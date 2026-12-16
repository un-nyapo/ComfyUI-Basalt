"""Run isolated real hosts through the existing B-1 test entry points."""

import http.client
import json
import os
import re
import secrets
import select
import selectors
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

from basalt_bridge.config import ServerConfig, read_settings
from basalt_bridge.integration.process import ProcessManager
from basalt_bridge.types import ModelSpec

from . import evidence, linux

ROOT = Path(__file__).resolve().parents[2]


class Failed(Exception):
    pass


class Held(Exception):
    pass


def require(condition, message):
    if not condition:
        raise Failed(message)


def confirm(message, word):
    if not sys.stdin.isatty():
        return False
    try:
        return input(f"{message}\n続行する場合は {word} と入力: ").strip() == word
    except EOFError:
        return False


def private_json(path, content):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(content, stream)
    return path


def settings(path):
    data = read_settings(path, "acceptance settings")
    required = {"basalt_root", "basalt_python", "comfy_root", "comfy_python", "model"}
    optional = {"comfy_port", "basalt_port", "launch_form", "comfy_flags", "frontend_root",
                "model_revision", "expected_sha", "gpu", "max_context", "kv", "model_id",
                "min_available_mib", "systemd_unit"}
    if not (required | {"model_id"}) <= data.keys() or data.keys() - required - optional:
        raise Held("設定の必須項目・項目名を確認してください")
    for field in required | ({"frontend_root"} & data.keys()):
        value = data[field]
        if not isinstance(value, str) or not Path(value).is_absolute() or any(c in value for c in ("\0", "\r", "\n")):
            raise Held(f"{field} に絶対パスを指定してください")
    for field in ("basalt_root", "comfy_root", "frontend_root"):
        if field in data:
            data[field] = str(Path(data[field]).resolve(strict=True))
            if not Path(data[field]).is_dir():
                raise Held(f"{field} をディレクトリにしてください")
    for field in ("basalt_python", "comfy_python"):
        if not Path(data[field]).is_file() or not os.access(data[field], os.X_OK):
            raise Held(f"{field} に実行可能な Python を指定してください")
    if not (Path(data["comfy_root"]) / "main.py").is_file():
        raise Held("comfy_root に ComfyUI の main.py が必要です")
    for field in ("comfy_port", "basalt_port"):
        port = data.setdefault(field, "auto")
        if port != "auto" and (type(port) is not int or not 1 <= port <= 65535):
            raise Held(f"{field} に auto または 1〜65535 を指定してください")
    if data["comfy_port"] == data["basalt_port"] != "auto":
        raise Held("ComfyUI と Basalt の固定ポートは異なる値にしてください")
    form = data.setdefault("launch_form", "cli")
    if form not in ("cli", "systemd", "wrapper"):
        raise Held("launch_form は cli、systemd、wrapper のいずれかです")
    if form == "systemd" and not re.fullmatch(r"b1-[A-Za-z0-9_.-]+\.service", str(data.get("systemd_unit", ""))):
        raise Held("systemd_unit に試験専用の b1-*.service を指定してください")
    flags = data.setdefault("comfy_flags", [])
    supported = {"--cpu", "--lowvram", "--novram", "--normalvram", "--highvram",
                 "--disable-smart-memory", "--disable-dynamic-vram"}
    if not isinstance(flags, list) or any(not isinstance(flag, str) or flag not in supported for flag in flags):
        raise Held("comfy_flags には設定例にある ComfyUI のフラグだけを指定してください")
    if "expected_sha" in data and not re.fullmatch("[0-9a-f]{40}", str(data["expected_sha"])):
        raise Held("expected_sha に40桁のコミットSHAを指定してください")
    if "model_revision" in data and (not isinstance(data["model_revision"], str)
                                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,99}", data["model_revision"])):
        raise Held("model_revision に共有用の配布版・リビジョンを指定してください")
    ram = data.setdefault("min_available_mib", 2048)
    if type(ram) is not int or ram < 0:
        raise Held("min_available_mib に0以上の整数を指定してください")
    controller = ProcessManager(ServerConfig(basalt_root=data["basalt_root"],
                                                basalt_python=data["basalt_python"]))
    controller.prepare(ModelSpec(data["model_id"], data["model"], data.get("gpu"),
                                 data.get("max_context"), data.get("kv")))
    return data


