"""Private Linux transport and the single-attempt Managed supervisor."""

import array
import json
import math
import os
import secrets
import select
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from ..config import strict_json
from ..types import BasaltError
from .process import LOOPBACK, OwnedProcess, _listening_sockets, _socket_inodes

_PACKET_LIMIT = 64 * 1024
_FILES = ("launch.json", "key", "listeners")
_GATE = """
import os, sys
fd, failure = map(int, sys.argv[1:3])
os.set_inheritable(failure, False)
allowed = os.read(fd, 1)
os.close(fd)
if allowed != b"+":
    sys.exit(23)
try:
    os.execv(sys.argv[3], sys.argv[3:])
except OSError:
    os.write(failure, b"E")
    sys.exit(24)
"""


class ChannelError(ValueError):
    """The private protocol could not safely proceed."""


class Cancelled(ChannelError):
    pass


def _read_poller(*fds):
    poller = select.poll()
    for fd in fds:
        poller.register(fd, select.POLLIN)
    return poller


def _poll_readable(poller, milliseconds):
    events = poller.poll(milliseconds)
    if any(mask & (select.POLLERR | select.POLLNVAL) for _, mask in events):
        raise ChannelError("Invalid wait descriptor")
    # A hangup is readable for EOF, including the exec-status pipe.
    return {fd for fd, mask in events if mask & (select.POLLIN | select.POLLHUP)}


def ready(fd, timeout=0):
    return bool(_poll_readable(_read_poller(fd), timeout))


def check_pidfd(fd, expected):
    if type(expected) is not int or expected <= 0 or os.readlink(f"/proc/self/fd/{fd}") != "anon_inode:[pidfd]":
        raise ChannelError("Expected a process descriptor")
    info = Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines()
    if f"Pid:\t{expected}" not in info or ready(fd):
        raise ChannelError("Unexpected process descriptor")


def process_parent(pid):
    fields = (Path("/proc") / str(pid) / "stat").read_bytes().rsplit(b")", 1)[1].split()
    return int(fields[1])


def send(channel, trial, event, *, fds=(), **fields):
    data = json.dumps(dict(fields, trial=trial, event=event), separators=(",", ":")).encode()
    if len(data) > _PACKET_LIMIT:
        raise ChannelError("Private packet too large")
    rights = [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", fds))] if fds else []
    if channel.sendmsg([data], rights, socket.MSG_DONTWAIT | socket.MSG_NOSIGNAL) != len(data):
        raise ChannelError("Short private packet")


def receive(channel, trial, count=0):
    itemsize = array.array("i").itemsize
    raw, ancillary, flags, _ = channel.recvmsg(
        _PACKET_LIMIT, socket.CMSG_SPACE(8 * itemsize), socket.MSG_DONTWAIT | socket.MSG_CMSG_CLOEXEC)
    fds = []
    try:
        invalid = False
        for level, kind, data in ancillary:
            if (level, kind) != (socket.SOL_SOCKET, socket.SCM_RIGHTS):
                invalid = True
                continue
            entries = array.array("i")
            entries.frombytes(data[:len(data) - len(data) % itemsize])
            fds.extend(entries)
            invalid |= len(data) % itemsize != 0
        if not raw:
            raise EOFError
        if invalid or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC) or len(fds) != count:
            raise ChannelError("Invalid descriptor transfer")
        try:
            value = strict_json(raw)
        except (ValueError, RecursionError):
            raise ChannelError("Invalid JSON in private packet") from None
        if not isinstance(value, dict) or value.get("trial") != trial or not isinstance(value.get("event"), str):
            raise ChannelError("Invalid private packet")
        return value, fds
    except BaseException:
        for fd in fds:
            os.close(fd)
        raise


def expect(channel, trial, event, deadline, count=0, *, cancelled=None, host_fd=None):
    channel_fd = channel.fileno()
    poller = _read_poller(channel_fd) if host_fd is None else _read_poller(channel_fd, host_fd)
    while True:
        if cancelled is not None and cancelled.is_set():
            raise Cancelled
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        timeout = min(remaining, 0.05) if cancelled is not None else remaining
        observed = _poll_readable(poller, math.ceil(timeout * 1000))
        if host_fd in observed:
            raise EOFError
        if cancelled is not None and cancelled.is_set():
            raise Cancelled
        if channel_fd in observed:
            value, fds = receive(channel, trial, count)
            if value["event"] != event:
                for fd in fds:
                    os.close(fd)
                raise ChannelError("Unexpected private reply")
            return value, fds


