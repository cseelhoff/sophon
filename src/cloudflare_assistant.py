"""Agentless Cloudflare Access enrollment, run beside the tunnel connector."""

from __future__ import annotations

from datetime import datetime, timezone
from functools import partial
import hmac
import html
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import secrets
import socket
import sys
import threading
import time
from typing import NamedTuple
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import requests

from status_ui import SECURITY_HEADERS, make_pkce_pair, sign_cookie, verify_cookie, verify_oidc_token_with_jwks_retry

API = 'https://api.cloudflare.com/client/v4'
EMAIL_POLICY = 'Sophon assistant: verified Keycloak emails'
IP_POLICY = 'Sophon assistant: enrolled public IPs'
PORTAL_POLICY = 'Sophon assistant: Keycloak enrollment'
DNS_COMMENT = 'managed by sophon-cloudflare-assistant'
CLIENT = 'sophon-cloudflare-assistant'
LOGIN = '__Host-sophon_connect_login'
SESSION = '__Host-sophon_connect_session'
YEAR = 365 * 86400
MAX_RULES = 1000
UPSTREAM_ERRORS = (requests.RequestException, ValueError, RuntimeError, OSError, KeyError, TypeError)


class Grant(NamedTuple):
    ip: str
    expires: int


def json_request(method, url, *, token='', **kwargs):
    response = requests.request(method, url, headers={'Authorization': f'Bearer {token}'} if token else {},
                                timeout=10, allow_redirects=False, **kwargs)
    if not 200 <= response.status_code < 300:
        # Do not log request/response bodies, authorization codes or credentials.
        raise RuntimeError(f'{method} {urlsplit(url).path} returned HTTP {response.status_code}')
    return response.json()


def cf_api(base, token, method, path, *, envelope=False, **kwargs):
    result = json_request(method, base + path, token=token, **kwargs)
    if result.get('success') is not True:
        raise RuntimeError(f'Cloudflare rejected {method} {path}')
    return result if envelope else result['result']


def cf_list(api, path, **filters):
    for page in range(1, 201):
        response = api('GET', path, envelope=True, params={**filters, 'page': page, 'per_page': 50})
        items = response['result']
        if not isinstance(items, list):
            raise ValueError(f'Expected a paginated list from {path}')
        yield from items
        total = (response.get('result_info') or {}).get('total_pages')
        if (total is not None and page >= total) or (total is None and len(items) < 50):
            return
    raise RuntimeError(f'Incomplete Cloudflare listing for {path}')


def destinations(app):
    return {entry['uri'] for entry in app.get('destinations') or []} | set(app.get('self_hosted_domains') or []) | (
        {app['domain']} if app.get('domain') else set())


def wildcard_app(api, domain, *, allow_missing=False):
    wildcard = f'*.{domain}'
    apps = [app for app in cf_list(api, '/access/apps') if wildcard in destinations(app)]
    if not apps and allow_missing:
        return ''
    if (len(apps) != 1 or apps[0].get('type') != 'self_hosted'
            or destinations(apps[0]) - {wildcard, domain}):
        raise RuntimeError(f'Expected one self-hosted Access app covering only {wildcard} and optionally {domain}')
    return apps[0]['id']


def reconcile_policy(api, app_id, name, decision, include):
    if len(include) > MAX_RULES:
        raise ValueError(f'{name} exceeds the Cloudflare limit of {MAX_RULES}')
    path = f'/access/apps/{app_id}/policies'
    matches = [policy for policy in cf_list(api, path) if policy['name'] == name]
    if len(matches) > 1:
        raise RuntimeError(f'Ambiguous managed policy: {name}')
    policy = matches[0] if matches else None
    if policy and policy['decision'] != decision:
        raise RuntimeError(f'Refusing to overwrite {name}: unexpected policy action')
    if not include:
        if policy:
            api('DELETE', f'{path}/{policy["id"]}')
        return
    wanted = {'name': name, 'decision': decision, 'include': include, 'require': [], 'exclude': []}
    if not policy:
        api('POST', path, json=wanted)
        return
    if (sorted(map(json.dumps, policy['include'])) != sorted(map(json.dumps, include))
            or policy.get('require') or policy.get('exclude')):
        api('PUT', f'{path}/{policy["id"]}', json={**wanted, 'precedence': policy['precedence']})


