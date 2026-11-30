import base64
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import struct
import unittest
from unittest.mock import patch
import urllib.error
import urllib.parse
import urllib.request

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
import yaml

from test_deployment import ROOT, run_fixture
from test_console import service_values

sys.path.insert(0, str(ROOT / "src"))
import bundle
import kopia_auth


class KopiaRoleTests(unittest.TestCase):
    def test_optional_coarse_stack_has_no_engine_socket_and_readonly_btrfs_source(self):
        variables = yaml.safe_load((ROOT / "group_vars/all.yml").read_text())
        variables.update(yaml.safe_load((ROOT / "roles/kopia/defaults/main.yml").read_text()))
        variables.update(domain_name="dev.invalid", sophon_version="fixture", kopia_volume_names=[],
                         kopia_coarse_volumes_dir="/srv/podman/volumes", kopia_coarse_work_dir="/srv/coarse")
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            for enabled in (False, True):
                variables["kopia_coarse_enabled"] = enabled
                result = run_fixture(directory, [{"ansible.builtin.template": {
                    "src": str(ROOT / "roles/kopia/templates/docker-compose.yml.j2"),
                    "dest": str(directory / "compose.yml")}, "vars": variables}])
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                compose = yaml.safe_load((directory / "compose.yml").read_text())
                services = compose["services"]
                self.assertNotIn("coarse-proxy", services)
                self.assertNotIn("coarse-engine", compose.get("networks", {}))
                if not enabled:
                    self.assertNotIn("coarse", services)
                    continue
                worker = services["coarse"]
                self.assertEqual(worker["image"], services["kopia"]["image"])
                self.assertEqual(worker["networks"], ["proxy"])
                self.assertEqual(worker["cap_add"], ["DAC_OVERRIDE"])
                self.assertNotIn("ENGINE_URL", worker["environment"])
                self.assertEqual(worker["volumes"][0], {
                    "type": "bind", "source": "/srv/podman/volumes", "target": "/volumes", "read_only": True})
                self.assertEqual(worker["volumes"][1]["source"], "/srv/coarse")
                self.assertEqual(worker["volumes"][2], "source-v3:/source:ro")
                self.assertFalse(any("podman.sock" in str(mount) for mount in worker["volumes"]))

    def test_configure_refuses_to_deploy_without_console_preflight(self):
        guard = yaml.safe_load((ROOT / "4-configure.yml").read_text())[0]["pre_tasks"][0]
        with tempfile.TemporaryDirectory() as temporary, patch.dict(
                os.environ, {"SOPHON_DEPLOYMENT_STEP": "configure", "SOPHON_PROXMOX_PASSWORD": "",
                             "SOPHON_VCENTER_PASSWORD": "", "SOPHON_KOPIA_PREFLIGHT_COMPLETE": ""}):
            result = run_fixture(Path(temporary), [guard])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("complete SFTP preflight before stack deployment", result.stdout + result.stderr)

    def test_collector_regressions(self):
        result = subprocess.run([sys.executable, str(ROOT / "tests/backup_checks.py")],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_kopia_runs_after_all_source_volumes_have_been_created(self):
        play = yaml.safe_load((ROOT / "4-configure.yml").read_text())[0]
        roles = [task["ansible.builtin.include_role"]["name"] for task in play["tasks"]
                 if "ansible.builtin.include_role" in task]
        self.assertEqual(roles[-1], "kopia")
        for name in ("traefik", "gitea", "nexus", "openldap", "keycloak", "arcane"):
            self.assertLess(roles.index(name), roles.index("kopia"))

    def test_core_templates_use_concise_hot_backup_labels_without_stopping_containers(self):
        variables = yaml.safe_load((ROOT / "group_vars/all.yml").read_text())
        roles = ("traefik", "openldap", "keycloak", "gitea", "nexus", "coredns", "cloudflared", "arcane", "kopia")
        for role in roles:
            variables.update(yaml.safe_load((ROOT / f"roles/{role}/defaults/main.yml").read_text()))
        variables.update(domain_name="dev.invalid", infravm_ip="192.0.2.3", vnet_dns="1.1.1.1",
                         coredns_dns_port=53, coredns_cf_account_id="", coredns_cf_zone_id="",
                         coredns_cf_tunnel_id="", cloudflared_token="dev-only", sophon_version="fixture",
                         nexus_secrets_key="0" * 64, nexus_pull_password="pull-fixture-password")
        expected_enabled = {"traefik", "ldap", "keycloak-db", "gitea", "gitea-db", "nexus", "nexus-db"}
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            tasks = [{"ansible.builtin.template": {
                "src": str(ROOT / f"roles/{role}/templates/docker-compose.yml.j2"),
                "dest": str(directory / f"{role}.yml")}, "vars": variables} for role in roles]
            result = run_fixture(directory, tasks)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            seen_enabled = set()
            for role in roles:
                compose = yaml.safe_load((directory / f"{role}.yml").read_text())
                for name, service in compose["services"].items():
                    labels = service.get("labels", {})
                    if isinstance(labels, list):
                        labels = dict(label.split("=", 1) for label in labels)
                    self.assertNotIn("sophon.backup.stop", labels, name)
                    self.assertNotIn("sophon.backup.version", labels, name)
                    self.assertFalse(any(key.startswith(("sophon.restore.", "sophon.backup.covers.",
                                                        "sophon.backup.archive-", "sophon.backup.paths.")) for key in labels))
                    if labels.get("sophon.backup.enable") == "true":
                        seen_enabled.add(name)
                    else:
                        self.assertFalse(any(key.startswith("sophon.backup.") for key in labels), name)
                    if name in ("gitea-db", "keycloak-db", "nexus-db", "ldap"):
                        self.assertNotIn("sophon.backup.paths", labels)
                        self.assertNotIn("sophon.backup.volumes", labels)
                        self.assertIn("sophon.backup.dump", labels)
                    if name == "nexus":
                        self.assertEqual(
                            labels["sophon.backup.paths"],
                            "/nexus-data/blobs/hosted,/nexus-data/keystores,/nexus-data/etc",
                        )
                        self.assertNotIn("proxy-cache", labels["sophon.backup.paths"])
                        self.assertNotIn("scratch", labels["sophon.backup.paths"])
                    if name == "gitea":
                        self.assertEqual(labels["sophon.backup.volumes"], "/data")
                        self.assertIn("git/lfs/tmp/", labels["sophon.backup.exclude"])
                        self.assertIn("/data/gitea/conf/app.ini:", labels["sophon.backup.ini"])
            self.assertEqual(seen_enabled, expected_enabled)

    def test_deployment_never_creates_a_collector_key_and_uses_locked_down_dump_proxy(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            stacks = directory / "stacks"
            archive = directory / "image.tar"
            archive.write_bytes(b"fixture")
            calls = directory / "docker-calls.jsonl"
            state = directory / "unhealthy"
            docker = directory / "bin/docker"
            docker.parent.mkdir()
            docker.write_text(
                f"#!{sys.executable}\n"
                "import json, pathlib, sys\n"
                f"with open({str(calls)!r}, 'a') as out:\n"
                "    out.write(json.dumps(sys.argv[1:]) + '\\n')\n"
                "args = sys.argv[1:]\n"
                "if 'inspect' in args:\n"
                f"    print('unhealthy' if pathlib.Path({str(state)!r}).exists() else 'healthy')\n"
                "elif 'exec' in args:\n"
                "    print(json.dumps({'status': 'complete', 'upload_status': 'complete', 'failures': []}))\n"
                "elif 'logs' in args:\n"
                "    sys.stderr.write('KOPIA_STARTUP_ERROR_JSON=' + json.dumps({\n"
                "        'message': 'invalid repository password FIXTURE_SECRET_VALUE fixture-private-key'}) + '\\n')\n"
            )
            docker.chmod(0o755)
            variables = yaml.safe_load((ROOT / "group_vars/all.yml").read_text())
            variables.update({name.removeprefix("SOPHON_").lower(): value
                              for name, value in service_values().items() if name.startswith("SOPHON_KOPIA_")})
            variables.update(sophon_version="fixture", domain_name="dev.invalid",
                             compose_stacks_dir=str(stacks),
                             compose_engine_host="unix:///fixture/podman.sock",
                             kopia_image_tars=[str(archive)])
            env = dict(os.environ, PATH=str(docker.parent) + os.pathsep + os.environ["PATH"],
                       ANSIBLE_ROLES_PATH=str(ROOT / "roles"))
            for attempt in range(2):
                if attempt:
                    (stacks / "kopia/.env").write_text("BACKUP_PORTAINER_API_KEY=LEGACY_FIXTURE_KEY\nUI_ONLY=bad\n")
                with patch.dict(os.environ, env, clear=True):
                    result = run_fixture(directory, [{"ansible.builtin.include_role": {
                        "name": str(ROOT / "roles/kopia")}, "vars": variables}])
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertNotIn("FIXTURE_SECRET", result.stdout + result.stderr)

                dotenv = (stacks / "kopia/.env").read_text()
                self.assertNotIn("PORTAINER", dotenv)
                self.assertNotIn("API_KEY", dotenv)
                self.assertNotIn("UI_ONLY", dotenv)
                compose = yaml.safe_load((stacks / "kopia/compose.yaml").read_text())
                kopia = compose["services"]["kopia"]
                proxy = compose["services"]["dump-proxy"]
                self.assertEqual(set(kopia["cap_add"]), {"DAC_OVERRIDE", "CHOWN", "FOWNER"})
                self.assertEqual(kopia["user"], "0:0")
                self.assertTrue(kopia["read_only"])
                self.assertFalse(any("podman.sock" in str(mount) for mount in kopia["volumes"]))
                self.assertIn({
                    "type": "bind",
                    "source": "/var/home/sophon/.local/share/containers/storage/volumes",
                    "target": "/volumes",
                    "read_only": True,
                }, kopia["volumes"])
                self.assertEqual(proxy["entrypoint"], ["python3", "/app/dump_proxy.py"])
                self.assertFalse(proxy.get("ports"))
                self.assertTrue(compose["networks"]["backup-engine"]["internal"])

            state.write_text("1")
            with patch.dict(os.environ, env, clear=True):
                result = run_fixture(directory, [{"ansible.builtin.include_role": {
                    "name": str(ROOT / "roles/kopia")}, "vars": variables}])
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("invalid repository password", result.stdout + result.stderr)
            self.assertNotIn("FIXTURE_SECRET", result.stdout + result.stderr)
            self.assertNotIn("fixture-private-key", result.stdout + result.stderr)

    def test_prepare_restore_and_tunnel_disable_templates_isolate_production_dns_and_certs(self):
        variables = yaml.safe_load((ROOT / "group_vars/all.yml").read_text())
        for role in ("coredns", "gitea", "arcane", "kopia"):
            variables.update(yaml.safe_load((ROOT / f"roles/{role}/defaults/main.yml").read_text()))
        variables.update(
            domain_name="dev.invalid",
            infravm_ip="192.0.2.3",
            vnet_dns="1.1.1.1",
            coredns_dns_port=53,
            coredns_cf_token="live-token-for-dns01-only",
            coredns_cf_account_id="acct-123",
            coredns_cf_zone_id="zone-123",
            coredns_cf_tunnel_id="tun-123",
            cf_tunnel_enabled=False,
            prepare_restore=True,
            kopia_readonly=True,
            sophon_version="fixture",
            kopia_volume_names=["gitea_gitea_data", "traefik_traefik_data"],
        )
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            tasks = [
                {"ansible.builtin.template": {
                    "src": str(ROOT / f"roles/{role}/templates/docker-compose.yml.j2"),
                    "dest": str(directory / f"{role}.yml")}, "vars": variables}
                for role in ("coredns", "gitea", "arcane", "kopia")
            ]
            # Verify cloudflared role skips completely when cf_tunnel_enabled is false.
            tasks.append({"ansible.builtin.include_role": {"name": str(ROOT / "roles/cloudflared")}, "vars": variables})
            # Verify traefik certificate validation guard skips during prepare_restore even with empty token.
            traefik_guard = next(
                task for task in yaml.safe_load((ROOT / "roles/traefik/tasks/main.yml").read_text())
                if task.get("name") == "Validate imported certificates"
            )
            tasks.append(dict(traefik_guard, vars=dict(variables, coredns_cf_token="", traefik_acme_replace_existing=False)))
            env = dict(os.environ, ANSIBLE_ROLES_PATH=str(ROOT / "roles"))
            with patch.dict(os.environ, env, clear=True):
                result = run_fixture(directory, tasks)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

            coredns = yaml.safe_load((directory / "coredns.yml").read_text())["services"]["coredns"]
            coredns_env = dict(entry.split("=", 1) for entry in coredns["environment"])
            self.assertEqual(coredns_env["CF_TOKEN"], "")
            self.assertEqual(coredns_env["CF_ACCOUNT_ID"], "")
            self.assertEqual(coredns_env["CF_TUNNEL_ID"], "")
            self.assertEqual(coredns_env["CF_ZONE_ID"], "")

            gitea_services = yaml.safe_load((directory / "gitea.yml").read_text())["services"]
            self.assertEqual(set(gitea_services), {"gitea", "gitea-db", "gitea-init"})
            self.assertEqual(gitea_services["gitea"]["extra_hosts"], ["auth.dev.invalid:192.0.2.3"])
            self.assertEqual(gitea_services["gitea-init"]["extra_hosts"], ["auth.dev.invalid:192.0.2.3"])
            self.assertNotIn("gitea admin auth", "\n".join(gitea_services["gitea-init"]["command"]))

            arcane = yaml.safe_load((directory / "arcane.yml").read_text())["services"]["arcane"]
            self.assertEqual(
                arcane["extra_hosts"],
                [
                    "auth.dev.invalid:192.0.2.3",
                    "git.dev.invalid:192.0.2.3",
                    "nexus.dev.invalid:192.0.2.3",
                    "registry.dev.invalid:192.0.2.3",
                    "registry-push.dev.invalid:192.0.2.3",
                ],
            )

            kopia_compose = yaml.safe_load((directory / "kopia.yml").read_text())["services"]
            kopia = kopia_compose["kopia"]
            self.assertEqual(kopia["environment"]["KOPIA_READONLY"], "${KOPIA_READONLY:-false}")
            self.assertEqual(kopia["labels"]["traefik.http.routers.kopia.middlewares"], "kopia-forward-auth")
            self.assertEqual(
                kopia["labels"]["traefik.http.middlewares.kopia-forward-auth.forwardauth.address"],
                "http://kopia-auth:8081/internal/verify",
            )
            self.assertEqual(
                kopia["labels"]["traefik.http.middlewares.kopia-forward-auth.forwardauth.authResponseHeaders"],
                "Authorization",
            )

            auth_svc = kopia_compose["kopia-auth"]
            self.assertEqual(auth_svc["image"], "localhost/sophon:latest")
            self.assertTrue(auth_svc["read_only"])
            self.assertEqual(auth_svc["cap_drop"], ["ALL"])
            self.assertEqual(auth_svc["extra_hosts"], ["auth.dev.invalid:192.0.2.3"])
            self.assertEqual(auth_svc["labels"]["coredns.dockerdiscovery.cf_tunnel"], "false")
            self.assertEqual(
                auth_svc["labels"]["traefik.http.routers.kopia-auth.rule"],
                "Host(`kopia.dev.invalid`) && (PathPrefix(`/auth/`) || Path(`/oauth2/callback`))",
            )
            self.assertEqual(auth_svc["labels"]["traefik.http.routers.kopia-auth.tls.domains[0].main"], "dev.invalid")
            self.assertEqual(auth_svc["labels"]["traefik.http.routers.kopia-auth.tls.domains[0].sans"], "*.dev.invalid")
            self.assertNotIn("KOPIA_PASSWORD", auth_svc["environment"])
            self.assertNotIn("KOPIA_SFTP_PRIVATE_KEY_B64", auth_svc["environment"])

    def test_keycloak_registers_kopia_pkce_client_and_bundle_ships_sidecar(self):
        self.assertIn("src/kopia_auth.py", bundle.PROJECT)
        self.assertFalse(bundle.excluded("kopia_auth.py"))

        kc_tasks = yaml.safe_load((ROOT / "roles/keycloak/tasks/configure.yml").read_text())
        create_task = next(t for t in kc_tasks if t.get("name") == "Create kopia client")
        body = create_task["ansible.builtin.uri"]["body"]
        self.assertEqual(body["clientId"], "kopia")
        self.assertTrue(body["publicClient"])
        self.assertEqual(body["attributes"]["pkce.code.challenge.method"], "S256")
        self.assertEqual(body["redirectUris"], ["https://kopia.{{ keycloak_domain }}/oauth2/callback"])
        self.assertEqual(body["webOrigins"], ["https://kopia.{{ keycloak_domain }}"])
        scope_task = next(t for t in kc_tasks if t.get("name") == 'Add "groups" scope as default scope on kopia client')
        self.assertIn("default-client-scopes", scope_task["ansible.builtin.uri"]["url"])


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _int_b64url(value: int) -> str:
    length = max(1, (value.bit_length() + 7) // 8)
    return _b64url(value.to_bytes(length, "big"))


def _make_rs256_jwt(private_key: rsa.RSAPrivateKey, kid: str, claims: dict) -> str:
    header = {"alg": "RS256", "typ": "JWT", "kid": kid}
    signing_input = f"{_b64url(json.dumps(header).encode())}.{_b64url(json.dumps(claims).encode())}".encode("ascii")
    sig = private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input.decode('ascii')}.{_b64url(sig)}"


class KopiaAuthServerTests(unittest.TestCase):
    def setUp(self):
        self.rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pub = self.rsa_key.public_key().public_numbers()
        self.jwks = {
            "keys": [{"kty": "RSA", "alg": "RS256", "use": "sig", "kid": "kc-1", "n": _int_b64url(pub.n), "e": _int_b64url(pub.e)}],
        }
        self.next_groups = ["arcane-admins"]
        self.fail_oidc = False
        self.last_pkce_verifier = ""
        self.last_nonce = ""

        self.cfg = kopia_auth.KopiaAuthConfig(
            domain="sophon.example.com",
            kopia_username="admin",
            kopia_password="kopia-local-password-123",
            session_secret=b"kopia-auth-unit-test-secret-0123456789",
        )
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), kopia_auth.make_handler(self.cfg))
        self.port = self.server.server_address[1]
        self.opener = urllib.request.build_opener(_NoRedirect())
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def _request(self, method: str, path: str, *, headers: dict | None = None, body: bytes | None = None):
        hdrs = {"Host": "kopia.sophon.example.com", **(headers or {})}
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=body, headers=hdrs, method=method)
        try:
            with self.opener.open(req, timeout=5) as resp:
                return resp.status, dict(resp.headers.items()), resp.headers.get_all("Set-Cookie") or [], resp.read().decode("utf-8")
        except urllib.error.HTTPError as err:
            try:
                raw = err.read().decode("utf-8")
                return err.code, dict(err.headers.items()), err.headers.get_all("Set-Cookie") or [], raw
            finally:
                err.close()

    @staticmethod
    def _cookie_pair(set_cookies: list[str], name: str) -> str:
        for header in set_cookies:
            pair = header.split(";", 1)[0].strip()
            if pair.startswith(f"{name}="):
                return pair
        return ""

    def _fake_exchange(self, config, code: str, code_verifier: str) -> dict:
        if self.fail_oidc:
            raise ConnectionError("Keycloak unreachable")
        self.last_pkce_verifier = code_verifier
        claims = {
            "iss": "https://auth.sophon.example.com/realms/sophon",
            "aud": "kopia",
            "sub": "uid-1",
            "preferred_username": "alice",
            "groups": list(self.next_groups),
            "nonce": self.last_nonce,
            "exp": int(time.time()) + 300,
        }
        return {"id_token": _make_rs256_jwt(self.rsa_key, "kc-1", claims)}

    def test_forward_auth_oidc_login_and_rbac(self):
        # Unauthenticated browser navigation redirects to sign-in card preserving validated relative path.
        status, hdrs, _, _ = self._request(
            "GET",
            "/internal/verify",
            headers={
                "Host": f"127.0.0.1:{self.port}",
                "X-Forwarded-Method": "GET",
                "X-Forwarded-Uri": "/snapshots?source=sophon",
                "Accept": "text/html,application/xhtml+xml",
            },
        )
        self.assertEqual(status, 302)
        self.assertEqual(
            hdrs["Location"],
            "https://kopia.sophon.example.com/auth/login?next=%2Fsnapshots%3Fsource%3Dsophon",
        )

        # Open-redirect inputs sanitize back to '/'.
        status, hdrs, _, _ = self._request(
            "GET",
            "/internal/verify",
            headers={"X-Forwarded-Method": "GET", "X-Forwarded-Uri": "//evil.example/pwn", "Accept": "text/html"},
        )
        self.assertEqual(status, 302)
        self.assertEqual(hdrs["Location"], "https://kopia.sophon.example.com/auth/login")

        # Unauthenticated API calls return 401 JSON WITHOUT WWW-Authenticate (suppresses browser Basic popup).
        status, hdrs, _, _ = self._request(
            "GET",
            "/internal/verify",
            headers={"X-Forwarded-Method": "GET", "X-Forwarded-Uri": "/api/v1/repo/status", "Accept": "application/json"},
        )
        self.assertEqual(status, 401)
        self.assertNotIn("WWW-Authenticate", hdrs)

        # Sign-in card renders primary Keycloak button + collapsed <details> local backup form.
        status, _, set_cookies, page = self._request("GET", "/auth/login?next=%2Fsnapshots")
        self.assertEqual(status, 200)
        self.assertIn("Sign in with Keycloak", page)
        self.assertIn('href="/auth/oidc?next=%2Fsnapshots"', page)
        self.assertIn('<details class="local-box">', page)
        self.assertIn("Use local backup password", page)
        self.assertTrue(self._cookie_pair(set_cookies, kopia_auth.CSRF_COOKIE))

        # Start PKCE OIDC flow.
        status, hdrs, set_cookies, _ = self._request("GET", "/auth/oidc?next=%2Fsnapshots")
        self.assertEqual(status, 302)
        pkce_cookie = self._cookie_pair(set_cookies, kopia_auth.LOGIN_COOKIE)
        auth_qs = urllib.parse.parse_qs(urllib.parse.urlsplit(hdrs["Location"]).query)
        state = auth_qs["state"][0]
        challenge = auth_qs["code_challenge"][0]
        self.last_nonce = auth_qs["nonce"][0]

        with patch.object(kopia_auth, "exchange_oidc_code", side_effect=self._fake_exchange), \
             patch.object(kopia_auth, "fetch_jwks", return_value=self.jwks):
            # Non-admin user is denied 403, and Sign out redirects to Keycloak logout to allow account switching.
            self.next_groups = ["nexus-developers"]
            status, _, _, denied_html = self._request(
                "GET",
                f"/oauth2/callback?code=code-1&state={state}",
                headers={"Cookie": pkce_cookie},
            )
            self.assertEqual(status, 403)
            self.assertIn("/auth/logout?oidc=1", denied_html)
            status, deny_logout_hdrs, _, _ = self._request("GET", "/auth/logout?oidc=1")
            self.assertEqual(status, 302)
            self.assertIn(
                "https://auth.sophon.example.com/realms/sophon/protocol/openid-connect/logout",
                deny_logout_hdrs["Location"],
            )

            # Admin user succeeds, PKCE verifier matches S256 challenge, and forwardAuth injects Basic header.
            self.next_groups = ["arcane-admins"]
            status, hdrs, set_cookies, _ = self._request("GET", "/auth/oidc?next=%2Fsnapshots")
            pkce_cookie = self._cookie_pair(set_cookies, kopia_auth.LOGIN_COOKIE)
            auth_qs = urllib.parse.parse_qs(urllib.parse.urlsplit(hdrs["Location"]).query)
            state = auth_qs["state"][0]
            challenge = auth_qs["code_challenge"][0]
            self.last_nonce = auth_qs["nonce"][0]

            status, hdrs, set_cookies, _ = self._request(
                "GET",
                f"/oauth2/callback?code=code-2&state={state}",
                headers={"Cookie": pkce_cookie},
            )
            self.assertEqual(status, 302)
            self.assertEqual(hdrs["Location"], "/snapshots")
            expected_challenge = _b64url(hashlib.sha256(self.last_pkce_verifier.encode("ascii")).digest())
            self.assertEqual(expected_challenge, challenge)
            sess_cookie = self._cookie_pair(set_cookies, kopia_auth.SESSION_COOKIE)
            self.assertTrue(sess_cookie)

        status, hdrs, _, _ = self._request("GET", "/internal/verify", headers={"Cookie": sess_cookie})
        self.assertEqual(status, 200)
        expected_basic = "Basic " + base64.b64encode(b"admin:kopia-local-password-123").decode("ascii")
        self.assertEqual(hdrs["Authorization"], expected_basic)

        # OIDC logout redirects through Keycloak logout endpoint and clears session cookie.
        status, hdrs, set_cookies, _ = self._request("GET", "/auth/logout", headers={"Cookie": sess_cookie})
        self.assertEqual(status, 302)
        self.assertIn("https://auth.sophon.example.com/realms/sophon/protocol/openid-connect/logout", hdrs["Location"])
        self.assertIn("Max-Age=0", "\n".join(set_cookies))

    def test_keycloak_outage_fallback_local_login_csrf_and_basic_passthrough(self):
        # Simulated Keycloak outage during callback renders Sign-in card with local form auto-opened.
        _, hdrs, set_cookies, _ = self._request("GET", "/auth/oidc?next=%2Fpolicies")
        pkce_cookie = self._cookie_pair(set_cookies, kopia_auth.LOGIN_COOKIE)
        state = urllib.parse.parse_qs(urllib.parse.urlsplit(hdrs["Location"]).query)["state"][0]
        self.fail_oidc = True
        with patch.object(kopia_auth, "exchange_oidc_code", side_effect=self._fake_exchange):
            status, _, set_cookies, fallback_html = self._request(
                "GET",
                f"/oauth2/callback?code=code-err&state={state}",
                headers={"Cookie": pkce_cookie},
            )
        self.assertEqual(status, 502)
        self.assertIn('<details class="local-box" open>', fallback_html)
        csrf_cookie = self._cookie_pair(set_cookies, kopia_auth.CSRF_COOKIE)
        csrf_val = re.search(r'name="csrf_token" value="([^"]+)"', fallback_html).group(1)

        # Cross-origin POST is rejected.
        form = urllib.parse.urlencode({
            "username": "admin",
            "password": "kopia-local-password-123",
            "csrf_token": csrf_val,
            "next": "/policies",
        }).encode("utf-8")
        status, _, _, _ = self._request(
            "POST",
            "/auth/local",
            headers={"Origin": "https://evil.example", "Content-Type": "application/x-www-form-urlencoded", "Cookie": csrf_cookie},
            body=form,
        )
        self.assertEqual(status, 403)

        # Missing/bad CSRF is rejected.
        bad_csrf_form = urllib.parse.urlencode({
            "username": "admin",
            "password": "kopia-local-password-123",
            "csrf_token": "tampered",
            "next": "/policies",
        }).encode("utf-8")
        status, _, set_cookies, retry_html = self._request(
            "POST",
            "/auth/local",
            headers={"Origin": "https://kopia.sophon.example.com", "Content-Type": "application/x-www-form-urlencoded", "Cookie": csrf_cookie},
            body=bad_csrf_form,
        )
        self.assertEqual(status, 400)
        csrf_cookie = self._cookie_pair(set_cookies, kopia_auth.CSRF_COOKIE)
        csrf_val = re.search(r'name="csrf_token" value="([^"]+)"', retry_html).group(1)

        # Wrong password returns 401 with local form open.
        wrong_pw_form = urllib.parse.urlencode({
            "username": "admin",
            "password": "wrong-password",
            "csrf_token": csrf_val,
            "next": "/policies",
        }).encode("utf-8")
        status, _, _, wrong_html = self._request(
            "POST",
            "/auth/local",
            headers={"Origin": "https://kopia.sophon.example.com", "Content-Type": "application/x-www-form-urlencoded", "Cookie": csrf_cookie},
            body=wrong_pw_form,
        )
        self.assertEqual(status, 401)
        self.assertIn('<details class="local-box" open>', wrong_html)

        # Valid local backup credentials issue session cookie and redirect 303 to /policies.
        good_form = urllib.parse.urlencode({
            "username": "admin",
            "password": "kopia-local-password-123",
            "csrf_token": csrf_val,
            "next": "/policies",
        }).encode("utf-8")
        status, hdrs, set_cookies, _ = self._request(
            "POST",
            "/auth/local",
            headers={"Origin": "https://kopia.sophon.example.com", "Content-Type": "application/x-www-form-urlencoded", "Cookie": csrf_cookie},
            body=good_form,
        )
        self.assertEqual(status, 303)
        self.assertEqual(hdrs["Location"], "/policies")
        local_sess = self._cookie_pair(set_cookies, kopia_auth.SESSION_COOKIE)
        self.assertTrue(local_sess)

        # Local session authenticates forwardAuth and logs out locally without touching Keycloak.
        status, hdrs, _, _ = self._request("GET", "/internal/verify", headers={"Cookie": local_sess})
        self.assertEqual(status, 200)
        self.assertTrue(hdrs["Authorization"].startswith("Basic "))

        status, hdrs, _, _ = self._request("GET", "/auth/logout", headers={"Cookie": local_sess})
        self.assertEqual(status, 302)
        self.assertEqual(hdrs["Location"], "/auth/login")

        # Programmatic HTTP Basic Auth clients still work directly, and bad Basic Auth is rejected 401.
        good_basic = "Basic " + base64.b64encode(b"admin:kopia-local-password-123").decode("ascii")
        bad_basic = "Basic " + base64.b64encode(b"admin:nope").decode("ascii")
        status, hdrs, _, _ = self._request("GET", "/internal/verify", headers={"Authorization": good_basic})
        self.assertEqual(status, 200)
        self.assertEqual(hdrs["Authorization"], good_basic)
        status, hdrs, _, _ = self._request("GET", "/internal/verify", headers={"Authorization": bad_basic})
        self.assertEqual(status, 401)
        self.assertNotIn("WWW-Authenticate", hdrs)

        # Malformed Host / Origin / X-Forwarded-Uri fail closed without uncaught ValueError.
        for bad_host in ("[", "evil.example@kopia.sophon.example.com", "kopia.sophon.example.com:8443"):
            status, _, _, _ = self._request("GET", "/auth/login", headers={"Host": bad_host})
            self.assertEqual(status, 421)
        status, _, _, _ = self._request("GET", "/internal/verify", headers={"X-Forwarded-Uri": "//["})
        self.assertEqual(status, 400)
        status, _, _, _ = self._request(
            "POST",
            "/auth/local",
            headers={"Origin": "https://kopia.sophon.example.com:badport", "Content-Type": "application/x-www-form-urlencoded"},
            body=b"username=admin",
        )
        self.assertEqual(status, 403)


if __name__ == "__main__":
    unittest.main()
