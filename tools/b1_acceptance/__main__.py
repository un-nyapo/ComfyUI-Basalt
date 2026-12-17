"""python -B -m tools.b1_acceptance --help"""

import argparse
import contextlib
import json
import os
import re
import shutil
import subprocess
import signal
import sys
import tempfile
import time
from pathlib import Path

from . import evidence, linux
from .checks import CHECKS, startup_sigterm
from .trial import ROOT, Failed, Held, Trial, child_environment, confirm, settings

from basalt_bridge.types import BasaltError

_PYTHON_INFO = """
import importlib.metadata as metadata
import json
import sys
from pathlib import Path
info = {"python": sys.version.split()[0], "prefix": [sys.prefix, sys.exec_prefix]}
for package in ("comfyui-frontend-package", "torch"):
    try:
        info[package] = metadata.version(package)
        if package == "torch":
            path = metadata.distribution(package).locate_file("torch/version.py")
            import ast
            for node in ast.parse(Path(path).read_text()).body:
                if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", None) == "cuda":
                    info["torch_cuda"] = ast.literal_eval(node.value)
                elif isinstance(node, ast.Assign) and any(getattr(target, "id", None) == "cuda" for target in node.targets):
                    info["torch_cuda"] = ast.literal_eval(node.value)
    except (metadata.PackageNotFoundError, OSError, ValueError, SyntaxError):
        pass
print(json.dumps(info))
"""


def python_info(executable, env):
    raw = evidence.command([executable, "-I", "-B", "-c", _PYTHON_INFO], env=env)
    try:
        info = json.loads(raw or "")
        prefixes = [Path(value).stat() for value in info.pop("prefix")]
        identities = {(item.st_dev, item.st_ino) for item in prefixes}
        return {key: evidence.version(info.get(key)) for key in (
            "python", "torch", "torch_cuda", "comfyui-frontend-package"
        )}, identities
    except (ValueError, KeyError, TypeError, OSError):
        raise Held("指定された Python の版・環境情報を取得できません") from None