def public_ip(value: str) -> str:
    address = ipaddress.ip_address(value)
    if (not address.is_global or address.is_multicast or getattr(address, 'scope_id', None)
            or getattr(address, 'ipv4_mapped', None)):
        raise ValueError('Expected one public IP address')
    return str(address)


def observed_ip(peer, headers):
    # ponytail: a private Compose network with only these two services is the
    # trust boundary; no LAN route or forwarded-IP fallback.
    peers = {info[4][0] for info in socket.getaddrinfo('sophon-tunnel-peer', None, type=socket.SOCK_STREAM)}
    if peer not in peers or len(headers) != 1:
        raise ValueError('Enrollment must arrive through Cloudflare Tunnel')
    return public_ip(headers[0])


def read_grants(path: Path) -> dict[str, Grant]:
    try:
        contents = path.read_text()
    except FileNotFoundError:
        return {}
    return {subject: Grant(public_ip(address), int(expires))
            for subject, (address, expires) in json.loads(contents).items()}


def write_grants(path: Path, grants: dict[str, Grant]):
    temp = path.with_suffix('.tmp')
    with temp.open('w') as stream:
        json.dump(grants, stream)
        stream.flush()
        os.fsync(stream.fileno())
    temp.replace(path)
    directory = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def ip_rules(grants, now):
    addresses = {grant.ip for grant in grants.values() if grant.expires > now}
    return [{'ip': {'ip': f'{address}/{ipaddress.ip_address(address).max_prefixlen}'}} for address in sorted(addresses)]


def verified_email(user):
    email = user.get('email') or ''
    if (user.get('enabled') is True and user.get('emailVerified') is True
            and re.fullmatch(r'[^@\s*]+@[^@\s*]+', email)):
        return email.lower()
    return ''


def eligible_seats(users, emails, now):
    result = []
    for user in users:
        last_login = user.get('last_successful_login')
        if (not last_login or user.get('access_seat') is not True or user.get('gateway_seat') is not False
                or user.get('active_device_count') != 0 or not user.get('seat_uid')
                or (user.get('email') or '').lower() not in emails):
            continue
        try:
            last = datetime.fromisoformat(last_login)
        except ValueError:
            logging.warning('Skipped an Access seat with an invalid last-login timestamp')
            continue
        if last.tzinfo is not None and last.timestamp() <= now - 3600:
            result.append({'seat_uid': user['seat_uid'], 'access_seat': False, 'gateway_seat': False})
    return result


def keycloak_reader(issuer, secret):
    token = json_request('POST', f'{issuer}/protocol/openid-connect/token', data={
        'grant_type': 'client_credentials', 'client_id': CLIENT, 'client_secret': secret,
    })['access_token']
    host, _, realm = issuer.rpartition('/realms/')
    return partial(json_request, 'GET'), f'{host}/admin/realms/{realm}/users', token


def keycloak_users(get, url, token):
    users = {}
    for start in range(0, 100000, 100):
        page = get(url, token=token, params={'first': start, 'max': 100})
        if not isinstance(page, list):
            raise ValueError('Expected a Keycloak user list')
        for user in page:
            email = verified_email(user)
            if email:
                users[user['id']] = email
        if len(page) < 100:
            return users
    raise RuntimeError('Incomplete Keycloak user listing')


