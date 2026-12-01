"""Credentials belong to connections, never to MCP content or structuredContent."""
import json
import pytest
from fastmcp import Client

import pearch_mcp
from pearch_response import clean_response, safe_account
from test_api_boundary import TOOLS, serve


@pytest.mark.parametrize('tool', TOOLS)
async def test_search_implementation_fields_never_cross_tool_boundary(monkeypatch, tool):
    public_requirement = {'requirement': 'Prior Python experience', 'must_have': True}
    payload = {**account(), 'status': 'Done', 'thread_id': 'existing-thread',
        'credits_used': 10, 'credits_breakdown': {'total': 0, 'items': []},
        'search_requirements': [{**public_requirement, 'sql_filter': 'private-query-plan',
            'force_llm_scoring': True}],
        'search_requirements_stats': [{'weighted_gap': 0.1}],
        'search_results': [{'docid': 'person-fixture', 'score': 4,
            'profile': {'title': 'Python engineer', 'd1_scoring': {'model': 'private-model-id'},
                'retrieval_rank': 14, 'ultra_final_score': 98,
                'ultra_match_probabilities': [0.98], 'ultra_requirement_importances': [1],
                'requirement_decision_is_llm_based': [True], 'applied_search_requirements_bitset': '1',
                'applied_search_requirement_indices': [0], 'applied_search_filters': [public_requirement]},
            'insights': {'overall_summary': 'Prior Python experience supported.'}}]}
    with serve(lambda r: (200, {}, payload)) as (url, _):
        monkeypatch.setenv('PEARCH_API_URL', url)
        monkeypatch.setenv('PEARCH_API_KEY', 'connection-fixture-key')
        async with Client(pearch_mcp.mcp) as client:
            reply = await client.call_tool(tool, TOOLS[tool])
        for surface in [reply.data, *[json.loads(c.text) for c in reply.content if hasattr(c, 'text')]]:
            encoded = json.dumps(surface)
            for field in ('sql_filter', 'force_llm_scoring', 'd1_scoring', 'private-model-id',
                          'private-query-plan', 'retrieval_rank', 'ultra_final_score',
                          'ultra_match_probabilities', 'ultra_requirement_importances',
                          'requirement_decision_is_llm_based', 'applied_search_requirements_bitset',
                          'applied_search_requirement_indices', 'search_requirements_stats'):
                assert field not in encoded
            if tool not in ('get_user_info', 'list_searches'):
                assert surface['search_requirements'] == [public_requirement]
                assert surface['search_results'][0]['score'] == 4
                assert surface['search_results'][0]['insights']['overall_summary']
                assert surface['search_results'][0]['profile']['applied_search_filters'] == [public_requirement]
                # Do not hide or invent a reconciliation of upstream billing contradictions.
                assert surface['credits_used'] == 10
                assert surface['credits_breakdown']['total'] == 0


@pytest.mark.parametrize('field', ['session_token', 'auth_token', 'sessionToken', 'authToken', 'session-token', 'AUTH_TOKEN'])
def test_token_name_variants_and_their_copies_are_removed(field):
    source = {'profile': {field: 'nested-private-credential', 'summary': 'copied nested-private-credential'}}
    result = clean_response(source)
    assert field not in result['profile']
    assert 'nested-private-credential' not in json.dumps(result)
    assert source['profile'][field] == 'nested-private-credential'


@pytest.mark.parametrize('inline', ['password=thread_id', 'secret=1', 'secret=AI', 'Bearer thread_id'])
def test_untrusted_text_cannot_rewrite_keys_identifiers_or_other_profile_fields(inline):
    payload = {'thread_id': '11111111-1111-4111-8111-111111111111',
               'status': 'Done', 'profile': {'summary': inline, 'headline': 'AI engineer'}}
    result = clean_response(payload)
    assert result['thread_id'] == payload['thread_id']
    assert result['profile']['headline'] == 'AI engineer'
    assert result['profile']['summary'] != inline


def test_identifier_that_contains_a_real_credential_fails_without_corrupting_it():
    with pytest.raises(ValueError, match='credential data'):
        clean_response({'thread_id': 'credential-fixture'}, ('credential-fixture',))


def test_account_rejects_mistyped_fields_without_inventing_zero_balance():
    result = safe_account({'credits_remaining': 'unknown', 'user': {'email': {'token': 'nested'}, 'is_oauth': 'true'},
                           'pricing': [{'id': 'fast', 'credits': True}], 'billing': {'cost_per_credit': float('nan')}})
    assert 'credits_remaining' not in result
    assert result['user'] == {}
    assert result['pricing'] == []
    assert 'cost_per_credit' not in result['billing']


