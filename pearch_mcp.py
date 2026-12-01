"""Pearch.ai MCP server.

Natural-language and structured people search, and company-leads search over the Pearch API.

Auth modes (PEARCH_MCP_AUTH):
  oauth   — Google OAuth via FastMCP's OAuthProxy: the MCP client does DCR + the
            authorization-code flow against THIS server, which proxies to Google;
            the verified Google email is mapped to the user's Pearch API key
            through an internal Pearch API endpoint. Raw Pearch API keys sent as
            a plain bearer keep working in this mode too (dual auth).
  pearch_oauth — sign in with the Pearch account: the same OAuthProxy flow, but
            the upstream is Pearch's own Supabase Auth OAuth server instead of
            Google. The Supabase access token stays on this server (clients only
            ever receive tokens issued by this server) and is validated and sent
            to the Pearch API on every tool call; no API key is involved. Raw
            Pearch API keys keep working as a plain bearer (dual auth).
  api_key — Authorization: Bearer <pearch api key>, validated against the Pearch
            API (the historical scheme, default).
  none    — no auth (local dev only; MCP_DISABLE_AUTH=1 is equivalent).
"""

import asyncio
import base64
import hashlib
import hmac
import html
import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AccessToken, TokenVerifier
from fastmcp.server.auth import oauth_proxy as _fastmcp_oauth_proxy
from fastmcp.server.auth.oauth_proxy import OAuthProxy
from fastmcp.utilities.ui import create_page
from fastmcp.server.auth.providers.google import GoogleTokenVerifier
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.event_store import EventStore
from fastmcp.server.middleware import Middleware
from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse
from pearch_response import clean_response, safe_account

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
log = logging.getLogger("pearch_mcp")

_DEFAULT_BASE_URL = "https://api.pearch.ai"
_TIMEOUT = 1800
_AUTH_TIMEOUT = 30

_SEARCH_WAIT_S = int(os.environ.get("PEARCH_MCP_SEARCH_WAIT_S", "40"))
_POLL_INTERVAL_S = float(os.environ.get("PEARCH_MCP_POLL_INTERVAL_S", "2"))
_HISTORY_PATHS = "/v2/search,/v2/search/submit,/v2/search_company_leads"
_HISTORY_PAGE = 100

_DEFAULT_API_KEY = "test_mcp_key"

_AUTH_MODE = os.environ.get("PEARCH_MCP_AUTH", "api_key").lower()
if os.environ.get("MCP_DISABLE_AUTH") == "1":
    _AUTH_MODE = "none"

# Public URL of this server. OAuth metadata, the fixed upstream redirect URI
# (<base>/auth/callback) and the token audience are all derived from it, so it
# MUST match the host clients actually connect to.
_BASE_URL = os.environ.get("PEARCH_MCP_BASE_URL", "http://localhost:8000").rstrip("/")

# The upstream identity is re-validated on EVERY MCP request (FastMCP swaps its
# JWT for the upstream token per request), so cache verified identities.
_TOKEN_CACHE_TTL_S = int(os.environ.get("PEARCH_MCP_TOKEN_CACHE_TTL_S", "300"))
_TOKEN_CACHE_MAX = 512

# Redirect-URI patterns (fnmatch) for MCP clients. A URI the client listed at
# DCR time is always accepted by FastMCP's ProxyDCRClient, so this list cannot
# lock a new client out — the consent screen is the real confused-deputy
# defence. Override with PEARCH_MCP_ALLOWED_CLIENT_REDIRECT_URIS
# (comma-separated, or `*` for any).
_DEFAULT_CLIENT_REDIRECT_URIS = [
    "http://localhost:*",
    "http://127.0.0.1:*",
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
    "https://*.pearch.ai/*",
    "cursor://*",
    "vscode://*",
    "vscode-insiders://*",
]


def _api_root() -> str:
    return (os.environ.get("PEARCH_API_URL") or _DEFAULT_BASE_URL).rstrip("/")


class _ApiRedirectError(urllib.error.URLError):
    """Locally generated error with a fixed, customer-safe explanation."""


class _RejectApiRedirects(urllib.request.HTTPErrorProcessor):
    """Stop API redirects before urllib can forward credentials or signed headers."""

    def http_response(self, request, response):
        if 300 <= response.code < 400:
            response.close()
            raise _ApiRedirectError(
                "Pearch API redirects are disabled; configure the final PEARCH_API_URL."
            )
        return super().http_response(request, response)

    https_response = http_response


def _open_api_request(request: urllib.request.Request, *, timeout: float):
    # A private opener leaves OAuth's browser redirects and other clients alone.
    return urllib.request.build_opener(_RejectApiRedirects()).open(request, timeout=timeout)


def _client_redirect_uris() -> list[str] | None:
    raw = os.environ.get("PEARCH_MCP_ALLOWED_CLIENT_REDIRECT_URIS")
    if raw is None:
        return list(_DEFAULT_CLIENT_REDIRECT_URIS)
    if raw.strip() == "*":
        return None
    return [p.strip() for p in raw.split(",") if p.strip()]


