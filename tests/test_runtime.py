import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import venv
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, call, patch
from urllib.request import ProxyHandler, build_opener

from basalt_bridge.integration.process import OwnedProcess, ProcessManager, _listening_sockets, _session_active
from basalt_bridge.runtime import Runtime
from basalt_bridge.types import BasaltError, ErrorCode, ModelPhase, Phase

from .support import FAST, ROOT, Installation, http_server


def wait_until(condition, timeout=4):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() >= deadline:
            raise AssertionError("condition did not become true")
        time.sleep(0.01)


class ManagedTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.install = Installation(Path(self.temp.name))

    def runtime(self, config=None, **kwargs):
        runtime = Runtime(config or self.install.config(), timing=kwargs.pop("timing", FAST), **kwargs)
        self.addCleanup(runtime.stop)
        return runtime

    def expect_error(self, category, call, *args):
        with self.assertRaises(BasaltError) as raised:
            call(*args)
        self.assertIs(raised.exception.code, category)

    def test_c02_start_then_c03_reuse_current_observation(self):
        runtime = self.runtime()
        manager = runtime._processes
        with patch.object(manager, "validate_python", wraps=manager.validate_python) as validate:
            self.assertIs(runtime.status().phase, Phase.STOPPED)
            self.assertEqual(self.install.starts(), [])
            validate.assert_not_called()
            ready = runtime.ensure_ready(self.install.model)
            again = runtime.ensure_ready(self.install.model)
            self.assertIs(runtime.status().phase, Phase.READY)
            validate.assert_called_once()
        self.assertIs(ready.phase, Phase.READY)
        self.assertEqual(ready.models[0].phase, ModelPhase.UNLOADED)
        self.assertEqual((ready.models[0].loaded, ready.models[0].loading), (False, False))
        self.assertEqual((ready.pid, ready.port, ready.generation), (again.pid, again.port, again.generation))
        self.assertGreater(again.checked_at, ready.checked_at)
        self.assertEqual(len(self.install.starts()), 1)

    def test_c03_reject_same_name_with_changed_file_or_load_spec(self):
        runtime = self.runtime()
        runtime.ensure_ready(self.install.model)
        self.expect_error(ErrorCode.CONFLICT, runtime.ensure_ready, replace(self.install.model, kv="fp16"))
        self.install.model_file.write_bytes(b"replaced fixture")
        self.expect_error(ErrorCode.CONFLICT, runtime.ensure_ready, self.install.model)
        self.assertEqual(len(self.install.starts()), 1)

    def test_c03_concurrent_calls_share_success_and_failure(self):
        for behavior, expected in (("ready", Phase.READY), ("failed", ErrorCode.REGISTRATION)):
            with self.subTest(behavior=behavior):
                self.install.behavior(behavior)
                runtime = self.runtime()
                entered = threading.Event()
                finish = threading.Event()
                original = runtime._wait_ready

                def pause(*args):
                    entered.set()
                    self.assertTrue(finish.wait(4))
                    return original(*args)

                with patch.object(runtime, "_wait_ready", side_effect=pause):
                    with ThreadPoolExecutor(max_workers=5) as pool:
                        requests = [pool.submit(runtime.ensure_ready, self.install.model)]
                        self.assertTrue(entered.wait(4))
                        request = runtime._read
                        joins = threading.Semaphore(0)
                        original_read = runtime._read_result

                        def submit_read(operation, leader):
                            if not leader:
                                self.assertIs(operation, request)
                                joins.release()
                            return original_read(operation, leader)

                        try:
                            with patch.object(runtime, "_read_result", side_effect=submit_read):
                                requests.extend(pool.submit(runtime.ensure_ready, self.install.model) for _ in range(4))
                                for _ in range(4):
                                    self.assertTrue(joins.acquire(timeout=4))
                                finish.set()
                                if expected is Phase.READY:
                                    first = requests[0].result(5)
                                    for future in requests:
                                        self.assertIs(future.result(5), first)
                                else:
                                    for future in requests:
                                        self.expect_error(expected, future.result, 5)
                        finally:
                            finish.set()
                runtime.stop()
        self.assertEqual(len(self.install.starts()), 2)

    def test_c04_waits_for_initial_503_then_starting_200(self):
        self.install.behavior("starting")
        runtime = self.runtime()
        observed = []
        probe = runtime._probe_child

        def record(*args):
            result = probe(*args)
            if result:
                observed.append(result.registering)
            return result

        with patch.object(runtime, "_probe_child", side_effect=record):
            result = runtime.ensure_ready(self.install.model)
        self.assertEqual(observed, [True, True, False])
        self.assertIs(result.phase, Phase.READY)

    def test_c04_terminal_registry_failure_with_ready_marker(self):
        self.install.behavior("failed")
        runtime = self.runtime()
        self.expect_error(ErrorCode.REGISTRATION, runtime.ensure_ready, self.install.model)
        state = runtime.status()
        self.assertEqual((state.phase, state.models[0].phase), (Phase.ERROR, ModelPhase.ERROR))
        self.assertFalse(Path(self.install.metadata()["launch"]).exists())

    def test_c05_venv_path_arguments_cwd_and_environment_are_local(self):
        runtime = self.runtime()
        self.assertTrue(self.install.python.is_symlink())
        self.assertTrue(self.install.python.samefile(sys._base_executable))
        host_env = {"PYTHONHOME": "/contaminated", "PYTHONPATH": "/previous/path", "VIRTUAL_ENV": "/previous",
                    "CUDA_VISIBLE_DEVICES": "3", "LD_LIBRARY_PATH": "/retained"}
        cwd = Path.cwd()
        with patch.dict(os.environ, host_env):
            ready = runtime.ensure_ready(self.install.model)
            self.assertEqual({name: os.environ[name] for name in host_env}, host_env)
        meta = self.install.metadata()
        self.assertEqual(Path.cwd(), cwd)
        self.assertEqual(meta["cwd"], str(self.install.root))
        self.assertEqual(meta["python"], str(self.install.python))
        # Python <= 3.13 sets the venv prefix through site initialization.
        self.assertEqual(meta["prefix"], str(self.install.python.parent.parent))
        self.assertEqual(meta["env"], {"PYTHONHOME": None, "PYTHONPATH": None, "VIRTUAL_ENV": None,
                                      "CUDA_VISIBLE_DEVICES": "3", "LD_LIBRARY_PATH": "/retained",
                                      "PYTHONNOUSERSITE": "1"})
        self.assertIn("--lazy", meta["argv"])
        self.assertEqual(meta["argv"][meta["argv"].index("--port") + 1], str(ready.port))
        config = json.loads(Path(meta["launch"]).read_text())
        self.assertEqual(config, {
            "version": 2, "server": {"image-remote-only": True, "totals-file": "off"},
            "models": [{"alias": "sample", "model": str(self.install.model_file), "vision": "off",
                        "gpu": "0", "max-context": 8192, "kv": "int8", "ram-reserve-mib": 2048}],
        })

    def test_r02_rejects_the_host_environment_even_through_a_directory_alias(self):
        alias = self.install.root / "host-prefix"
        alias.symlink_to(sys.prefix, target_is_directory=True)
        for python in (sys.executable, alias / os.path.relpath(sys.executable, sys.prefix)):
            with self.subTest(python=python):
                config = replace(self.install.config(), basalt_python=str(python))
                runtime = self.runtime(config)
                self.expect_error(ErrorCode.CONFIG, runtime.ensure_ready, self.install.model)
                self.assertIsNone(runtime.status().pid)
        self.assertEqual(self.install.starts(), [])

    def test_r02_classifies_probe_failures_without_starting_basalt_or_changing_parent(self):
        config = replace(self.install.config(), basalt_python=str(self.install.root / "incorrect-python"))
        executable = Path(config.basalt_python)
        runtime = self.runtime(config)
        env, cwd = os.environ.copy(), Path.cwd()
        cases = (
            ("exit 17", ErrorCode.CONFIG),
            ("printf 'not JSON'", ErrorCode.RESPONSE),
            ("printf '%s' '[\"/\"]'", ErrorCode.RESPONSE),
            ("exec head -c 32768 /dev/zero", ErrorCode.RESPONSE),
            ("exec sleep 30", ErrorCode.DEADLINE),
        )
        for script, category in cases:
            with self.subTest(script=script):
                executable.write_text(f"#!/bin/sh\n{script}\n")
                executable.chmod(0o700)
                with patch("basalt_bridge.integration.process._PYTHON_PROBE_TIMEOUT", 0.25), patch.object(
                    runtime._processes, "spawn", wraps=runtime._processes.spawn,
                ) as spawn:
                    self.expect_error(category, runtime.ensure_ready, self.install.model)
                    spawn.assert_not_called()
                self.assertIsNone(runtime.status().pid)
                self.assertEqual(os.environ.copy(), env)
                self.assertEqual(Path.cwd(), cwd)
        self.assertEqual(self.install.starts(), [])

    def test_c06_rejects_missing_python_model_and_invalid_values_without_spawn(self):
        runtime = self.runtime(replace(self.install.config(), basalt_python=str(self.install.root / "missing")))
        self.expect_error(ErrorCode.CONFIG, runtime.ensure_ready, self.install.model)
        runtime = self.runtime()
        self.expect_error(ErrorCode.CONFIG, runtime.ensure_ready, replace(self.install.model, path="/missing.basalt"))
        self.expect_error(ErrorCode.CONFIG, runtime.ensure_ready, replace(self.install.model, max_context=-1))
        self.expect_error(ErrorCode.CONFIG, runtime.ensure_ready, replace(self.install.model, model_id=""))
        self.assertEqual(self.install.starts(), [])

    def test_c07_early_exit_timeout_cleanup_and_explicit_retry(self):
        runtime = self.runtime(timing=replace(FAST, startup=2.5))
        for behavior, category in (("exit", ErrorCode.EXITED), ("no_listener", ErrorCode.DEADLINE)):
            self.install.behavior(behavior)
            self.expect_error(category, runtime.ensure_ready, self.install.model)
            self.assertIsNone(runtime.status().pid)
            self.assertFalse(Path(self.install.metadata()["key_file"]).exists())
        self.install.behavior("ready")
        self.assertIs(runtime.ensure_ready(self.install.model).phase, Phase.READY)
        self.assertEqual(len(self.install.starts()), 3)

    def test_c08_fixed_port_never_adopts_existing_listener(self):
        with http_server(lambda path, key: (200, {"service": "basalt"}, {})) as (port, requests):
            runtime = self.runtime(self.install.config(port))
            self.expect_error(ErrorCode.PORT, runtime.ensure_ready, self.install.model)
            self.assertEqual(self.install.starts(), [])
            self.assertEqual(requests, [])
            with socket.create_connection(("127.0.0.1", port), 0.3):
                pass

    def test_c08_auto_retries_after_competing_listener_binds_between_selection_and_spawn(self):
        config = self.install.config()
        manager = ProcessManager(config)
        spawn = manager.spawn
        with ExitStack() as stack:
            collisions = []

            def competing_start(plan, port):
                if not collisions:
                    collisions.append(stack.enter_context(
                        http_server(lambda path, key: (200, {"service": "basalt"}, {}), port)
                    ))
                return spawn(plan, port)

            runtime = self.runtime(config, processes=manager)
            with patch.object(manager, "spawn", side_effect=competing_start):
                state = runtime.ensure_ready(self.install.model)
            self.assertEqual(state.generation, 2)
            self.assertNotEqual(state.port, collisions[0][0])
            self.assertEqual(collisions[0][1], [])
            runtime.stop()
            with socket.create_connection(("127.0.0.1", collisions[0][0]), 0.3):
                pass

    def test_c09_rejects_other_http_ignored_keys_and_wrong_keys(self):
        for behavior, category in (("non_basalt", ErrorCode.UNSUPPORTED), ("no_auth", ErrorCode.AUTH),
                                   ("any_key", ErrorCode.AUTH), ("wrong_key", ErrorCode.AUTH)):
            with self.subTest(behavior=behavior):
                self.install.behavior(behavior)
                runtime = self.runtime()
                self.expect_error(category, runtime.ensure_ready, self.install.model)
                self.assertIsNone(runtime.status().pid)
                self.assertFalse(Path(self.install.metadata()["key_file"]).exists())

    def test_c10_missing_signal_handle_recognized_without_pid_signal(self):
        runtime = self.runtime(self.install.config(stop_on_exit=False))
        ready = runtime.ensure_ready(self.install.model)
        child = runtime._child
        fd = child.pidfd
        child.pidfd = None
        try:
            with patch("basalt_bridge.integration.process.signal.pidfd_send_signal") as send:
                state = runtime.status()
                self.assertEqual((state.error, state.pid), (ErrorCode.OWNERSHIP, ready.pid))
                self.assertIsNone(state.capabilities)
                self.expect_error(ErrorCode.OWNERSHIP, runtime.stop)
                self.assertTrue(child.alive())
                send.assert_not_called()
        finally:
            child.pidfd = fd

    def test_c10_dead_child_invalidates_snapshot_without_new_start(self):
        runtime = self.runtime(self.install.config(stop_on_exit=False))
        ready = runtime.ensure_ready(self.install.model)
        child = runtime._child
        child.process.kill()
        child.process.wait(1)
        state = runtime.status()
        self.assertEqual((state.error, state.models, state.capabilities), (ErrorCode.EXITED, (), None))
        self.assertEqual(len(self.install.starts()), 1)
        self.assertFalse(Path(self.install.metadata()["key_file"]).exists())
        self.assertEqual(ready.pid, child.pid)

    def test_c11_invalid_contract_is_unknown_and_optional_queries_are_optional(self):
        for behavior, code in (("invalid_json", ErrorCode.RESPONSE), ("missing_flags", ErrorCode.RESPONSE),
                               ("contradiction", ErrorCode.INCONSISTENT)):
            self.install.behavior(behavior)
            runtime = self.runtime()
            self.expect_error(code, runtime.ensure_ready, self.install.model)
            self.assertEqual(runtime.status().phase, Phase.UNKNOWN)
        self.install.behavior("missing_optional")
        runtime = self.runtime()
        state = runtime.ensure_ready(self.install.model)
        self.assertIsNone(state.capabilities.openapi_routes)
        self.assertIsNone(state.capabilities.props_features)
        self.assertEqual(state.capabilities.input_modalities, ("text",))
        self.assertEqual(state.capabilities.reasoning_efforts, ("low",))

    def test_c12_graceful_and_forced_stop_are_reaped_and_listener_closes(self):
        for behavior, returncode in (("ready", -15), ("ignore_term", -9)):
            with self.subTest(behavior=behavior):
                self.install.behavior(behavior)
                runtime = self.runtime()
                ready = runtime.ensure_ready(self.install.model)
                child = runtime._child
                self.assertIs(runtime.stop().phase, Phase.STOPPED)
                self.assertEqual(child.returncode, returncode)
                self.assertEqual(child.process.returncode, 0)
                self.assertFalse(child.directory.exists())
                with self.assertRaises(OSError):
                    socket.create_connection(("127.0.0.1", ready.port), 0.25)

    def test_r01_stop_allows_port_reuse_and_next_start_respects_port_policy(self):
        self.install.behavior("exit_on_term")
        manager = ProcessManager(self.install.config())
        for fixed in (True, False):
            with self.subTest(fixed=fixed), ExitStack() as stack:
                port = manager.port_candidate("auto") if fixed else "auto"
                runtime = self.runtime(self.install.config(port, stop_on_exit=False))
                ready = runtime.ensure_ready(self.install.model)
                child = runtime._child
                wait = child.process.wait
                holder = []
                request_log = self.install.root / f"foreign-{fixed}.log"

                def start_replacement(*args, **kwargs):
                    code = wait(*args, **kwargs)
                    self.assertEqual(code, 0)
                    with request_log.open("wb") as log:
                        replacement = subprocess.Popen(
                            [sys.executable, "-B", "-m", "http.server", str(ready.port), "--bind", "127.0.0.1"],
                            cwd=self.install.root, start_new_session=True, stdout=log, stderr=log,
                        )

                    def close_replacement():
                        replacement.terminate()
                        replacement.wait(timeout=3)

                    stack.callback(close_replacement)
                    wait_until(lambda: replacement.poll() is not None or bool(list(_listening_sockets(ready.port))))
                    self.assertIsNone(replacement.poll())
                    holder.append((replacement, set(_listening_sockets(ready.port))))
                    return code

                owned_fd = child.pidfd
                with patch.object(child.process, "wait", side_effect=start_replacement), patch(
                    "signal.pidfd_send_signal", wraps=signal.pidfd_send_signal
                ) as send, patch("os.kill", wraps=os.kill) as kill, patch("os.killpg", wraps=os.killpg) as killpg:
                    self.assertIs(runtime.stop().phase, Phase.STOPPED)
                    send.assert_called_once_with(owned_fd, signal.SIGTERM)
                    kill.assert_not_called()
                    killpg.assert_not_called()
                replacement, listeners = holder[0]
                self.assertNotEqual(replacement.pid, ready.pid)
                self.assertFalse(child.directory.exists())
                self.assertIsNone(child.pidfd)
                if fixed:
                    self.expect_error(ErrorCode.PORT, runtime.ensure_ready, self.install.model)
                else:
                    restarted = runtime.ensure_ready(self.install.model)
                    self.assertIs(restarted.phase, Phase.READY)
                    self.assertNotEqual(restarted.port, ready.port)
                    runtime.stop()
                self.assertIsNone(replacement.poll())
                self.assertEqual(set(_listening_sockets(ready.port)), listeners)
                self.assertEqual(request_log.read_bytes(), b"")
                opener = build_opener(ProxyHandler({}))
                with opener.open(f"http://127.0.0.1:{ready.port}/a.basalt", timeout=2) as response:
                    self.assertEqual(response.read(), b"fake fixture")

    def test_r01_observed_owned_inode_and_unstable_port_are_not_cleared(self):
        process = Mock(spec=subprocess.Popen, pid=123, **{"poll.return_value": 0})
        child = OwnedProcess(process, None, self.install.root, 10001, "test-key")
        owned = ("1234", "tcp", "0100007F", child.port)
        replacement = ("4321", *owned[1:])
        child._listener_inodes.add(owned[0])
        prefix = "basalt_bridge.integration.process."
        with patch(prefix + "_session_active", return_value=False), patch(
            prefix + "_confirmed_foreign", return_value=True
        ) as belongs_elsewhere:
            with patch(prefix + "_listening_sockets", return_value=[owned]):
                self.expect_error(ErrorCode.STOP, child.stop, 0, 0, 0)
            belongs_elsewhere.assert_not_called()
            with patch(prefix + "_listening_sockets", side_effect=([replacement], [owned])):
                self.expect_error(ErrorCode.STOP, child.stop, 0, 0, 0)
            belongs_elsewhere.assert_called_once_with({replacement[0]}, child.pid)
        self.assertTrue(child.directory.is_dir())

    def test_c12_residual_real_descendant_prevents_success_until_it_exits(self):
        self.install.behavior("descendant")
        runtime = self.runtime()
        runtime.ensure_ready(self.install.model)
        try:
            self.expect_error(ErrorCode.STOP, runtime.stop)
            self.assertIs(runtime.status().phase, Phase.ERROR)
            self.expect_error(ErrorCode.STOP, runtime.ensure_ready, self.install.model)
        finally:
            (self.install.root / "release_descendant").touch()
        wait_until(lambda: not _session_active(runtime._child.pid))
        self.assertIs(runtime.stop().phase, Phase.STOPPED)

    def test_c12_stop_timeout_preserves_handle_if_kill_cannot_reap(self):
        process = Mock(spec=subprocess.Popen)
        process.pid = 1
        process.poll.return_value = None
        process.wait.side_effect = subprocess.TimeoutExpired("fake", 0.1)
        child = OwnedProcess(process, 12, self.install.root, 10001, "fake-test-key")
        with patch("basalt_bridge.integration.process.signal.pidfd_send_signal") as send:
            self.expect_error(ErrorCode.STOP, child.stop, 0.1, 0.1, 0.1)
        self.assertEqual(send.call_args_list, [call(12, signal.SIGTERM), call(12, signal.SIGKILL)])
        self.assertEqual(child.pidfd, 12)
        self.assertTrue(child.directory.is_dir())

    def test_c13_start_cancelled_and_duplicate_stop_share_result(self):
        self.install.behavior("hold")
        runtime = self.runtime()
        manager = runtime._processes
        release = threading.Event()
        stopping = threading.Event()
        original_stop = manager.stop

        def paused_stop(*args):
            stopping.set()
            self.assertTrue(release.wait(4))
            return original_stop(*args)

        with patch.object(manager, "stop", side_effect=paused_stop) as stop_child:
            with ThreadPoolExecutor(max_workers=4) as pool:
                start = pool.submit(runtime.ensure_ready, self.install.model)
                wait_until(lambda: bool(runtime.status().models))
                read = runtime._read
                join_entered = threading.Event()
                read_result = runtime._read_result

                def join(operation, leader):
                    if not leader:
                        self.assertIs(operation, read)
                        join_entered.set()
                    return read_result(operation, leader)

                with patch.object(runtime, "_read_result", side_effect=join):
                    joined = pool.submit(runtime.ensure_ready, self.install.model)
                    self.assertTrue(join_entered.wait(4))
                    first = pool.submit(runtime.stop)
                    try:
                        self.assertTrue(stopping.wait(4))
                        second = pool.submit(runtime.stop)
                        self.assertIs(runtime.status().phase, Phase.STOPPING)
                        self.expect_error(ErrorCode.CANCELLED, start.result, 5)
                        self.expect_error(ErrorCode.CANCELLED, joined.result, 5)
                        self.expect_error(ErrorCode.CANCELLED, runtime.ensure_ready, self.install.model)
                    finally:
                        release.set()
                    self.assertIs(first.result(5), second.result(5))
            stop_child.assert_called_once()
        self.assertEqual(len(self.install.starts()), 1)
        self.assertIs(runtime.status().phase, Phase.STOPPED)

    def test_c14_standalone_normal_eof_calls_shared_stop(self):
        host_environment = self.install.root / "host-venv"
        venv.EnvBuilder(symlinks=True).create(host_environment)
        host_python = host_environment / "bin" / "python"
        self.assertTrue(host_python.samefile(self.install.python))
        host = subprocess.Popen([str(host_python), "-B", "-m", "basalt_bridge.testing", "standalone"],
                                cwd=ROOT, env=self.install.cli_env(), text=True,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        stdout, stderr = host.communicate("start\n", timeout=15)
        self.assertEqual(host.returncode, 0, stderr)
        state = json.loads(stdout)["state"]
        self.assertEqual(state["phase"], "Ready")
        self.assertIn("Stopped", stderr)
        self.assertFalse(Path(f"/proc/{state['pid']}").exists())
        self.assertFalse(Path(self.install.metadata()["key_file"]).exists())
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", state["port"]), 0.25)

    def test_c16_permissions_secret_rotation_and_child_output_drained(self):
        self.install.behavior("flood")
        runtime = self.runtime()
        with self.assertLogs("basalt_bridge.runtime", "INFO") as log:
            ready = runtime.ensure_ready(self.install.model)
            meta = self.install.metadata()
            path = Path(meta["key_file"])
            key = path.read_text().strip()
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(Path(meta["launch"]).stat().st_mode & 0o777, 0o600)
            cmdline = Path(f"/proc/{ready.pid}/cmdline").read_bytes()
            self.assertNotIn(key.encode(), cmdline)
            self.assertNotIn(key, repr(runtime._child))
            self.assertNotIn(key, repr(ready))
            runtime.stop()
            again = runtime.ensure_ready(self.install.model)
        self.assertNotIn(key, "\n".join(log.output))
        self.assertFalse(path.parent.exists())
        self.assertNotEqual(Path(self.install.metadata()["key_file"]).read_text().strip(), key)
        self.assertGreater(again.generation, ready.generation)
