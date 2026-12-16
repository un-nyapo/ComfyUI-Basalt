"""Host side of one supervised Managed launch."""

import os
import secrets
import select
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from ..types import BasaltError, ErrorCode
from .process import OwnedProcess, _process_stat
from .supervisor import (Cancelled, ChannelError, check_pidfd, directory_identity, expect, private_file,
                         process_parent, ready, recorded_inodes, remove_directory, send)

_BOOTSTRAP = (
    "import sys; sys.path.insert(0, sys.argv.pop(1)); "
    "from basalt_bridge.integration.supervisor import main; raise SystemExit(main())"
)
_PACKAGE_ROOT = Path(__file__).resolve().parents[2]


class SupervisedProcess(OwnedProcess):
    """A Basalt handle backed by the private supervisor and a standby pidfd."""

    def __init__(self, process, channel, trial, plan, port, tmp):
        super().__init__(process, None, None, port, "")
        self._supervisor_fd = None
        self._channel = channel
        self._trial = trial
        self._plan = plan
        self._tmp = tmp
        self._pid = None
        self._operations = threading.Lock()
        self._fds = threading.RLock()
        self._finished = threading.Event()
        self._lost = threading.Event()
        self._watcher = None
        self._watch_ready = threading.Event()
        self._armed = False
        self._fallback_sent = False
        self.returncode = None

    @classmethod
    def create(cls, plan, port, observer):
        try:
            host_fd = os.pidfd_open(os.getpid())
        except OSError:
            raise BasaltError(ErrorCode.UNSUPPORTED, "Managed supervision requires a host pidfd.") from None
        local = None
        process = None
        try:
            local, peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            with peer:
                endpoints = [host_fd, peer.fileno()]
                observer_fd = -1 if observer is None else observer.fileno()
                if observer_fd >= 0:
                    endpoints.append(observer_fd)
                trial = secrets.token_hex(16)
                tmp = Path(tempfile.gettempdir()).resolve()
                process = subprocess.Popen(
                    [sys.executable, "-I", "-B", "-S", "-c", _BOOTSTRAP, str(_PACKAGE_ROOT),
                     str(peer.fileno()), str(host_fd), str(os.getpid()), trial, str(observer_fd)],
                    pass_fds=endpoints, start_new_session=True, env=dict(plan.environment),
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return cls(process, local, trial, plan, port, tmp)
        except BaseException as error:
            if local is not None:
                local.close()
            if process is not None:
                # No launch packet was sent. The helper exits on EOF or its bootstrap deadline.
                try:
                    process.wait(timeout=5.1)
                except subprocess.TimeoutExpired:
                    raise BasaltError(ErrorCode.STOP, "Supervisor startup could not be reaped.") from None
            if isinstance(error, (OSError, ValueError)):
                raise BasaltError(ErrorCode.LAUNCH, "Could not start the Managed supervisor.") from None
            raise
        finally:
            os.close(host_fd)

    @property
    def pid(self):
        return self._pid

    @property
    def supervision_lost(self):
        with self._fds:
            if self._lost.is_set() or (self._supervisor_fd is not None and ready(self._supervisor_fd)):
                return True
            if self._finished.is_set():
                return False
            poller = select.poll()
            poller.register(self._channel, 0)
            return bool(poller.poll(0))

    def alive(self):
        with self._fds:
            return self.pidfd is not None and not self.supervision_lost and not ready(self.pidfd)

    def activate(self, deadline, cancelled, timing, on_loss, permit):
        with self._operations:
            try:
                if cancelled.is_set():
                    raise Cancelled
                _, (supervisor_fd,) = expect(self._channel, self._trial, "hello", deadline, 1, cancelled=cancelled)
                try:
                    check_pidfd(supervisor_fd, self.process.pid)
                    if process_parent(self.process.pid) != os.getpid():
                        raise ChannelError("Supervisor is not our child")
                except BaseException:
                    os.close(supervisor_fd)
                    raise
                self._supervisor_fd = supervisor_fd
                plan = self._plan
                self._limits = (timing.terminate, timing.kill, timing.release)
                send(self._channel, self._trial, "start", deadline=deadline, tmp=str(self._tmp),
                     root=str(plan.root), executable=str(plan.executable), python=str(plan.python),
                     config=plan.config_json, port=self.port, terminate=timing.terminate,
                     kill=timing.kill, release=timing.release)
                message, (dirfd,) = expect(self._channel, self._trial, "directory", deadline, 1, cancelled=cancelled)
                try:
                    path = Path(message["path"])
                    if path.parent != self._tmp or not path.name.startswith("comfyui-basalt-"):
                        raise ChannelError("Unexpected launch directory")
                    directory_identity(path, dirfd)
                except BaseException:
                    os.close(dirfd)
                    raise
                self.directory, self.directory_fd = path, dirfd
                send(self._channel, self._trial, "accept_directory")
                message, (pidfd,) = expect(self._channel, self._trial, "offer", deadline, 1, cancelled=cancelled)
                try:
                    pid = message["pid"]
                    check_pidfd(pidfd, pid)
                    process = Path("/proc") / str(pid)
                    if (process_parent(pid) != self.process.pid or process.stat().st_uid != os.geteuid()
                            or _process_stat(process)[1] != pid or ready(pidfd)):
                        raise ChannelError("Unexpected gated child")
                except BaseException:
                    os.close(pidfd)
                    raise
                self._pid, self.pidfd = pid, pidfd
                self.journal_fd = private_file(dirfd, "listeners", os.O_RDWR | os.O_APPEND)
                with os.fdopen(private_file(dirfd, "key", os.O_RDONLY), "r", encoding="ascii") as stream:
                    self.key = stream.read(64).strip()
                if len(self.key) != 43 or not all(c.isalnum() or c in "-_" for c in self.key):
                    raise ChannelError("Invalid startup key")
                self._watcher = threading.Thread(target=self._watch, args=(on_loss,),
                                                 name="basalt-supervisor-watch", daemon=True)
                self._watcher.start()
                while not self._watch_ready.wait(0.05):
                    if cancelled.is_set():
                        raise Cancelled
                    if time.monotonic() >= deadline:
                        raise TimeoutError
                if cancelled.is_set():
                    raise Cancelled
                if self.supervision_lost:
                    raise ChannelError("Supervisor became unavailable before permission")
                permit(self._arm)
                expect(self._channel, self._trial, "armed", deadline, cancelled=cancelled)
            except Cancelled:
                raise BasaltError(ErrorCode.CANCELLED, "Managed startup was cancelled.") from None
            except TimeoutError:
                raise BasaltError(ErrorCode.DEADLINE, "Managed supervisor startup timed out.") from None
            except (EOFError, OSError, ValueError, KeyError, TypeError, RuntimeError):
                raise BasaltError(ErrorCode.LAUNCH, "Managed supervisor handshake failed.") from None
            finally:
                self._plan = None

    def _arm(self):
        # Once the packet may have reached the helper, stop must allow for a live child.
        self._armed = True
        send(self._channel, self._trial, "arm")

    def _record_listeners(self, inodes):
        with self._fds:
            if self.supervision_lost:
                raise BasaltError(ErrorCode.OWNERSHIP, "Managed supervisor connection was lost.")
            super()._record_listeners(inodes)

    def has_seen_listener(self):
        with self._fds:
            try:
                return super().has_seen_listener() or (
                    self.journal_fd is not None and bool(recorded_inodes(self.journal_fd)))
            except (OSError, ValueError):
                raise BasaltError(ErrorCode.OWNERSHIP, "Managed listener history is unavailable.") from None

    def _watch(self, on_loss):
        watch_fd = None
        try:
            with self._fds:
                if self._finished.is_set():
                    return
                watch_fd = os.dup(self._supervisor_fd)
                poller = select.poll()
                poller.register(watch_fd, select.POLLIN)
                # HUP also detects a broken IPC channel while the helper remains alive.
                poller.register(self._channel, 0)
            self._watch_ready.set()
            poller.poll()
            if self._finished.is_set():
                return
            self._lost.set()
            on_loss(self)
            with self._operations:
                if not self._finished.is_set():
                    try:
                        self._recover(*self._limits)
                    except BasaltError:
                        # Keep the original capabilities for a later explicit stop.
                        pass
        except (OSError, ValueError):
            self._lost.set()
            on_loss(self)
        finally:
            self._watch_ready.set()
            if watch_fd is not None:
                os.close(watch_fd)

    def stop(self, term_timeout, kill_timeout, release_timeout):
        with self._operations:
            if not self._finished.is_set():
                self._stop(term_timeout, kill_timeout, release_timeout)
        # Do not join under the operation lock used by the watcher.
        if (self._watcher is not None and self._watcher.ident is not None
                and self._watcher is not threading.current_thread()):
            self._watcher.join()

    def _stop(self, term_timeout, kill_timeout, release_timeout):
        if self._armed and self.pidfd is None:
            raise BasaltError(ErrorCode.OWNERSHIP, "Managed ownership was lost.")
        if self._armed and not self.supervision_lost:
            try:
                send(self._channel, self._trial, "stop")
                result, _ = expect(self._channel, self._trial, "result",
                                   time.monotonic() + term_timeout + kill_timeout + release_timeout + 1)
                if type(result.get("released")) is not bool:
                    raise ChannelError("Invalid cleanup result")
                if result["released"] and (type(result.get("code")) is not int or not ready(self.pidfd)
                                           or self.directory.exists() or not self._released()):
                    raise ChannelError("Supervisor cleanup could not be corroborated")
            except (EOFError, OSError, ValueError):
                pass
            else:
                if not result["released"]:
                    raise BasaltError(ErrorCode.STOP, "Supervisor could not verify Managed cleanup.")
                self.returncode = result.get("code")
                try:
                    self.process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
                else:
                    self._close()
                    return
        self._recover(term_timeout, kill_timeout, release_timeout)

    def _recover(self, term_timeout, kill_timeout, release_timeout):
        # EOF lets a live supervisor abort the gate or finish its own stop first.
        self._lost.set()
        try:
            self._channel.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.process.wait(timeout=(term_timeout + kill_timeout + release_timeout + 0.6) if self._armed else 1)
        except subprocess.TimeoutExpired:
            if self._supervisor_fd is None:
                raise BasaltError(ErrorCode.STOP, "Supervisor startup exit could not be verified.") from None
            try:
                signal.pidfd_send_signal(self._supervisor_fd, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError:
                raise BasaltError(ErrorCode.STOP, "Cannot stop the owned supervisor.") from None
            try:
                self.process.wait(timeout=kill_timeout)
            except subprocess.TimeoutExpired:
                raise BasaltError(ErrorCode.STOP, "The Managed supervisor has not exited.") from None
        try:
            if self._supervisor_fd is not None and not ready(self._supervisor_fd):
                raise ChannelError("Supervisor exit unconfirmed")
            if self.pidfd is not None and not ready(self.pidfd):
                if not self._fallback_sent:
                    self._send(signal.SIGKILL)
                    self._fallback_sent = True
                if not ready(self.pidfd, int(kill_timeout * 1000)):
                    raise ChannelError("Standby child did not exit")
            if self.pid is not None:
                end = time.monotonic() + release_timeout
                while not self._released():
                    if time.monotonic() >= end:
                        raise ChannelError("Managed resources remain")
                    time.sleep(0.05)
            if self.directory is not None:
                try:
                    remove_directory(self.directory, self.directory_fd)
                except FileNotFoundError:
                    if self.directory.exists():
                        raise
            self._close()
        except (OSError, ValueError):
            raise BasaltError(ErrorCode.STOP, "Could not verify standby Managed cleanup.") from None

    def _close(self):
        with self._fds:
            self._finished.set()
            self._channel.close()
            for attr in ("pidfd", "directory_fd", "journal_fd", "_supervisor_fd"):
                fd = getattr(self, attr)
                if fd is not None:
                    os.close(fd)
                    setattr(self, attr, None)
            self.key = ""