async def test_poll_preserves_id_when_pending_payload_contains_secret_looking_text(monkeypatch):
    thread = '11111111-1111-4111-8111-111111111111'
    def reply(request):
        body = json.loads(request['body'])
        if 'thread_id' not in body:
            return 202, {}, {'thread_id': thread, 'profile': {'summary': 'password=thread_id secret=1'}}
        assert body['thread_id'] == thread
        return 200, {}, {'thread_id': thread, 'status': 'Done', 'search_results': []}
    with serve(reply) as (url, requests):
        monkeypatch.setenv('PEARCH_API_URL', url)
        monkeypatch.setenv('PEARCH_API_KEY', 'connection-fixture-key')
        async with Client(pearch_mcp.mcp) as client:
            response = await client.call_tool('search_people', {'query': 'engineer', 'wait_seconds': 1})
        assert response.data['thread_id'] == thread
        assert len(requests) == 2


def account():
    return {
        'user': {'email': 'recruiter@example.test', 'api_key': 'hidden-account-credential', 'is_oauth': True,
                 'sub_client': None, 'future_private_field': 'private-user-note'},
        'credits_remaining': 42, 'credits_stale': False, 'organization_id': 'org-fixture',
        'pricing': [{'id': 'fast_search_cost', 'credits': 1, 'description': 'per returned profile',
                     'internal_note': 'pricing-secret'}],
        'credit_limits': {'enabled': True, 'daily': None, 'monthly': 100},
        'billing': {'plan': 'self_service', 'cost_per_credit': 0.1, 'trial': None,
                    'limits': {'search_rpm': 60, 'contact_availability_filters': False, 'docid_whitelist_max': None},
                    'packages': [{'credits': 100, 'price_usd': 10, 'price_id': 'price-test', 'interval': 'month', 'purchasable': True}],
                    'future_secret': 'private-billing-note'},
        'unknown_future_object': {'value': 'unknown-internal-value'},
    }


async def test_account_allowlist_preserves_billing_without_exposing_private_fields(monkeypatch):
    with serve(lambda r: (200, {}, account())) as (url, requests):
        monkeypatch.setenv('PEARCH_API_URL', url)
        monkeypatch.setenv('PEARCH_API_KEY', 'connection-fixture-key')
        async with Client(pearch_mcp.mcp) as client:
            reply = await client.call_tool('get_user_info', {})
        raw = json.dumps(reply.data)
        for value in ('api_key', 'hidden-account-credential', 'private-user-note', 'pricing-secret',
                      'private-billing-note', 'unknown-internal-value'):
            assert value not in raw
        assert reply.data['user']['email'] == 'recruiter@example.test'
        assert reply.data['user']['is_oauth'] is True  # Account flag, not the current connection mechanism.
        assert reply.data['credits_remaining'] == 42
        assert reply.data['pricing'][0]['credits'] == 1
        assert reply.data['credit_limits']['daily'] is None
        assert reply.data['billing']['limits']['docid_whitelist_max'] is None
        assert reply.data['billing']['packages'][0]['price_usd'] == 10
        assert requests[-1]['headers']['Authorization'] == 'Bearer connection-fixture-key'


@pytest.mark.parametrize('tool', TOOLS)
async def test_all_tool_responses_remove_nested_secrets_and_diagnostics(monkeypatch, tool):
    payload = {**account(), 'thread_id': 'existing-thread', 'status': 'Done', 'api_call_history': [],
               'search_results': [{'docid': 'person-fixture', 'profile': {'headline': 'Engineer',
                   'accessToken': 'nested-secret', 'summary': 'hidden-account-credential nested-secret connection-fixture-key'},
                   'trace_url': 'https://internal.invalid/trace'}],
               'profile': {'name': 'Person', 'password': 'profile-secret'},
               'langsmith_url': 'https://internal.invalid/debug', 'tpsql_meta': {'table': 'internal-index'},
               'echo': 'hidden-account-credential connection-fixture-key'}
    with serve(lambda r: (200, {}, payload)) as (url, _):
        monkeypatch.setenv('PEARCH_API_URL', url)
        monkeypatch.setenv('PEARCH_API_KEY', 'connection-fixture-key')
        async with Client(pearch_mcp.mcp) as client:
            reply = await client.call_tool(tool, TOOLS[tool])
        raw = json.dumps({'data': reply.data, 'content': [c.model_dump() for c in reply.content]})
        for value in ('hidden-account-credential', 'nested-secret', 'profile-secret', 'connection-fixture-key',
                      'api_key', 'accessToken', 'langsmith_url', 'trace_url', 'internal-index'):
            assert value not in raw


@pytest.mark.parametrize('status', [400, 401, 403, 429, 500])
async def test_http_errors_do_not_echo_upstream_body(monkeypatch, status, caplog):
    payload = {'error': 'SQL stack trace: unlabelled-internal-secret', 'api_key': 'hidden-account-credential'}
    with serve(lambda r: (status, {}, payload)) as (url, _):
        monkeypatch.setenv('PEARCH_API_URL', url)
        monkeypatch.setenv('PEARCH_API_KEY', 'connection-fixture-key')
        async with Client(pearch_mcp.mcp) as client:
            reply = await client.call_tool('get_user_info', {}, raise_on_error=False)
        assert reply.is_error
        raw = json.dumps([c.model_dump() for c in reply.content]) + caplog.text
        for value in ('unlabelled-internal-secret', 'hidden-account-credential', 'connection-fixture-key', 'SQL stack trace'):
            assert value not in raw
        assert str(status) in raw