def http_get(port, route, *, json_limit=0):
    """Only call for an already verified trial listener. Never retain HTTP bodies."""
    conn = http.client.HTTPConnection(linux.LOOPBACK, port, timeout=2)
    try:
        conn.request("GET", route)
        response = conn.getresponse()
        value = None
        if response.status in (200, 503) and json_limit:
            if response.length is not None and response.length > json_limit:
                return response.status, None
            raw = bytearray()
            deadline = time.monotonic() + 5
            while len(raw) <= json_limit and time.monotonic() < deadline:
                chunk = response.read1(min(65536, json_limit + 1 - len(raw)))
                if not chunk:
                    value = json.loads(raw)
                    break
                raw.extend(chunk)
        return response.status, value
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        return None, None
    finally:
        conn.close()


def reply_fields(result, model_id):
    if not isinstance(result, dict) or type(result.get("ok")) is not bool:
        raise Failed("試験入口の応答形式が不正です")
    out = {"ok": result["ok"]}
    if not result["ok"]:
        out["error"] = result.get("error") if result.get("error") in evidence._ERRORS else "other"
        return out
    state = result.get("state")
    if not isinstance(state, dict):
        raise Failed("試験入口に Runtime 状態がありません")
    out["state"] = {
        **{k: state[k] for k in ("pid", "port", "generation") if type(state.get(k)) is int},
        "phase": state.get("phase") if state.get("phase") in {
            "Stopped", "Starting", "Ready", "Stopping", "Disconnected", "Connecting", "Unknown", "Error"
        } else None,
        "mode": state.get("mode") if state.get("mode") in ("managed", "external") else None,
        "selected": model_id if state.get("selected") == model_id else None,
        "error": state.get("error") if state.get("error") in evidence._ERRORS else None,
        "external_sleep": state.get("external_sleep") if type(state.get("external_sleep")) is bool else None,
        "models": [{"model_id": model_id,
                    "phase": row.get("phase") if row.get("phase") in (
                        "Registering", "Unloaded", "Loading", "Awake", "Asleep", "Unknown", "Error") else None,
                    **{k: row.get(k) if type(row.get(k)) is bool else None for k in ("loaded", "loading", "asleep")}}
                   for row in state.get("models", []) if row.get("model_id") == model_id],
    }
    return out


def child_environment(home):
    # Use the installed interpreters and GPU libraries. Keep user data and caches private.
    prefixes = ("CUDA_", "HIP_", "ROCR_", "HSA_", "NVIDIA_", "ONEAPI_", "ZE_", "SYCL_", "LC_")
    exact = {"PATH", "LANG", "LD_LIBRARY_PATH", "CUDA_HOME", "CUDA_PATH", "ROCM_PATH",
             "SSL_CERT_FILE", "SSL_CERT_DIR"}
    env = {key: value for key, value in os.environ.items() if key in exact or key.startswith(prefixes)}
    env.update(HOME=str(home), XDG_CACHE_HOME=str(home / "cache"), XDG_CONFIG_HOME=str(home / "config"),
               XDG_DATA_HOME=str(home / "data"), XDG_STATE_HOME=str(home / "state"), PYTHONNOUSERSITE="1")
    return env


def peer(client):
    return struct.unpack("3i", client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))


