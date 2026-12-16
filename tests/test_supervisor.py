"""R03 process and private IPC regressions. The Basalt fixture needs no GPU."""

import os
import resource
import select
import signal
import subprocess
import sys
import socket
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, patch

from basalt_bridge.config import ServerConfig
from basalt_bridge.integration import supervised
from basalt_bridge.integration.process import OwnedProcess
from basalt_bridge.integration.supervisor import (ChannelError, SupervisedChild, process_parent, ready, receive, send)
from basalt_bridge.runtime import Runtime
from basalt_bridge.types import BasaltError, ErrorCode, Mode, Phase

from .support import FAST, ROOT, Installation
from .test_runtime import wait_until


def fault_helper(stage, marker):
    """Exec'd only by these tests. Faults affect the real private protocol."""
    from basalt_bridge.integration import supervisor

    original = supervisor.send

    def inject(channel, trial, event, *, fds=(), **fields):
        if stage == "before_hello" and event == "hello":
            os._exit(61)
        if stage == "before_offer" and event == "offer":
            os._exit(62)
        if stage == "after_arm" and event == "armed":
            os._exit(63)
        if stage == "wrong_directory" and event == "directory":
            with open(os.devnull, "rb") as stream:
                return original(channel, trial, event, fds=(stream.fileno(),), **fields)
        if event == "offer":
            if stage == "wrong_type":
                with open(os.devnull, "rb") as stream:
                    return original(channel, trial, event, fds=(stream.fileno(),), **fields)
            if stage == "wrong_process":
                fd = os.pidfd_open(os.getpid())
                try:
                    return original(channel, trial, event, fds=(fd,), **fields)
                finally:
                    os.close(fd)
            if stage == "extra_fd":
                return original(channel, trial, event, fds=fds * 2, **fields)
            if stage == "wrong_trial":
                return original(channel, "other-trial", event, fds=fds, **fields)
            if stage == "pause_offer":
                Path(marker).write_text(str(os.getpid()))
                poller = select.poll()
                poller.register(channel, select.POLLIN)
                if not poller.poll(5000):
                    raise TimeoutError("Waiting for the test host to disconnect")
        result = original(channel, trial, event, fds=fds, **fields)
        if stage == "after_directory" and event == "directory":
            os._exit(64)
        if stage == "disconnect" and event == "armed":
            def close_channel():
                wait_until(lambda: Path(marker).exists())
                channel.shutdown(socket.SHUT_RDWR)
            threading.Thread(target=close_channel, daemon=True).start()
        return result

    supervisor.send = inject
    if stage == "pidfd_failed":
        original_open = os.pidfd_open

        def fail_child(pid, *args):
            if pid != os.getpid():
                raise OSError("test child pidfd failure")
            return original_open(pid, *args)

        os.pidfd_open = fail_child
    return supervisor.main()


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.install = Installation(self.root)
        self.tmp = self.root / "launches"
        self.tmp.mkdir()
        self.marker = self.root / "trigger"

    def runtime(self, **kwargs):
        runtime = Runtime(self.install.config(**kwargs), timing=FAST)
        self.addCleanup(runtime.stop)
        return runtime

    def helper(self, stage):
        command = ("import sys; sys.path.insert(0, sys.argv.pop(1)); "
                   f"from tests.test_supervisor import fault_helper; raise SystemExit(fault_helper({stage!r}, {str(self.marker)!r}))")
        return patch.object(supervised, "_BOOTSTRAP", command)

    def no_launch_files(self):
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_wait_and_ownership_handoff_reap_supervisor_and_close_descriptors(self):
        runtime = self.runtime()
        before = len(os.listdir("/proc/self/fd"))
        with patch.object(supervised.tempfile, "gettempdir", return_value=str(self.tmp)):
            state = runtime.ensure_ready(self.install.model)
        handle = runtime._child
        self.assertEqual(process_parent(handle.process.pid), os.getpid())
        self.assertEqual(process_parent(state.pid), handle.process.pid)
        self.assertTrue(handle._watcher.is_alive())
        with patch.object(supervised.signal, "pidfd_send_signal", wraps=signal.pidfd_send_signal) as host_signal:
            self.assertIs(runtime.stop().phase, Phase.STOPPED)
            host_signal.assert_not_called()
        self.assertEqual(handle.process.returncode, 0)
        self.assertEqual(handle.returncode, -signal.SIGTERM)
        self.assertFalse(handle._watcher.is_alive())
        for attr in ("pidfd", "_supervisor_fd", "directory_fd", "journal_fd"):
            self.assertIsNone(getattr(handle, attr))
        self.assertEqual(len(os.listdir("/proc/self/fd")), before)
        self.no_launch_files()

    def test_supervisor_exits_at_each_start_boundary_without_leaving_launch_resources(self):
        for stage in ("before_hello", "after_directory", "before_offer", "after_arm", "pidfd_failed"):
            with self.subTest(stage=stage):
                runtime = self.runtime()
                before = len(os.listdir("/proc/self/fd"))
                with self.helper(stage), patch.object(supervised.tempfile, "gettempdir", return_value=str(self.tmp)):
                    with self.assertRaises(BasaltError) as failure:
                        runtime.ensure_ready(self.install.model)
                self.assertIn(failure.exception.code, (ErrorCode.LAUNCH, ErrorCode.OWNERSHIP, ErrorCode.EXITED))
                self.assertIs(runtime.stop().phase, Phase.STOPPED)
                self.no_launch_files()
                self.assertEqual(len(os.listdir("/proc/self/fd")), before)

    def test_bad_transfers_never_release_gate_or_leak_descriptors(self):
        for stage in ("wrong_directory", "wrong_type", "wrong_process", "extra_fd", "wrong_trial"):
            with self.subTest(stage=stage):
                runtime = self.runtime()
                before = len(os.listdir("/proc/self/fd"))
                with self.helper(stage), patch.object(supervised.tempfile, "gettempdir", return_value=str(self.tmp)):
                    with self.assertRaises(BasaltError) as failure:
                        runtime.ensure_ready(self.install.model)
                self.assertIs(failure.exception.code, ErrorCode.LAUNCH)
                self.assertEqual(self.install.starts(), [])
                self.no_launch_files()
                self.assertEqual(len(os.listdir("/proc/self/fd")), before)

    def test_truncated_rights_are_closed(self):
        left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with left, right, open(os.devnull, "rb") as source:
            before = len(os.listdir("/proc/self/fd"))
            send(left, "attempt", "offer", fds=(source.fileno(),) * 12)
            with self.assertRaises(ChannelError):
                receive(right, "attempt", 1)
            self.assertEqual(len(os.listdir("/proc/self/fd")), before)

    def test_stop_cancels_pending_handshake_without_holding_state_lock(self):
        runtime = self.runtime()
        with self.helper("pause_offer"), patch.object(supervised.tempfile, "gettempdir", return_value=str(self.tmp)):
            with ThreadPoolExecutor(max_workers=2) as pool:
                startup = pool.submit(runtime.ensure_ready, self.install.model)
                wait_until(self.marker.exists)
                self.assertIs(runtime.status().phase, Phase.STARTING)
                self.assertFalse(startup.done())
                self.assertIs(runtime.stop().phase, Phase.STOPPED)
                with self.assertRaises(BasaltError) as failure:
                    startup.result(timeout=2)
        self.assertIs(failure.exception.code, ErrorCode.CANCELLED)
        self.assertEqual(self.install.starts(), [])
        self.no_launch_files()

    def _check_stop_during_spawn(self, *, stop_on_exit):
        runtime = self.runtime(stop_on_exit=stop_on_exit)
        manager = runtime._processes
        spawn = manager.spawn
        stop = manager.stop
        spawned = threading.Event()
        release_spawn = threading.Event()
        cleaning = threading.Event()
        release_cleanup = threading.Event()
        handles = []

        def pause_spawn(*args):
            handle = spawn(*args)
            handles.append(handle)
            spawned.set()
            self.assertTrue(release_spawn.wait(4))
            return handle

        def pause_cleanup(handle, *args):
            self.assertIs(handle, handles[0])
            cleaning.set()
            self.assertTrue(release_cleanup.wait(4))
            return stop(handle, *args)

        with (patch.object(manager, "spawn", side_effect=pause_spawn),
              patch.object(manager, "stop", side_effect=pause_cleanup),
              patch.object(supervised.SupervisedProcess, "activate", autospec=True,
                           side_effect=supervised.SupervisedProcess.activate) as activate,
              patch.object(supervised.tempfile, "gettempdir", return_value=str(self.tmp)),
              ThreadPoolExecutor(max_workers=2) as pool):
            start = pool.submit(runtime.ensure_ready, self.install.model)
            try:
                self.assertTrue(spawned.wait(4))
                stopping = pool.submit(runtime.stop)
                wait_until(lambda: runtime.status().phase is Phase.STOPPING)
                observed = runtime.status()
                release_spawn.set()
                self.assertTrue(cleaning.wait(4))
                state = runtime.status()
                self.assertIs(state.phase, Phase.STOPPING)
                self.assertEqual(state, observed)
                self.assertFalse(stopping.done())
                activate.assert_not_called()
                if stop_on_exit:
                    self.assertEqual(self.install.starts(), [])
            finally:
                release_spawn.set()
                release_cleanup.set()
            with self.assertRaises(BasaltError) as failure:
                start.result(timeout=4)
            self.assertIs(failure.exception.code, ErrorCode.CANCELLED)
            state = stopping.result(timeout=4)
            self.assertIs(state.phase, Phase.STOPPED)
            self.assertEqual(state.generation, observed.generation)
        self.assertIsNotNone(handles[0].process.returncode)
        self.assertIsNone(handles[0].pidfd)
        self.no_launch_files()

    def test_stop_during_supervisor_spawn_keeps_stopping_generation_and_reaps_handle(self):
        self._check_stop_during_spawn(stop_on_exit=True)

    def test_stop_during_direct_spawn_keeps_stopping_generation_and_reaps_handle(self):
        self._check_stop_during_spawn(stop_on_exit=False)

    def test_stop_before_permission_prevents_arm_packet(self):
        runtime = self.runtime()
        before_permission = threading.Event()
        release_permission = threading.Event()
        launch_thread = None
        original = supervised.SupervisedProcess.supervision_lost.fget

        def paused_loss_check(handle):
            lost = original(handle)
            if (threading.get_ident() == launch_thread and handle._watch_ready.is_set()
                    and not before_permission.is_set()):
                before_permission.set()
                self.assertTrue(release_permission.wait(4))
            return lost

        def start():
            nonlocal launch_thread
            launch_thread = threading.get_ident()
            return runtime.ensure_ready(self.install.model)

        with (patch.object(supervised.SupervisedProcess, "supervision_lost", property(paused_loss_check)),
              patch.object(supervised, "send", wraps=supervised.send) as sent,
              patch.object(supervised.tempfile, "gettempdir", return_value=str(self.tmp)),
              ThreadPoolExecutor(max_workers=2) as pool):
            starting = pool.submit(start)
            try:
                self.assertTrue(before_permission.wait(4))
                stopping = pool.submit(runtime.stop)
                wait_until(lambda: runtime.status().phase is Phase.STOPPING)
            finally:
                release_permission.set()
            with self.assertRaises(BasaltError) as failure:
                starting.result(timeout=4)
            self.assertIs(failure.exception.code, ErrorCode.CANCELLED)
            self.assertIs(stopping.result(timeout=4).phase, Phase.STOPPED)
            self.assertNotIn("arm", [packet.args[2] for packet in sent.call_args_list])
        self.assertEqual(self.install.starts(), [])
        self.no_launch_files()

    def test_high_ipc_descriptors_support_start_readiness_and_stop(self):
        limits = resource.getrlimit(resource.RLIMIT_NOFILE)
        soft, hard = limits
        if soft != resource.RLIM_INFINITY and soft < 1150:
            if hard != resource.RLIM_INFINITY and hard < 1150:
                self.skipTest("hard descriptor limit prevents exercising FDs above 1023")
            resource.setrlimit(resource.RLIMIT_NOFILE, (1150, hard))
            self.addCleanup(resource.setrlimit, resource.RLIMIT_NOFILE, limits)
        runtime = self.runtime()
        with ExitStack() as stack:
            while stack.enter_context(open(os.devnull, "rb")).fileno() < 1100:
                pass
            stack.enter_context(patch.object(supervised.tempfile, "gettempdir", return_value=str(self.tmp)))
            state = runtime.ensure_ready(self.install.model)
            handle = runtime._child
            self.assertGreater(handle._channel.fileno(), 1100)
            inherited = os.listdir(f"/proc/{handle.process.pid}/fd")
            self.assertTrue(any(int(fd) > 1100 for fd in inherited))
            self.assertIs(state.phase, Phase.READY)
            self.assertIs(runtime.status().phase, Phase.READY)
            self.assertIs(runtime.stop().phase, Phase.STOPPED)
            self.assertEqual(handle.process.returncode, 0)
            self.assertIsNone(handle.pidfd)
        self.no_launch_files()

    def test_lost_supervisor_recovers_only_after_exit_and_late_callback_cannot_change_next_attempt(self):
        runtime = self.runtime()
        with patch.object(supervised.tempfile, "gettempdir", return_value=str(self.tmp)):
            first = runtime.ensure_ready(self.install.model)
            old = runtime._child
            standby_fd = os.dup(old.pidfd)
            original = old._send
            confirmed = []

            def after_owner_exit(sig):
                confirmed.append(ready(old._supervisor_fd))
                return original(sig)

            try:
                with patch.object(old, "_send", side_effect=after_owner_exit):
                    signal.pidfd_send_signal(old._supervisor_fd, signal.SIGKILL)
                    wait_until(lambda: old._finished.is_set())
                self.assertEqual(confirmed, [True])
                self.assertTrue(ready(standby_fd))
                self.assertIs(runtime._state.phase, Phase.UNKNOWN)
            finally:
                os.close(standby_fd)
            second = runtime.ensure_ready(self.install.model)
            self.assertNotEqual(first.pid, second.pid)
            runtime._supervisor_lost(old)
            self.assertIs(runtime.status().phase, Phase.READY)
        runtime.stop()
        self.no_launch_files()

    def test_broken_channel_stops_owner_and_invalidates_ready_while_idle(self):
        runtime = self.runtime()
        with self.helper("disconnect"), patch.object(supervised.tempfile, "gettempdir", return_value=str(self.tmp)):
            runtime.ensure_ready(self.install.model)
            child = runtime._child
            self.marker.touch()
            wait_until(lambda: child._finished.is_set())
            self.assertIs(runtime._state.phase, Phase.UNKNOWN)
            self.assertFalse(child.alive())
        runtime.stop()
        self.no_launch_files()

    def test_opt_out_keeps_direct_child_and_shutdown_does_not_autostop(self):
        runtime = self.runtime(stop_on_exit=False)
        with patch.object(supervised.SupervisedProcess, "create", side_effect=AssertionError("unexpected supervision")):
            state = runtime.ensure_ready(self.install.model)
            child = runtime._child
            self.assertIs(type(child), OwnedProcess)
            self.assertEqual(process_parent(state.pid), os.getpid())
            runtime._shutdown()
            self.assertTrue(child.alive())
            self.assertIs(runtime.stop().phase, Phase.STOPPED)

    def test_passive_and_invalid_managed_paths_never_bootstrap(self):
        runtime = self.runtime()
        with patch.object(supervised.SupervisedProcess, "create") as create:
            self.assertIs(runtime.status().phase, Phase.STOPPED)
            self.install.model_file.unlink()
            with self.assertRaises(BasaltError) as failure:
                runtime.ensure_ready(self.install.model)
            self.assertIs(failure.exception.code, ErrorCode.CONFIG)
            create.assert_not_called()

    def test_host_sigkill_while_child_waits_for_pidfd_offer(self):
        self._check_host_exit_at_offer(signal.SIGKILL)

    def test_host_sigterm_while_child_waits_for_pidfd_offer(self):
        self._check_host_exit_at_offer(signal.SIGTERM)

    def _check_host_exit_at_offer(self, sig):
        with self.helper("pause_offer"):
            bootstrap = supervised._BOOTSTRAP
        entry = ("import sys; from basalt_bridge.integration import supervised; "
                 "from basalt_bridge.testing import main; "
                 f"supervised._BOOTSTRAP = {bootstrap!r}; sys.exit(main(['standalone']))")
        env = {**self.install.cli_env(), "TMPDIR": str(self.tmp)}
        host = subprocess.Popen([sys.executable, "-B", "-c", entry], cwd=ROOT, env=env,
                                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            host.stdin.write(b"start\n")
            host.stdin.flush()
            wait_until(self.marker.exists)
            wait_until(lambda: bool(self.marker.read_text()))
            supervisor = int(self.marker.read_text())
            self.assertEqual(process_parent(supervisor), host.pid)
            supervisor_fd = os.pidfd_open(supervisor)
            try:
                host.send_signal(sig)
                self.assertEqual(host.wait(timeout=4), -sig)
                self.assertTrue(ready(supervisor_fd, 4000))
            finally:
                os.close(supervisor_fd)
            self.assertEqual(self.install.starts(), [])
            self.no_launch_files()
        finally:
            if host.poll() is None:
                host.kill()
                host.wait(timeout=4)
            host.stdin.close()

    def test_external_cannot_bootstrap_or_stop_supervisor(self):
        runtime = Runtime(ServerConfig(mode=Mode.EXTERNAL, external_url="http://127.0.0.1:3"), timing=FAST)
        with patch.object(supervised.SupervisedProcess, "create") as create:
            self.assertIs(runtime.status().phase, Phase.DISCONNECTED)
            with self.assertRaises(BasaltError) as failure:
                runtime.stop()
            self.assertIs(failure.exception.code, ErrorCode.PERMISSION)
            create.assert_not_called()

    def test_single_child_does_not_resend_same_stop_signal(self):
        child = SupervisedChild(Mock(spec=subprocess.Popen), 15, self.tmp, 12345, "")
        with patch("signal.pidfd_send_signal") as signal_process:
            for _ in range(2):
                child._send(signal.SIGTERM)
                child._send(signal.SIGKILL)
        self.assertEqual(signal_process.call_args_list, [call(15, signal.SIGTERM), call(15, signal.SIGKILL)])

    def test_listener_history_from_either_owner_blocks_release(self):
        launch = self.tmp / "listeners"
        writer = os.open(launch, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
        reader = os.open(launch, os.O_RDWR | os.O_APPEND)
        try:
            process = Mock(spec=subprocess.Popen)
            process.pid = 23
            supervisor = SupervisedChild(process, None, self.tmp, 12345, "")
            host = OwnedProcess(process, None, self.tmp, 12345, "")
            supervisor.journal_fd, host.journal_fd = writer, reader
            supervisor._record_listeners({"210"})
            host._record_listeners({"211"})
            with patch("basalt_bridge.integration.process._session_active", return_value=False), patch(
                "basalt_bridge.integration.process._confirmed_foreign", return_value=True
            ), patch("basalt_bridge.integration.process._listening_sockets") as listeners:
                listeners.return_value = [("210", "tcp", "0100007F", 12345)]
                self.assertFalse(host._released())
                listeners.return_value = [("211", "tcp", "0100007F", 12345)]
                self.assertFalse(supervisor._released())
        finally:
            os.close(reader)
            os.close(writer)