class Run:
    def __init__(self, report, workspace):
        self.workspace = workspace
        self.report = report
        self.conf = None
        self.gentoo = False
        self.interactive = sys.stdin.isatty()
        self.events = []
        self.trial_number = 0
        self.current = None
        self.cleanup_blocked = False
        home = workspace / "home"
        home.mkdir()
        self.env = child_environment(home)

    def services(self):
        return linux.related(Path(self.conf["basalt_root"]), Path(self.conf["comfy_root"]), linux.processes())

    def event(self, kind, **data):
        self.events.append({"at": evidence.now(), "event": kind, **data})
        self.report.write(f"{self.current}.json", self.events)

    def available(self, name):
        port = self.conf[name]
        try:
            return linux.loopback_candidate(0 if port == "auto" else port)
        except OSError:
            if self.current:
                rows = linux.owned_listeners([], (port,), all_owners=linux.processes())
                self.event("port_unavailable", port=port, listeners=rows)
            raise Held("試験用ポートを確保できません") from None

    def preflight(self, path, *, live_run):
        release = Path("/etc/gentoo-release")
        release_text = release.read_text()[:1024].strip() if release.is_file() else ""
        self.gentoo = bool(re.match(r"Gentoo(?: Base System)?\b", release_text)
                           and re.fullmatch(r"[A-Za-z0-9 .+_()-]{1,100}", release_text))
        info = self.report.environment
        info.update(bridge_sha=evidence.sha(ROOT), kernel=os.uname().release, linux_ticks_per_second=os.sysconf("SC_CLK_TCK"),
                    boot_time_unix=next((int(line[6:]) for line in Path("/proc/stat").read_text().splitlines()
                                         if line.startswith("btime ")), None),
                    gentoo=release_text if self.gentoo else None, configuration="未検証")
        self.report.save()
        self.conf = settings(path)
        self.model = {key: self.conf[key] for key in ("model_id", "gpu", "max_context", "kv") if key in self.conf}
        self.model["path"] = self.conf["model"]
        self.managed = {"mode": "managed", "basalt_root": self.conf["basalt_root"],
                        "basalt_python": self.conf["basalt_python"], "managed_port": self.conf["basalt_port"],
                        "stop_on_exit": True}
        info["configuration"] = "形式・パス・モデル設定の検証済み"
        info["trial_configuration"] = {
            **{k: self.conf[k] for k in ("model_id", "model_revision", "gpu", "max_context", "kv", "comfy_port",
                                         "basalt_port", "launch_form", "min_available_mib", "comfy_flags")
               if k in self.conf}, "frontend_override": "frontend_root" in self.conf,
        }
        model = Path(self.conf["model"]).stat()
        info["model_file"] = {"size_bytes": model.st_size, "device": model.st_dev,
                              "inode": model.st_ino, "mtime_ns": model.st_mtime_ns}
        info["memory"] = evidence.memory()
        info["gpu"] = evidence.gpu_rows("gpu", ("index", "name", "driver_version", "memory.total"))
        nvcc = evidence.command(["nvcc", "--version"])
        cuda = re.search(r"\brelease ([0-9.]+), V([0-9.]+)", nvcc or "")
        info["cuda_toolkit"] = cuda[2] if cuda else None
        basalt = Path(self.conf["basalt_root"])
        comfy = Path(self.conf["comfy_root"])
        services = self.services()
        info["existing_services"] = {k: linux.records(v) for k, v in services.items()}
        known_ports = {self.conf[k] for k in ("comfy_port", "basalt_port") if self.conf[k] != "auto"}
        info["existing_listeners"] = linux.owned_listeners(
            services["basalt"] + services["comfyui"], known_ports, all_owners=linux.processes())
        info["basalt_sha"], info["comfy_sha"] = evidence.sha(basalt), evidence.sha(comfy)
        comfy_version = comfy / "comfyui_version.py"
        raw_comfy = comfy_version.read_text()[:8192] if comfy_version.is_file() else ""
        match = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', raw_comfy, re.M)
        info["comfy_version"] = evidence.version(match[1]) if match else None
        info["basalt_version"] = None
        if not services["basalt"]:
            raw_basalt = evidence.command([str(basalt / "bin/basalt"), "--version"], cwd=basalt, env=self.env)
            found = re.search(r"\bv?(\d+\.\d+\.\d+[A-Za-z0-9.+_-]*)\b", raw_basalt or "")
            info["basalt_version"] = evidence.version(found[1]) if found else None
        basalt_py, basalt_prefixes = python_info(self.conf["basalt_python"], self.env)
        comfy_py, comfy_prefixes = python_info(self.conf["comfy_python"], self.env)
        info["basalt_python"] = basalt_py
        info["comfy_python"] = comfy_py
        info["independent_python"] = not bool(basalt_prefixes & comfy_prefixes)
        info["checkout_clean"] = evidence.command(
            ["git", "status", "--porcelain", "--", "__init__.py", "basalt_bridge", "tools/b1_acceptance"], cwd=ROOT
        ) == ""
        self.report.save()
        probes = {}
        for key in ("comfy_port", "basalt_port"):
            try:
                probes[key] = {"requested": self.conf[key], "free": True, "candidate": self.available(key)}
            except Held:
                probes[key] = {"requested": self.conf[key], "free": False}
        info["port_probes"] = probes
        self.report.save()
        if not info["bridge_sha"] or ("expected_sha" in self.conf and self.conf["expected_sha"] != info["bridge_sha"]):
            raise Held("対象チェックアウトの SHA が不明、または expected_sha と一致しません")
        if live_run and self.gentoo and not info["checkout_clean"]:
            raise Held("対象の製品コードまたは試験ツールに未コミットの変更があります")
        if not info["independent_python"]:
            raise Held("Basalt と ComfyUI の Python 環境が同一です")
        if services["basalt"]:
            raise Held("既存 Basalt を検出しました。管理元で停止と資源を確認した後に再実行してください")
        if info["memory"]["ram_kib"].get("MemAvailable", 0) < self.conf["min_available_mib"] * 1024:
            raise Held("MemAvailable が試験前の設定下限を下回っています")
        if any(not row["free"] for row in probes.values()):
            raise Held("指定した試験用ポートが使用中、または bind できません")
        if live_run and services["comfyui"] and not confirm(
            "既存 ComfyUI を検出しました。同時に試験できる GPU と RAM の余裕を確認してください。", "run"
        ):
            raise Held("既存 ComfyUI との資源競合の確認待ちです")
        info["preflight"] = "完了"
        self.report.save()
        print("事前確認 成功", flush=True)

    @contextlib.contextmanager
    def trial(self, **kwargs):
        self.trial_number += 1
        directory = self.workspace / f"t{self.trial_number:02}"
        directory.mkdir(mode=0o700)
        trial = Trial(self, directory, **kwargs)
        try:
            yield trial
        finally:
            # A second terminal interrupt should not interrupt the cleanup of a known trial.
            with defer_interrupts() as pending:
                try:
                    clean = trial.cleanup()
                    logs = trial.logs()
                    if clean:
                        shutil.rmtree(directory)
                    self.event("cleanup", trial=directory.name, complete=clean, directory_removed=clean, logs=logs)
                except (OSError, ValueError, Failed) as error:
                    clean = False
                    self.event("cleanup", trial=directory.name, complete=False, error=type(error).__name__)
                finally:
                    trial.close()
                if not clean:
                    self.cleanup_blocked = True
            if pending:
                raise KeyboardInterrupt
            if not clean and sys.exc_info()[0] is None:
                raise Held("試験専用プロセスを安全に回収できませんでした")

    def tests(self, selected, *, startup=False):
        for key in selected:
            print(f"{key}  {evidence.EXPECT[key]}", flush=True)
            if self.cleanup_blocked:
                self.report.results[key]["actual"] = "前の試験の残留を確認するまで停止"
                self.report.save()
                continue
            if self.services()["basalt"]:
                self.report.results[key]["actual"] = "新たな Basalt プロセスを検出したため判定を中断"
                self.report.save()
                break
            self.current, self.events = key, []
            row = self.report.results[key]
            row.update(status="保留", actual="実行中。異常終了時は試験別 JSON を確認")
            self.report.save()
            self.event("started")
            started = time.monotonic()
            try:
                message = startup_sigterm(self) if startup else CHECKS[key](self)
                status = "PASS" if self.gentoo else "保留"
                if not self.gentoo:
                    message = "Gentoo 実機証跡待ち。観測結果は試験別 JSON を参照"
            except KeyboardInterrupt:
                row["actual"] = "ユーザー中断。取得済みの観測と回収結果を保存"
                raise
            except Held as exc:
                status, message = "保留", str(exc)
            except Failed as exc:
                status, message = "FAIL", str(exc)
            except (OSError, ValueError, BasaltError, subprocess.SubprocessError) as exc:
                status, message = "保留", f"観測・試験入口で {type(exc).__name__} が発生"
            finally:
                self.event("finished", seconds=round(time.monotonic() - started, 3))
                self.report.save()
            row.update(status=status, actual=message)
            self.report.save()
            print(f"{key}  {status}  {message}", flush=True)


