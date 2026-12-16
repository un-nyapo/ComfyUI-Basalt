"""Opt-in local acceptance controls. No ComfyUI HTTP routes or nodes."""

import argparse
import atexit
import json
import logging
import os
import socket
import stat
import struct
import sys
import threading
from dataclasses import asdict
from pathlib import Path

from .config import absolute_path, load_test_model
from .runtime import Runtime, get_runtime
from .types import BasaltError, ErrorCode, Mode

_LOG = logging.getLogger(__name__)
_SOCKET_NAME = "control.sock"
_COMMANDS = ("start", "status", "stop")
_MAX_REPLY = 256 * 1024


def _socket_path() -> Path:
    directory = absolute_path(os.environ.get("COMFYUI_BASALT_TEST_SOCKET_DIR"), "COMFYUI_BASALT_TEST_SOCKET_DIR")
    try:
        info = directory.lstat()
    except OSError:
        raise BasaltError(ErrorCode.CONFIG, "Create the owner-only test socket directory first.") from None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise BasaltError(ErrorCode.CONFIG, "Test socket directory must be owned by this user and have mode 0700.")
    if len(os.fsencode(directory / _SOCKET_NAME)) >= 108:
        raise BasaltError(ErrorCode.CONFIG, "Use a shorter test socket directory path.")
    return directory / _SOCKET_NAME


def _error(error: BasaltError):
    return {"ok": False, "error": error.code.value, "detail": error.message}


def _dispatch(runtime: Runtime, command: str):
    try:
        if command == "status":
            state = runtime.status()
        elif command == "start":
            model = load_test_model() if runtime.config.mode is Mode.MANAGED else None
            state = runtime.ensure_ready(model)
        elif command == "stop":
            state = runtime.stop()
        else:
            raise BasaltError(ErrorCode.PERMISSION, "Use one of the fixed operations: start, status, stop.")
        return {"ok": True, "state": asdict(state)}
    except BasaltError as error:
        return _error(error)


class _TestControl:
    def __init__(self, runtime, path):
        self.runtime = runtime
        self.path = path
        self.closed = threading.Event()
        self.clients = threading.BoundedSemaphore(4)
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        try:
            self.listener.bind(str(path))
        except OSError:
            self.listener.close()
            raise BasaltError(ErrorCode.CONFIG, "Could not create the test socket. Use an empty private directory.") from None
        info = path.lstat()
        self.identity = info.st_ino, info.st_dev
        try:
            path.chmod(0o600)
            self.listener.listen(4)
            self.listener.settimeout(0.2)
            self.thread = threading.Thread(target=self._serve, name="basalt-test-control", daemon=True)
            self.thread.start()
        except (OSError, RuntimeError):
            self.close()
            raise BasaltError(ErrorCode.CONFIG, "Could not start the local test control.") from None

    def _serve(self):
        while not self.closed.is_set():
            try:
                peer, _ = self.listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            if not self.clients.acquire(blocking=False):
                peer.close()
                continue
            thread = threading.Thread(target=self._reply, args=(peer,), daemon=True)
            try:
                thread.start()
            except RuntimeError:
                peer.close()
                self.clients.release()
                return

    def _reply(self, peer):
        try:
            with peer:
                peer.settimeout(1)
                credentials = peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
                _, uid, _ = struct.unpack("3i", credentials)
                if uid != os.geteuid() or self.closed.is_set():
                    return
                data, _, flags, _ = peer.recvmsg(32)
                command = data.decode("ascii", errors="replace") if not flags & socket.MSG_TRUNC else ""
                if self.closed.is_set():
                    return
                result = _dispatch(self.runtime, command)
                reply = (json.dumps(result, ensure_ascii=True) + "\n").encode("ascii")
                if len(reply) > _MAX_REPLY:
                    reply = b'{"ok":false,"error":"invalid_response","detail":"Test reply is too large."}\n'
                peer.sendall(reply)
        except OSError:
            pass
        finally:
            self.clients.release()

    def close(self):
        self.closed.set()
        self.listener.close()
        try:
            info = self.path.lstat()
            if (info.st_ino, info.st_dev) == self.identity and stat.S_ISSOCK(info.st_mode):
                self.path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            _LOG.error("B-1 test socket cleanup failed. Inspect the private test directory.")


def _enable_observer(runtime, directory):
    path = directory / "supervisor.sock"
    if runtime.config.mode is not Mode.MANAGED or not runtime.config.stop_on_exit or not path.exists():
        return
    info = path.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise BasaltError(ErrorCode.CONFIG, "Supervisor evidence socket must be owner-only.")
    observer = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        observer.connect(str(path))
    except OSError:
        observer.close()
        raise BasaltError(ErrorCode.CONFIG, "Could not connect to the supervisor evidence socket.") from None
    runtime._processes.test_observer = observer
    atexit.register(observer.close)


def enable_comfy_test_control():
    """Called by ComfyUI's package import only with the explicit test flag."""
    try:
        path = _socket_path()
        runtime = get_runtime()
        _enable_observer(runtime, path.parent)
        control = _TestControl(runtime, path)
    except BasaltError as error:
        _LOG.error("B-1 test control: %s", error)
        return
    atexit.register(control.close)
    _LOG.info("B-1 owner-only local test control is listening.")


def _send(command):
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
            client.settimeout(160)
            client.connect(str(_socket_path()))
            client.sendall(command.encode("ascii"))
            data, _, flags, _ = client.recvmsg(_MAX_REPLY)
        if not data or flags & socket.MSG_TRUNC:
            raise ValueError
        result = json.loads(data)
    except BasaltError as error:
        result = _error(error)
    except (OSError, ValueError):
        result = _error(BasaltError(ErrorCode.UNREACHABLE, "Check the isolated ComfyUI test process and socket."))
    print(json.dumps(result), flush=True)
    return 0 if result["ok"] else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description="B-1 local acceptance controls")
    subcommands = parser.add_subparsers(dest="entry", required=True)
    subcommands.add_parser("standalone", help="read fixed commands from stdin in a standalone Python host")
    client = subcommands.add_parser("send", help="send a fixed command to the isolated ComfyUI test host")
    client.add_argument("command", choices=_COMMANDS)
    args = parser.parse_args(argv)
    if args.entry == "send":
        return _send(args.command)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        runtime = get_runtime()
        if os.environ.get("COMFYUI_BASALT_TEST_SOCKET_DIR"):
            _enable_observer(runtime, _socket_path().parent)
        for line in sys.stdin:
            print(json.dumps(_dispatch(runtime, line.strip())), flush=True)
    except KeyboardInterrupt:
        return 0
    except BasaltError as error:
        print(json.dumps(_error(error)), flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
