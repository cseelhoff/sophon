import base64
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

FILES = Path(__file__).resolve().parents[1] / "roles/kopia/files"
sys.path.insert(0, str(FILES))
spec = importlib.util.spec_from_file_location("kopia_runtime", FILES / "runtime.py")
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)


class RuntimeTests(unittest.TestCase):
    def test_active_start_configures_native_policy_actions_and_triggers_initial_snapshot(self):
        for enabled in ("true", "false"):
            with self.subTest(enabled=enabled), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                (root / "last-run.json").write_text('{"status":"stale"}')
                environment = dict(
                    os.environ, KOPIA_PASSWORD="fixture-repository-password",
                    KOPIA_SERVER_PASSWORD="fixture-ui-password", KOPIA_SFTP_HOST="dev.invalid",
                    KOPIA_SFTP_USERNAME="backup", KOPIA_SFTP_PATH="/dev-repository", KOPIA_SFTP_PORT="22",
                    KOPIA_CLIENT_USERNAME="backup", KOPIA_CLIENT_HOSTNAME="dev",
                    KOPIA_SFTP_PRIVATE_KEY_B64=base64.b64encode(b"fixture-key").decode(),
                    KOPIA_SFTP_KNOWN_HOSTS_B64=base64.b64encode(b"fixture-pins").decode(),
                    KOPIA_BACKUPS_ENABLED=enabled, KOPIA_SNAPSHOT_INTERVAL="6h", SOURCE_ROOT=temporary,
                    ENGINE_URL="http://dump-proxy:2375",
                )
                callbacks = {}
                server = Mock()
                server.poll.return_value = None

                def sleep(_):
                    callbacks[signal.SIGTERM](signal.SIGTERM, None)

                with patch.object(runtime, "Path", side_effect=lambda path:
                                  root / "credentials" if path == "/tmp/credentials" else Path(path)), \
                        patch.object(runtime.subprocess, "run",
                                     return_value=subprocess.CompletedProcess([], 0, b"", b"")) as commands, \
                        patch.object(runtime.subprocess, "Popen", return_value=server) as processes, \
                        patch.object(runtime.signal, "signal", side_effect=lambda sig, fn: callbacks.update({sig: fn})), \
                        patch.object(runtime.time, "sleep", side_effect=sleep):
                    runtime.start(environment)

                self.assertEqual(processes.call_count, 1)
                server_argv = processes.call_args.args[0]
                self.assertIn("--enable-actions", server_argv)
                self.assertNotIn("fixture-ui-password", " ".join(server_argv))
                self.assertEqual(processes.call_args.kwargs["env"]["KOPIA_SERVER_CONTROL_PASSWORD"], "fixture-ui-password")

                argvs = [call.args[0] for call in commands.call_args_list]
                for argv in argvs:
                    self.assertNotIn("fixture-ui-password", " ".join(argv))
                    self.assertNotIn("fixture-repository-password", " ".join(argv))
                self.assertIn("--enable-actions", argvs[0])
                source_policy = next(a for a in argvs if "policy" in a and "/sophon-state" in a)
                self.assertIn("--before-snapshot-root-action=/app/backup.py", source_policy)
                self.assertIn("--after-snapshot-root-action=/app/backup.py", source_policy)
                self.assertIn("--action-command-mode=essential", source_policy)
                self.assertIn(f"--snapshot-interval={'6h' if enabled == 'true' else '0s'}", source_policy)

                triggered = any("server" in a and "snapshot" in a for a in argvs)
                self.assertEqual(triggered, enabled == "true")
                server.terminate.assert_called_once()

    def _run_start(self, environment, root, policy_document):
        """Drive start() to the point the server is up, with Kopia's policy export mocked."""
        callbacks = {}
        server = Mock()
        server.poll.return_value = None

        def sleep(_):
            callbacks[signal.SIGTERM](signal.SIGTERM, None)

        def command(argv, **_):
            if "policy" in argv and "export" in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps(policy_document).encode(), b"")
            return subprocess.CompletedProcess(argv, 0, b"", b"")

        output = io.StringIO()
        with patch.object(runtime, "Path", side_effect=lambda path:
                          root / "credentials" if path == "/tmp/credentials" else Path(path)), \
                patch.object(runtime.subprocess, "run", side_effect=command) as commands, \
                patch.object(runtime.subprocess, "Popen", return_value=server), \
                patch.object(runtime.signal, "signal", side_effect=lambda sig, fn: callbacks.update({sig: fn})), \
                patch.object(runtime.time, "sleep", side_effect=sleep), \
                contextlib.redirect_stdout(output):
            runtime.start(environment)
        return output.getvalue(), [call.args[0] for call in commands.call_args_list]

    def test_policy_edits_made_outside_sophon_are_reported_and_reverted_on_restart(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            document = {
                "(global)": {"retention": {"keepLatest": 10, "keepDaily": 14}},
                "backup@sophon:/sophon-state": {"scheduling": {"intervalSeconds": 21600}},
                "backup@sophon:/sophon-coarse": {"retention": {"keepLatest": 4}},
            }
            environment = dict(
                os.environ, KOPIA_PASSWORD="fixture-repository-password",
                KOPIA_SERVER_PASSWORD="fixture-ui-password", KOPIA_SFTP_HOST="dev.invalid",
                KOPIA_SFTP_USERNAME="backup", KOPIA_SFTP_PATH="/dev-repository", KOPIA_SFTP_PORT="22",
                KOPIA_CLIENT_USERNAME="backup", KOPIA_CLIENT_HOSTNAME="sophon",
                KOPIA_SFTP_PRIVATE_KEY_B64=base64.b64encode(b"fixture-key").decode(),
                KOPIA_SFTP_KNOWN_HOSTS_B64=base64.b64encode(b"fixture-pins").decode(),
                KOPIA_BACKUPS_ENABLED="true", KOPIA_SNAPSHOT_INTERVAL="6h", SOURCE_ROOT=temporary,
                ENGINE_URL="http://dump-proxy:2375",
            )

            first, _ = self._run_start(environment, root, document)
            baseline = json.loads((root / "policy-baseline.json").read_text())
            # Only the targets this container reconciles are recorded; coarse reports its own drift.
            self.assertEqual(set(baseline), {"(global)", "backup@sophon:/sophon-state"})
            self.assertNotIn("KOPIA_POLICY_DRIFT_JSON", first)

            # An operator lowers retention in the Kopia Web UI, then the container restarts.
            document["(global)"]["retention"]["keepLatest"] = 3
            document["backup@sophon:/sophon-coarse"]["retention"]["keepLatest"] = 1
            second, argvs = self._run_start(environment, root, document)

            self.assertIn("KOPIA_POLICY_DRIFT_JSON=", second)
            report = json.loads(second.split("KOPIA_POLICY_DRIFT_JSON=")[1].splitlines()[0])
            self.assertEqual(report, {"reverted": ["(global).retention.keepLatest"], "count": 1})
            self.assertIn("do NOT survive a container restart", second)
            # The drift report never leaks credentials, and the reconcile still runs after warning.
            self.assertNotIn("fixture-ui-password", second)
            self.assertNotIn("fixture-repository-password", second)
            self.assertTrue(any("policy" in argv and "/sophon-state" in argv for argv in argvs))

    def test_unreadable_policy_export_neither_warns_nor_blocks_startup(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            environment = dict(
                os.environ, KOPIA_PASSWORD="fixture-repository-password",
                KOPIA_SERVER_PASSWORD="fixture-ui-password", KOPIA_SFTP_HOST="dev.invalid",
                KOPIA_SFTP_USERNAME="backup", KOPIA_SFTP_PATH="/dev-repository", KOPIA_SFTP_PORT="22",
                KOPIA_CLIENT_USERNAME="backup", KOPIA_CLIENT_HOSTNAME="sophon",
                KOPIA_SFTP_PRIVATE_KEY_B64=base64.b64encode(b"fixture-key").decode(),
                KOPIA_SFTP_KNOWN_HOSTS_B64=base64.b64encode(b"fixture-pins").decode(),
                KOPIA_BACKUPS_ENABLED="false", KOPIA_SNAPSHOT_INTERVAL="6h", SOURCE_ROOT=temporary,
                ENGINE_URL="http://dump-proxy:2375",
            )
            (root / "policy-baseline.json").write_text('{"(global)": {"retention": {"keepLatest": 10}}}')
            output, argvs = self._run_start(environment, root, "not-a-policy-document")
            self.assertNotIn("KOPIA_POLICY_DRIFT_JSON", output)
            self.assertTrue(any("policy" in argv and "/sophon-state" in argv for argv in argvs))
            # A baseline that could not be re-read is left intact rather than replaced with junk.
            self.assertEqual(json.loads((root / "policy-baseline.json").read_text()),
                             {"(global)": {"retention": {"keepLatest": 10}}})

    def test_policy_export_command_emits_the_document_kopia_holds(self):
        environment = {"KOPIA_SERVER_USERNAME": "admin", "KOPIA_SERVER_PASSWORD": "secret"}
        document = {"(global)": {"retention": {"keepLatest": 10}},
                    "backup@sophon:/sophon-state": {"actions": {"beforeSnapshotRoot": {"script": "/app/backup.py"}}}}
        output = io.StringIO()
        with patch.object(runtime.subprocess, "run",
                          return_value=subprocess.CompletedProcess([], 0, json.dumps(document).encode(), b"")), \
                contextlib.redirect_stdout(output):
            runtime.policy_document(environment)
        self.assertEqual(json.loads(output.getvalue()), document)

        # An empty export is a visible failure, never a silently empty artifact on the workstation.
        with patch.object(runtime.subprocess, "run",
                          return_value=subprocess.CompletedProcess([], 0, b"", b"")):
            with self.assertRaisesRegex(RuntimeError, "policy export"):
                runtime.policy_document(environment)

    def test_readonly_mode_connects_readonly_and_skips_repository_mutations_and_actions(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            base_env = dict(
                os.environ, KOPIA_PASSWORD="fixture-repository-password",
                KOPIA_SERVER_PASSWORD="fixture-ui-password", KOPIA_SFTP_HOST="dev.invalid",
                KOPIA_SFTP_USERNAME="sophon-restore", KOPIA_SFTP_PATH="/repository", KOPIA_SFTP_PORT="22",
                KOPIA_CLIENT_USERNAME="backup", KOPIA_CLIENT_HOSTNAME="sophon",
                KOPIA_SFTP_PRIVATE_KEY_B64=base64.b64encode(b"fixture-key").decode(),
                KOPIA_SFTP_KNOWN_HOSTS_B64=base64.b64encode(b"fixture-pins").decode(),
                KOPIA_BACKUPS_ENABLED="false", KOPIA_READONLY="true",
                KOPIA_SNAPSHOT_INTERVAL="6h", SOURCE_ROOT=temporary,
                ENGINE_URL="http://dump-proxy:2375",
            )
            with self.assertRaisesRegex(ValueError, "KOPIA_READONLY"):
                runtime.start(base_env | {"KOPIA_BACKUPS_ENABLED": "true"})

            callbacks = {}
            server = Mock()
            server.poll.return_value = None

            def sleep(_):
                callbacks[signal.SIGTERM](signal.SIGTERM, None)

            with patch.object(runtime, "Path", side_effect=lambda path:
                              root / "credentials" if path == "/tmp/credentials" else Path(path)), \
                    patch.object(runtime.subprocess, "run",
                                 return_value=subprocess.CompletedProcess([], 0, b"", b"")) as commands, \
                    patch.object(runtime.subprocess, "Popen", return_value=server) as processes, \
                    patch.object(runtime.signal, "signal", side_effect=lambda sig, fn: callbacks.update({sig: fn})), \
                    patch.object(runtime.time, "sleep", side_effect=sleep):
                runtime.start(base_env)
            self.assertEqual(processes.call_count, 1)
            self.assertNotIn("--enable-actions", processes.call_args.args[0])
            self.assertEqual(len(commands.call_args_list), 1)
            connect_argv = commands.call_args_list[0].args[0]
            self.assertIn("--readonly", connect_argv)
            self.assertNotIn("--enable-actions", connect_argv)
            self.assertFalse(any("maintenance" in call.args[0] or "policy" in call.args[0]
                                 or "set-client" in call.args[0] for call in commands.call_args_list))

    def test_health_and_trigger_snapshot_use_control_api_without_ui_scraping(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            environment = {"KOPIA_SERVER_USERNAME": "admin", "KOPIA_SERVER_PASSWORD": "secret"}
            calls = []

            def fake_kopia(env, *args, **kwargs):
                self.assertEqual(env["KOPIA_SERVER_CONTROL_PASSWORD"], "secret")
                self.assertEqual(env["KOPIA_SERVER_PASSWORD"], "secret")
                calls.append(args)
                if args == ("server", "snapshot", "/sophon-state"):
                    (root / "last-run.json").write_text('{"status":"complete","upload_status":"complete","failures":[],"run":"r1"}')
                    return b""
                return b"IDLE: backup@sophon:/sophon-state\n"

            out = io.StringIO()
            with patch.object(runtime, "kopia", side_effect=fake_kopia), contextlib.redirect_stdout(out):
                runtime.health(environment)
                record = runtime.trigger_snapshot(environment, root, "/sophon-state")
            self.assertIn("Repository connected", out.getvalue())
            self.assertEqual(record["run"], "r1")
            self.assertIn(("server", "snapshot", "/sophon-state"), calls)


if __name__ == "__main__":
    unittest.main()