class Trial:
    def __init__(self, run, directory, *, comfy=True, ipc=True, port=None, server=None, model=None):
        self.run = run
        self.conf = run.conf
        self.directory = directory
        self.comfy = comfy
        self.ipc = ipc and comfy
        self.port = port
        self.socket = directory / "i" / "control.sock"
        self.tmp = directory / "tmp"
        self.raw_log = directory / "private.log"
        self.raw_log.touch(mode=0o600, exist_ok=False)
        for path in (self.socket.parent, self.tmp):
            path.mkdir(mode=0o700)
        self.env = {**run.env, "TMPDIR": str(self.tmp)}
        self.server = server if server is not None else {
            "mode": "managed", "basalt_root": self.conf["basalt_root"], "basalt_python": self.conf["basalt_python"],
            "managed_port": self.conf["basalt_port"], "stop_on_exit": True,
        }
        self.model = dict(model if model is not None else run.model)
        self.env["COMFYUI_BASALT_CONFIG"] = str(private_json(directory / "server.json", self.server))
        self.env["COMFYUI_BASALT_TEST_CONFIG"] = str(private_json(directory / "model.json", self.model))
        self.supervised = self.server["mode"] == "managed" and self.server.get("stop_on_exit", True)
        self.observer = None
        self.supervisor = None
        self.supervisor_handle = None
        self.supervisor_compute_gpu = None
        self.supervisor_gpu_device = None
        if self.ipc or (not self.comfy and self.supervised):
            self.env["COMFYUI_BASALT_TEST_SOCKET_DIR"] = str(self.socket.parent)
        self.plugin = None
        self.script = None
        self.process = None
        self.host = None
        self.host_handle = None
        self.child = None
        self.child_handle = None
        self.child_listeners = []
        self.child_members = []
        self.host_listener_inodes = set()
        self.host_members = []
        self.manual = False
        self.started = None
        self.control_started = False

    def arguments(self):
        python = self.conf["comfy_python"]
        if not self.comfy:
            return [python, "-B", "-s", "-m", "basalt_bridge.testing", "standalone"]
        source = Path(self.conf["comfy_root"])
        self.script = self.directory / "main.py"
        # ComfyUI resolves its implicit extra_model_paths.yaml alongside main.py.
        # Copy this entry file only. Import the rest from the installed source tree.
        shutil.copyfile(source / "main.py", self.script)
        self.env["PYTHONPATH"] = str(source)
        base = self.directory / "comfy"
        custom = base / "custom_nodes"
        custom.mkdir(parents=True)
        self.plugin = custom / "ComfyUI-Basalt"
        self.plugin.symlink_to(ROOT, target_is_directory=True)
        self.port = self.port or self.run.available("comfy_port")
        args = [python, "-B", "-s", str(self.script), "--base-directory", str(base),
                "--listen", linux.LOOPBACK, "--port", str(self.port), "--disable-auto-launch",
                *self.conf["comfy_flags"]]
        if "frontend_root" in self.conf:
            args += ["--front-end-root", self.conf["frontend_root"]]
        return args

    def start(self, *, manual=False):
        self.manual = manual
        if self.supervised and (self.ipc or not self.comfy):
            self.observer = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            self.observer.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
            self.observer.setblocking(False)
            path = self.socket.with_name("supervisor.sock")
            self.observer.bind(str(path))
            path.chmod(0o600)
        args = self.arguments()
        self.run.event("host_launch", trial=self.directory.name, port=self.port,
                       host="comfyui" if self.comfy else "standalone", manual=manual)
        self.started = time.monotonic()
        if manual:
            launcher = self.directory / "launch.sh"
            # Preserve the ComfyUI PID as the main process of the dedicated unit or wrapper.
            command = shlex.join(["env", "-i", *(f"{k}={v}" for k, v in self.env.items()), *args])
            launcher.write_text("#!/bin/sh\numask 077\ncd " + shlex.quote(str(self.directory)) +
                                " || exit 1\nexec " + command + " >>" + shlex.quote(str(self.raw_log)) + " 2>&1\n")
            launcher.chmod(0o700)
            print(f"試験専用の起動入口 {launcher}\nポート {self.port}", flush=True)
            if self.conf["launch_form"] == "systemd":
                print(f"試験専用 user ユニット {self.conf['systemd_unit']} の ExecStart に上記を指定し、"
                      "普段と同じ停止方針で起動してください。", flush=True)
            else:
                print("専用ラッパーの ComfyUI 起動先として上記を指定してください。", flush=True)
            if not confirm("試験専用の起動を済ませてください。", "ready"):
                raise Held("試験用の起動の確認待ちです")
        else:
            with self.raw_log.open("ab") as log:
                self.process = subprocess.Popen(
                    args, cwd=self.directory if self.comfy else ROOT, env=self.env, start_new_session=True,
                    stdin=subprocess.DEVNULL if self.comfy else subprocess.PIPE,
                    stdout=log if self.comfy else subprocess.PIPE, stderr=log,
                )
            self.host = linux.proc(self.process.pid)
            if self.host and self.host.ppid == os.getpid() and self.host.session == self.process.pid:
                try:
                    self.host_handle = linux.Owned(self.host)
                except ProcessLookupError:
                    require(False, "試験ホストが開始時に終了しました")
            require(self.host_handle is not None, "試験ホストを所有確認できません")
        if self.comfy:
            require(linux.wait_for(self.listening, 90), "試験 ComfyUI の待受を所有確認できません")
            self.run.event("host_listening", trial=self.directory.name,
                           seconds=round(time.monotonic() - self.started, 3))

    def listening(self):
        if self.process and self.process.poll() is not None:
            raise Failed("ComfyUI が待受を開始する前に終了しました")
        contenders = [row for row in linux.tcp() if row["port"] == self.port]
        if len(contenders) != 1 or contenders[0]["address"] != linux.LOOPBACK:
            return False
        inode = contenders[0]["inode"]
        if self.host is None and self.manual:
            for row in linux.processes():
                args = linux.argv(row.pid)
                if (row.uid == os.geteuid() and str(self.script) in args[:6]
                        and inode in (linux.sockets(row) or ())):
                    self.host = row
                    break
        if not self.host or inode not in (linux.sockets(self.host) or ()):
            return False
        self.host_listener_inodes.add(inode)
        return True

    def connect(self):
        client = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        try:
            client.settimeout(160)
            client.connect(str(self.socket))
            pid, uid, _ = peer(client)
            if self.host is None or pid != self.host.pid or uid != os.geteuid() or not linux.same(self.host):
                raise Failed("試験ソケットの相手を所有確認できません")
            self.control_started = True
            return client
        except BaseException:
            client.close()
            raise

    def ask_raw(self, operation):
        if self.comfy:
            with self.connect() as client:
                client.sendall(operation.encode("ascii"))
                data, _, flags, _ = client.recvmsg(256 * 1024)
                require(not flags & socket.MSG_TRUNC, "試験ソケット応答が長すぎます")
        else:
            stdin, stdout = self.process.stdin, self.process.stdout
            stdin.write((operation + "\n").encode("ascii"))
            stdin.flush()
            data = bytearray()
            deadline = time.monotonic() + 160
            with selectors.DefaultSelector() as selector:
                selector.register(stdout, selectors.EVENT_READ)
                while b"\n" not in data:
                    if not selector.select(max(0, deadline - time.monotonic())):
                        raise Failed("単体 Python の応答期限を超えました")
                    part = os.read(stdout.fileno(), 8192)
                    require(part and len(data) + len(part) <= 256 * 1024, "単体 Python の応答が欠落または過大です")
                    data.extend(part)
        return reply_fields(json.loads(data), self.conf["model_id"])

    def ask(self, operation):
        started = time.monotonic()
        result = self.ask_raw(operation)
        self.run.event("runtime_" + operation, trial=self.directory.name, reply=result,
                       seconds=round(time.monotonic() - started, 3))
        return result

    def get(self, route, limit=0):
        require(self.listening(), "ComfyUI HTTP の相手を所有確認できません")
        return http_get(self.port, route, json_limit=limit)

    def launch_dirs(self):
        return sorted(path for path in self.tmp.glob("comfyui-basalt-*") if path.is_dir() and not path.is_symlink())

    def track_child(self, pid=None, port=None):
        if self.child or not self.host or not linux.same(self.host):
            return self.child
        rows = linux.processes()
        by_pid = {row.pid: row for row in rows}
        for row in rows:
            if ((pid is not None and row.pid != pid) or row.session != row.pid
                    or row.uid != os.geteuid() or row.executable is None):
                continue
            supervisor = by_pid.get(row.ppid) if self.supervised else None
            if self.supervised:
                if not self.is_supervisor(supervisor):
                    continue
                args_supervisor = linux.argv(supervisor.pid)
                if len(args_supervisor) < 2 or not re.fullmatch("[0-9a-f]{32}", args_supervisor[-2]):
                    continue
            elif row.ppid != self.host.pid:
                continue
            args = linux.argv(row.pid)
            directories = self.launch_dirs()
            sockets = linux.owned_listeners([row], (port,) if port else ())
            if port is not None and not any(row.pid in item["owners"] and item["port"] == port for item in sockets):
                continue
            has_launch_args = any(str(path / "key") in args and str(path / "launch.json") in args
                                  for path in directories)
            if not has_launch_args and not (pid is not None and port is not None and len(directories) == 1
                                            and all((directories[0] / name).is_file()
                                                    for name in ("key", "launch.json"))):
                continue
            try:
                handle = linux.Owned(row)
                try:
                    supervisor_handle = linux.Owned(supervisor) if supervisor else None
                except ProcessLookupError:
                    handle.close()
                    continue
            except ProcessLookupError:
                continue
            self.child, self.child_handle = row, handle
            self.supervisor, self.supervisor_handle = supervisor, supervisor_handle
            self.supervisor_trial = args_supervisor[-2] if supervisor else None
            self.child_listeners = [item for item in sockets if row.pid in item["owners"]]
            self.child_members = linux.family(rows, [row])
            return row
        return None

    def is_supervisor(self, row):
        if (row is None or self.host is None or row.ppid != self.host.pid or row.session != row.pid
                or row.uid != os.geteuid() or row.executable != self.host.executable):
            return False
        return any("from basalt_bridge.integration.supervisor import main" in arg
                   for arg in linux.argv(row.pid)[:6])

    def active_supervisors(self):
        return [row.pid for row in linux.processes() if self.is_supervisor(row)]

    def supervisor_result(self):
        if self.observer is None or self.supervisor is None or self.child is None:
            return None
        size = struct.calcsize("3i")
        while True:
            try:
                raw, ancillary, flags, _ = self.observer.recvmsg(4096, socket.CMSG_SPACE(size))
            except BlockingIOError:
                return None
            if flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC):
                continue
            creds = [struct.unpack("3i", data) for level, kind, data in ancillary
                     if (level, kind) == (socket.SOL_SOCKET, socket.SCM_CREDENTIALS) and len(data) == size]
            if len(creds) != 1 or creds[0][:2] != (self.supervisor.pid, os.geteuid()):
                continue
            try:
                record = json.loads(raw)
            except ValueError:
                continue
            trial = getattr(self, "supervisor_trial", None)
            if (not isinstance(record, dict) or record.get("event") != "stopped"
                    or record.get("supervisor") != self.supervisor.pid or record.get("pid") != self.child.pid
                    or not trial or record.get("trial") != trial
                    or record.get("cause") not in ("stop", "host_exit", "supervisor_signal", "channel_closed", "cancelled")
                    or type(record.get("released")) is not bool or type(record.get("code")) is not int
                    or type(record.get("term_sent")) is not bool or type(record.get("kill_sent")) is not bool):
                continue
            return {key: record[key] for key in ("supervisor", "pid", "cause", "released", "code", "term_sent", "kill_sent")}

    def auto_recovered(self, timeout=35, *, causes=("host_exit",)):
        if self.supervisor_handle is None:
            return False
        result = linux.wait_for(self.supervisor_result, timeout)
        self.run.event("supervisor_recovery", trial=self.directory.name, result=result)
        return bool(result and result["cause"] in causes and result["released"] and result["term_sent"] and
                    linux.wait_for(self.supervisor_gone, 3) and self.child_gone() and not self.launch_dirs())

    def supervisor_gone(self):
        if self.supervisor_handle is None:
            return False
        poller = select.poll()
        poller.register(self.supervisor_handle.fd, select.POLLIN)
        return any(mask & (select.POLLIN | select.POLLHUP) for _, mask in poller.poll(0))

    def snapshot(self, label, *, memory=True):
        rows = linux.processes()
        roots = [row for row in (self.host, self.supervisor, self.child) if row is not None]
        observed = linux.family(rows, roots)
        if self.host and linux.same(self.host) and not self.manual:
            self.host_members = [row for row in linux.family(rows, [self.host]) if row.session == self.host.session]
        if self.child and linux.same(self.child):
            self.child_members = linux.family(rows, [self.child])
        seen = {row.pid for row in observed}
        for row in self.host_members + self.child_members:
            if row.pid not in seen and linux.same(row):
                observed.append(row)
                seen.add(row.pid)
        ports = {row["port"] for row in self.child_listeners}
        if self.port:
            ports.add(self.port)
        data = {"trial": self.directory.name, "label": label, "processes": linux.records(observed),
                "roots": linux.records(roots), "tcp": linux.owned_listeners(observed, ports, all_owners=rows),
                "unix_inodes": linux.unix(self.socket), "socket_path_exists": self.socket.exists(),
                "launch_directories": len(self.launch_dirs()), "exit_code": self.exit_code()}
        if memory:
            data["memory"] = evidence.memory({row.pid for row in observed})
            if self.supervisor:
                sample = data["memory"]["compute_mib"]
                data["supervisor_compute_gpu"] = None if sample is None else any(
                    int(item["pid"]) == self.supervisor.pid for item in sample)
                if linux.same(self.supervisor) and self.supervisor_compute_gpu is not True and sample is not None:
                    self.supervisor_compute_gpu = data["supervisor_compute_gpu"]
                if linux.same(self.supervisor):
                    try:
                        entries = (Path("/proc") / str(self.supervisor.pid) / "fd").iterdir()
                        device = any(os.readlink(entry).startswith(("/dev/nvidia", "/dev/dri/", "/dev/kfd"))
                                     for entry in entries)
                        if linux.same(self.supervisor) and self.supervisor_gpu_device is not True:
                            self.supervisor_gpu_device = device
                    except OSError:
                        pass
                data["supervisor_gpu_device"] = self.supervisor_gpu_device
                try:
                    status = (Path("/proc") / str(self.supervisor.pid) / "status").read_text().splitlines()
                    data["supervisor_rss_kib"] = next((int(line.split()[1]) for line in status
                                                       if line.startswith("VmRSS:")), None)
                except OSError:
                    data["supervisor_rss_kib"] = None
        self.run.event("observation", **data)
        return data

    def logs(self):
        return evidence.log_tail(self.raw_log, plugin=self.plugin)

    def exit_code(self):
        if self.process:
            return self.process.poll()
        return None

    def child_gone(self):
        if self.child is None:
            return False
        rows = linux.processes()
        inodes = {item["inode"] for item in self.child_listeners}
        return (not linux.family(rows, [self.child]) and not any(linux.same(row) for row in self.child_members)
                and not any(item["inode"] in inodes for item in linux.tcp()))

    def host_alive(self):
        if self.host_handle:
            return not self.host_handle.exited()
        if self.process:
            return self.exit_code() is None
        return linux.same(self.host) if self.host else None

    def host_gone(self):
        return self.host_alive() is False

    def host_reaped(self):
        # A pidfd exit notification and Popen's wait status can arrive in separate polls.
        return self.host_gone() and self.exit_code() is not None

    def host_session_remaining(self):
        if not self.host or self.manual:
            return []
        return linux.records(row for row in linux.processes()
                             if row.session == self.host.session and row.generation != self.host.generation)

    def socket_path_exists(self):
        try:
            self.socket.lstat()
        except FileNotFoundError:
            return False
        return True

    def observe_host_exit(self, label):
        errors = {}

        def observe(name, probe):
            try:
                return probe()
            except (OSError, ValueError) as error:
                errors[name] = {"type": type(error).__name__, "errno": getattr(error, "errno", None)}
                return None

        def listeners():
            child_inodes = {row["inode"] for row in self.child_listeners}
            return [{**row, "recorded_host": row["inode"] in self.host_listener_inodes,
                     "recorded_basalt": row["inode"] in child_inodes}
                    for row in linux.tcp() if row["port"] == self.port
                    or row["inode"] in self.host_listener_inodes or row["inode"] in child_inodes]

        def current_process(identity):
            row = linux.proc(identity.pid) if identity else None
            return linux.records([row])[0] if row and row.generation == identity.generation else None

        data = {
            "pid": self.host.pid if self.host else None,
            "host_process": observe("host_process", lambda: current_process(self.host)),
            "host_alive": observe("host_alive", self.host_alive),
            "exit_code": observe("exit_code", self.exit_code),
            "same_session_processes": observe("same_session_processes", self.host_session_remaining),
            "tcp_listeners": observe("tcp_listeners", listeners),
            "unix_inodes": observe("unix_inodes", lambda: linux.unix(self.socket)),
            "socket_path_exists": observe("socket_path_exists", self.socket_path_exists),
            "launch_directories": observe("launch_directories", lambda: len(self.launch_dirs())),
            "supervisor_pid": self.supervisor.pid if self.supervisor else None,
            "supervisor_alive": observe("supervisor_alive", lambda: not self.supervisor_gone())
            if self.supervisor_handle else None,
            "basalt_pid": self.child.pid if self.child else None,
            "basalt_process": observe("basalt_process", lambda: current_process(self.child)),
            "basalt_alive": observe("basalt_alive", lambda: not self.child_handle.exited()) if self.child_handle else None,
            "errors": errors,
        }
        self.run.event("host_exit_observation", trial=self.directory.name, label=label, **data)
        return data

    def host_released(self):
        # Normal-exit checks still require release of the trial host's active resources.
        if not self.host_gone() or (self.process and self.exit_code() is None):
            return False
        return (not self.host_session_remaining() and not linux.unix(self.socket) and not any(
            row["inode"] in self.host_listener_inodes for row in linux.tcp()))

    def checked_signal(self, sig):
        if not self.host_handle:
            return False
        args = linux.argv(self.host.pid)
        expected = str(self.script) if self.comfy else "basalt_bridge.testing"
        return expected in args[:6] and self.host_handle.send(sig, exact=True)

    def recover(self):
        # Signal only a pinned, revalidated Basalt. A failed listener observation
        # must not prevent this step, and a listener never authorizes a signal.
        sent = False
        failure = None
        try:
            if self.child_handle:
                sent = self.child_handle.send(signal.SIGTERM, exact=True)
        except (OSError, ValueError) as error:
            failure = type(error).__name__
        self.run.event("recovery_signal", trial=self.directory.name, signal="SIGTERM",
                       pid=self.child.pid, sent=sent, error=failure)
        try:
            released = bool(linux.wait_for(self.child_gone, 25) if sent else self.child_gone())
        except (OSError, ValueError) as error:
            released = False
            failure = type(error).__name__
        self.run.event("recovery_result", trial=self.directory.name, released=released, error=failure)
        return released

    def cleanup(self):
        if self.host and linux.same(self.host):
            try:
                if self.server["mode"] == "managed":
                    self.track_child()
                    if self.comfy and self.ipc and self.control_started:
                        self.ask("stop")
            except (OSError, ValueError, Failed) as error:
                self.run.event("cleanup_control_unavailable", trial=self.directory.name, error=type(error).__name__)
            if self.process:
                try:
                    if self.comfy:
                        sent = self.checked_signal(signal.SIGINT)
                    else:
                        self.process.stdin.close()
                        if not linux.wait_for(self.host_reaped, 1):
                            self.checked_signal(signal.SIGINT)
                        sent = True
                    if sent:
                        linux.wait_for(self.host_reaped, 25)
                except (OSError, ValueError) as error:
                    self.run.event("cleanup_host_wait_error", trial=self.directory.name, error=type(error).__name__)
            else:
                self.run.event("cleanup_manual_stop_required", trial=self.directory.name)
        if not self.host and not (self.process or self.manual):
            return not self.launch_dirs()
        before = self.observe_host_exit("before_cleanup")
        exited = before["host_alive"] is False or (
            before["host_alive"] is None and self.process and before["exit_code"] is not None)
        if not exited:
            self.run.event("cleanup_host_exit_unconfirmed", trial=self.directory.name)
            return False

        # Parent exit is sufficient to consider recovery of its pinned Basalt.
        # Other residuals only affect whether the whole trial can be released.
        if self.supervisor_handle and not linux.wait_for(self.supervisor_gone, 25):
            self.run.event("supervisor_cleanup_unconfirmed", trial=self.directory.name)
            child_released = False
        else:
            child_released = self.recover() if self.child else not self.launch_dirs()
        after = self.observe_host_exit("after_cleanup")
        return (child_released and (not self.child_handle or after["basalt_alive"] is False)
                and not after["errors"] and after["host_alive"] is False
                and (not self.process or after["exit_code"] is not None)
                and not after["same_session_processes"] and not after["unix_inodes"]
                and not any(row["recorded_host"] for row in after["tcp_listeners"]))

    def close(self):
        if self.process:
            for stream in (self.process.stdin, self.process.stdout):
                if stream:
                    stream.close()
        if self.observer:
            self.observer.close()
        for handle in (self.host_handle, self.child_handle, self.supervisor_handle):
            if handle:
                handle.close()