def provision(domain, account, zone, tunnel, token, access_token):
    """Provision the only public route to the assistant; CoreDNS does not own it."""
    host = f'connect.{domain}'
    target = 'http://sophon-cloudflare-assistant:8080'
    tunnel_api = partial(cf_api, f'{API}/accounts/{account}', token)
    access_api = partial(cf_api, f'{API}/accounts/{account}', access_token)
    zone_api = partial(cf_api, f'{API}/zones/{zone}', token)
    wildcard_app(access_api, domain)
    changed = False
    portal = [app for app in cf_list(access_api, '/access/apps') if host in destinations(app)]
    if not portal:
        access_api('POST', '/access/apps', json={
            'type': 'self_hosted', 'name': f'Sophon Enrollment ({host})', 'domain': host,
            'destinations': [{'type': 'public', 'uri': host}],
            'policies': [{'name': PORTAL_POLICY, 'decision': 'bypass', 'include': [{'everyone': {}}]}],
        })
        changed = True
    elif len(portal) != 1 or portal[0].get('type') != 'self_hosted' or destinations(portal[0]) != {host}:
        raise RuntimeError(f'Conflicting enrollment Access application for {host}')
    route_path = f'/cfd_tunnel/{tunnel}/configurations'
    config = tunnel_api('GET', route_path)['config']
    ingress = config.get('ingress') or [{'service': 'http_status:404'}]
    wanted_route = {'hostname': host, 'service': target, 'originRequest': {'httpHostHeader': host}}
    matches = [route for route in ingress if route.get('hostname') == host]
    if matches and (len(matches) != 1 or matches[0]['service'] != target or matches[0].get('path')):
        raise RuntimeError(f'Conflicting enrollment tunnel route for {host}')
    if (not matches or ingress[0] != matches[0]
            or (matches[0].get('originRequest') or {}).get('httpHostHeader') != host):
        config['ingress'] = [wanted_route,
                             *(route for route in ingress if route.get('hostname') != host)]
        tunnel_api('PUT', route_path, json={'config': config})
        changed = True
    records = list(cf_list(zone_api, '/dns_records', name=host))
    cname = f'{tunnel}.cfargotunnel.com'
    if not records:
        zone_api('POST', '/dns_records', json={'type': 'CNAME', 'name': host, 'content': cname,
                                               'proxied': True, 'comment': DNS_COMMENT})
        changed = True
    elif (len(records) != 1 or records[0]['type'] != 'CNAME' or records[0]['content'] != cname
          or records[0].get('proxied') is not True):
        raise RuntimeError(f'Conflicting enrollment DNS record for {host}')
    return changed


def retire(domain, account, token):
    api = partial(cf_api, f'{API}/accounts/{account}', token)
    app_id = wildcard_app(api, domain, allow_missing=True)
    if app_id:
        reconcile_policy(api, app_id, IP_POLICY, 'bypass', [])
        reconcile_policy(api, app_id, EMAIL_POLICY, 'allow', [])


