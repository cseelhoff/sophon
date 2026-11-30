"""Sophon Kopia SSO & Local-Backup Authentication Sidecar (`https://kopia.<domain>`).

Runs on the pre-loaded `sophon:latest` image behind Traefik `forwardAuth`. Provides primary
Keycloak PKCE S256 SSO (`arcane-admins` group required) plus a collapsible local backup password
form and programmatic HTTP Basic Auth pass-through so Kopia remains reachable even if Keycloak or
OpenLDAP is unavailable during disaster recovery.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass, field
import hmac
import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import secrets
import sys
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import requests

from status_ui import (
    SECURITY_HEADERS,
    _b64url_encode,
    make_pkce_pair,
    render_forbidden_html,
    sign_cookie,
    user_has_admin_group,
    verify_cookie,
    verify_oidc_token_with_jwks_retry,
)

SESSION_COOKIE = '__Host-sophon_kopia_session'
LOGIN_COOKIE = '__Host-sophon_kopia_pkce'
CSRF_COOKIE = '__Host-sophon_kopia_csrf'

SESSION_TTL_SECONDS = 8 * 3600
PKCE_TTL_SECONDS = 600
CSRF_TTL_SECONDS = 900
MAX_FORM_BYTES = 4096


@dataclass(slots=True)
class KopiaAuthConfig:
    domain: str
    kopia_username: str
    kopia_password: str
    session_secret: bytes
    oidc_realm: str = 'sophon'
    oidc_client_id: str = 'kopia'
    admin_group: str = 'arcane-admins'
    verify_oidc_tls: bool = False
    _jwks_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _jwks_cache: tuple[float, dict] | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self.domain = self.domain.strip().lower().rstrip('.')
        self.oidc_realm = self.oidc_realm.strip() or 'sophon'
        self.oidc_client_id = self.oidc_client_id.strip() or 'kopia'
        self.admin_group = self.admin_group.strip() or 'arcane-admins'

    @property
    def fqdn(self) -> str:
        return f'kopia.{self.domain}'

    @property
    def issuer(self) -> str:
        return f'https://auth.{self.domain}/realms/{self.oidc_realm}'

    @property
    def login_url(self) -> str:
        return f'https://{self.fqdn}/auth/login'

    @property
    def callback_url(self) -> str:
        return f'https://{self.fqdn}/oauth2/callback'

    @property
    def upstream_basic_auth(self) -> str:
        raw = f'{self.kopia_username}:{self.kopia_password}'.encode('utf-8')
        return 'Basic ' + base64.b64encode(raw).decode('ascii')


def fetch_jwks(config: KopiaAuthConfig, *, force: bool = False) -> dict:
    with config._jwks_lock:
        now = time.monotonic()
        if not force and config._jwks_cache and (now - config._jwks_cache[0]) < 300:
            return config._jwks_cache[1]
        resp = requests.get(
            f'{config.issuer}/protocol/openid-connect/certs',
            timeout=10,
            verify=config.verify_oidc_tls,
        )
        resp.raise_for_status()
        jwks = resp.json()
        config._jwks_cache = (now, jwks)
        return jwks


def exchange_oidc_code(config: KopiaAuthConfig, code: str, code_verifier: str) -> dict:
    resp = requests.post(
        f'{config.issuer}/protocol/openid-connect/token',
        data={
            'grant_type': 'authorization_code',
            'client_id': config.oidc_client_id,
            'code': code,
            'redirect_uri': config.callback_url,
            'code_verifier': code_verifier,
        },
        timeout=10,
        verify=config.verify_oidc_tls,
    )
    resp.raise_for_status()
    return resp.json()


def parse_cookie_header(raw: str) -> dict[str, str]:
    # ponytail: split on ';' instead of http.cookies.SimpleCookie so arbitrary sibling cookies never raise CookieError
    out: dict[str, str] = {}
    for item in (raw or '').split(';'):
        if '=' in item:
            k, v = item.split('=', 1)
            out[k.strip()] = v.strip()
    return out


def sanitize_next_path(raw_next: str | None) -> str:
    candidate = (raw_next or '').strip()
    if not candidate or len(candidate) > 512:
        return '/'
    if not candidate.startswith('/') or candidate.startswith('//') or '\\' in candidate:
        return '/'
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in candidate):
        return '/'
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return '/'
    if parsed.scheme or parsed.netloc:
        return '/'
    path = parsed.path or '/'
    if (
        path in ('/auth', '/healthz')
        or path.startswith('/auth/')
        or path.startswith('/oauth2/')
        or path.startswith('/internal/')
    ):
        return '/'
    return f'{path}?{parsed.query}' if parsed.query else path


def check_basic_auth(header_value: str, expected_username: str, expected_password: str) -> bool:
    scheme, _, rest = (header_value or '').partition(' ')
    if scheme.lower() != 'basic' or not rest.strip():
        return False
    try:
        decoded = base64.b64decode(rest.strip(), validate=True).decode('utf-8')
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return False
    if ':' not in decoded:
        return False
    username, password = decoded.split(':', 1)
    user_ok = hmac.compare_digest(username.encode('utf-8'), expected_username.encode('utf-8'))
    pass_ok = hmac.compare_digest(password.encode('utf-8'), expected_password.encode('utf-8'))
    return user_ok and pass_ok


def render_login_html(
    *,
    domain: str,
    admin_group: str,
    csrf_token: str,
    next_path: str = '/',
    username_value: str = 'admin',
    error: str = '',
    open_local: bool = False,
) -> str:
    safe_domain = html.escape(domain)
    safe_group = html.escape(admin_group)
    safe_csrf = html.escape(csrf_token, quote=True)
    safe_next = html.escape(next_path, quote=True)
    safe_user = html.escape(username_value, quote=True)
    oidc_href = '/auth/oidc' if next_path == '/' else f"/auth/oidc?{urlencode({'next': next_path})}"
    safe_oidc_href = html.escape(oidc_href, quote=True)
    open_attr = ' open' if (open_local or bool(error)) else ''
    error_html = f'<div class="alert" role="alert">{html.escape(error)}</div>' if error else ''

    # ponytail: native HTML <details>/<summary> handles collapsible backup login with zero client JS
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Sign in to Kopia — Sophon Appliance</title>
  <style>
    * {{ box-sizing: border-box; }}
    body {{
      font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      background: #0f172a; color: #e2e8f0; margin: 0; padding: 20px;
      display: grid; place-items: center; min-height: 100vh;
    }}
    .card {{
      width: 100%; max-width: 440px; background: #1e293b; border: 1px solid #334155;
      border-radius: 14px; padding: 28px; box-shadow: 0 16px 40px rgba(0, 0, 0, .4);
    }}
    .eyebrow {{
      font-size: 0.75rem; text-transform: uppercase; letter-spacing: 0.08em;
      color: #94a3b8; font-weight: 600; margin-bottom: 6px;
    }}
    h1 {{ margin: 0 0 6px; font-size: 1.35rem; color: #f8fafc; }}
    .sub {{ margin: 0 0 22px; font-size: 0.9rem; color: #94a3b8; line-height: 1.45; }}
    .alert {{
      background: rgba(239, 68, 68, 0.14); border: 1px solid rgba(248, 113, 113, 0.45);
      color: #fecaca; border-radius: 9px; padding: 11px 13px; margin-bottom: 18px;
      font-size: 0.88rem; line-height: 1.45;
    }}
    a.btn-primary {{
      display: block; width: 100%; text-align: center; background: #2563eb; color: #ffffff;
      text-decoration: none; padding: 12px 16px; border-radius: 9px; font-weight: 600;
      font-size: 0.96rem; border: 1px solid #3b82f6;
    }}
    a.btn-primary:hover {{ background: #1d4ed8; }}
    .hint {{
      margin: 8px 0 0; text-align: center; font-size: 0.78rem; color: #94a3b8;
    }}
    .hint code {{ background: #0f172a; padding: 1px 5px; border-radius: 4px; color: #93c5fd; }}
    .divider {{
      display: flex; align-items: center; gap: 10px; margin: 20px 0 16px;
      color: #64748b; font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.06em;
    }}
    .divider::before, .divider::after {{
      content: ""; flex: 1; height: 1px; background: #334155;
    }}
    details.local-box {{
      background: #0f172a; border: 1px solid #334155; border-radius: 10px; padding: 12px 14px;
    }}
    details.local-box summary {{
      cursor: pointer; font-size: 0.88rem; font-weight: 600; color: #cbd5e1;
      user-select: none; list-style-position: inside;
    }}
    details.local-box[open] summary {{ margin-bottom: 14px; color: #f8fafc; }}
    .field {{ margin-bottom: 12px; }}
    label {{ display: block; font-size: 0.8rem; color: #cbd5e1; margin-bottom: 5px; font-weight: 500; }}
    input[type="text"], input[type="password"] {{
      width: 100%; background: #1e293b; border: 1px solid #475569; border-radius: 8px;
      color: #f8fafc; padding: 9px 11px; font-size: 0.92rem;
    }}
    input[type="text"]:focus, input[type="password"]:focus {{
      outline: 2px solid #3b82f6; border-color: transparent;
    }}
    button.btn-secondary {{
      width: 100%; background: #334155; color: #f8fafc; border: 1px solid #475569;
      border-radius: 8px; padding: 10px 14px; font-size: 0.9rem; font-weight: 600; cursor: pointer;
    }}
    button.btn-secondary:hover {{ background: #475569; }}
  </style>
</head>
<body>
  <main class="card">
    <div class="eyebrow">Sophon Backup · {safe_domain}</div>
    <h1>Sign in to Kopia</h1>
    <p class="sub">Use Keycloak SSO for everyday administration, or the local Kopia server password during disaster recovery.</p>
    {error_html}
    <a class="btn-primary" href="{safe_oidc_href}">Sign in with Keycloak</a>
    <p class="hint">Requires membership in <code>{safe_group}</code></p>
    <div class="divider"><span>Backup access</span></div>
    <details class="local-box"{open_attr}>
      <summary>Use local backup password</summary>
      <form method="post" action="/auth/local" autocomplete="on">
        <input type="hidden" name="csrf_token" value="{safe_csrf}">
        <input type="hidden" name="next" value="{safe_next}">
        <div class="field">
          <label for="kopia-username">Local username</label>
          <input id="kopia-username" name="username" type="text" value="{safe_user}" autocomplete="username" required>
        </div>
        <div class="field">
          <label for="kopia-password">Local server password</label>
          <input id="kopia-password" name="password" type="password" autocomplete="current-password" required>
        </div>
        <button class="btn-secondary" type="submit">Sign in with local credentials</button>
      </form>
    </details>
  </main>
</body>
</html>"""