def directory_identity(directory, fd):
    info = os.fstat(fd)
    path = directory.stat(follow_symlinks=False)
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077
            or (path.st_dev, path.st_ino) != (info.st_dev, info.st_ino)):
        raise ChannelError("Private directory ownership changed")


def private_file(dirfd, name, flags):
    fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=dirfd)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1:
        os.close(fd)
        raise ChannelError("Invalid private file")
    return fd


def write_file(dirfd, name, data):
    with os.fdopen(private_file(dirfd, name, os.O_WRONLY | os.O_CREAT | os.O_EXCL), "w") as stream:
        stream.write(data)


def remove_directory(directory, fd):
    directory_identity(directory, fd)
    for name in _FILES:
        try:
            entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(entry.st_mode) or entry.st_uid != os.geteuid() or entry.st_mode & 0o077:
            raise ChannelError("Unexpected launch file")
        os.unlink(name, dir_fd=fd)
    directory_identity(directory, fd)
    directory.rmdir()


def record_inodes(fd, inodes):
    if inodes:
        raw = "".join(f"{inode}\n" for inode in sorted(inodes)).encode("ascii")
        if os.write(fd, raw) != len(raw):
            raise ChannelError("Incomplete listener record")


def recorded_inodes(fd):
    raw = os.pread(fd, _PACKET_LIMIT + 1, 0)
    rows = raw.decode("ascii").splitlines()
    if len(raw) > _PACKET_LIMIT or (raw and not raw.endswith(b"\n")) or any(not row.isdecimal() for row in rows):
        raise ChannelError("Invalid listener record")
    return set(rows)


class SupervisedChild(OwnedProcess):
    def __init__(self, *args):
        super().__init__(*args)
        self.signals = set()
        self._attempted = set()

    def _send(self, sig):
        if sig not in self._attempted:
            if super()._send(sig):
                self.signals.add(sig)
            self._attempted.add(sig)


def receipt(fd, trial, child, cause, success):
    if fd < 0 or child is None:
        return
    # Datagram delivery is optional and cannot block shutdown.
    observer = socket.socket(fileno=fd)
    try:
        send(observer, trial, "stopped", supervisor=os.getpid(), pid=child.pid,
             cause=cause, released=success, code=child.process.returncode,
             term_sent=signal.SIGTERM in child.signals, kill_sent=signal.SIGKILL in child.signals)
    except OSError:
        pass
    finally:
        observer.detach()


