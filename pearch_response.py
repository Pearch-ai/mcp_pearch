"""Customer-facing MCP projections. Authentication consumes the original API response.

Only tool responses cross this boundary: never use the projected account to
authenticate a connection. No credentials or raw payloads are logged here.
"""
import math
import re
from typing import Any

_SECRET = re.compile(r'api.?key|authorization|password|secret|token|cookie|credential', re.I)
_BEARER = re.compile(r'\bBearer\s+[A-Za-z0-9._~+/=-]+', re.I)
_ASSIGNMENT = re.compile(
    r'''((?:api[_ -]?key|password|secret|(?:access[_ -]?|refresh[_ -]?)?token|authorization|cookie|credential)["']?\s*[=:]\s*)'''
    r'''(?:"(?P<double>(?:\\.|[^"\\])*)"|'(?P<single>(?:\\.|[^'\\])*)'|(?P<bare>[^\s,;}"']+))''', re.I,
)
_INTERNAL = {'trace_url', 'langsmith_url', 'tpsql_meta', 'retrieval_epoch_stats',
             'tpsql_search_stop', 'internal', 'debug', 'raw_provider', 'stack_trace', 'traceback',
             'sql_filter', 'force_llm_scoring', 'd1_scoring', 'retrieval_rank',
             'ultra_final_score', 'ultra_match_probabilities', 'ultra_requirement_importances',
             'requirement_decision_is_llm_based', 'applied_search_requirement_indices',
             'applied_search_requirements_bitset', 'search_requirements_stats'}
_IDENTIFIERS = {'thread_id', 'task_id', 'uuid', 'docid'}


def clean_response(data: Any, known_secrets: tuple[str, ...] = ()) -> Any:
    """Remove secret/diagnostic keys and redact secret copies in otherwise useful data.

    This preserves professional profiles and contact reveals that were explicitly
    requested. Unknown account fields additionally require safe_account's allowlist.
    """
    secrets = {s for s in known_secrets if isinstance(s, str) and s}

    def collect(value, sensitive=False):
        if isinstance(value, dict):
            for key, child in value.items():
                collect(child, sensitive or bool(_SECRET.search(str(key))) or str(key).lower() == 'token')
        elif isinstance(value, list):
            for child in value: collect(child, sensitive)
        elif isinstance(value, str):
            if sensitive and value: secrets.add(value)
            # Arbitrary profile/query text is untrusted. Inline "secret=1" must
            # never establish a global rule that rewrites every UUID or key.

    collect(data)
    ordered = sorted(secrets, key=len, reverse=True)

    def text(value):
        for secret in ordered: value = value.replace(secret, '[REDACTED]')
        return _ASSIGNMENT.sub(r'\1[REDACTED]', _BEARER.sub('Bearer [REDACTED]', value))

    def walk(value):
        if isinstance(value, dict):
            result = {}
            for key, child in value.items():
                name = str(key)
                if _SECRET.search(name) or name.lower() in _INTERNAL:
                    continue
                if name in _IDENTIFIERS and isinstance(child, str):
                    if any(secret in child for secret in ordered):
                        raise ValueError('An upstream identifier contains credential data')
                    result[name] = child  # Opaque identifiers are never rewritten.
                elif any(secret in name for secret in ordered):
                    continue  # Never emit credentials as keys, or rename structural keys.
                else:
                    result[name] = walk(child)
            return result
        if isinstance(value, list): return [walk(v) for v in value]
        if isinstance(value, str): return text(value)
        return value

    return walk(data)


def _fields(value, *, strings=(), numbers=(), booleans=(), nullable=()):
    if not isinstance(value, dict): return {}
    result = {}
    for name, item in value.items():
        if name in nullable and item is None:
            result[name] = None
        elif name in strings and type(item) is str and '[REDACTED]' not in item:
            result[name] = item
        elif name in numbers and (type(item) is int or type(item) is float and math.isfinite(item)):
            result[name] = item
        elif name in booleans and type(item) is bool:
            result[name] = item
    return result


def safe_account(data: dict[str, Any]) -> dict[str, Any]:
    """Typed, default-deny account projection; missing values remain unknown.

    is_oauth is the backend's account attribute, not proof of how the current MCP
    connection authenticated. Keep pricing units/descriptions supplied by the API;
    never invent a tariff or change credits to currency.
    """
    data = clean_response(data)
    result = _fields(data, strings={'organization_id'}, numbers={'credits_remaining'},
                     booleans={'credits_stale', 'first_purchase_offer_eligible'})
    result['user'] = _fields(data.get('user'), strings={'email', 'sub_client', 'credits_expiry_date_at'},
                             booleans={'is_oauth'}, nullable={'sub_client', 'credits_expiry_date_at'})
    if isinstance(data.get('pricing'), list):
        result['pricing'] = []
        for row in data['pricing']:
            price = _fields(row, strings={'id', 'description', 'unit', 'currency'}, numbers={'credits'})
            if price.get('id') and 'credits' in price: result['pricing'].append(price)
    if isinstance(data.get('credit_limits'), dict):
        result['credit_limits'] = _fields(data['credit_limits'], numbers={'daily', 'monthly'},
                                           booleans={'enabled'}, nullable={'daily', 'monthly'})
    billing = data.get('billing')
    if isinstance(billing, dict):
        safe = _fields(billing, strings={'plan', 'state', 'currency', 'credits_expiry_date_at'},
                       numbers={'cost_per_credit', 'credits_validity_months', 'first_purchase_bonus_multiplier'},
                       booleans={'autocharge_enabled', 'first_purchase_bonus_eligible', 'packages_enabled'})
        if isinstance(billing.get('limits'), dict):
            caps = {'search_rpm', 'enrichment_rpm', 'docid_blacklist_max', 'docid_whitelist_max'}
            safe['limits'] = _fields(billing['limits'], numbers=caps, nullable=caps,
                                      booleans={'contact_availability_filters', 'custom_filters'})
        if 'trial' in billing:
            safe['trial'] = None if billing['trial'] is None else _fields(billing['trial'],
                strings={'started_at', 'expires_at'}, numbers={'credits_granted', 'days'}, booleans={'active'})
        if isinstance(billing.get('packages'), list):
            safe['packages'] = [_fields(p, strings={'price_id', 'interval', 'currency'}, numbers={'credits', 'price_usd'},
                                        booleans={'purchasable'}) for p in billing['packages'] if isinstance(p, dict)]
        result['billing'] = safe
    if isinstance(data.get('purchased_price_ids'), list):
        result['purchased_price_ids'] = [v for v in data['purchased_price_ids'] if type(v) is str and '[REDACTED]' not in v]
    return result
