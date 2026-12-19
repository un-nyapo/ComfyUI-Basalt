"""Linux process ownership, launch preparation and termination."""

import errno
import ipaddress
import json
import os
import re
import secrets
import selectors
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from ..config import ServerConfig, absolute_path, strict_json
from ..types import BasaltError, ErrorCode, Mode, ModelSpec

MANAGED_NATIVE_RAM_MIB = 2048
LOOPBACK = "127.0.0.1"
_PYTHON_PROBE_TIMEOUT = 3.0
_PYTHON_PROBE_LIMIT = 16 * 1024
_PYTHON_PROBE = "import json, sys; print(json.dumps([sys.prefix, sys.exec_prefix]))"


@dataclass(frozen=True)
class LaunchPlan:
    root: Path
    executable: Path
    python: Path
    port: int | str
    model_id: str
    config_json: str = field(repr=False)
    files: tuple = field(repr=False)
    environment: tuple = field(repr=False)
    vision: str = "off"
    gpu: int | None = None


def _file_identity(path: Path, label: str, *, execute=False):
    try:
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or not os.access(path, os.X_OK if execute else os.R_OK):
            raise OSError
    except (OSError, ValueError):
        raise BasaltError(ErrorCode.CONFIG, f"Check that {label} exists and is accessible.") from None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _shipped_profiles(root: Path):
    directory = root / "data" / "profiles"
    return tuple((path, _file_identity(path, "a Basalt profile"))
                 for path in sorted(directory.rglob("*")) if path.is_file())


def _child_environment(python: Path) -> tuple:
    environment = os.environ.copy()
    host_python_roots = {
        os.path.realpath(value) for key, value in environment.items()
        if (key == "VIRTUAL_ENV" or key.startswith("CONDA_PREFIX")) and value
    }
    if sys.prefix != sys.base_prefix:
        host_python_roots.add(os.path.realpath(sys.prefix))
    for key in list(environment):
        if key.startswith(("PYTHON", "CONDA_", "_CONDA_")) or key in {
            "VIRTUAL_ENV", "VIRTUAL_ENV_PROMPT", "__PYVENV_LAUNCHER__", "_CE_CONDA", "_CE_M", "PWD",
            "COMFYUI_BASALT_CONFIG", "COMFYUI_BASALT_TEST_CONFIG", "COMFYUI_BASALT_TEST_SOCKET_DIR",
        }:
            environment.pop(key)
    search_path = [
        entry for entry in environment.get("PATH", os.defpath).split(os.pathsep)
        if entry and all(not Path(os.path.realpath(entry)).is_relative_to(root) for root in host_python_roots)
    ]
    environment["PATH"] = os.pathsep.join([str(python.parent), *search_path])
    environment["PYTHONNOUSERSITE"] = "1"
    return tuple(sorted(environment.items()))


def _write_private(path: Path, value: str):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as file:
        file.write(value)