@contextlib.contextmanager
def defer_interrupts():
    pending = []
    previous = {sig: signal.signal(sig, lambda received, _: pending.append(received))
                for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        yield pending
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def interrupt(_signal, _frame):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description="ComfyUI-Basalt B-1 Gentoo 実機受入")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "preflight"):
        sub = commands.add_parser(name)
        sub.add_argument("config", type=Path)
        sub.add_argument("--output", type=Path, default=Path.cwd() / "b1-results")
        if name == "run":
            selection = sub.add_mutually_exclusive_group()
            selection.add_argument("--startup-sigterm", action="store_true", help="G07 の起動途中の補足観測")
            selection.add_argument("--only", nargs="+", choices=CHECKS, metavar="ID", help="G01〜G10 から選択")
    commands.add_parser("archive").add_argument("result", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    if args.command == "archive":
        try:
            print(evidence.archive(args.result))
        except (OSError, ValueError) as exc:
            parser.exit(2, f"アーカイブ生成失敗 ({type(exc).__name__})\n")
        return 0
    if sys.platform != "linux" or not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        parser.exit(2, "Linux、CPython 3.10 以上、pidfd が必要です\n")
    if os.geteuid() == 0:
        parser.exit(2, "通常ユーザーで実行してください\n")
    startup = args.command == "run" and args.startup_sigterm
    selected = list(dict.fromkeys(args.only or CHECKS)) if args.command == "run" else []
    if startup:
        selected = ["G07"]
    report = evidence.Report(args.output, selected)
    if startup:
        report.environment["suite"] = "startup_sigterm"
    workspace = Path(tempfile.mkdtemp(prefix="b1-", dir="/tmp"))
    run = Run(report, workspace)
    previous = {sig: signal.signal(sig, interrupt) for sig in (signal.SIGTERM, signal.SIGHUP)}
    print(f"結果ディレクトリ {report.directory}", flush=True)
    code = 0
    try:
        fd = os.pidfd_open(os.getpid())
        try:
            signal.pidfd_send_signal(fd, 0)
        finally:
            os.close(fd)
        run.preflight(args.config, live_run=args.command == "run")
        if args.command == "run":
            if startup:
                run.tests(selected, startup=True)
            else:
                run.tests(selected)
            statuses = {report.results[key]["status"] for key in selected}
            code = 1 if "FAIL" in statuses else 2 if statuses - {"PASS"} else 0
    except (Held, BasaltError, OSError, ValueError, RuntimeError) as exc:
        message = str(exc) if isinstance(exc, (Held, BasaltError)) else f"事前確認で {type(exc).__name__} が発生"
        report.environment["run_note"] = message
        print(message, file=sys.stderr)
        code = 2
    except KeyboardInterrupt:
        report.environment["run_note"] = "中断"
        code = 130
    finally:
        with defer_interrupts():
            if run.cleanup_blocked:
                report.environment["cleanup"] = "試験専用作業領域を保全。回収結果を確認してください"
                print(f"試験専用作業領域 {workspace}", file=sys.stderr)
            else:
                shutil.rmtree(workspace)
            report.environment["finished_at"] = evidence.now()
            report.save()
            try:
                print(f"添付用アーカイブ {evidence.archive(report.directory)}", flush=True)
            except (OSError, ValueError) as exc:
                print(f"アーカイブ生成失敗 ({type(exc).__name__})。archive コマンドで再試行できます", file=sys.stderr)
                if code == 0:
                    code = 2
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
