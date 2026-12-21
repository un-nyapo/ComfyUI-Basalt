import json
import os
import select
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from basalt_bridge.config import load_server_config, load_test_model
from basalt_bridge.types import BasaltError, ErrorCode, Mode

from .support import ROOT, Installation, write_json
from .test_runtime import wait_until


_COMFY_IMPORT = """
import importlib.util
import sys
spec = importlib.util.spec_from_file_location("ComfyUI-Basalt", sys.argv[1])
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
assert not hasattr(module, "NODE_CLASS_MAPPINGS")
assert callable(module.comfy_entrypoint)
print("imported", flush=True)
"""


class EntryTests(unittest.TestCase):
    def test_c01_normal_comfy_style_import_and_node_listing_are_inert(self):
        run = subprocess.run([sys.executable, "-B", "-c", _COMFY_IMPORT + """
assert "ComfyUI-Basalt.basalt_bridge.runtime" not in sys.modules
assert "ComfyUI-Basalt.basalt_bridge.testing" not in sys.modules
assert "torch" not in sys.modules
""", str(ROOT / "__init__.py")], cwd=ROOT,
            env={**os.environ, "COMFYUI_BASALT_TEST_SOCKET_DIR": "", "COMFYUI_BASALT_CONFIG": "/unreadable/config"},
            capture_output=True, text=True, timeout=5, check=True)
        self.assertEqual(run.stdout.strip(), "imported")

    def test_c06_empty_invalid_untrusted_and_default_config(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "server.json"
            with patch.dict(os.environ, {"COMFYUI_BASALT_CONFIG": str(path)}):
                for payload in ("", "{}", '{"mode":"external","mode":"managed"}', "null", '{"managed_port":0}',
                                '{"managed_port":true}', '{"mode":[]}', '{"shell":"echo hi"}',
                                '{"mode":"external","external_url":"http://user:password@localhost/"}'):
                    path.write_text(payload)
                    path.chmod(0o600 if payload != "{}" else 0o644)
                    with self.subTest(payload=payload), self.assertRaises(BasaltError) as raised:
                        load_server_config()
                    self.assertIs(raised.exception.code, ErrorCode.CONFIG)
                path.unlink()
                target = root / "target.json"
                write_json(target, {})
                path.symlink_to(target)
                with self.assertRaises(BasaltError):
                    load_server_config()
            env = {key: value for key, value in os.environ.items() if key != "COMFYUI_BASALT_CONFIG"}
            with patch.dict(os.environ, env | {"XDG_CONFIG_HOME": directory}, clear=True):
                self.assertIs(load_server_config().mode, Mode.MANAGED)

    def test_c16_external_key_file_is_private_and_excluded_from_repr(self):
        with tempfile.TemporaryDirectory() as directory:
            key_file = Path(directory) / "external.key"
            token = "test-fixture-key-123456"
            key_file.write_text(token + "\n")
            server_file = Path(directory) / "server.json"
            write_json(server_file, {"mode": "external", "external_url": "https://localhost:43210/basalt",
                                     "external_key_file": str(key_file)})
            with patch.dict(os.environ, {"COMFYUI_BASALT_CONFIG": str(server_file)}):
                key_file.chmod(0o640)
                with self.assertRaises(BasaltError) as raised:
                    load_server_config()
                self.assertNotIn(token, repr(raised.exception))
                key_file.chmod(0o600)
                cfg = load_server_config()
                self.assertEqual(cfg.external_key, token)
                self.assertNotIn(token, repr(cfg))

    def test_c17_model_file_rejects_arbitrary_paths_for_other_roles(self):
        with tempfile.TemporaryDirectory() as directory:
            test_file = Path(directory) / "test.json"
            with patch.dict(os.environ, {"COMFYUI_BASALT_TEST_CONFIG": str(test_file)}):
                for key in ("server", "engine", "vision", "executable", "external_url"):
                    write_json(test_file, {"path": "/tmp/test.basalt", "model_id": "sample", key: "invalid"})
                    with self.subTest(key=key), self.assertRaises(BasaltError) as raised:
                        load_test_model()
                    self.assertIs(raised.exception.code, ErrorCode.CONFIG)

    def _wait_for_test_host_import(self, host):
        # The Unix socket is visible at bind(), before chmod() and listen().
        # The existing import marker is emitted after the listener is ready.
        ready, _, _ = select.select([host.stdout], [], [], 4)
        self.assertTrue(ready, "The test host did not finish importing.")
        self.assertEqual(host.stdout.readline().strip(), "imported")

    def test_c17_enabled_comfy_style_host_only_accepts_fixed_owner_local_operations(self):
        with tempfile.TemporaryDirectory() as directory:
            install = Installation(Path(directory))
            control = Path(directory) / "ipc"
            control.mkdir(mode=0o700)
            sock = control / "control.sock"
            env = install.cli_env() | {"COMFYUI_BASALT_TEST_SOCKET_DIR": str(control)}
            host = subprocess.Popen([sys.executable, "-B", "-c", _COMFY_IMPORT + "sys.stdin.read()",
                                     str(ROOT / "__init__.py")], cwd=ROOT, env=env, text=True,
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            start = None
            try:
                self._wait_for_test_host_import(host)
                self.assertEqual(sock.stat().st_mode & 0o777, 0o600)
                with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as peer:
                    peer.settimeout(3)
                    peer.connect(str(sock))
                    peer.sendall(b'{"op":"start","cmd":"arbitrary payload"}')
                    reply = json.loads(peer.recv(4096))
                self.assertEqual(reply["error"], "permission")
                self.assertEqual(self._command("status", env)["phase"], "Stopped")
                self.assertEqual(install.starts(), [])
                start = self._command("start", env)
                self.assertEqual(start["phase"], "Ready")
                self.assertEqual(self._command("status", env)["pid"], start["pid"])
            finally:
                _, stderr = host.communicate(timeout=10)
            self.assertEqual(host.returncode, 0, stderr)
            self.assertFalse(sock.exists())
            self.assertFalse(Path(f"/proc/{start['pid']}").exists())

    def test_c17_stop_can_interrupt_an_ipc_start(self):
        with tempfile.TemporaryDirectory() as directory:
            install = Installation(Path(directory))
            install.behavior("hold")
            control = Path(directory) / "ipc"
            control.mkdir(mode=0o700)
            env = install.cli_env() | {"COMFYUI_BASALT_TEST_SOCKET_DIR": str(control)}
            host = subprocess.Popen([sys.executable, "-B", "-c", _COMFY_IMPORT + "sys.stdin.read()",
                                     str(ROOT / "__init__.py")], cwd=ROOT, env=env, text=True,
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            start = None
            try:
                self._wait_for_test_host_import(host)
                start = subprocess.Popen([sys.executable, "-B", "-m", "basalt_bridge.testing", "send", "start"],
                                         cwd=ROOT, env=env, text=True,
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                wait_until(lambda: self._command("status", env)["phase"] == "Starting")
                self.assertEqual(self._command("stop", env)["phase"], "Stopped")
                output, _ = start.communicate(timeout=8)
                self.assertEqual(json.loads(output)["error"], "cancelled")
            finally:
                host.communicate(timeout=10)
                if start is not None and start.poll() is None:
                    start.kill()
                    start.communicate(timeout=2)

    def test_c17_bad_socket_directory_is_rejected_without_touching_existing_file(self):
        with tempfile.TemporaryDirectory() as directory:
            install = Installation(Path(directory))
            control = Path(directory) / "ipc"
            control.mkdir(mode=0o700)
            evidence = control / "control.sock"
            evidence.write_text("kept")
            env = install.cli_env() | {"COMFYUI_BASALT_TEST_SOCKET_DIR": str(control)}
            run = subprocess.run([sys.executable, "-B", "-c", _COMFY_IMPORT, str(ROOT / "__init__.py")],
                                 cwd=ROOT, env=env, text=True, capture_output=True, timeout=5, check=True)
            self.assertIn("empty private directory", run.stderr)
            self.assertEqual(evidence.read_text(), "kept")
            self.assertEqual(install.starts(), [])

    @staticmethod
    def _command(command, env):
        run = subprocess.run([sys.executable, "-B", "-m", "basalt_bridge.testing", "send", command],
                             cwd=ROOT, env=env, text=True, capture_output=True, timeout=10, check=True)
        return json.loads(run.stdout)["state"]