def supervise(channel, host_fd, trial, observer):
    deadline = time.monotonic() + 5
    options, _ = expect(channel, trial, "start", deadline, host_fd=host_fd)
    path_fields = ("tmp", "root", "executable", "python")
    timing_fields = ("terminate", "kill", "release")
    if (any(not isinstance(options.get(name), str) or not Path(options[name]).is_absolute()
            or "\0" in options[name] for name in path_fields)
            or not isinstance(options.get("config"), str)
            or type(options.get("port")) is not int or not 1 <= options["port"] <= 65535
            or any(type(options.get(name)) not in (float, int) or options[name] < 0
                   for name in (*timing_fields, "deadline"))):
        raise ChannelError("Invalid launch packet")
    limits = tuple(options[name] for name in timing_fields)
    deadline = min(options["deadline"], time.monotonic() + 120)
    if time.monotonic() >= deadline or ready(host_fd):
        raise EOFError
    directory = Path(tempfile.mkdtemp(prefix="comfyui-basalt-", dir=options["tmp"]))
    try:
        dirfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        directory.rmdir()
        raise
    child = None
    journal = None
    gate = None
    exec_status = None
    armed = False
    released = False
    ending = False

    def request_exit(_signum, _frame):
        nonlocal ending
        ending = True

    def capture():
        if child is not None and child.alive():
            try:
                owned = _socket_inodes(Path("/proc") / str(child.pid))
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                return
            if child.alive():
                child._record_listeners({row[0] for row in _listening_sockets() if row[0] in owned})

    def finish(cause):
        nonlocal released
        success = False
        try:
            if child is not None:
                try:
                    capture()
                finally:
                    child.stop(*limits)
            else:
                remove_directory(directory, dirfd)
            released = success = True
        except (BasaltError, OSError, ValueError):
            pass
        receipt(observer, trial, child, cause, success)
        try:
            send(channel, trial, "result", released=success,
                 code=child.process.returncode if child is not None else None)
        except (OSError, ValueError):
            pass
        return success

    signal.signal(signal.SIGTERM, request_exit)
    try:
        send(channel, trial, "directory", path=str(directory), fds=(dirfd,))
        expect(channel, trial, "accept_directory", deadline, host_fd=host_fd)
        journal = private_file(dirfd, "listeners", os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_EXCL)
        write_file(dirfd, "launch.json", options["config"])
        write_file(dirfd, "key", secrets.token_urlsafe(32) + "\n")
        args = [options["executable"], "serve", "--config", str(directory / "launch.json"),
                "--python", options["python"], "--host", LOOPBACK, "--port", str(options["port"]),
                "--lazy", "--api-key-file", str(directory / "key")]
        exec_status, exec_write = os.pipe()
        try:
            reader, gate = os.pipe()
            try:
                process = subprocess.Popen(
                    [sys.executable, "-I", "-B", "-S", "-c", _GATE, str(reader), str(exec_write), *args],
                    cwd=options["root"], env=os.environ.copy(), start_new_session=True,
                    pass_fds=(reader, exec_write), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL)
            finally:
                os.close(reader)
        finally:
            os.close(exec_write)
        try:
            pidfd = os.pidfd_open(process.pid)
        except OSError:
            # The only write end is ours. EOF cancels the still-gated child.
            os.close(gate)
            gate = None
            process.wait(timeout=3)
            raise
        child = SupervisedChild(process, pidfd, directory, options["port"], "")
        child.journal_fd = journal
        child.directory_fd = dirfd
        send(channel, trial, "offer", pid=child.pid, fds=(pidfd,))
        expect(channel, trial, "arm", deadline, host_fd=host_fd)
        if ready(host_fd) or ending:
            raise EOFError
        os.write(gate, b"+")
        armed = True
        os.close(gate)
        gate = None
        channel_fd = channel.fileno()
        poller = _read_poller(host_fd, channel_fd, exec_status)
        events = _poll_readable(poller, math.ceil(max(0, deadline - time.monotonic()) * 1000))
        if host_fd in events or ending:
            raise EOFError
        if exec_status not in events or os.read(exec_status, 1):
            raise ChannelError("Basalt did not exec")
        poller.unregister(exec_status)
        os.close(exec_status)
        exec_status = None
        send(channel, trial, "armed")
        # Socket EOF and host pidfd readiness can arrive separately during exit.
        # An EOF without host exit is also a stop request.
        while True:
            events = _poll_readable(poller, 200)
            if not events and not child._listener_inodes:
                capture()
            if host_fd in events or ending:
                finish("host_exit" if host_fd in events else "supervisor_signal")
                return 0 if released else 1
            if channel_fd in events:
                try:
                    command, _ = receive(channel, trial)
                except EOFError:
                    finish("host_exit" if ready(host_fd, 500) else "channel_closed")
                    return 0 if released else 1
                if command["event"] != "stop":
                    raise ChannelError("Unknown stop operation")
                if finish("stop"):
                    return 0
    except (EOFError, OSError, ValueError, KeyError, subprocess.SubprocessError):
        if gate is not None:
            os.close(gate)
            gate = None
        cause = "host_exit" if ready(host_fd, 100) else "channel_closed" if armed else "cancelled"
        return 0 if finish(cause) else 1
    finally:
        if gate is not None:
            os.close(gate)
        if exec_status is not None:
            os.close(exec_status)
        if child is not None and child.pidfd is not None:
            os.close(child.pidfd)
        if journal is not None:
            os.close(journal)
        os.close(dirfd)


def main():
    channel_fd, host_fd, host_pid, trial, observer = sys.argv[1:]
    # A fresh process owns the only wait for Basalt, even if the host ignores SIGCHLD.
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    try:
        with socket.socket(fileno=int(channel_fd)) as channel:
            check_pidfd(int(host_fd), int(host_pid))
            self_fd = os.pidfd_open(os.getpid())
            try:
                send(channel, trial, "hello", fds=(self_fd,))
            finally:
                os.close(self_fd)
            return supervise(channel, int(host_fd), trial, int(observer))
    except (EOFError, OSError, ValueError, KeyError):
        return 1