def make_handler(config: KopiaAuthConfig):
    class KopiaAuthRequestHandler(BaseHTTPRequestHandler):
        server_version = 'SophonKopiaAuth/1.0'

        def log_message(self, fmt: str, *args) -> None:
            sys.stderr.write(f'[kopia-auth] {self.address_string()} - {fmt % args}\n')

        def _send_common_headers(self) -> None:
            for k, v in SECURITY_HEADERS:
                self.send_header(k, v)

        def _write_body(self, raw: bytes) -> None:
            if self.command != 'HEAD':
                self.wfile.write(raw)

        def _send_json(
            self,
            status_code: int,
            payload: dict,
            extra_headers: list[tuple[str, str]] | None = None,
        ) -> None:
            raw = json.dumps(payload).encode('utf-8')
            self.send_response(status_code)
            self._send_common_headers()
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(raw)))
            for k, v in extra_headers or ():
                self.send_header(k, v)
            self.end_headers()
            self._write_body(raw)

        def _send_html(
            self,
            status_code: int,
            body_html: str,
            extra_headers: list[tuple[str, str]] | None = None,
        ) -> None:
            raw = body_html.encode('utf-8')
            self.send_response(status_code)
            self._send_common_headers()
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(raw)))
            for k, v in extra_headers or ():
                self.send_header(k, v)
            self.end_headers()
            self._write_body(raw)

        def _redirect(
            self,
            location: str,
            *,
            status_code: int = 302,
            extra_headers: list[tuple[str, str]] | None = None,
        ) -> None:
            self.send_response(status_code)
            self._send_common_headers()
            self.send_header('Location', location)
            self.send_header('Content-Length', '0')
            for k, v in extra_headers or ():
                self.send_header(k, v)
            self.end_headers()

        def _cookies(self) -> dict[str, str]:
            return parse_cookie_header(self.headers.get('Cookie', ''))

        def _get_session(self) -> dict | None:
            token = self._cookies().get(SESSION_COOKIE, '')
            return verify_cookie(token, config.session_secret)

        def _ensure_csrf_cookie(self, *, force_new: bool = False) -> tuple[str, list[tuple[str, str]]]:
            now = time.time()
            if not force_new:
                existing = verify_cookie(self._cookies().get(CSRF_COOKIE, ''), config.session_secret, now=now)
                if existing and existing.get('csrf') and float(existing.get('exp', 0)) - now > 120:
                    return str(existing['csrf']), []
            csrf_token = _b64url_encode(secrets.token_bytes(24))
            signed = sign_cookie({'csrf': csrf_token, 'exp': now + CSRF_TTL_SECONDS}, config.session_secret)
            cookie_hdr = f'{CSRF_COOKIE}={signed}; Max-Age={CSRF_TTL_SECONDS}; Path=/; HttpOnly; Secure; SameSite=Lax'
            return csrf_token, [('Set-Cookie', cookie_hdr)]

        def _send_login_card(
            self,
            status_code: int,
            *,
            next_path: str = '/',
            username_value: str | None = None,
            error: str = '',
            open_local: bool = False,
            force_new_csrf: bool = False,
            extra_headers: list[tuple[str, str]] | None = None,
        ) -> None:
            csrf_token, csrf_headers = self._ensure_csrf_cookie(force_new=force_new_csrf)
            headers = list(extra_headers or ()) + csrf_headers
            page = render_login_html(
                domain=config.domain,
                admin_group=config.admin_group,
                csrf_token=csrf_token,
                next_path=next_path,
                username_value=config.kopia_username if username_value is None else username_value,
                error=error,
                open_local=open_local,
            )
            self._send_html(status_code, page, extra_headers=headers)

        def _valid_external_host(self) -> bool:
            raw_host = (self.headers.get('Host') or '').strip().lower()
            if not raw_host:
                return False
            if raw_host.endswith(':443'):
                raw_host = raw_host[:-4]
            return raw_host.rstrip('.') == config.fqdn

        def _valid_same_origin(self) -> bool:
            origin = (self.headers.get('Origin') or '').strip()
            if origin:
                try:
                    parsed = urlsplit(origin)
                    port = parsed.port
                except ValueError:
                    return False
                hostname = (parsed.hostname or '').lower().rstrip('.')
                if (
                    parsed.scheme.lower() != 'https'
                    or hostname != config.fqdn
                    or port not in (None, 443)
                    or parsed.username
                    or parsed.password
                    or parsed.path
                    or parsed.query
                    or parsed.fragment
                ):
                    return False
            fetch_site = (self.headers.get('Sec-Fetch-Site') or '').strip().lower()
            if fetch_site and fetch_site != 'same-origin':
                return False
            return True

        def _handle_verify(self) -> None:
            if self._get_session() is not None:
                self._send_json(200, {'ok': True}, extra_headers=[('Authorization', config.upstream_basic_auth)])
                return

            auth_header = self.headers.get('Authorization', '')
            if auth_header:
                if check_basic_auth(auth_header, config.kopia_username, config.kopia_password):
                    self._send_json(200, {'ok': True}, extra_headers=[('Authorization', config.upstream_basic_auth)])
                else:
                    self._send_json(401, {'error': 'unauthorized'})
                return

            fwd_method = (self.headers.get('X-Forwarded-Method') or self.command or 'GET').upper()
            fwd_uri = self.headers.get('X-Forwarded-Uri') or '/'
            try:
                fwd_path = urlsplit(fwd_uri).path or '/'
            except ValueError:
                self._send_json(400, {'error': 'invalid_uri'})
                return
            accept = (self.headers.get('Accept') or '').lower()
            wants_json_only = 'application/json' in accept and 'text/html' not in accept

            if fwd_method not in ('GET', 'HEAD') or fwd_path.startswith('/api/') or wants_json_only:
                self._send_json(401, {'error': 'unauthorized'})
                return

            next_path = sanitize_next_path(fwd_uri)
            target = config.login_url if next_path == '/' else f"{config.login_url}?{urlencode({'next': next_path})}"
            self._redirect(target)

        def _handle_logout(self, *, oidc_hint: bool = False) -> None:
            session = self._get_session()
            clear_headers = [
                ('Set-Cookie', f'{SESSION_COOKIE}=; Max-Age=0; Path=/; HttpOnly; Secure; SameSite=Lax'),
                ('Set-Cookie', 'Kopia-Auth=; Max-Age=0; Path=/; HttpOnly; Secure; SameSite=Lax'),
                ('Set-Cookie', 'Kopia-Session-Cookie=; Max-Age=0; Path=/; HttpOnly; Secure; SameSite=Lax'),
            ]
            use_oidc_logout = (session and session.get('method') == 'oidc') or (session is None and oidc_hint)
            if use_oidc_logout:
                logout_url = f'{config.issuer}/protocol/openid-connect/logout?' + urlencode({
                    'client_id': config.oidc_client_id,
                    'post_logout_redirect_uri': config.login_url,
                })
                self._redirect(logout_url, extra_headers=clear_headers)
                return
            self._redirect('/auth/login', extra_headers=clear_headers)

        def do_HEAD(self) -> None:
            self.do_GET()

        def do_GET(self) -> None:
            parsed = urlsplit(self.path)
            path = parsed.path

            if path == '/healthz':
                self._send_json(200, {'ok': True})
                return

            if path == '/internal/verify':
                self._handle_verify()
                return

            if not self._valid_external_host():
                self._send_json(421, {'error': 'invalid_host'})
                return

            params = parse_qs(parsed.query)

            if path == '/auth/login':
                next_path = sanitize_next_path((params.get('next') or ['/'])[0])
                if self._get_session() is not None:
                    self._redirect(next_path)
                    return
                open_local = (params.get('local') or [''])[0].lower() in ('1', 'true', 'yes')
                self._send_login_card(200, next_path=next_path, open_local=open_local)
                return

            if path == '/auth/oidc':
                next_path = sanitize_next_path((params.get('next') or ['/'])[0])
                verifier, challenge = make_pkce_pair()
                state = _b64url_encode(secrets.token_bytes(24))
                nonce = _b64url_encode(secrets.token_bytes(24))
                login_cookie = sign_cookie(
                    {
                        'state': state,
                        'nonce': nonce,
                        'verifier': verifier,
                        'next': next_path,
                        'exp': time.time() + PKCE_TTL_SECONDS,
                    },
                    config.session_secret,
                )
                auth_query = urlencode({
                    'client_id': config.oidc_client_id,
                    'response_type': 'code',
                    'scope': 'openid profile email groups',
                    'redirect_uri': config.callback_url,
                    'state': state,
                    'nonce': nonce,
                    'code_challenge': challenge,
                    'code_challenge_method': 'S256',
                })
                self._redirect(
                    f'{config.issuer}/protocol/openid-connect/auth?{auth_query}',
                    extra_headers=[
                        (
                            'Set-Cookie',
                            f'{LOGIN_COOKIE}={login_cookie}; Max-Age={PKCE_TTL_SECONDS}; '
                            'Path=/; HttpOnly; Secure; SameSite=Lax',
                        ),
                    ],
                )
                return

            if path == '/oauth2/callback':
                code = (params.get('code') or [''])[0]
                state = (params.get('state') or [''])[0]
                oidc_error = (params.get('error') or [''])[0]
                login_state = verify_cookie(self._cookies().get(LOGIN_COOKIE, ''), config.session_secret)
                clear_login = [('Set-Cookie', f'{LOGIN_COOKIE}=; Max-Age=0; Path=/; HttpOnly; Secure; SameSite=Lax')]
                next_path = sanitize_next_path(str((login_state or {}).get('next') or '/'))

                if not login_state or not state or not hmac.compare_digest(state, str(login_state.get('state', ''))):
                    self._send_login_card(
                        400,
                        next_path=next_path,
                        open_local=True,
                        error='Keycloak login state expired. Try again or use the local backup password below.',
                        extra_headers=clear_login,
                    )
                    return

                if oidc_error or not code:
                    self._send_login_card(
                        400,
                        next_path=next_path,
                        open_local=True,
                        error='Keycloak sign-in did not complete. Try again or use the local backup password below.',
                        extra_headers=clear_login,
                    )
                    return

                try:
                    token_res = exchange_oidc_code(config, code, str(login_state['verifier']))
                    id_token = str(token_res.get('id_token') or '')
                    claims = verify_oidc_token_with_jwks_retry(
                        id_token,
                        lambda force=False: fetch_jwks(config, force=force),
                        expected_issuer=config.issuer,
                        expected_client_id=config.oidc_client_id,
                        expected_nonce=str(login_state['nonce']),
                    )
                except Exception as exc:
                    sys.stderr.write(f'[kopia-auth] OIDC callback failed: {exc}\n')
                    self._send_login_card(
                        502,
                        next_path=next_path,
                        open_local=True,
                        error='Keycloak SSO is unavailable or failed verification. Sign in with the local backup password below.',
                        extra_headers=clear_login,
                    )
                    return

                username = str(claims.get('preferred_username') or claims.get('email') or claims.get('sub') or 'user')
                if not user_has_admin_group(claims, config.admin_group):
                    self._send_html(
                        403,
                        render_forbidden_html(username, config.admin_group, logout_path='/auth/logout?oidc=1'),
                        extra_headers=clear_login,
                    )
                    return

                session_cookie = sign_cookie(
                    {
                        'user': username,
                        'method': 'oidc',
                        'exp': time.time() + SESSION_TTL_SECONDS,
                    },
                    config.session_secret,
                )
                self._redirect(
                    next_path,
                    extra_headers=clear_login + [
                        (
                            'Set-Cookie',
                            f'{SESSION_COOKIE}={session_cookie}; Max-Age={SESSION_TTL_SECONDS}; '
                            'Path=/; HttpOnly; Secure; SameSite=Lax',
                        ),
                    ],
                )
                return

            if path == '/auth/logout':
                fetch_dest = (self.headers.get('Sec-Fetch-Dest') or '').strip().lower()
                fetch_site = (self.headers.get('Sec-Fetch-Site') or '').strip().lower()
                if (fetch_dest and fetch_dest != 'document') or fetch_site == 'cross-site':
                    self._send_json(400, {'error': 'invalid_logout_navigation'})
                    return
                oidc_hint = (params.get('oidc') or [''])[0].lower() in ('1', 'true', 'yes')
                self._handle_logout(oidc_hint=oidc_hint)
                return

            self._send_json(404, {'error': 'not_found'})

        def do_POST(self) -> None:
            parsed = urlsplit(self.path)
            path = parsed.path

            if not self._valid_external_host():
                self._send_json(421, {'error': 'invalid_host'})
                return

            if not self._valid_same_origin():
                self._send_json(403, {'error': 'invalid_origin'})
                return

            if path == '/auth/logout':
                self._handle_logout()
                return

            if path != '/auth/local':
                self._send_json(404, {'error': 'not_found'})
                return

            content_type = (self.headers.get('Content-Type') or '').split(';', 1)[0].strip().lower()
            if content_type != 'application/x-www-form-urlencoded':
                self._send_json(415, {'error': 'unsupported_media_type'})
                return

            try:
                length = int(self.headers.get('Content-Length') or '0')
            except ValueError:
                length = -1
            if length <= 0 or length > MAX_FORM_BYTES:
                self._send_json(400, {'error': 'invalid_body_length'})
                return

            raw_body = self.rfile.read(length).decode('utf-8', errors='replace')
            fields = parse_qs(raw_body, keep_blank_values=True)
            username = (fields.get('username') or [''])[0]
            password = (fields.get('password') or [''])[0]
            csrf_token = (fields.get('csrf_token') or [''])[0]
            next_path = sanitize_next_path((fields.get('next') or ['/'])[0])

            csrf_cookie = verify_cookie(self._cookies().get(CSRF_COOKIE, ''), config.session_secret)
            expected_csrf = str((csrf_cookie or {}).get('csrf') or '')
            if not csrf_token or not expected_csrf or not hmac.compare_digest(csrf_token, expected_csrf):
                self._send_login_card(
                    400,
                    next_path=next_path,
                    username_value=username or config.kopia_username,
                    open_local=True,
                    force_new_csrf=True,
                    error='Login session expired. Please re-enter the local backup password.',
                )
                return

            user_ok = hmac.compare_digest(username.encode('utf-8'), config.kopia_username.encode('utf-8'))
            pass_ok = hmac.compare_digest(password.encode('utf-8'), config.kopia_password.encode('utf-8'))
            if not (user_ok and pass_ok):
                self._send_login_card(
                    401,
                    next_path=next_path,
                    username_value=username or config.kopia_username,
                    open_local=True,
                    error='Invalid local username or password.',
                )
                return

            session_cookie = sign_cookie(
                {
                    'user': config.kopia_username,
                    'method': 'local',
                    'exp': time.time() + SESSION_TTL_SECONDS,
                },
                config.session_secret,
            )
            self._redirect(
                next_path,
                status_code=303,
                extra_headers=[
                    ('Set-Cookie', f'{CSRF_COOKIE}=; Max-Age=0; Path=/; HttpOnly; Secure; SameSite=Lax'),
                    (
                        'Set-Cookie',
                        f'{SESSION_COOKIE}={session_cookie}; Max-Age={SESSION_TTL_SECONDS}; '
                        'Path=/; HttpOnly; Secure; SameSite=Lax',
                    ),
                ],
            )

    return KopiaAuthRequestHandler


