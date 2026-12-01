# Pearch.ai MCP
[![Trust Score](https://archestra.ai/mcp-catalog/api/badge/quality/Pearch-ai/mcp_pearch)](https://archestra.ai/mcp-catalog/pearch-ai__mcp_pearch)

MCP server for [Pearch.AI](https://pearch.ai): natural-language search over **people** and **companies/leads** (B2B). Use it from Claude, Cursor, VS Code, or any MCP-compatible client.

> [Evaluating AI Recruitment Sourcing Tools by Human Preference](https://arxiv.org/abs/2504.02463v1)

## Tools

| Tool | Description |
|------|-------------|
| **search_people** | People search with a natural-language `query` or structured `search_requirements`. Supports fast/pro/superfast search types, contact reveal & contact filters, real-time profile refresh, insights, and thread-based pagination/follow-ups. |
| **get_search_status** | Wait for a people search that is still running (by `thread_id`) and return its results. Free. |
| **list_searches** | Your recent people and company-leads searches, newest first, with `thread_id`, query, status, results and credits. Free. |
| **search_company_leads** | Find companies and leads/contacts within them (B2B). Example: company *"AI startups in SF, 50–200 employees"* + leads *"CTOs and engineering managers"*, with optional personalized outreach messages. |
| **get_profile** | Look up and enrich a single person by LinkedIn slug or email (contact reveal, real-time refresh, GitHub enrichment). |
| **get_user_info** | Authenticated user info: email, remaining credits, pricing plan. Free. |

### Credentials and response privacy

Personal recruiters and product backends can authenticate with a Pearch API key
in the connection's `Authorization: Bearer ...` header. OAuth is an alternative,
not a prerequisite for key-based users. Neither method puts credentials in tool
arguments. An account's `user.is_oauth` flag does not identify the authentication
method of the current connection.

Account results expose an explicit, typed set of user/billing fields. API keys,
tokens, unknown account fields, and known service diagnostics are excluded from
MCP responses. Upstream HTTP errors return a status and safe explanation instead
of their raw body. Existing profile data and authorized contact reveals remain
available. Missing fields or missing pricing units are unknown, not zero or free.

### Tool permissions and side effects

`search_people`, `search_company_leads`, and `get_profile` are not read-only:
they can create saved jobs, refresh/enrich stored information, or consume credits.
They advertise `readOnlyHint=false` and `idempotentHint=false`; repeating a call
is not guaranteed to be free of additional effects. `destructiveHint=true` is
conservative: their full set of modes is not guaranteed to make only additive
updates. This does not add a delete operation or change what these tools do.

`get_search_status`, `list_searches`, and `get_user_info` remain read-only.
All tools publish the same human-readable name in `title` and `annotations.title`
for compatibility with clients and directory validators.

Clients may request confirmation for operations with side effects. Cached thread
reads still follow the existing API rules; annotations describe all modes of a
tool, not the cost or effect of an individual call. Authentication, arguments,
pricing, polling and pagination are unchanged by this metadata correction.

### Long searches (Pro)

MCP clients drop a tool call that runs past their own limit (often 60 seconds), while a
Pro search usually takes 1–4 minutes. `search_people` therefore starts every new search
in the background (`async=true` on `/v2/search`) and waits up to `wait_seconds` (default
40). A search finished by then returns its results as before. Otherwise the call returns
at once with `status` `pending`/`running`, `thread_id` and `task_id`; the model then calls
`get_search_status(thread_id)`, which waits again and returns the results when the search
is done. Waiting costs nothing: the search is charged once, when it finishes, and the
returned `credits_used` is that charge.

- `wait_seconds=0` submits and returns `thread_id` and `task_id` immediately.
- Pagination with `thread_id` stays synchronous; pages of a finished search are cached.
- `list_searches` recovers `thread_id` of earlier searches, including ones started in the
  web app or through the API.

Status is read by polling `/v2/search` with the bare `thread_id`, which the API answers
with HTTP 202 while the first search is still running, so it works for OAuth sign-in as
well as API keys.

### Structured people search

Pass `search_requirements` to `search_people` when you already have a list of criteria:

```json
{
  "search_requirements": [
    {
      "search_requirement": "Software engineer with 5+ years of Python experience",
      "must_have": true
    },
    {
      "search_requirement": "Experience at a fintech company",
      "must_have": false
    }
  ],
  "search_type": "fast",
  "limit": 10,
  "insights": true,
  "reveal_emails": true
}
```

- `search_requirement`: required, non-empty text. Keep each criterion short and self-contained.
- `must_have`: `true` for mandatory criteria, `false` for nice-to-have preferences (the default).

The list must contain at least one requirement. `query` is optional when using
`search_requirements`; if both are supplied, the API gives `search_requirements`
precedence. See the [Pearch search API contract](https://apidocs.pearch.ai/reference/post_v2-search).

Both inputs support the same search options: search type, insights and scoring,
profile refresh, contact reveal and filters, strict filtering, low-confidence
results, time budget, pagination, response fields, profile exclusions, and free
masked results. Search-type restrictions are the same for both inputs; for example,
`superfast` does not support insights, profile scoring, or high freshness.

For pagination, send the returned `thread_id` with `limit` and optionally `offset`,
omitting `query` and `search_requirements`. To change criteria, start a new search
without `thread_id`. Existing `query` calls and thread follow-ups are still forwarded
as before; the API decides which follow-up parameters it accepts.

`custom_filters` is not exposed by this MCP server. Express criteria in `query` or
`search_requirements` instead.

## Remote server (recommended)

The hosted server lives at `https://mcp.pearch.ai/mcp` and supports two auth schemes at once:

### OAuth (no key handling)

Add the server without any headers — OAuth-capable clients (Claude, Cursor, VS Code) discover the flow automatically and open a Google sign-in. Sign in with the Google account whose email matches your Pearch account:

```bash
claude mcp add --transport http pearch https://mcp.pearch.ai/mcp
```

Your searches bill credits against your own Pearch account. If your Pearch account has no API key yet, create one first in the [Pearch.ai Dashboard](https://platform.pearch.ai/dashboard).

### API key

Pass the same Pearch API key as `api.pearch.ai`:

```json
{
  "mcpServers": {
    "Pearch.ai": {
      "url": "https://mcp.pearch.ai/mcp",
      "headers": {
        "Authorization": "Bearer ${env:PEARCH_API_KEY}"
      }
    }
  }
}
```

Use **`test_mcp_key`** for **masked (sample) results** — no sign-up required.

## Local (stdio) installation

Requires **Python 3.10+** and `pip install -r requirements.txt` (or `pip install fastmcp`).

### Claude Desktop / Claude Code

```bash
fastmcp install claude-desktop pearch_mcp.py --env PEARCH_API_KEY=test_mcp_key
```

Or manually under `mcpServers`:

```json
"Pearch.ai": {
  "command": "python",
  "args": ["/path/to/mcp_pearch/pearch_mcp.py"],
  "env": { "PEARCH_API_KEY": "test_mcp_key" }
}
```

### Cursor

```bash
fastmcp install cursor pearch_mcp.py --env PEARCH_API_KEY=test_mcp_key
```

Replace `test_mcp_key` with your dashboard key for full results.

## Running your own HTTP server

```bash
uvicorn pearch_mcp:app --host 0.0.0.0 --port 8000
```

Health: `GET /health` or `/healthcheck` (reports the auth mode).

### Environment variables

| Variable | Default | Purpose |
|----------|---------|---------|
| `PEARCH_MCP_AUTH` | `api_key` | `pearch_oauth` \| `oauth` \| `api_key` \| `none`. `pearch_oauth` signs users in with their Pearch account (Supabase Auth); `oauth` signs in with Google. In both OAuth modes raw API-key bearers are still accepted (dual auth). |
| `PEARCH_MCP_BASE_URL` | `http://localhost:8000` | Public URL of this server. OAuth metadata, token audience, and the `/auth/callback` redirect URI all derive from it. |
| `PEARCH_MCP_SUPABASE_URL` / `PEARCH_MCP_SUPABASE_CLIENT_ID` / `PEARCH_MCP_SUPABASE_CLIENT_SECRET` | — | Pearch's Supabase project URL and a **confidential** OAuth app registered there (Authentication → OAuth Apps; redirect URI `<base_url>/auth/callback`). Required in `pearch_oauth` mode. |
| `PEARCH_MCP_GOOGLE_CLIENT_ID` / `PEARCH_MCP_GOOGLE_CLIENT_SECRET` | — | Google OAuth 2.0 Web application client (register `<base_url>/auth/callback` as a redirect URI). Required in `oauth` mode. |
| `PEARCH_MCP_INTERNAL_TOKEN` | — | Shared secret for internal email→API-key mapping and request-source signing. Required in `oauth` mode and for verified MCP attribution with API keys. Must match the backend's `MCP_INTERNAL_TOKEN`; never distribute to end users. |
| `PEARCH_MCP_OAUTH_STORE` | `disk` | `redis` keeps OAuth state (client registrations, tokens — encrypted) in Redis so it survives restarts and allows >1 replica. |
| `PEARCH_MCP_OAUTH_REDIS_HOST` / `REDIS_ENDPOINT`, `REDIS_PORT`, `PEARCH_MCP_OAUTH_REDIS_DB` / `REDIS_DB`, `REDIS_PASSWORD`, `REDIS_SSL` | —, `6379`, `4`, —, `false` | Redis connection for the OAuth store. Set `REDIS_SSL=true` for TLS-only services such as Azure Managed Redis. |
| `PEARCH_MCP_OAUTH_REDIS_PREFIX` | `mcp-pearch` | Prefix applied to every OAuth collection so one Redis database can safely host multiple applications. |
| `PEARCH_MCP_ALLOWED_CLIENT_REDIRECT_URIS` | built-in list | Comma-separated fnmatch patterns for MCP client redirect URIs (`*` = any). |
| `PEARCH_MCP_TOKEN_CACHE_TTL_S` | `300` | Verified-identity cache TTL; also the revocation lag. |
| `PEARCH_API_URL` | `https://api.pearch.ai` | Server-controlled Pearch API base. Tools cannot override it. Use the final URL: API redirects are refused. |
| `PEARCH_API_KEY` | `test_mcp_key` | Fallback key for stdio/local use. |
| `PEARCH_MCP_SEARCH_WAIT_S` | `40` | Default time a tool call waits for a background people search before handing back `thread_id`. Keep it below the clients' tool-call limit. |
| `PEARCH_MCP_POLL_INTERVAL_S` | `2` | Interval between status polls while waiting. |
| `MCP_DISABLE_AUTH` | — | `1` is equivalent to `PEARCH_MCP_AUTH=none` (local dev only). |

Enabling `pearch_oauth`: first list the Supabase OAuth app's client id in `MCP_OAUTH_CLIENT_IDS` on the Pearch API. Without it sign-in succeeds but every tool call is refused (HTTP 403), and the MCP logs `the Pearch API refused a token obtained through sign-in`.

Tool requests to the Pearch API include `X-Pearch-Source: mcp` on both POST and GET calls,
including people search, company-leads search, pagination, and profile enrichment. The
hosted server also sends `X-Pearch-Source-Signature` when the internal secret is configured
and the destination origin matches `PEARCH_API_URL`. The HMAC binds the bearer credential,
method, decoded path plus raw query, body, and timestamp. The backend accepts signatures
within 300 seconds, so server clocks must be synchronized. API requests use only the
server-configured destination; redirects are refused before forwarding any credentials.

The backend records verified MCP traffic as `api_calls.request_source` for analytics and
DevAdmin history. A bare source header is insufficient. Unsigned self-hosted MCP traffic
using API keys remains `api`; authenticated allowlisted OAuth clients are recognized without
headers. Deploy signing before enabling backend source logging, after applying its database
migration. Older backends ignore the headers. Authentication, account attribution, and
billing are unchanged.

In the OAuth modes the ingress/reverse proxy must route the **whole host** to the server, not just `/mcp`: the flow adds `/.well-known/oauth-*`, `/authorize`, `/token`, `/register`, `/revoke`, `/consent`, and `/auth/callback`.

## Development

```bash
export PEARCH_API_KEY='test_mcp_key'   # or your key for full results
fastmcp dev inspector pearch_mcp.py
```

Tests (the OAuth flow is exercised end to end against a fake Supabase and a fake Pearch API):

```bash
pip install -r requirements.txt pytest pytest-asyncio respx httpx
python -m pytest
```

## Privacy Policy

Pearch.AI's privacy policy: https://pearch.ai/privacy-policy — covers data collection, usage, storage, third-party sharing, retention, and contact information. Data deletion / opt-out: https://pearch.ai/opt-out. Terms of service: https://pearch.ai/tos.

## Support

- [Open an issue](https://github.com/Pearch-ai/mcp_pearch/issues)
- [f@pearch.ai](mailto:f@pearch.ai)

## License

MIT — see [LICENSE](LICENSE).

## Tool connection settings and migration

All six tools obtain credentials from the authenticated MCP connection. `api_key` and
`base_url` are no longer tool arguments. OAuth and `Authorization: Bearer <key>`
connections continue to work; local stdio uses `PEARCH_API_KEY` (default `test_mcp_key`
for masked samples). Only the server operator can set `PEARCH_API_URL`.

Refresh the connector's tool list after upgrading. Older clients that send either
removed argument, including null or empty values, receive a migration error before
any tool request reaches the Pearch API. Remove those arguments and configure the
credential on the connection. They are deliberately not ignored: silently switching
from an explicit demo key to the signed-in user's key could spend credits unexpectedly.
To change accounts or use the demo key, change the connection credential.

Pearch API redirects (all HTTP 3xx) are refused, including during token verification
and legacy Google email-to-key mapping. For a self-hosted API, configure its final URL
directly. OAuth browser redirects are unaffected. Search options, async polling,
pagination, source signatures and credit accounting remain unchanged.

### Webhook migration

`search_people` no longer accepts `webhook_url`. MCP returns search results in the
conversation: if a search returns `pending`/`running`, call `get_search_status` with
its `thread_id` until it finishes. History and pagination continue to work.

Older calls containing `webhook_url`, including null or empty values, are rejected
before starting a search or sending a search request to the Pearch API. Remove the
argument, refresh the tool list, and retry. The error does not echo the supplied URL.
The argument is not silently ignored: an automation expecting a webhook must migrate
to polling or use a direct Pearch API integration. This MCP change does not change
the direct API's webhook contract.