# Monochrome logos of the clients we recognise (Simple Icons, CC0 artwork; the brands' own
# guidelines still apply). Shown only when the return address itself proves the client.
_CLIENT_ICONS = {
    'claude': '<svg fill="#111827" role="img" viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><path d="m4.7144 15.9555 4.7174-2.6471.079-.2307-.079-.1275h-.2307l-.7893-.0486-2.6956-.0729-2.3375-.0971-2.2646-.1214-.5707-.1215-.5343-.7042.0546-.3522.4797-.3218.686.0608 1.5179.1032 2.2767.1578 1.6514.0972 2.4468.255h.3886l.0546-.1579-.1336-.0971-.1032-.0972L6.973 9.8356l-2.55-1.6879-1.3356-.9714-.7225-.4918-.3643-.4614-.1578-1.0078.6557-.7225.8803.0607.2246.0607.8925.686 1.9064 1.4754 2.4893 1.8336.3643.3035.1457-.1032.0182-.0728-.164-.2733-1.3539-2.4467-1.445-2.4893-.6435-1.032-.17-.6194c-.0607-.255-.1032-.4674-.1032-.7285L6.287.1335 6.6997 0l.9957.1336.419.3642.6192 1.4147 1.0018 2.2282 1.5543 3.0296.4553.8985.2429.8318.091.255h.1579v-.1457l.1275-1.706.2368-2.0947.2307-2.6957.0789-.7589.3764-.9107.7468-.4918.5828.2793.4797.686-.0668.4433-.2853 1.8517-.5586 2.9021-.3643 1.9429h.2125l.2429-.2429.9835-1.3053 1.6514-2.0643.7286-.8196.85-.9046.5464-.4311h1.0321l.759 1.1293-.34 1.1657-1.0625 1.3478-.8804 1.1414-1.2628 1.7-.7893 1.36.0729.1093.1882-.0183 2.8535-.607 1.5421-.2794 1.8396-.3157.8318.3886.091.3946-.3278.8075-1.967.4857-2.3072.4614-3.4364.8136-.0425.0304.0486.0607 1.5482.1457.6618.0364h1.621l3.0175.2247.7892.522.4736.6376-.079.4857-1.2142.6193-1.6393-.3886-3.825-.9107-1.3113-.3279h-.1822v.1093l1.0929 1.0686 2.0035 1.8092 2.5075 2.3314.1275.5768-.3218.4554-.34-.0486-2.2039-1.6575-.85-.7468-1.9246-1.621h-.1275v.17l.4432.6496 2.3436 3.5214.1214 1.0807-.17.3521-.6071.2125-.6679-.1214-1.3721-1.9246L14.38 17.959l-1.1414-1.9428-.1397.079-.674 7.2552-.3156.3703-.7286.2793-.6071-.4614-.3218-.7468.3218-1.4753.3886-1.9246.3157-1.53.2853-1.9004.17-.6314-.0121-.0425-.1397.0182-1.4328 1.9672-2.1796 2.9446-1.7243 1.8456-.4128.164-.7164-.3704.0667-.6618.4008-.5889 2.386-3.0357 1.4389-1.882.929-1.0868-.0062-.1579h-.0546l-6.3385 4.1164-1.1293.1457-.4857-.4554.0608-.7467.2307-.2429 1.9064-1.3114Z"/></svg>',
    'openai': '<svg fill="#111827" role="img" viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><path d="M22.2819 9.8211a5.9847 5.9847 0 0 0-.5157-4.9108 6.0462 6.0462 0 0 0-6.5098-2.9A6.0651 6.0651 0 0 0 4.9807 4.1818a5.9847 5.9847 0 0 0-3.9977 2.9 6.0462 6.0462 0 0 0 .7427 7.0966 5.98 5.98 0 0 0 .511 4.9107 6.051 6.051 0 0 0 6.5146 2.9001A5.9847 5.9847 0 0 0 13.2599 24a6.0557 6.0557 0 0 0 5.7718-4.2058 5.9894 5.9894 0 0 0 3.9977-2.9001 6.0557 6.0557 0 0 0-.7475-7.0729zm-9.022 12.6081a4.4755 4.4755 0 0 1-2.8764-1.0408l.1419-.0804 4.7783-2.7582a.7948.7948 0 0 0 .3927-.6813v-6.7369l2.02 1.1686a.071.071 0 0 1 .038.052v5.5826a4.504 4.504 0 0 1-4.4945 4.4944zm-9.6607-4.1254a4.4708 4.4708 0 0 1-.5346-3.0137l.142.0852 4.783 2.7582a.7712.7712 0 0 0 .7806 0l5.8428-3.3685v2.3324a.0804.0804 0 0 1-.0332.0615L9.74 19.9502a4.4992 4.4992 0 0 1-6.1408-1.6464zM2.3408 7.8956a4.485 4.485 0 0 1 2.3655-1.9728V11.6a.7664.7664 0 0 0 .3879.6765l5.8144 3.3543-2.0201 1.1685a.0757.0757 0 0 1-.071 0l-4.8303-2.7865A4.504 4.504 0 0 1 2.3408 7.872zm16.5963 3.8558L13.1038 8.364 15.1192 7.2a.0757.0757 0 0 1 .071 0l4.8303 2.7913a4.4944 4.4944 0 0 1-.6765 8.1042v-5.6772a.79.79 0 0 0-.407-.667zm2.0107-3.0231l-.142-.0852-4.7735-2.7818a.7759.7759 0 0 0-.7854 0L9.409 9.2297V6.8974a.0662.0662 0 0 1 .0284-.0615l4.8303-2.7866a4.4992 4.4992 0 0 1 6.6802 4.66zM8.3065 12.863l-2.02-1.1638a.0804.0804 0 0 1-.038-.0567V6.0742a4.4992 4.4992 0 0 1 7.3757-3.4537l-.142.0805L8.704 5.459a.7948.7948 0 0 0-.3927.6813zm1.0976-2.3654l2.602-1.4998 2.6069 1.4998v2.9994l-2.5974 1.4997-2.6067-1.4997Z"/></svg>',
    'cursor': '<svg fill="#111827" role="img" viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><path d="M11.503.131 1.891 5.678a.84.84 0 0 0-.42.726v11.188c0 .3.162.575.42.724l9.609 5.55a1 1 0 0 0 .998 0l9.61-5.55a.84.84 0 0 0 .42-.724V6.404a.84.84 0 0 0-.42-.726L12.497.131a1.01 1.01 0 0 0-.996 0M2.657 6.338h18.55c.263 0 .43.287.297.515L12.23 22.918c-.062.107-.229.064-.229-.06V12.335a.59.59 0 0 0-.295-.51l-9.11-5.257c-.109-.063-.064-.23.061-.23"/></svg>',
    'visualstudiocode': '<svg fill="#111827" role="img" viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><path d="M23.15 2.587L18.21.21a1.494 1.494 0 0 0-1.705.29l-9.46 8.63-4.12-3.128a.999.999 0 0 0-1.276.057L.327 7.261A1 1 0 0 0 .326 8.74L3.899 12 .326 15.26a1 1 0 0 0 .001 1.479L1.65 17.94a.999.999 0 0 0 1.276.057l4.12-3.128 9.46 8.63a1.492 1.492 0 0 0 1.704.29l4.942-2.377A1.5 1.5 0 0 0 24 20.06V3.939a1.5 1.5 0 0 0-.85-1.352zm-5.146 14.861L10.826 12l7.178-5.448v10.896z"/></svg>',
}
# (icon, https domains that prove the vendor, deep-link schemes of local apps, words in a declared name)
_CLIENT_BRANDS = (
    ("claude", ("claude.ai", "claude.com", "anthropic.com"), (), ("claude",)),
    ("openai", ("chatgpt.com", "openai.com"), (), ("chatgpt", "openai", "codex")),
    ("cursor", (), ("cursor",), ("cursor",)),
    ("visualstudiocode", (), ("vscode", "vscode-insiders"), ("vs code", "vscode", "visual studio code")),
)
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_ON_THIS_COMPUTER = "App on this computer"


def client_icon_uri(key: str) -> str:
    return "data:image/svg+xml;base64," + base64.b64encode(_CLIENT_ICONS[key].encode()).decode()


def _recognise_client(client_name: str | None, redirect_uri: str) -> tuple[str | None, str]:
    """Which known client is asking, and the line that tells where it runs.

    A client names and describes itself when it registers, so a name proves nothing. The
    return address does: the code is delivered there, so only a vendor's own https domain
    (exact host or a subdomain, never a lookalike) counts as verified. Apps on this computer
    (localhost, editor deep links) can be named by anyone, so they are recognised by the
    declared name but labelled as such, and the address stays on the page.
    """
    parsed = urllib.parse.urlparse(redirect_uri)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme == "https":
        for icon, domains, _schemes, _words in _CLIENT_BRANDS:
            if any(host == domain or host.endswith("." + domain) for domain in domains):
                return icon, host
        return None, host
    if scheme == "http" and host in _LOCAL_HOSTS:
        name = (client_name or "").lower()
        for icon, _domains, _schemes, words in _CLIENT_BRANDS:
            if any(word in name for word in words):
                return icon, _ON_THIS_COMPUTER
        return None, _ON_THIS_COMPUTER
    for icon, _domains, schemes, _words in _CLIENT_BRANDS:
        if scheme in schemes:
            return icon, _ON_THIS_COMPUTER
    return None, host or scheme or "unknown address"