def main() -> int:
    domain = os.environ.get('KOPIA_AUTH_DOMAIN', '').strip()
    username = os.environ.get('KOPIA_SERVER_USERNAME', 'admin').strip() or 'admin'
    password = os.environ.get('KOPIA_SERVER_PASSWORD', '')
    secret_raw = os.environ.get('KOPIA_AUTH_SESSION_SECRET', '').strip()

    if not domain or not password or len(secret_raw) < 16:
        sys.stderr.write(
            'KOPIA_AUTH_DOMAIN, KOPIA_SERVER_PASSWORD, and KOPIA_AUTH_SESSION_SECRET (>=16 chars) are required.\n'
        )
        return 2

    port = int(os.environ.get('KOPIA_AUTH_PORT', '8081'))
    bind_host = os.environ.get('KOPIA_AUTH_BIND', '0.0.0.0')
    config = KopiaAuthConfig(
        domain=domain,
        kopia_username=username,
        kopia_password=password,
        session_secret=secret_raw.encode('utf-8'),
        oidc_realm=os.environ.get('KOPIA_AUTH_OIDC_REALM', 'sophon'),
        oidc_client_id=os.environ.get('KOPIA_AUTH_OIDC_CLIENT_ID', 'kopia'),
        admin_group=os.environ.get('KOPIA_AUTH_ADMIN_GROUP', 'arcane-admins'),
        verify_oidc_tls=os.environ.get('KOPIA_AUTH_VERIFY_TLS', 'false').lower() in ('1', 'true', 'yes'),
    )
    server = ThreadingHTTPServer((bind_host, port), make_handler(config))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        server.server_close()


if __name__ == '__main__':
    raise SystemExit(main())
