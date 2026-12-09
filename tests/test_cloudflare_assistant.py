import http.client
from http.server import ThreadingHTTPServer
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib.parse import urlencode

import jinja2
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import cloudflare_assistant as assistant


class EnrollmentTests(unittest.TestCase):
    def test_confirmed_enrollment_grants_only_the_observed_ip_and_can_revoke(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'grants.json'
            sync = mock.Mock()
            ready = threading.Event()
            ready.set()
            key = b'unit-test signing key'
            origin = 'https://connect.example.com'
            issuer = 'https://auth.example.com/realms/sophon'
            handler = assistant.make_handler(origin, issuer, 'secret', key, path, threading.Lock(), sync, ready)
            session = assistant.sign_cookie({'purpose': assistant.SESSION, 'sub': 'user-id', 'csrf': 'nonce',
                                             'exp': time.time() + 300}, key)
            headers = {'Host': 'connect.example.com', 'CF-Connecting-IP': '8.8.8.8',
                       'Origin': origin, 'Cookie': f'{assistant.SESSION}={session}',
                       'Content-Type': 'application/x-www-form-urlencoded'}
            get = mock.Mock(return_value={'enabled': True, 'emailVerified': True, 'email': 'u@example.com'})
            resolve = assistant.socket.getaddrinfo

            def lookup(host, *args, **kwargs):
                return resolve('127.0.0.1' if host == 'sophon-tunnel-peer' else host, *args, **kwargs)

            with (ThreadingHTTPServer(('127.0.0.1', 0), handler) as server,
                  mock.patch.object(assistant.socket, 'getaddrinfo', side_effect=lookup),
                  mock.patch.object(assistant, 'keycloak_reader', return_value=(get, 'https://auth.example.com/users', 'read'))):
                thread = threading.Thread(target=server.serve_forever)
                thread.start()

                def request(method, body=None, **extra):
                    conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=5)
                    try:
                        conn.request(method, '/', body, headers | extra)
                        response = conn.getresponse()
                        return response.status, response.read().decode()
                    finally:
                        conn.close()

                try:
                    status, page = request('GET')
                    self.assertEqual(status, 200)
                    csrf = re.search(r'name="csrf" value="([^"]+)"', page)[1]
                    grant = urlencode({'csrf': csrf, 'action': 'grant'})
                    self.assertEqual(request('POST', grant, **{'CF-Connecting-IP': '1.1.1.1'})[0], 403)
                    self.assertEqual(request('POST', grant, Origin='https://other.example.com')[0], 403)
                    self.assertFalse(path.exists())
                    self.assertEqual(request('POST', grant)[0], 303)
                    record = assistant.read_grants(path)['user-id']
                    self.assertEqual(record.ip, '8.8.8.8')
                    self.assertAlmostEqual(record.expires - time.time(), 365 * 86400, delta=3)
                    self.assertEqual(request('POST', urlencode({'csrf': csrf, 'action': 'revoke'}))[0], 303)
                    self.assertEqual(assistant.read_grants(path), {})
                    self.assertEqual(sync.call_count, 2)
                finally:
                    server.shutdown()
                    thread.join()

    def test_cf_header_requires_the_tunnel_peer_and_one_public_address(self):
        peer = '10.89.5.2'
        with mock.patch.object(assistant.socket, 'getaddrinfo', return_value=[(None, None, None, None, (peer, 0))]):
            self.assertEqual(assistant.observed_ip(peer, ['2606:4700:4700::1111']), '2606:4700:4700::1111')
            for address, header in [('10.89.5.3', ['1.1.1.1']), (peer, ['10.0.0.4']),
                                    (peer, ['1.1.1.1', '8.8.8.8']), (peer, ['1.1.1.1/24']), (peer, [])]:
                with self.subTest(address=address, header=header), self.assertRaises(ValueError):
                    assistant.observed_ip(address, header)