_ALLOWED_FLOWS_COOKIE = "PEARCH_ALLOWED_FLOWS"
_ALLOWED_FLOWS_MAX = 10
_ALLOWED_FLOWS_TTL_S = 15 * 60
_PEARCH_WORDMARK_URL = "https://platform.pearch.ai/pearch.png"
_CONSENT_SCOPE_LINES = {
    "email": "See your email address",
    "profile": "See your name and basic profile",
}
_CONSENT_HIDDEN_SCOPES = frozenset({"offline_access"})
_CONSENT_STYLES = """
    .pm-card { background: #fff; border: 1px solid #e5e7eb; border-radius: 0.75rem; box-shadow: 0 1px 3px rgba(0,0,0,0.1);
               max-width: 28rem; width: 100%; margin: 1rem; padding: 1.5rem; text-align: left; }
    .pm-card .pm-logo { display: block; width: 118px; height: 24px; margin: 0 0 1rem; }
    .pm-card h1 { font-size: 1.5rem; line-height: 1.25; font-weight: 600; margin: 0 0 0.5rem; color: #0a0a0a; }
    .pm-card .pm-muted { color: #6b7280; font-size: 0.875rem; }
    .pm-card .pm-client { display: flex; align-items: center; gap: 0.75rem; margin-bottom: 0.75rem; }
    .pm-card .pm-icon { display: inline-flex; align-items: center; justify-content: center; width: 2.5rem; height: 2.5rem;
                        border-radius: 0.5rem; background: #f3f4f6; }
    .pm-card .pm-icon img { width: 1.5rem; height: 1.5rem; }
    .pm-card .pm-initial { font-size: 1.125rem; font-weight: 600; color: #374151; }
    .pm-card .pm-origin { color: #6b7280; font-size: 0.875rem; word-break: break-all; }
    .pm-card .pm-section { margin-top: 1.25rem; }
    .pm-card .pm-label { font-size: 0.875rem; font-weight: 500; }
    .pm-card ul { margin: 0.5rem 0 0 1.25rem; color: #6b7280; font-size: 0.875rem; line-height: 1.45; }
    .pm-card .pm-note { margin-top: 1.25rem; color: #6b7280; font-size: 0.75rem; line-height: 1.4; }
    .pm-card .pm-note p + p { margin-top: 0.25rem; }
    .pm-card .pm-note strong { color: #374151; font-weight: 500; word-break: break-all; }
    .pm-card .pm-details { margin-top: 1rem; font-size: 0.75rem; color: #6b7280; }
    .pm-card .pm-details summary { cursor: pointer; }
    .pm-card .pm-details dl { margin-top: 0.5rem; display: grid; grid-template-columns: auto 1fr; gap: 0.25rem 0.75rem; }
    .pm-card .pm-details dd { word-break: break-all; }
    .pm-card .pm-actions { display: flex; gap: 0.75rem; margin-top: 1.5rem; }
    .pm-card .pm-btn { flex: 1; border: 1px solid #d1d5db; border-radius: 0.375rem; background: #fff; color: #0a0a0a;
                       padding: 0.625rem 1rem; font-size: 0.875rem; font-weight: 500; cursor: pointer; }
    .pm-card .pm-btn.pm-primary { background: #111827; border-color: #111827; color: #fff; }
    .pm-card .pm-btn:hover { opacity: 0.9; }
"""


def create_pearch_consent_html(
    client_id: str,
    redirect_uri: str,
    scopes: list[str],
    txn_id: str,
    csrf_token: str,
    client_name: str | None = None,
    title: str = "Connect to Pearch",
    server_name: str | None = None,
    server_icon_url: str | None = None,
    server_website_url: str | None = None,
    client_website_url: str | None = None,
    csp_policy: str | None = None,
) -> str:
    """Pearch-styled replacement for FastMCP's consent page.

    Same form contract as FastMCP's (txn_id, csrf_token, action=approve|deny posted to the
    current URL), so FastMCP's handler keeps doing the transaction, CSRF and cookie work.
    The page is the one place that shows which client gets access and where the result
    goes (a malicious client can register itself), so it stays even though the sign-in
    that follows is Pearch's own.
    """
    name = html.escape(client_name or "This application")
    uri = html.escape(redirect_uri)
    shown_scopes = [scope for scope in scopes if scope not in _CONSENT_HIDDEN_SCOPES]
    lines = ["Search people and companies on your behalf and use your Pearch credits"]
    lines += [_CONSENT_SCOPE_LINES[scope] for scope in shown_scopes if scope in _CONSENT_SCOPE_LINES]
    items = "".join(f"<li>{html.escape(line)}</li>" for line in lines)
    permissions = html.escape(", ".join(shown_scopes) or "none")

    icon_key, origin = _recognise_client(client_name, redirect_uri)
    if icon_key:
        icon = f'<span class="pm-icon"><img src="{client_icon_uri(icon_key)}" alt="" width="24" height="24" /></span>'
    else:
        initial = next((ch for ch in (client_name or "") if ch.isalnum()), "?").upper()
        icon = f'<span class="pm-icon pm-initial" aria-hidden="true">{html.escape(initial)}</span>'

    content = f"""
        <div class="pm-card">
            <img class="pm-logo" src="{_PEARCH_WORDMARK_URL}" alt="Pearch.ai" width="118" height="24" />
            <div class="pm-client">{icon}<span class="pm-origin">{html.escape(origin)}</span></div>
            <h1>{name} wants to access your Pearch account</h1>
            <p class="pm-muted">You will sign in to Pearch next.</p>
            <div class="pm-section">
                <p class="pm-label">This will allow {name} to:</p>
                <ul>{items}</ul>
            </div>
            <div class="pm-note">
                <p>Only allow access if you just started connecting this app yourself.</p>
                <p>After you choose, you will be sent back to <strong>{uri}</strong>.</p>
            </div>
            <details class="pm-details">
                <summary>Details</summary>
                <dl>
                    <dt>Application ID</dt><dd>{html.escape(client_id)}</dd>
                    <dt>Permissions</dt><dd>{permissions}</dd>
                </dl>
            </details>
            <form id="consentForm" method="POST" action="">
                <input type="hidden" name="txn_id" value="{html.escape(txn_id, quote=True)}" />
                <input type="hidden" name="csrf_token" value="{html.escape(csrf_token, quote=True)}" />
                <input type="hidden" name="submit" value="true" />
                <div class="pm-actions">
                    <button type="submit" name="action" value="deny" class="pm-btn">Deny</button>
                    <button type="submit" name="action" value="approve" class="pm-btn pm-primary">Allow access</button>
                </div>
            </form>
        </div>
    """

    if csp_policy is None:
        # Chrome needs the scheme of a custom-protocol redirect (cursor://, vscode://) in form-action.
        scheme = urllib.parse.urlparse(redirect_uri).scheme.lower()
        schemes = ["https:", "http:"] + ([f"{scheme}:"] if scheme and scheme not in ("http", "https") else [])
        csp_policy = (
            "default-src 'none'; style-src 'unsafe-inline'; img-src https: data:; "
            f"base-uri 'none'; form-action {' '.join(schemes)}"
        )
    return create_page(content=content, title=title, additional_styles=_CONSENT_STYLES, csp_policy=csp_policy)


# FastMCP builds its consent page through this module-level function (version pinned in
# requirements.txt), so swapping it keeps the handler, CSRF and cookies untouched.
_fastmcp_oauth_proxy.create_consent_html = create_pearch_consent_html