def make_handler(origin, issuer, client_secret, cookie_key, grant_path, lock, sync_ips, ready):
    callback = origin + '/oauth2/callback'
    token_url = f'{issuer}/protocol/openid-connect/token'

    def confirmation(csrf, ip):
        return hmac.digest(cookie_key, f'{csrf}:{ip}'.encode(), 'sha256').hex()

    class Handler(BaseHTTPRequestHandler):
        timeout = 15

        def log_request(self, *args):
            pass  # OAuth codes in the request URI must never be logged.

        def reply(self, status, message='', *, location='', cookies=(), actions=''):
            self.send_response(status)
            for key, value in SECURITY_HEADERS:
                self.send_header(key, 'same-origin' if key == 'Referrer-Policy' else value)
            for name, value, age in cookies:
                self.send_header('Set-Cookie', f'{name}={value}; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age={age}')
            if location:
                self.send_header('Location', location)
            body = ('<!doctype html><html lang="en"><meta charset="utf-8"><title>Sophon network access</title>'
                    '<h1>Sophon network access</h1><p>' + html.escape(message) + '</p>' + actions + '</html>').encode()
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def client_ip(self):
            if self.headers.get_all('Host') != [urlsplit(origin).netloc]:
                raise ValueError('Unexpected enrollment hostname')
            return observed_ip(self.client_address[0], self.headers.get_all('CF-Connecting-IP', []))

        def cookie(self, name):
            try:
                cookies = SimpleCookie(self.headers.get('Cookie', ''))
            except CookieError:
                return None
            value = cookies.get(name)
            token = value.value if value else ''
            if not token.isascii():
                return None
            data = verify_cookie(token, cookie_key)
            return data if data and data.get('purpose') == name else None

        def do_GET(self):
            try:
                ip = self.client_ip()
            except (ValueError, OSError):
                return self.reply(403, 'Use the public Sophon enrollment hostname.')
            parts = urlsplit(self.path)
            if parts.path == '/oauth2/callback':
                try:
                    login = self.cookie(LOGIN)
                    query = parse_qs(parts.query, max_num_fields=20)
                    if not login or query.get('state') != [login['state']] or len(query.get('code', [])) != 1:
                        raise ValueError('Missing or invalid login state')
                    tokens = json_request('POST', token_url, data={
                        'grant_type': 'authorization_code', 'client_id': CLIENT, 'client_secret': client_secret,
                        'redirect_uri': callback, 'code': query['code'][0], 'code_verifier': login['verifier'],
                    })
                    claims = verify_oidc_token_with_jwks_retry(
                        tokens['id_token'], lambda **_: json_request('GET', f'{issuer}/protocol/openid-connect/certs'),
                        expected_issuer=issuer, expected_client_id=CLIENT, expected_nonce=login['nonce'])
                    audience = claims['aud']
                    if (CLIENT not in ([audience] if isinstance(audience, str) else audience)
                            or claims.get('email_verified') is not True or not claims.get('sub')):
                        raise ValueError('An email-verified Sophon account is required')
                    session = sign_cookie({'purpose': SESSION, 'sub': claims['sub'], 'csrf': secrets.token_urlsafe(),
                                           'exp': min(time.time() + 900, claims['exp'])}, cookie_key)
                except UPSTREAM_ERRORS:
                    logging.warning('Enrollment sign-in not completed')
                    return self.reply(403, 'Sign-in failed. Check that your Sophon email is verified.',
                                      actions='<a href="/">Start over</a>', cookies=[(LOGIN, '', 0)])
                return self.reply(303, location='/', cookies=[(SESSION, session, 900), (LOGIN, '', 0)])
            if parts.path != '/':
                return self.reply(404, 'Not found.')
            session = self.cookie(SESSION)
            if not session:
                verifier, challenge = make_pkce_pair()
                state, nonce = secrets.token_urlsafe(), secrets.token_urlsafe()
                login = sign_cookie({'purpose': LOGIN, 'state': state, 'nonce': nonce, 'verifier': verifier,
                                     'exp': time.time() + 600}, cookie_key)
                query = urlencode({'client_id': CLIENT, 'redirect_uri': callback, 'response_type': 'code',
                                   'scope': 'openid email', 'state': state, 'nonce': nonce,
                                   'code_challenge': challenge, 'code_challenge_method': 'S256'})
                return self.reply(302, location=f'{issuer}/protocol/openid-connect/auth?{query}',
                                  cookies=[(LOGIN, login, 600)])
            try:
                with lock:
                    grant = read_grants(grant_path).get(session['sub'])
            except UPSTREAM_ERRORS as error:
                logging.error('Could not read the grant store: %s', error)
                return self.reply(503, 'Network grant status is unavailable.')
            current = (f'Current grant: {grant.ip} until {datetime.fromtimestamp(grant.expires, timezone.utc):%Y-%m-%d %H:%M} UTC.'
                       if grant and grant.expires > time.time() else 'No active network grant.')
            return self.reply(200, f'{current} Cloudflare sees {ip}. Anyone sharing that address can bypass '
                              "Cloudflare Access for Sophon's wildcard application. Application logins still apply.",
                              actions=f'<form method="post"><input type="hidden" name="csrf" value="{confirmation(session["csrf"], ip)}">'
                              '<button name="action" value="grant">Authorize my current IP for 365 days</button> '
                              '<button name="action" value="revoke">Revoke my grant</button></form>')

        def do_POST(self):
            try:
                ip = self.client_ip()
                session = self.cookie(SESSION)
                size = int(self.headers.get('Content-Length', '0'))
                if (self.path != '/' or not session or not 0 < size <= 4096
                        or self.headers.get('Origin') != origin
                        or self.headers.get_content_type() != 'application/x-www-form-urlencoded'):
                    raise ValueError('Invalid enrollment request')
                form = parse_qs(self.rfile.read(size).decode('utf-8'), max_num_fields=2)
                csrf = form.get('csrf', [''])[0]
                action = form.get('action')
                if (not csrf.isascii() or not hmac.compare_digest(csrf, confirmation(session['csrf'], ip))
                        or action not in (['grant'], ['revoke'])):
                    raise ValueError('Invalid enrollment form')
            except (ValueError, OSError):
                return self.reply(403, 'Invalid enrollment request. Reopen the enrollment page.')
            sub = session['sub']
            if action == ['grant']:
                try:
                    get, url, token = keycloak_reader(issuer, client_secret)
                    if not verified_email(get(f'{url}/{quote(sub, safe="")}', token=token)):
                        return self.reply(403, 'An enabled Sophon account with a verified email is required.')
                except UPSTREAM_ERRORS as error:
                    logging.error('Could not verify enrollment account: %s', type(error).__name__)
                    return self.reply(503, 'Could not verify your account. Try again later.')
            try:
                with lock:
                    if not ready.is_set():
                        return self.reply(503, 'Cloudflare enrollment is not reconciled yet. Try again later.')
                    now = int(time.time())
                    grants = {k: v for k, v in read_grants(grant_path).items() if v.expires > now}
                    if action == ['grant']:
                        grants[sub] = Grant(ip, now + YEAR)
                        if len(grants) > MAX_RULES:
                            return self.reply(409, 'The network grant limit has been reached.')
                    else:
                        grants.pop(sub, None)
                    write_grants(grant_path, grants)
                    sync_ips(grants)
            except UPSTREAM_ERRORS as error:
                logging.error('Network grant reconciliation failed: %s', error)
                return self.reply(503, 'Cloudflare did not confirm the change. Pending changes are retried automatically.',
                                  actions='<a href="/">Return to enrollment</a>')
            return self.reply(303, location='/')

    return Handler