class ReconciliationTests(unittest.TestCase):
    def test_expiry_removes_only_managed_policy_and_preserves_static_rules(self):
        static = {'id': 'operator', 'name': 'Operators', 'decision': 'allow',
                  'include': [{'email_domain': {'domain': 'mail.mil'}}]}
        managed = {'id': 'dynamic', 'name': assistant.IP_POLICY, 'decision': 'bypass', 'precedence': 1,
                   'include': [{'ip': {'ip': '1.1.1.1/32'}}]}
        api = mock.Mock(return_value={'result': [static, managed]})
        grants = {'a': assistant.Grant('1.1.1.1', 100),
                  'b': assistant.Grant('2606:4700:4700::1111', 110)}
        assistant.reconcile_policy(api, 'app', assistant.IP_POLICY, 'bypass', assistant.ip_rules(grants, 100))
        api.assert_called_with('PUT', '/access/apps/app/policies/dynamic', json={
            'name': assistant.IP_POLICY, 'decision': 'bypass', 'precedence': 1, 'require': [], 'exclude': [],
            'include': [{'ip': {'ip': '2606:4700:4700::1111/128'}}],
        })
        assistant.reconcile_policy(api, 'app', assistant.IP_POLICY, 'bypass', assistant.ip_rules(grants, 110))
        api.assert_called_with('DELETE', '/access/apps/app/policies/dynamic')

    def test_seat_cleanup_only_selects_verified_access_only_users_after_an_hour(self):
        seat = {'access_seat': True, 'gateway_seat': False, 'active_device_count': 0,
                'email': 'person@example.com', 'last_successful_login': '1970-01-01T00:00:00Z'}
        accounts = [seat | {'seat_uid': 'eligible'},
                    seat | {'seat_uid': 'recent', 'last_successful_login': '1970-01-01T00:00:01Z'},
                    seat | {'seat_uid': 'gateway', 'gateway_seat': True},
                    seat | {'seat_uid': 'device', 'active_device_count': 1},
                    seat | {'seat_uid': 'unrelated', 'email': 'someone@other.example.com'}]
        self.assertEqual(assistant.eligible_seats(accounts, {'person@example.com'}, 3599), [])
        self.assertEqual(assistant.eligible_seats(accounts, {'person@example.com'}, 3600),
                         [{'seat_uid': 'eligible', 'access_seat': False, 'gateway_seat': False}])

    def test_keycloak_sync_does_not_allow_unverified_or_disabled_accounts(self):
        user = {'enabled': True, 'emailVerified': True}
        get = mock.Mock(return_value=[user | {'id': 'a', 'email': 'A@example.com'},
                                      user | {'id': 'b', 'email': 'b@example.com', 'enabled': False},
                                      user | {'id': 'c', 'email': 'c@example.com', 'emailVerified': False}])
        self.assertEqual(assistant.keycloak_users(get, 'https://auth.example.com/users', 'read'),
                         {'a': 'a@example.com'})


class DeploymentTests(unittest.TestCase):
    def test_compose_keeps_the_connector_independent_and_standby_unpublished(self):
        env = jinja2.Environment(undefined=jinja2.StrictUndefined)
        env.filters['to_json'] = env.filters['tojson']
        template = env.from_string((ROOT / 'roles/cloudflared/templates/docker-compose.yml.j2').read_text())

        def render(active=False, restore=False):
            return yaml.safe_load(template.render(
                cf_assistant_active=active, cf_assistant_restore_only=restore, cloudflared_image_tag='test',
                coredns_cf_account_id='acct', cloudflared_token='connector-only', cf_assistant_domain='example.com',
                keycloak_realm='sophon', infravm_ip='10.1.1.4'))

        self.assertEqual(set(render()['services']), {'cloudflared'})
        active = render(active=True)
        connector = active['services']['cloudflared']
        service = active['services']['cloudflare-assistant']
        self.assertNotIn('depends_on', connector)
        self.assertNotIn('ports', service)
        self.assertEqual(service['networks'], ['enrollment'])
        self.assertIn('sophon-tunnel-peer', connector['networks']['enrollment']['aliases'])
        restore = render(restore=True)
        self.assertEqual(set(restore['services']), {'cloudflare-assistant'})
        self.assertEqual(restore['services']['cloudflare-assistant']['network_mode'], 'none')
        self.assertEqual(restore['volumes'], active['volumes'])