class _IdentityCache:
    def __init__(self) -> None:
        self._cache: dict[str, tuple[float, AccessToken]] = {}

    def get(self, token: str) -> AccessToken | None:
        hit = self._cache.get(self._key(token))
        if hit and hit[0] > time.monotonic():
            return hit[1]
        return None

    def put(self, token: str, access: AccessToken) -> None:
        now = time.monotonic()
        if len(self._cache) >= _TOKEN_CACHE_MAX:
            self._cache = {k: v for k, v in self._cache.items() if v[0] > now}
            if len(self._cache) >= _TOKEN_CACHE_MAX:
                self._cache.clear()
        self._cache[self._key(token)] = (now + _TOKEN_CACHE_TTL_S, access)

    @staticmethod
    def _key(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()


class PearchApiKeyVerifier(TokenVerifier):
    """Validate a Pearch bearer (API key or Supabase OAuth access token) against GET /v1/user.

    `scopes` are the scopes granted to every token the Pearch API accepts; the OAuth
    proxy requires them on the upstream token.
    """

    def __init__(self, base_url: str | None = None, scopes: list[str] | None = None):
        super().__init__(required_scopes=scopes)
        self._base_url = (base_url or _api_root()).rstrip("/")
        self._scopes = list(scopes or [])
        self._cache = _IdentityCache()

    async def verify_token(self, token: str) -> AccessToken | None:
        if not token:
            return None
        if token == _DEFAULT_API_KEY:
            return AccessToken(
                token=token,
                client_id="test_mcp",
                scopes=[],
                claims={"api_key": token},
            )
        cached = self._cache.get(token)
        if cached is not None:
            return cached
        user = await asyncio.to_thread(self._fetch_user, token)
        if user is None:
            return None
        # /v1/user nests identity under "user": {"email": ...}; fall back to top level.
        info = user.get("user") if isinstance(user.get("user"), dict) else user
        email = ((info or {}).get("email") or "").lower()
        access = AccessToken(
            token=token,
            client_id="pearch-api",
            scopes=list(self._scopes),
            claims={"api_key": token, "email": email},
        )
        self._cache.put(token, access)
        return access

    def _fetch_user(self, token: str) -> dict[str, Any] | None:
        req = urllib.request.Request(
            f"{self._base_url}/v1/user",
            headers={"Authorization": f"Bearer {token}", "accept": "application/json"},
            method="GET",
        )
        try:
            with _open_api_request(req, timeout=_AUTH_TIMEOUT) as resp:
                if resp.getcode() != 200:
                    return None
                return json.load(resp)
        except urllib.error.HTTPError as error:
            self._log_refusal(error)
            return None
        except (urllib.error.URLError, json.JSONDecodeError) as error:
            log.warning("pearch-mcp: could not verify a token against the Pearch API: %s", error)
            return None

    def _log_refusal(self, error: urllib.error.HTTPError) -> None:
        # The API hides why it answers 403, and a wrong API key gets the same answer, so
        # that case stays quiet. A refused token that sign-in just produced (scopes are
        # set only on that verifier) means the API does not list the OAuth client:
        # without this line the sign-in loops with no explanation.
        if error.code in (401, 403):
            if self._scopes:
                log.warning(
                    "pearch-mcp: the Pearch API refused a token obtained through sign-in (HTTP %s); "
                    "check that the Supabase OAuth client is listed in MCP_OAUTH_CLIENT_IDS on the API",
                    error.code,
                )
            return
        log.warning("pearch-mcp: Pearch API error while verifying a token (HTTP %s)", error.code)


def _fetch_api_key_for_email(email: str) -> str | None:
    internal_token = os.environ.get("PEARCH_MCP_INTERNAL_TOKEN", "")
    if not internal_token:
        log.error("pearch-mcp: PEARCH_MCP_INTERNAL_TOKEN is not set; cannot map OAuth identity to an API key")
        return None
    qs = urllib.parse.urlencode({"email": email})
    req = urllib.request.Request(
        f"{_api_root()}/v1/internal/mcp/api_key?{qs}",
        headers={"X-Internal-Token": internal_token, "accept": "application/json"},
        method="GET",
    )
    try:
        with _open_api_request(req, timeout=_AUTH_TIMEOUT) as resp:
            if resp.getcode() != 200:
                return None
            return (json.load(resp) or {}).get("api_key") or None
    except (urllib.error.HTTPError, urllib.error.URLError, json.JSONDecodeError):
        return None


class PearchGoogleVerifier(GoogleTokenVerifier):
    """Google token verification (tokeninfo/userinfo) + Pearch account mapping.

    A valid Google identity that has no Pearch account (or no API key) is
    rejected: tool calls bill credits against the caller's own key.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._cache = _IdentityCache()

    async def verify_token(self, token: str) -> AccessToken | None:
        cached = self._cache.get(token)
        if cached is not None:
            return cached

        access = await super().verify_token(token)
        if access is None:
            return None

        email = (access.claims.get("email") or "").lower() if access.claims else ""
        user_data = (access.claims or {}).get("google_user_data") or {}
        if not email or user_data.get("verified_email") is False:
            log.warning("pearch-mcp: rejecting unverified Google email (%s)", email or "?")
            return None

        api_key = await asyncio.to_thread(_fetch_api_key_for_email, email)
        if not api_key:
            log.warning(
                "pearch-mcp: no Pearch API key for %s — sign up and create a key at platform.pearch.ai",
                email,
            )
            return None
        access.claims["api_key"] = api_key

        self._cache.put(token, access)
        return access


class DualAuthOAuthProxy(OAuthProxy):
    """OAuthProxy that also accepts raw Pearch API keys and pins upstream scopes.

    - load_access_token: FastMCP-issued tokens are JWTs (3 dot-separated
      segments); anything else is treated as a Pearch API key so header-based
      clients keep working in oauth mode.
    - authorize: FastMCP forwards whatever scopes the MCP client requested to
      Google. A client asking for less than openid+email would get a token with
      no email, and the account mapping would reject every request with an
      opaque 401. Pinning the scopes fixes it at the source.
    """

    def __init__(self, *, api_key_verifier: PearchApiKeyVerifier, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._api_key_verifier = api_key_verifier

    async def authorize(self, client: Any, params: Any) -> str:
        if self.required_scopes:
            params.scopes = list(self.required_scopes)
        return await super().authorize(client, params)

    async def _handle_consent(self, request: Any) -> Any:
        """Remember, in a signed cookie, which sign-ins this browser allowed.

        FastMCP's callback trusts the `state` it gets back and never asks whether the
        browser delivering it is the one that pressed Allow. So someone could start a
        connection with their own client, stop at the upstream link and send that link
        to a signed-in user: their account would end up bound to the attacker's client.
        Only a redirect to the upstream sign-in counts as an allowed sign-in (Allow, or
        a client this browser already allowed), merely opening a consent page does not.
        """
        response = await super()._handle_consent(request)
        location = response.headers.get("location", "") if isinstance(response, RedirectResponse) else ""
        if location.startswith(self._upstream_authorization_endpoint):
            if request.method == "POST":
                txn_id = str((await request.form()).get("txn_id", ""))
            else:
                txn_id = request.query_params.get("txn_id", "")
            if txn_id:
                flows = [txn_id] + [f for f in self._decode_list_cookie(request, _ALLOWED_FLOWS_COOKIE) if f != txn_id]
                self._set_list_cookie(
                    response,
                    _ALLOWED_FLOWS_COOKIE,
                    self._encode_list_cookie(flows[:_ALLOWED_FLOWS_MAX]),
                    max_age=_ALLOWED_FLOWS_TTL_S,
                )
        return response

    async def _handle_idp_callback(self, request: Any) -> Any:
        state = request.query_params.get("state")
        if state and state not in self._decode_list_cookie(request, _ALLOWED_FLOWS_COOKIE):
            log.warning("pearch-mcp: refused an upstream callback from a browser that did not allow this sign-in")
            return HTMLResponse(
                _fastmcp_oauth_proxy.create_error_html(
                    error_title="Sign-in not completed",
                    error_message="Finish signing in in the same browser where you allowed the connection, "
                    "then start again from your app.",
                ),
                status_code=400,
            )
        return await super()._handle_idp_callback(request)

    async def load_access_token(self, token: str) -> AccessToken | None:
        if token.count(".") == 2:
            return await super().load_access_token(token)
        access = await self._api_key_verifier.verify_token(token)
        if access is None:
            return None
        # API-key identities carry no OAuth scopes; grant the proxy's required
        # scopes so FastMCP's scope gate does not 403 a valid key.
        return access.model_copy(update={"scopes": list(self.required_scopes or [])})


def _oauth_client_storage(client_secret: str) -> Any:
    """Back OAuth state (DCR registrations, transactions, codes, upstream Google tokens).

    Returning None keeps FastMCP's default encrypted DiskStore — fine locally,
    but it dies with the pod, forcing every client to re-authenticate on each
    rollout and blocking >1 replica. The deployment sets
    PEARCH_MCP_OAUTH_STORE=redis. FastMCP only encrypts the store it creates
    itself, so a custom store must be wrapped in Fernet here — upstream Google
    tokens must not sit in shared Redis in plaintext.
    """
    if os.environ.get("PEARCH_MCP_OAUTH_STORE", "disk").lower() != "redis":
        return None

    from cryptography.fernet import Fernet
    from fastmcp.server.auth.jwt_issuer import derive_jwt_key
    from key_value.aio.stores.redis import RedisStore
    from key_value.aio.wrappers.encryption import FernetEncryptionWrapper
    from key_value.aio.wrappers.prefix_collections import PrefixCollectionsWrapper
    from redis.asyncio import Redis

    host = os.environ.get("PEARCH_MCP_OAUTH_REDIS_HOST") or os.environ.get("REDIS_ENDPOINT", "")
    if not host:
        raise RuntimeError("PEARCH_MCP_OAUTH_STORE=redis requires PEARCH_MCP_OAUTH_REDIS_HOST or REDIS_ENDPOINT")
    port = int(os.environ.get("REDIS_PORT", "6379"))
    db = int(os.environ.get("PEARCH_MCP_OAUTH_REDIS_DB", os.environ.get("REDIS_DB", "4")))
    ssl = os.environ.get("REDIS_SSL", "false").lower() in {"1", "true", "yes"}
    prefix = os.environ.get("PEARCH_MCP_OAUTH_REDIS_PREFIX", "mcp-pearch")
    log.info("pearch-mcp: OAuth state store = redis %s:%s/%s prefix=%s tls=%s (encrypted)", host, port, db, prefix, ssl)
    return FernetEncryptionWrapper(
        key_value=PrefixCollectionsWrapper(
            key_value=RedisStore(
                client=Redis(
                    host=host,
                    port=port,
                    db=db,
                    password=os.environ.get("REDIS_PASSWORD") or None,
                    ssl=ssl,
                    decode_responses=True,
                )
            ),
            prefix=prefix,
        ),
        fernet=Fernet(
            key=derive_jwt_key(
                high_entropy_material=client_secret,
                salt="pearchmcp-oauth-store-encryption-key",
            )
        ),
        raise_on_decryption_error=False,
    )


def _build_oauth_auth() -> OAuthProxy:
    client_id = os.environ.get("PEARCH_MCP_GOOGLE_CLIENT_ID", "")
    client_secret = os.environ.get("PEARCH_MCP_GOOGLE_CLIENT_SECRET", "")
    if not client_id or not client_secret:
        raise RuntimeError(
            "PEARCH_MCP_AUTH=oauth requires PEARCH_MCP_GOOGLE_CLIENT_ID and "
            "PEARCH_MCP_GOOGLE_CLIENT_SECRET (Google OAuth 2.0 Web application "
            f"client with redirect URI {_BASE_URL}/auth/callback)"
        )

    scopes = ["openid", "https://www.googleapis.com/auth/userinfo.email"]
    verifier = PearchGoogleVerifier(required_scopes=scopes, timeout_seconds=_AUTH_TIMEOUT)

    log.info("pearch-mcp: Google OAuth base_url=%s callback=%s/auth/callback", _BASE_URL, _BASE_URL)
    return DualAuthOAuthProxy(
        api_key_verifier=PearchApiKeyVerifier(),
        upstream_authorization_endpoint="https://accounts.google.com/o/oauth2/v2/auth",
        upstream_token_endpoint="https://oauth2.googleapis.com/token",
        upstream_revocation_endpoint="https://oauth2.googleapis.com/revoke",
        upstream_client_id=client_id,
        upstream_client_secret=client_secret,
        token_verifier=verifier,
        base_url=_BASE_URL,
        redirect_path="/auth/callback",
        allowed_client_redirect_uris=_client_redirect_uris(),
        client_storage=_oauth_client_storage(client_secret),
        extra_authorize_params={"access_type": "offline", "prompt": "consent"},
        require_authorization_consent=True,
    )


_PEARCH_OAUTH_SCOPES = ["email", "profile", "offline_access"]


def _build_pearch_oauth_auth() -> OAuthProxy:
    supabase_url = os.environ.get("PEARCH_MCP_SUPABASE_URL", "").rstrip("/")
    client_id = os.environ.get("PEARCH_MCP_SUPABASE_CLIENT_ID", "")
    client_secret = os.environ.get("PEARCH_MCP_SUPABASE_CLIENT_SECRET", "")
    if not (supabase_url and client_id and client_secret):
        raise RuntimeError(
            "PEARCH_MCP_AUTH=pearch_oauth requires PEARCH_MCP_SUPABASE_URL, "
            "PEARCH_MCP_SUPABASE_CLIENT_ID and PEARCH_MCP_SUPABASE_CLIENT_SECRET (a confidential "
            f"OAuth app in Supabase Auth with redirect URI {_BASE_URL}/auth/callback)"
        )

    log.info("pearch-mcp: Pearch OAuth upstream=%s callback=%s/auth/callback", supabase_url, _BASE_URL)
    return DualAuthOAuthProxy(
        api_key_verifier=PearchApiKeyVerifier(),
        upstream_authorization_endpoint=f"{supabase_url}/auth/v1/oauth/authorize",
        upstream_token_endpoint=f"{supabase_url}/auth/v1/oauth/token",
        upstream_client_id=client_id,
        upstream_client_secret=client_secret,
        token_verifier=PearchApiKeyVerifier(scopes=_PEARCH_OAUTH_SCOPES),
        base_url=_BASE_URL,
        redirect_path="/auth/callback",
        token_endpoint_auth_method="client_secret_basic",
        allowed_client_redirect_uris=_client_redirect_uris(),
        client_storage=_oauth_client_storage(client_secret),
        require_authorization_consent=True,
    )


def _build_auth() -> Any:
    if _AUTH_MODE == "none":
        log.warning("pearch-mcp: AUTH DISABLED (PEARCH_MCP_AUTH=none) — local dev only")
        return None
    if _AUTH_MODE == "api_key":
        log.info("pearch-mcp: auth = Pearch API key")
        return PearchApiKeyVerifier()
    if _AUTH_MODE == "pearch_oauth":
        return _build_pearch_oauth_auth()
    if _AUTH_MODE != "oauth":
        raise RuntimeError(f"unknown PEARCH_MCP_AUTH={_AUTH_MODE!r} (expected pearch_oauth|oauth|api_key|none)")
    return _build_oauth_auth()


def _resolve_api_key() -> str:
    try:
        access = get_access_token()
    except Exception:
        access = None
    if access:
        claimed = (access.claims or {}).get("api_key")
        if claimed:
            return claimed
        if access.token:
            return access.token
    return os.environ.get("PEARCH_API_KEY") or _DEFAULT_API_KEY


class _RejectRetiredArguments(Middleware):
    async def on_call_tool(self, context, call_next):
        # FastMCP may ignore extra arguments. Reject even null/empty overrides:
        # silently falling back could charge a different account than intended.
        if {"api_key", "base_url"}.intersection(context.message.arguments or {}):
            raise ToolError(
                "api_key and base_url are connection settings, not tool arguments. "
                "Remove these arguments and refresh the tool list. "
                "Authenticate through OAuth or the connection's Authorization header; "
                "for local stdio use PEARCH_API_KEY. Only the server operator sets PEARCH_API_URL."
            )
        if context.message.name == "search_people" and "webhook_url" in (context.message.arguments or {}):
            raise ToolError(
                "webhook_url is no longer supported in MCP. Remove it and retry the call. "
                "If the search returns pending/running, call get_search_status with the returned thread_id. "
                "This rejected call did not start a search."
            )
        return await call_next(context)


mcp = FastMCP(
    "Pearch_MCP",
    instructions=(
        "Natural-language search over people and companies/leads (B2B) via Pearch.AI. "
        "Use search_people for people search, search_company_leads for B2B company+lead "
        "discovery, get_profile to enrich a single person, get_user_info for credits/plan. "
        "search_people accepts a natural-language query or structured search_requirements. "
        "A search that outlasts one tool call (typical for Pro) comes back with status "
        "pending/running and a thread_id: call get_search_status with it until the results "
        "arrive instead of repeating the search. list_searches finds earlier searches and "
        "their thread_id. "
        "Authenticate via OAuth (sign in with the Google account of your Pearch user) or "
        "with a Pearch API key (Authorization: Bearer, same key as api.pearch.ai). "
        "For masked sample results, configure test_mcp_key as the connection credential. "
        "Credentials and API addresses are connection settings, never tool arguments."
    ),
    auth=_build_auth(),
    middleware=[_RejectRetiredArguments()],
)


def _headers(key: str, *, method: str, url: str, data: bytes = b"") -> dict[str, str]:
    headers = {
        "accept": "application/json",
        "Content-Type": "application/json",
        "Authorization": f"Bearer {key}",
        "X-Pearch-Source": "mcp",
    }
    secret = os.environ.get("PEARCH_MCP_INTERNAL_TOKEN")
    configured = urllib.parse.urlsplit(_api_root())
    destination = urllib.parse.urlsplit(url)
    if secret and (destination.scheme, destination.netloc) == (configured.scheme, configured.netloc):
        timestamp = str(int(time.time()))
        target = urllib.parse.unquote(destination.path) or "/"
        if destination.query:
            target += "?" + destination.query
        payload = json.dumps(
            [
                "pearch-mcp-source-v1", timestamp, method.upper(), target,
                hashlib.sha256(key.encode()).hexdigest(), hashlib.sha256(data).hexdigest(),
            ],
            ensure_ascii=True,
            separators=(",", ":"),
        ).encode()
        signature = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
        headers["X-Pearch-Source-Signature"] = f"v1:{timestamp}:{signature}"
    return headers


def _read_error(e: urllib.error.HTTPError) -> RuntimeError:
    # Upstream error bodies may contain credentials, provider details or queries.
    # Even an unlabelled secret must not enter the model or the MCP error log.
    hints = {400: "Check the request arguments.", 401: "Reconnect using the host's credential settings.",
             403: "Check account access and permissions.", 429: "Request rate limit reached."}
    return ToolError(f"Pearch API error {e.code}. " + hints.get(e.code, "The upstream service could not complete the request."))


def _send(
    method: str,
    path: str,
    key: str,
    body: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    url = f"{_api_root()}/{path.lstrip('/')}"
    clean = {
        k: ("true" if v is True else "false" if v is False else v)
        for k, v in (params or {}).items()
        if v is not None
    }
    if clean:
        url += "?" + urllib.parse.urlencode(clean)
    data = json.dumps(body).encode("utf-8") if body is not None else b""
    req = urllib.request.Request(
        url,
        data=data if body is not None else None,
        headers=_headers(key, method=method, url=url, data=data),
        method=method,
    )
    try:
        with _open_api_request(req, timeout=_TIMEOUT) as resp:
            if resp.getcode() not in (200, 202):
                raise RuntimeError(f"HTTP {resp.getcode()}")
            payload = json.load(resp)
            if not isinstance(payload, dict):
                raise ToolError("Pearch returned an unexpected response format.")
            return resp.getcode(), clean_response(payload, (key, os.environ.get("PEARCH_MCP_INTERNAL_TOKEN", "")))
    except urllib.error.HTTPError as e:
        raise _read_error(e) from None
    except _ApiRedirectError:
        raise ToolError("Pearch API redirects are disabled; contact the server operator.") from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise ToolError("Pearch request did not complete. Recover an existing search before submitting it again.") from None
    except (ValueError, UnicodeError):
        raise ToolError("Pearch returned an invalid or unsafe response.") from None


async def _post(path: str, body: dict[str, Any], key: str) -> tuple[int, dict[str, Any]]:
    return await asyncio.to_thread(_send, "POST", path, key, body)


async def _request(
    path: str,
    body: dict[str, Any],
    key: str,
) -> tuple[int, dict[str, Any]]:
    # The demo key has no credits: force the masked free mode for it. Company-leads
    # thread replays reject the free param, and their credit check is skipped on
    # the cached path anyway.
    if (
        key == _DEFAULT_API_KEY
        and "free" not in body
        and not (path.endswith("search_company_leads") and "thread_id" in body)
    ):
        body["free"] = True
    return await _post(path, body, key)


async def _get_request(
    path: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    key = _resolve_api_key()
    _, payload = await asyncio.to_thread(_send, "GET", path, key, None, params)
    return payload


def _body(**kwargs: Any) -> dict[str, Any]:
    return {k: v for k, v in kwargs.items() if v is not None}


def _wait_budget(wait_seconds: int | None) -> float:
    if wait_seconds is None:
        return _SEARCH_WAIT_S
    return min(max(wait_seconds, 0), _TIMEOUT)


async def _await_thread(
    thread_id: str,
    key: str,
    short_response: bool,
    wait_s: float,
    *,
    poll_first: bool,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    deadline = time.monotonic() + wait_s
    poll = {"thread_id": thread_id, "short_response": short_response}
    pending = None
    if poll_first:
        status, payload = await _post("v2/search", poll, key)
        if status != 202:
            return payload, None
        pending = payload
    while (remaining := deadline - time.monotonic()) > 0:
        await asyncio.sleep(min(_POLL_INTERVAL_S, remaining))
        status, payload = await _post("v2/search", poll, key)
        if status != 202:
            return payload, None
        pending = payload
    return None, pending


def _finished_search(result: dict[str, Any]) -> dict[str, Any]:
    if "credits_used_total" not in result:
        return result
    return {**result, "credits_used": result["credits_used_total"]}


def _still_running(pending: dict[str, Any] | None, thread_id: str, waited: float) -> dict[str, Any]:
    pending = pending or {}
    return {
        "status": pending.get("status") or "pending",
        "thread_id": thread_id,
        "task_id": pending.get("task_id"),
        "waited_seconds": round(waited),
        "next_step": (
            "The search is still running on Pearch and is charged once, when it finishes. "
            "Call get_search_status with this thread_id to wait for the results; "
            "do not start the same search again."
        ),
    }


def _search_summary(row: dict[str, Any]) -> dict[str, Any]:
    params = row.get("parameters") or {}
    requirements = params.get("search_requirements") or []
    query = params.get("query") or "\n".join(
        item.get("search_requirement") or ""
        for item in requirements
        if isinstance(item, dict)
    ).strip() or None
    company_leads = (row.get("path") or "").endswith("search_company_leads")
    return _body(
        thread_id=row.get("thread_id"),
        task_id=row.get("uuid"),
        kind="company_leads" if company_leads else "people",
        query=params.get("company_query") if company_leads else query,
        lead_query=params.get("lead_query"),
        search_type=params.get("type"),
        limit=params.get("limit"),
        created_at=row.get("created_at"),
        created_by=row.get("created_by"),
        status=row.get("task_status"),
        http_status=row.get("response_status"),
        results=row.get("items_count"),
        credits_used=row.get("credits_used"),
        duration_seconds=row.get("response_time"),
        error=row.get("error_message"),
    )


class SearchRequirement(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    search_requirement: str = Field(
        min_length=1,
        description="A short, self-contained requirement for a person's professional profile.",
    )
    must_have: bool = Field(
        default=False,
        description="True for a mandatory requirement; false for a nice-to-have preference.",
    )


@mcp.tool(
    title="Search People",
    annotations={
        "title": "Search People",
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": True,
    },
)
async def search_people(
    query: str | None = None,
    search_type: str | None = None,
    limit: int = 5,
    offset: int = 0,
    thread_id: str | None = None,
    wait_seconds: int | None = None,
    insights: bool | None = None,
    insights_items: list[str] | None = None,
    profile_scoring: bool | None = None,
    high_freshness: bool | None = None,
    reveal_emails: bool | None = None,
    reveal_phones: bool | None = None,
    filter_out_no_emails: bool | None = None,
    filter_out_no_phones: bool | None = None,
    filter_out_no_phones_or_emails: bool | None = None,
    strict_filters: bool | None = None,
    fill_with_low_confidence_results: bool | None = None,
    time_budget: int | None = None,
    short_response: bool = True,
    omit_fields: list[str] | None = None,
    docid_blacklist: list[str] | None = None,
    docid_whitelist: list[str] | None = None,
    free: bool | None = None,
    search_requirements: list[SearchRequirement] | None = None,
) -> dict[str, Any]:
    """Search for people using a natural-language query or structured search requirements.

    Pass a natural-language query (e.g. "software engineers in California with 5+ years
    Python") or a non-empty search_requirements list. Each requirement has
    search_requirement (a short, self-contained text) and must_have (true for mandatory,
    false for nice-to-have; defaults to false). If both inputs are provided,
    search_requirements takes precedence in the API. All search options below work
    with either input, subject to the same search-type restrictions.

    search_type: "fast" (1 credit/candidate, ~30s; the default for new
    searches), "pro" (5 credits/candidate, higher quality, can take a few minutes), or
    "superfast" (1 credit/candidate, cheapest and quickest; incompatible with
    insights/profile_scoring/high_freshness). Leave search_type unset on thread_id
    follow-ups to keep the thread's original type.

    Credits per returned candidate: type cost + insights +1 + high_freshness +2 +
    reveal_emails +6 (only when found) + reveal_phones +6 (only when found); any
    filter_out_no_* contact filter +1.

    Long searches: a new search runs in the background and this call waits for it up to
    wait_seconds (default 40). A finished search returns its results here. A search that
    is still running returns status "pending"/"running" with thread_id and task_id right
    away: call get_search_status with that thread_id to keep waiting, and do not repeat
    the search. Pro searches usually take 1-4 minutes, so expect that hand-off.
    wait_seconds=0 submits and returns thread_id and task_id at once.

    Pagination: reuse thread_id from a previous response and change only limit/offset.
    To change query or search_requirements, start a new search without thread_id.
    Other thread follow-ups are forwarded to the API, whose restrictions apply.
    offset + limit must not exceed 1000.

    Options: insights_items subset of ["overall_summary", "short_quotes", "rationale",
    "short_rationale"]; filter_out_no_emails / filter_out_no_phones /
    filter_out_no_phones_or_emails return only candidates with that contact info;
    high_freshness refreshes profiles in real time; strict_filters disables filter
    relaxation when too few candidates match; fill_with_low_confidence_results pads
    underfilled results with low-confidence matches; time_budget (seconds) caps search
    time; short_response returns compact profiles (recommended for MCP);
    docid_blacklist/docid_whitelist exclude/pin LinkedIn slugs; free=true returns
    masked trial results without spending credits (limit capped at 25; automatic for
    test_mcp_key).

    Returns thread_id, search_results (each: docid, profile, score, insights),
    total_estimate, credits_used, credits_remaining, status.
    """
    if search_requirements is not None and not search_requirements:
        raise ValueError("search_requirements must contain at least one search requirement")
    if limit < 1:
        limit = 1
    if offset < 0:
        offset = 0
    if offset + limit > 1000:
        if offset >= 1000:
            raise ValueError("offset must be below 1000 (the API serves at most the top 1000 results)")
        limit = 1000 - offset
    if search_type is None and thread_id is None:
        search_type = "fast"
    body = _body(
        query=query,
        search_requirements=(
            [requirement.model_dump() for requirement in search_requirements]
            if search_requirements is not None
            else None
        ),
        type=search_type,
        limit=limit,
        offset=offset,
        thread_id=thread_id,
        insights=insights,
        insights_items=insights_items,
        profile_scoring=profile_scoring,
        high_freshness=high_freshness,
        reveal_emails=reveal_emails,
        reveal_phones=reveal_phones,
        filter_out_no_emails=filter_out_no_emails,
        filter_out_no_phones=filter_out_no_phones,
        filter_out_no_phones_or_emails=filter_out_no_phones_or_emails,
        strict_filters=strict_filters,
        fill_with_low_confidence_results=fill_with_low_confidence_results,
        time_budget=time_budget,
        omit_fields=omit_fields,
        docid_blacklist=docid_blacklist,
        docid_whitelist=docid_whitelist,
        free=free,
    )
    body["short_response"] = short_response
    if thread_id is None:
        body["async"] = True
    key = _resolve_api_key()
    started = time.monotonic()
    status, payload = await _request("v2/search", body, key=key)
    if status != 202:
        return payload
    search_thread = payload.get("thread_id") or thread_id
    result, pending = await _await_thread(
        search_thread,
        key,
        short_response,
        _wait_budget(wait_seconds) - (time.monotonic() - started),
        poll_first=False,
    )
    if result is None:
        return _still_running(pending or payload, search_thread, time.monotonic() - started)
    if thread_id is None:
        return _finished_search(result)
    _, page = await _request("v2/search", body, key=key)
    return page


@mcp.tool(
    title="Get Search Status",
    annotations={
        "title": "Get Search Status",
        "readOnlyHint": True,
        "openWorldHint": True,
    },
)
async def get_search_status(
    thread_id: str,
    wait_seconds: int | None = None,
    short_response: bool = True,
) -> dict[str, Any]:
    """Wait for a people search that is still running and return its results.

    Pass the thread_id that search_people returned with status "pending" or "running".
    The call waits up to wait_seconds (default 40). A finished search returns the same
    result as search_people (thread_id, search_results, total_estimate, credits_used,
    ...); credits_used is what the thread has cost in total. A search still running returns status "pending"/"running" with the same
    thread_id: call this tool again. Waiting costs no credits; the search is charged once,
    when it finishes. An error means the search did not finish (it failed or was
    cancelled): start a new search.

    For other pages of a finished search use search_people with thread_id, limit and
    offset.
    """
    key = _resolve_api_key()
    started = time.monotonic()
    result, pending = await _await_thread(
        thread_id,
        key,
        short_response,
        _wait_budget(wait_seconds),
        poll_first=True,
    )
    if result is None:
        return _still_running(pending, thread_id, time.monotonic() - started)
    return _finished_search(result)


@mcp.tool(
    title="List Searches",
    annotations={
        "title": "List Searches",
        "readOnlyHint": True,
        "openWorldHint": False,
    },
)
async def list_searches(
    limit: int = 10,
    offset: int = 0,
    include_organization: bool = False,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict[str, Any]:
    """List your recent people and company-leads searches, newest first, with their thread_id.

    Covers searches started anywhere (this MCP, the Pearch web app, the API). Use it to
    find an earlier search, then read its results with get_search_status (people search)
    or with search_people / search_company_leads and its thread_id; pages that were
    already returned cost no credits. include_organization adds searches by other
    members of your organization. date_from / date_to take ISO dates (YYYY-MM-DD).
    limit: up to 50. For more, pass next_offset from the previous response as offset.

    Free (0 credits).
    """
    limit = min(max(limit, 1), 50)
    offset = max(offset, 0)
    history = await _get_request(
        "v1/api_call_history",
        _body(
            limit=_HISTORY_PAGE,
            offset=offset,
            paths=_HISTORY_PATHS,
            org_history=True if include_organization else None,
            date_from=date_from,
            date_to=date_to,
        ),
    )
    searches = []
    consumed = 0
    for row in history.get("api_call_history") or []:
        consumed += 1
        if (row.get("parameters") or {}).get("thread_id"):
            continue
        searches.append(_search_summary(row))
        if len(searches) == limit:
            break
    next_offset = offset + consumed
    return {
        "searches": searches,
        "next_offset": next_offset if next_offset < (history.get("total_count") or 0) else None,
    }


@mcp.tool(
    title="Search Company Leads",
    annotations={
        "title": "Search Company Leads",
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": True,
    },
)
async def search_company_leads(
    company_query: str | None = None,
    lead_query: str | None = None,
    limit: int = 5,
    leads_limit: int = 3,
    reveal_emails: bool | None = None,
    reveal_phones: bool | None = None,
    filter_out_no_emails: bool | None = None,
    filter_out_no_phones: bool | None = None,
    filter_out_no_phones_or_emails: bool | None = None,
    high_freshness: bool | None = None,
    company_high_freshness: bool | None = None,
    outreach_message_instruction: str | None = None,
    short_response: bool = True,
    omit_fields: list[str] | None = None,
    thread_id: str | None = None,
    free: bool | None = None,
) -> dict[str, Any]:
    """Find companies and leads (contacts) within those companies. For B2B sales or headhunting.

    company_query: natural-language description of companies (e.g. "AI startups in San
    Francisco with 50-200 employees"). lead_query: optional, who to find at those companies
    (e.g. "CTOs and engineering managers") — do not put company criteria here.
    limit: max companies (up to 10000). leads_limit: leads per company (up to 10).
    outreach_message_instruction generates personalized outreach text per lead.
    company_high_freshness looks companies up on the internet in real time;
    high_freshness refreshes lead profiles.

    Credits: 5 per company; per lead 2 + outreach message 3 + reveal_emails 3 +
    reveal_phones 8 + high_freshness 1; contact filters +1 per lead.

    thread_id replays a previous search from cache: with thread_id only limit,
    leads_limit, short_response and omit_fields may be changed — any other parameter is
    rejected. To change the query or options, start a new search without thread_id.

    Returns thread_id, search_results (companies, each with leads), query, duration.
    """
    limit = min(max(limit, 1), 10000)
    leads_limit = min(max(leads_limit, 1), 10)
    if thread_id:
        disallowed = {
            "company_query": company_query,
            "lead_query": lead_query,
            "outreach_message_instruction": outreach_message_instruction,
            "reveal_emails": reveal_emails,
            "reveal_phones": reveal_phones,
            "filter_out_no_emails": filter_out_no_emails,
            "filter_out_no_phones": filter_out_no_phones,
            "filter_out_no_phones_or_emails": filter_out_no_phones_or_emails,
            "high_freshness": high_freshness,
            "company_high_freshness": company_high_freshness,
            "free": free,
        }
        given = [name for name, value in disallowed.items() if value is not None]
        if given:
            raise ValueError(
                "with thread_id only limit, leads_limit, short_response and omit_fields may be "
                f"changed; drop thread_id to start a new search with: {', '.join(given)}"
            )
        body = _body(
            thread_id=thread_id,
            limit=limit,
            leads_limit=leads_limit,
            omit_fields=omit_fields,
        )
    else:
        if not company_query:
            raise ValueError("company_query is required when thread_id is not provided")
        body = _body(
            company_query=company_query,
            lead_query=lead_query,
            limit=limit,
            leads_limit=leads_limit,
            reveal_emails=reveal_emails,
            reveal_phones=reveal_phones,
            filter_out_no_emails=filter_out_no_emails,
            filter_out_no_phones=filter_out_no_phones,
            filter_out_no_phones_or_emails=filter_out_no_phones_or_emails,
            high_freshness=high_freshness,
            company_high_freshness=company_high_freshness,
            outreach_message_instruction=outreach_message_instruction,
            omit_fields=omit_fields,
            free=free,
        )
    body["short_response"] = short_response
    _, payload = await _request("v2/search_company_leads", body, key=_resolve_api_key())
    return payload


@mcp.tool(
    title="Get Person Profile",
    annotations={
        "title": "Get Person Profile",
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": True,
    },
)
async def get_profile(
    docid: str | None = None,
    uuid: str | None = None,
    email: str | None = None,
    reveal_emails: bool | None = None,
    reveal_phones: bool | None = None,
    high_freshness: bool | None = None,
    with_profile: bool | None = None,
    github_enrich: bool | None = None,
    short_response: bool = True,
) -> dict[str, Any]:
    """Look up and enrich a single person's profile.

    Identify the person by exactly one of: docid (LinkedIn slug, e.g. "john-doe-123"),
    uuid (masked profile UUID from free/masked search results — unmasks it, flat 25
    credits), or email (resolves the email to a LinkedIn profile first).

    Credits: with_profile 1, high_freshness (real-time refresh) 2, reveal_emails 6,
    reveal_phones 6, github_enrich 8, email-to-LinkedIn resolution 6.

    Returns profile, credits_used, credits_remaining.
    """
    if sum(1 for v in (docid, uuid, email) if v) != 1:
        raise ValueError("pass exactly one of docid, uuid or email")
    params = _body(
        docid=docid,
        uuid=uuid,
        email=email,
        reveal_emails=reveal_emails,
        reveal_phones=reveal_phones,
        high_freshness=high_freshness,
        with_profile=with_profile,
        github_enrich=github_enrich,
        short_response=short_response,
    )
    return await _get_request("v1/profile", params)


@mcp.tool(
    title="Get Account Info",
    annotations={
        "title": "Get Account Info",
        "readOnlyHint": True,
        "openWorldHint": False,
    },
)
async def get_user_info() -> dict[str, Any]:
    """Get the authenticated Pearch user: email, remaining credits, pricing plan.

    Free (0 credits). Use it to check the credit balance before expensive searches.
    Returns only customer-safe account and billing fields, never credentials.
    Works with OAuth and API-key connections; user.is_oauth is an account attribute,
    not the authentication method of this connection. Missing fields are unknown.
    """
    return safe_account(await _get_request("v1/user", {}))


@mcp.custom_route("/health", methods=["GET"])
@mcp.custom_route("/healthcheck", methods=["GET"])
async def health_check(request):
    return JSONResponse(
        {
            "status": "healthy",
            "service": "pearch-mcp",
            "auth": _AUTH_MODE,
            "base_url": _BASE_URL if _AUTH_MODE in ("oauth", "pearch_oauth") else None,
        }
    )


class _ApiKeyOnly401:
    """API-key mode only: strip the OAuth `WWW-Authenticate: Bearer` challenge on 401.

    Without this, OAuth-capable MCP clients (Claude,
    Cursor) treat the challenge as a signal to run OAuth discovery against
    /.well-known/oauth-* — which the API-key configuration does not serve — and
    hang until their connect timeout. In oauth mode the challenge is exactly
    what clients need, so this wrapper is NOT applied.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        async def send_no_challenge(message: Any) -> None:
            if message["type"] == "http.response.start" and message.get("status") == 401:
                message["headers"] = [
                    (k, v)
                    for (k, v) in message.get("headers", [])
                    if k.lower() != b"www-authenticate"
                ]
            await send(message)

        await self.app(scope, receive, send_no_challenge)


_event_store = EventStore()
app = mcp.http_app(event_store=_event_store, retry_interval=2000)
if _AUTH_MODE == "api_key":
    app = _ApiKeyOnly401(app)

if __name__ == "__main__":
    import argparse

    p = argparse.ArgumentParser(description="Pearch MCP server")
    p.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--path", default="/mcp")
    args = p.parse_args()
    if args.transport == "http":
        mcp.run(
            transport="http",
            host=args.host,
            port=args.port,
            path=args.path.rstrip("/") or "/mcp",
        )
    else:
        mcp.run()