def _probe_python(plan: LaunchPlan, deadline: float) -> bytes:
    deadline = min(deadline, time.monotonic() + _PYTHON_PROBE_TIMEOUT)
    with subprocess.Popen(
        [str(plan.python), "-I", "-B", "-c", _PYTHON_PROBE], cwd=plan.root, env=dict(plan.environment),
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as process:
        try:
            output = bytearray()
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise BasaltError(ErrorCode.DEADLINE, "The dedicated Python verification timed out.")
                    chunk = os.read(process.stdout.fileno(), _PYTHON_PROBE_LIMIT + 1 - len(output))
                    if not chunk:
                        break
                    output.extend(chunk)
                    if len(output) > _PYTHON_PROBE_LIMIT:
                        raise BasaltError(ErrorCode.RESPONSE, "The dedicated Python verification returned too much data.")
            if process.wait(timeout=max(0, deadline - time.monotonic())) != 0:
                raise BasaltError(ErrorCode.CONFIG, "The dedicated Python failed to execute the verification.")
            return bytes(output)
        finally:
            if process.poll() is None:
                process.kill()


def _prefix_identity(value: str) -> tuple[int, int]:
    info = absolute_path(value, "Python environment prefix").stat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("Python prefix is not a directory")
    return info.st_dev, info.st_ino


def _listening_sockets(port: int | None = None):
    """Socket inodes and addresses in the current network namespace."""
    for name in ("tcp", "tcp6"):
        path = Path("/proc/net") / name
        try:
            with path.open(encoding="ascii") as table:
                next(table)
                for line in table:
                    fields = line.split()
                    if fields[3] != "0A":
                        continue
                    address, hex_port = fields[1].split(":")
                    if port is None or int(hex_port, 16) == port:
                        yield fields[9], name, address, int(hex_port, 16)
        except FileNotFoundError:
            if name == "tcp":
                raise


def _process_stat(entry: Path):
    tail = (entry / "stat").read_bytes().rsplit(b")", 1)[1].split()
    return tail[0], int(tail[3]), int(tail[19])  # state, session, start time


def _socket_inodes(process: Path) -> set[str]:
    inodes = set()
    for fd in (process / "fd").iterdir():
        try:
            target = os.readlink(fd)
        except FileNotFoundError:
            continue
        if target.startswith("socket:["):
            inodes.add(target[8:-1])
    return inodes


def _session_active(leader: int) -> bool:
    # A private session lets us observe descendants even after reparenting.
    # Session IDs are never used as signal targets.
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            state, session, _ = _process_stat(entry)
        except (FileNotFoundError, ProcessLookupError):
            continue
        if session == leader and state not in (b"Z", b"X"):
            return True
    return False


def _confirmed_foreign(inodes: set[str], session: int) -> bool:
    """Find a live holder outside the managed session for every candidate socket."""
    pending = inodes.copy()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            state, sid, started = _process_stat(entry)
            if sid == session or state in (b"Z", b"X"):
                continue
            matches = _socket_inodes(entry) & pending
            if not matches:
                continue
            state_after, sid_after, started_after = _process_stat(entry)
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        if (sid_after, started_after) == (sid, started) and state_after not in (b"Z", b"X"):
            pending.difference_update(matches)
            if not pending:
                return True
    return False


@dataclass
class OwnedProcess:
    process: subprocess.Popen = field(repr=False)
    pidfd: int | None = field(repr=False)
    directory: Path
    port: int
    key: str = field(repr=False)
    listener_seen: bool = False
    _listener_inodes: set[str] = field(default_factory=set, init=False, repr=False)
    journal_fd: int | None = field(default=None, init=False, repr=False)
    directory_fd: int | None = field(default=None, init=False, repr=False)

    @property
    def pid(self):
        return self.process.pid

    def alive(self) -> bool:
        return self.process.poll() is None

    def has_seen_listener(self):
        return self.listener_seen

    def _record_listeners(self, inodes):
        if self.journal_fd is not None:
            from .supervisor import record_inodes
            try:
                record_inodes(self.journal_fd, inodes - self._listener_inodes)
            except (OSError, ValueError):
                raise BasaltError(ErrorCode.OWNERSHIP, "Cannot retain Managed listener identities.") from None
        self._listener_inodes.update(inodes)

    def verify_listener(self) -> bool:
        """True only while the live child holds the expected listening socket."""
        if not self.alive():
            return False
        if self.pidfd is None:
            raise BasaltError(ErrorCode.OWNERSHIP, "The managed process handle is unavailable.")
        try:
            sockets = list(_listening_sockets())
            candidates = [item for item in sockets if item[3] == self.port]
            if not candidates:
                return False
            inodes = _socket_inodes(Path("/proc") / str(self.pid))
            owned = [item for item in sockets if item[0] in inodes]
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            # A launcher transitioning through exec/exit can briefly hide its
            # file descriptors. No HTTP follows until ownership can be checked.
            if not self.alive() or not self.listener_seen:
                return False
            raise BasaltError(ErrorCode.OWNERSHIP, "Cannot inspect Basalt's listener.") from None
        except OSError:
            raise BasaltError(ErrorCode.OWNERSHIP, "Cannot inspect Basalt's listener.") from None
        address = ipaddress.IPv4Address(LOOPBACK).packed
        expected_address = f"{int.from_bytes(address, sys.byteorder):08X}"
        if owned:
            if not self.alive():
                return False
            self._record_listeners({item[0] for item in owned})
            self.listener_seen = any(item[3] == self.port for item in owned) or self.listener_seen
            if len(owned) != 1 or owned[0][1:] != ("tcp", expected_address, self.port):
                raise BasaltError(ErrorCode.OWNERSHIP, "Basalt did not create the expected single loopback listener.")
        if candidates and candidates != owned:
            raise BasaltError(ErrorCode.PORT, "The managed port is held by another listener.")
        return bool(owned) and self.alive()

    def verify_connection(self, sock, deadline):
        """Match the accepted TCP socket in the live owned process before POST."""
        local, remote = sock.getsockname(), sock.getpeername()
        if local[0] != LOOPBACK or remote != (LOOPBACK, self.port):
            raise BasaltError(ErrorCode.OWNERSHIP, "Managed connection has an unexpected peer.")
        address = f"{int.from_bytes(ipaddress.IPv4Address(LOOPBACK).packed, sys.byteorder):08X}"
        server = f"{address}:{self.port:04X}"
        client = f"{address}:{local[1]:04X}"
        while time.monotonic() < deadline and self.verify_listener():
            try:
                with Path("/proc/net/tcp").open(encoding="ascii") as table:
                    next(table)
                    matches = {row[9] for line in table if (row := line.split())[1:4] == [server, client, "01"]}
                if matches - {"0"} and matches <= _socket_inodes(Path("/proc") / str(self.pid)):
                    if self.verify_listener():
                        return
            except (OSError, ValueError, IndexError):
                break
            time.sleep(0.01)
        raise BasaltError(ErrorCode.OWNERSHIP, "Could not prove the accepted Managed connection before POST.")

    def _released(self) -> bool:
        if self.journal_fd is not None:
            from .supervisor import recorded_inodes
            self._listener_inodes.update(recorded_inodes(self.journal_fd))
        sockets = set(_listening_sockets())
        if _session_active(self.pid) or self._listener_inodes.intersection(item[0] for item in sockets):
            return False
        candidates = {item for item in sockets if item[3] == self.port}
        if not candidates:
            return True
        # A different inode alone does not identify its holder. Require a live
        # foreign holder and recheck the port so a concurrent rebind is retried.
        return (_confirmed_foreign({item[0] for item in candidates}, self.pid)
                and candidates == set(_listening_sockets(self.port))
                and not _session_active(self.pid))

    def _send(self, sig):
        try:
            signal.pidfd_send_signal(self.pidfd, sig)
        except ProcessLookupError:
            return False
        except OSError:
            raise BasaltError(ErrorCode.STOP, "Cannot signal the owned Basalt child.") from None
        return True

    def stop(self, term_timeout: float, kill_timeout: float, release_timeout: float):
        if self.alive():
            if self.pidfd is None:
                raise BasaltError(ErrorCode.OWNERSHIP, "The child is alive and its signal handle is unavailable.")
            self._send(signal.SIGTERM)
            try:
                self.process.wait(timeout=term_timeout)
            except subprocess.TimeoutExpired:
                self._send(signal.SIGKILL)
                try:
                    self.process.wait(timeout=kill_timeout)
                except subprocess.TimeoutExpired:
                    raise BasaltError(ErrorCode.STOP, "Basalt did not exit after SIGTERM and SIGKILL.") from None

        self.release(release_timeout)

    def release(self, release_timeout):
        deadline = time.monotonic() + release_timeout
        try:
            while not self._released():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise BasaltError(ErrorCode.STOP, "A managed descendant or listener remains, or its release could not be verified.")
                time.sleep(min(0.05, remaining))
            if self.directory_fd is not None:
                from .supervisor import remove_directory
                remove_directory(self.directory, self.directory_fd)
            else:
                try:
                    shutil.rmtree(self.directory)
                except FileNotFoundError:
                    if self.directory.exists():
                        raise
            if self.pidfd is not None:
                os.close(self.pidfd)
                self.pidfd = None
            self.key = ""
        except (OSError, ValueError):
            raise BasaltError(ErrorCode.STOP, "Could not verify shutdown or clean the private launch files.") from None


class ProcessManager:
    def __init__(self, config: ServerConfig):
        self._config = config
        self.test_observer = None

    def _require_managed(self):
        if self._config.mode is not Mode.MANAGED:
            raise BasaltError(ErrorCode.PERMISSION, "External mode has no process privileges.")

    def prepare(self, model: ModelSpec, *, images=False) -> LaunchPlan:
        self._require_managed()
        if sys.platform != "linux" or not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
            raise BasaltError(ErrorCode.UNSUPPORTED, "Managed requires Linux with pidfd support.")
        if (not isinstance(model, ModelSpec) or model.mode is not Mode.MANAGED
                or not isinstance(model.model_id, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", model.model_id
        )):
            raise BasaltError(ErrorCode.CONFIG, "Supply a local model and a valid model_id.")
        vision = model.vision
        if vision == "auto":
            vision = "dynamic" if images else "off"
        if vision not in ("off", "dynamic"):
            raise BasaltError(ErrorCode.UNSUPPORTED, "Managed lazy Vision supports off or dynamic.")
        if images and vision == "off":
            raise BasaltError(ErrorCode.UNSUPPORTED, "Images require Managed dynamic Vision. Check the Loader and Profile Vision setting.")
        try:
            root = absolute_path(self._config.basalt_root, "basalt_root").resolve(strict=True)
            executable = root / "bin" / "basalt"
            # Keep the venv executable pathname, including its final symlink.
            python = absolute_path(self._config.basalt_python, "basalt_python")
            requested_model = absolute_path(model.path, "model path")
            path = requested_model.resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            raise BasaltError(ErrorCode.CONFIG, "Check that the Basalt root and model path exist.") from None
        if not root.is_dir():
            raise BasaltError(ErrorCode.CONFIG, "basalt_root must be an installation directory.")
        if requested_model.suffix.lower() != ".basalt" or path.suffix.lower() != ".basalt":
            raise BasaltError(ErrorCode.CONFIG, "The model must be a .basalt file.")
        files = [
            _file_identity(executable, "bin/basalt", execute=True),
            _file_identity(python, "the dedicated Basalt Python", execute=True),
            _file_identity(path, "the Basalt model"),
        ]
        if model.identity is not None and model.identity != files[-1]:
            raise BasaltError(ErrorCode.CONFLICT, "The selected model changed. Re-evaluate the Loader.")
        if not files[-1][2]:
            raise BasaltError(ErrorCode.CONFIG, "The Basalt model is empty.")
        for venv in (python.parent / "pyvenv.cfg", python.parent.parent / "pyvenv.cfg"):
            if venv.exists():
                files.append((venv, _file_identity(venv, "pyvenv.cfg")))
        # The native launcher executes the Python server from this install.
        # Include its source files so an in-place server update changes the plan.
        server = root / "serve"
        for source in sorted(server.rglob("*")):
            if source.suffix in (".py", ".jinja") and "tests" not in source.relative_to(server).parts:
                files.append((source, _file_identity(source, "an installed Basalt server source")))
        files.extend(_shipped_profiles(root))
        entry = {"model": str(path), "alias": model.model_id, "vision": vision,
                 "ram-reserve-mib": MANAGED_NATIVE_RAM_MIB}
        if model.gpu is not None:
            if type(model.gpu) is not int or model.gpu < 0:
                raise BasaltError(ErrorCode.CONFIG, "gpu must be a non-negative device index.")
            entry["gpu"] = str(model.gpu)
        if model.max_context is not None:
            if type(model.max_context) is not int or model.max_context <= 0:
                raise BasaltError(ErrorCode.CONFIG, "max_context must be a positive integer.")
            entry["max-context"] = model.max_context
        if model.kv is not None:
            if not isinstance(model.kv, str) or not re.fullmatch(r"[a-z0-9]{1,16}", model.kv):
                raise BasaltError(ErrorCode.CONFIG, "kv must be a Basalt KV format name.")
            entry["kv"] = model.kv
        config_json = json.dumps({
            "version": 2,
            "server": {"image-remote-only": True, "totals-file": "off"},
            "models": [entry],
        })
        return LaunchPlan(root, executable, python, self._config.managed_port, model.model_id,
                          config_json, tuple(files), _child_environment(python), vision, model.gpu)

    def port_candidate(self, port: int | str) -> int:
        self._require_managed()
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                probe.bind((LOOPBACK, 0 if port == "auto" else port))
                return probe.getsockname()[1]
        except OSError as error:
            if error.errno == errno.EADDRINUSE:
                raise BasaltError(ErrorCode.PORT, "Managed port is already in use.") from None
            raise BasaltError(ErrorCode.LAUNCH, "Cannot reserve a candidate loopback port.") from None

    def occupied(self, port: int) -> bool:
        self._require_managed()
        try:
            self.port_candidate(port)
        except BasaltError as error:
            if error.code is ErrorCode.PORT:
                return True
            raise
        return False

    def validate_python(self, plan: LaunchPlan, deadline: float):
        self._require_managed()
        try:
            output = _probe_python(plan, deadline)
        except subprocess.TimeoutExpired:
            raise BasaltError(ErrorCode.DEADLINE, "The dedicated Python verification timed out.") from None
        except (OSError, ValueError):
            raise BasaltError(ErrorCode.CONFIG, "Cannot execute the dedicated Basalt Python.") from None
        try:
            prefixes = strict_json(output)
            if not isinstance(prefixes, list) or len(prefixes) != 2 or not all(isinstance(p, str) for p in prefixes):
                raise ValueError
            child = {_prefix_identity(p) for p in prefixes}
            host = {_prefix_identity(p) for p in (sys.prefix, sys.exec_prefix)}
        except (BasaltError, OSError, ValueError, RecursionError):
            raise BasaltError(ErrorCode.RESPONSE, "The dedicated Python returned invalid environment information.") from None
        if child & host:
            raise BasaltError(ErrorCode.CONFIG, "Basalt requires a Python environment separate from the host Python.")

    def spawn(self, plan: LaunchPlan, port: int) -> OwnedProcess:
        self._require_managed()
        if self._config.stop_on_exit:
            from .supervised import SupervisedProcess
            return SupervisedProcess.create(plan, port, self.test_observer)
        try:
            pidfd = os.pidfd_open(os.getpid())
            try:
                signal.pidfd_send_signal(pidfd, 0)
            finally:
                os.close(pidfd)
        except OSError:
            raise BasaltError(ErrorCode.UNSUPPORTED, "Linux pidfd is unavailable in this environment.") from None

        directory = None
        key = secrets.token_urlsafe(32)
        try:
            directory = Path(tempfile.mkdtemp(prefix="comfyui-basalt-")).absolute()
            config_file, key_file = directory / "launch.json", directory / "key"
            _write_private(config_file, plan.config_json)
            _write_private(key_file, key + "\n")
            args = [str(plan.executable), "serve", "--config", str(config_file), "--python", str(plan.python),
                    "--host", LOOPBACK, "--port", str(port), "--lazy", "--api-key-file", str(key_file)]
            process = subprocess.Popen(
                args, cwd=plan.root, env=dict(plan.environment), shell=False, start_new_session=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except (OSError, ValueError):
            if directory is not None:
                try:
                    shutil.rmtree(directory)
                except OSError:
                    raise BasaltError(ErrorCode.STOP, "Failed to clean the private launch files after a launch error.") from None
            raise BasaltError(ErrorCode.LAUNCH, "Could not start Basalt. Check its installation and dedicated Python.") from None
        try:
            pidfd = os.pidfd_open(process.pid)
        except OSError:
            # Keep the direct child and files for observation and reaping.
            # A missing pidfd provides no authority to signal a numeric PID.
            pidfd = None
        return OwnedProcess(process, pidfd, directory, port, key)

    def stop(self, child: OwnedProcess, term_timeout: float, kill_timeout: float, release_timeout: float):
        self._require_managed()
        child.stop(term_timeout, kill_timeout, release_timeout)