def serve(domain, realm, account, access_token, seat_token, client_secret, cookie_key, grant_path):
    origin = f'https://connect.{domain}'
    issuer = f'https://auth.{domain}/realms/{quote(realm, safe="")}'
    api = partial(cf_api, f'{API}/accounts/{account}', access_token)
    seats = partial(cf_api, f'{API}/accounts/{account}', seat_token)
    lock, ready = threading.Lock(), threading.Event()
    app_id = ''

    def sync_ips(grants):
        reconcile_policy(api, app_id, IP_POLICY, 'bypass', ip_rules(grants, time.time()))

    def maintain():
        nonlocal app_id
        next_seat_cleanup = 0.0
        while True:
            users = None
            try:
                users = keycloak_users(*keycloak_reader(issuer, client_secret))
            except UPSTREAM_ERRORS as error:
                logging.error('Keycloak user sync failed: %s', error)
            try:
                with lock:
                    app_id = wildcard_app(api, domain)
                    old = read_grants(grant_path)
                    now = time.time()
                    grants = {sub: grant for sub, grant in old.items()
                              if grant.expires > now and (users is None or sub in users)}
                    sync_ips(grants)
                    if grants != old:
                        write_grants(grant_path, grants)
                    ready.set()
            except UPSTREAM_ERRORS as error:
                ready.clear()
                logging.error('IP expiry reconciliation failed; Cloudflare may still allow stale IPs: %s', error)
            if users is not None and app_id:
                emails = set(users.values())
                try:
                    reconcile_policy(api, app_id, EMAIL_POLICY, 'allow',
                                     [{'email': {'email': email}} for email in sorted(emails)])
                except UPSTREAM_ERRORS as error:
                    logging.error('Access email sync failed: %s', error)
                if seat_token and time.monotonic() >= next_seat_cleanup:
                    try:
                        remove = eligible_seats(cf_list(seats, '/access/users'), emails, time.time())
                        for offset in range(0, len(remove), 50):
                            seats('PATCH', '/access/seats', json=remove[offset:offset + 50])
                        next_seat_cleanup = time.monotonic() + 3600
                        logging.info('Released %d Sophon Access seats', len(remove))
                    except UPSTREAM_ERRORS as error:
                        logging.error('Access seat cleanup failed: %s', error)
            time.sleep(300)

    threading.Thread(target=maintain, daemon=True).start()
    handler = make_handler(origin, issuer, client_secret, cookie_key, grant_path, lock, sync_ips, ready)
    ThreadingHTTPServer(('0.0.0.0', 8080), handler).serve_forever()


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    env = os.environ
    domain, account, access_token = (env[key] for key in ('DOMAIN', 'CF_ACCOUNT_ID', 'CF_ACCESS_TOKEN'))
    if sys.argv[1:] == ['provision']:
        if provision(domain, account, env['CF_ZONE_ID'], env['CF_TUNNEL_ID'], env['CF_DEPLOY_TOKEN'], access_token):
            print('changed')
    elif sys.argv[1:] == ['retire']:
        retire(domain, account, access_token)
    else:
        os.umask(0o077)
        serve(domain, env['KEYCLOAK_REALM'], account, access_token, env.get('CF_SEAT_TOKEN', ''),
              env['OIDC_CLIENT_SECRET'], bytes.fromhex(env['COOKIE_KEY']), Path('/data/grants.json'))


if __name__ == '__main__':
    main()
