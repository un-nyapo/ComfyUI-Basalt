"""Run B-2 observations in an isolated Gentoo ComfyUI and package redacted evidence."""

import argparse
import hashlib
import json
import os
import platform
import re
import signal
import shutil
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path

from basalt_bridge.config import read_settings
from basalt_bridge.integration.memory import _ram_mib
from basalt_bridge.types import BasaltError
from tools.b1_acceptance import evidence, linux
from tools.b1_acceptance.__main__ import python_info
from tools.b1_acceptance.trial import Held, child_environment, private_json

from . import api

ROOT = Path(__file__).resolve().parents[2]
CASES = {
    "G01": "V3 registration and lazy operation",
    "G02": "Standard, extra and nested model paths",
    "G03": "Profile scope, overrides and mismatches",
    "G04": "Text generation and sampling",
    "G05": "Same-configuration reuse",
    "G06": "Changed configuration and previous child recovery",
    "G07": "Auto release before output",
    "G08": "Following GPU processing and ComfyUI eviction",
    "G09": "Standard cache and input invalidation",
    "G10": "Browser widget and workflow round trip",
    "G11": "External inference and no control",
    "G12": "Interrupted inference and recovery",
    "G13": "Invalid model and recovery",
    "G14": "B-1 regression and termination after generation",
}
_CHAT = re.compile(r"\bBasalt chat (start|finish) mode=(managed|external)(?: http=(\d{3}) elapsed_s=([\d.]+))?$")
_CONTROL = re.compile(r"\bManaged Auto control route=(/wake|/sleep|/v1/load|/v1/unload) http=(\d{3})$")
_CONFIG = re.compile(r"\bManaged Auto configuration generation=(\d+) model_dev=(\d+) model_inode=(\d+) "
                     r"gpu=(\d+|None) context=(\d+|None) kv=(fp16|fp8|int8|nvfp4|k8v4|k8v5|f32|None)$")
_MEMORY = re.compile(r"\bManaged Auto (prepare|sleep check|release) gpu=(gpu-[0-9a-f-]{36}) "
                     r"((?:[a-z_]+=(?:\d+|None)(?: |$))+)$", re.IGNORECASE)


def _path(data, name, *, executable=False):
    value = data.get(name)
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise Held(f"{name} に絶対パスを指定してください")
    path = Path(value)
    if executable and (not path.is_file() or not os.access(path, os.X_OK)):
        raise Held(f"{name} に実行可能な Python を指定してください")
    return path if executable else path.resolve(strict=True)


def preflight(settings, env, *, external=False):
    data = read_settings(settings, "B-2 acceptance settings")
    sha = evidence.sha(ROOT)
    if not sha or data.get("expected_sha") != sha:
        raise Held("expected_sha を試験対象の Bridge HEAD に合わせてください")
    comfy = _path(data, "comfy_root")
    comfy_python = _path(data, "comfy_python", executable=True)
    version, comfy_prefixes = python_info(str(comfy_python), env)
    if not (comfy / "main.py").is_file():
        raise Held("ComfyUI main.py が見つかりません")
    recorded = {"started_at": evidence.now(), "bridge_sha": sha, "comfy_sha": evidence.sha(comfy),
                "comfy_environment": version, "os": platform.release(), "launch_form": "cli",
                "gentoo": Path("/etc/gentoo-release").is_file(), "systemd": Path("/run/systemd/system").is_dir()}
    if not recorded["gentoo"]:
        raise Held("この実機受入ツールは Gentoo を対象にしています")
    config = {"comfy_root": comfy, "comfy_python": comfy_python}
    if external:
        config["external"] = _path(data, "external_server_settings")
        if read_settings(config["external"], "External settings").get("mode") != "external":
            raise Held("External 専用の server.json を指定してください")
        config["external_id"] = data.get("external_model_id")
        if not isinstance(config["external_id"], str) or not config["external_id"]:
            raise Held("external_model_id を指定してください")
        return config, recorded
    basalt = _path(data, "basalt_root")
    basalt_python = _path(data, "basalt_python", executable=True)
    version, basalt_prefixes = python_info(str(basalt_python), env)
    if comfy_prefixes & basalt_prefixes or not os.access(basalt / "bin/basalt", os.X_OK):
        raise Held("Basalt の実行ファイルと独立 Python 環境を指定してください")
    config.update(basalt_root=basalt, basalt_python=basalt_python, model=_path(data, "model"))
    for key, extension in (("model", ".basalt"), ("second_model", ".basalt"), ("profile", ".json")):
        if key not in data:
            continue
        # Preserve the configuration's named position for its relative model refs.
        original = Path(data[key])
        if not original.is_absolute() or original.suffix.lower() != extension or not original.is_file():
            raise Held(f"{key} のファイル形式とパスを確認してください")
        config[key] = original if key == "profile" else original.resolve(strict=True)
    changes = data.get("change_context", 4096)
    if type(changes) is not int or not 1 <= changes <= 2**31 - 1:
        raise Held("change_context にモデルが対応する正のコンテキスト長を指定してください")
    config["change_context"] = changes
    initial_ram = _ram_mib()
    gpus = evidence.gpu_rows("gpu", ("index", "uuid", "driver_version", "memory.free", "memory.total"))
    if initial_ram < 8192 or not gpus:
        raise Held("NVIDIA GPU と 8192 MiB 以上の利用可能 RAM を確認してください")
    services = linux.related(basalt, comfy, linux.processes())
    if any(services.values()):
        raise Held("既存の ComfyUI/Basalt を検出しました。管理元で停止と資源を確認してから再実行してください")
    paths = [config[key] for key in ("model", "profile", "second_model") if key in config]
    recorded.update(basalt_sha=evidence.sha(basalt), basalt_environment=version,
                    ram_available_with_cgroup_mib=initial_ram, gpus=gpus,
                    inputs=[{"type": path.suffix.lower(), "device": path.stat().st_dev, "inode": path.stat().st_ino,
                             "size": path.stat().st_size, "mtime_ns": path.stat().st_mtime_ns,
                             "ctime_ns": path.stat().st_ctime_ns} for path in paths])
    return config, recorded


def fingerprint(path):
    with path.open("rb") as stream:
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def package(directory):
    output = directory.with_suffix(".tar.gz")
    with tarfile.open(output, "w:gz") as archive:
        for name in ("environment.json", "results.json", "observations.json", "report.md"):
            archive.add(directory / name, arcname=f"{directory.name}/{name}", recursive=False)
    atomic_sha = f"{fingerprint(output)}  {output.name}\n"
    evidence.atomic(output.with_suffix(output.suffix + ".sha256"), atomic_sha)
    return output


class Trial:
    def __init__(self, directory, config, env, record):
        self.directory, self.config, self.env, self.record = directory, config, env, record
        self.port = linux.loopback_candidate()
        self.log = directory / "private-comfy.log"
        self.host = self.handle = None
        self.observed = {}
        self.rescued = False

    def __enter__(self):
        config = self.config
        custom = self.directory / "custom_nodes"
        custom.mkdir()
        (custom / "ComfyUI-Basalt").symlink_to(ROOT)
        extra = {}
        if "external" in config:
            server = config["external"]
        else:
            model_dir = self.directory / "models" / "basalt"
            model_dir.mkdir(parents=True)
            (model_dir / "sample.basalt").symlink_to(config["model"])
            extra_model = self.directory / "extra-models"
            (extra_model / "nested").mkdir(parents=True)
            (model_dir / "duplicate.basalt").symlink_to(config["model"])
            (extra_model / "duplicate.basalt").symlink_to(config.get("second_model", config["model"]))
            (extra_model / "nested" / "sample.basalt").symlink_to(config["model"])
            if config.get("second_model"):
                (extra_model / "second.basalt").symlink_to(config["second_model"])
            extra = {"trial": {"basalt": str(extra_model)}}
            if config.get("profile"):
                extra["trial"]["basalt_profiles"] = str(config["profile"].parent)
            server = private_json(self.directory / "server.json", {
                "mode": "managed", "basalt_python": str(config["basalt_python"]), "basalt_root": str(config["basalt_root"]),
            })
        paths = private_json(self.directory / "extra-model-paths.yaml", extra)
        self.env = dict(self.env, COMFYUI_BASALT_CONFIG=str(server))
        command = [str(config["comfy_python"]), "-B", "main.py", "--listen", "127.0.0.1", "--port",
                   str(self.port), "--disable-auto-launch", "--base-directory", str(self.directory),
                   "--max-concurrent-workflows", "1", "--extra-model-paths-config", str(paths)]
        if "external" in config:
            command.append("--cpu")
        try:
            with self.log.open("wb") as log:
                self.host = subprocess.Popen(command, cwd=config["comfy_root"], env=self.env,
                                             stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                             start_new_session=True)
            identity = linux.proc(self.host.pid)
            if identity is None or identity.ppid != os.getpid() or identity.session != self.host.pid:
                raise Held("試験 ComfyUI の所有を照合できません")
            self.handle = linux.Owned(identity)
            if not linux.wait_for(self.ready, 90):
                raise Held("試験 ComfyUI の起動と所有リスナーを確認できません")
            return self
        except BaseException:
            self.close()
            raise

    def ready(self):
        if self.host.poll() is not None:
            raise Held("試験 ComfyUI が終了しました。Python 環境と起動設定を確認してください")
        return bool(self.identity_listeners())

    def identity_listeners(self):
        host = self.handle.identity
        return [row for row in linux.owned_listeners([host], (self.port,))
                if row["port"] == self.port and row["address"] == "127.0.0.1" and row["owners"] == [host.pid]]

    def call(self, path, data=None):
        if not self.ready():
            raise Held("試験 ComfyUI の HTTP 所有を確認できません")
        return api.call(self.port, path, data)

    def close(self):
        if self.host is None:
            return
        if self.handle is not None:
            before = linux.family(linux.processes(), (self.handle.identity,))
            self.observed.update((row.generation, row) for row in before)
        if self.host.poll() is None and self.handle is not None and self.handle.send(signal.SIGINT):
            try:
                self.host.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self.rescued = self.handle.send(signal.SIGTERM)
                self.host.wait(timeout=30)
        if self.handle is not None:
            self.handle.close()
        family = linux.family(linux.processes(), tuple(self.observed.values()))
        remaining = [entry for entry in family if entry.live]
        self.record["termination"] = {"host_exit_code": self.host.poll(), "rescue_signal": self.rescued,
                                      "remaining_owned_processes": linux.records(remaining)}
        if self.host.poll() is None or remaining:
            raise Held("試験プロセスが残留しています。所有確認と回収が必要です")

    def __exit__(self, *_):
        self.close()

    def snapshot(self):
        data = evidence.log_tail(self.log)
        with self.log.open("rb") as stream:
            stream.seek(max(0, stream.seek(0, os.SEEK_END) - 512 * 1024))
            lines = stream.read(512 * 1024).decode(errors="replace").splitlines()
        process_rows = linux.processes()
        family = linux.family(process_rows, (self.handle.identity,))
        for row in family:
            self.observed[row.generation] = row
        runtime = data["runtime"]
        operations = []
        for line in lines:
            for kind, pattern in (("chat", _CHAT), ("control", _CONTROL), ("memory", _MEMORY),
                                  ("config", _CONFIG)):
                if match := pattern.search(line):
                    operations.append([kind, *match.groups()])
        return {"at": evidence.now(), "runtime": runtime, "operations": operations[-100:],
                "processes": linux.records(family), "memory": evidence.memory({row.pid for row in family}),
                "versions": data["versions"]}

    def submit(self, workflow, *, interrupt=False):
        start = time.monotonic()
        before = self.snapshot()
        status, identifier = api.enqueue(self.call, workflow)
        observed = False
        if identifier and interrupt:
            count = sum(row[:2] == ["chat", "start"] for row in before["operations"])
            observed = bool(linux.wait_for(lambda: sum(
                row[:2] == ["chat", "start"] for row in self.snapshot()["operations"]) > count, 60))
            if observed:
                code, _ = self.call("/interrupt", {"prompt_id": identifier})
                observed = code == 200
        execution = api.result(api.history(self.call, identifier, time.monotonic() + 1200)) if identifier else {}
        return {"submitted_at": before["at"], "http": status, "elapsed_s": round(time.monotonic() - start, 3),
                "result": execution, "interrupt_dispatched": observed, "before": before, "after": self.snapshot()}


def write_report(directory, record, observations, outcomes):
    report = ["# B-2 Gentoo 実機受入", "", f"- 対象 SHA `{record.get('bridge_sha', '不明')}`",
              f"- 事前確認 {record.get('preflight', '未完了')}", "",
              "| ID | 対象 | 判定 | 根拠 |", "| --- | --- | --- | --- |"]
    for key, subject in CASES.items():
        status, reason = outcomes[key]
        report.append(f"| {key} | {subject} | {status} | {reason} |")
    for name, content in (("environment", record), ("results", outcomes), ("observations", observations)):
        evidence.atomic(directory / (name + ".json"), json.dumps(content, ensure_ascii=False, indent=2) + "\n")
    evidence.atomic(directory / "report.md", "\n".join(report) + "\n")


def exercise(trial, outcomes, observations, interrupt):
    config = trial.config

    def run(name, **kwargs):
        model = kwargs.pop("model", config.get("external_id", "sample.basalt"))
        profile = None if "external" in config else kwargs.pop("profile", "default")
        row = trial.submit(api.graph(model, profile=profile, **kwargs))
        observations[name] = row
        return row

    def success(row):
        data = row["result"]
        return data.get("success") and data.get("text_present") and data.get("reasoning_is_string")

    def new_operations(row, kind):
        before, after = (value["operations"] for value in (row["before"], row["after"]))
        return [item for item in after[len(before):] if item[0] == kind]

    schemas = {name: trial.call("/object_info/" + name)[1].get(name)
               for name in ("BasaltModelLoader", "BasaltGenerate")}
    observations["schemas"] = {name: bool(data) for name, data in schemas.items()}
    observations["before_generate"] = trial.snapshot()
    loader = schemas["BasaltModelLoader"]
    generated = schemas["BasaltGenerate"]
    if not loader or loader["output"] != ["BASALT_MODEL"] or not generated or generated["output_name"] != ["text", "reasoning"]:
        outcomes["G01"] = ("FAIL", "V3 型または出力順の照合に失敗")
        return
    if "external" in config:
        first, repeat = run("external_first"), run("external_repeat")
        unknown = run("external_unknown", model="bridge-acceptance-unknown-unregistered")
        valid = (all(success(row) and "2" not in row["result"]["cached_nodes"] for row in (first, repeat))
                 and unknown["http"] == 400 and not observations["external_repeat"]["after"]["runtime"])
        outcomes["G11"] = ("保留", "登録ID・反復・未知IDを確認。外部側の権限監査と認証失敗は手順に従う") if valid else (
            "FAIL", "External の応答、再推論または未知ID拒否を確認できません")
        return
    models = loader["input"]["required"]["model"][1]["options"]
    outcomes["G01"] = ("保留", "実APIで2ノードと遅延起動を観測。ブラウザ確認待ち")
    if observations["before_generate"]["runtime"]:
        outcomes["G01"] = ("FAIL", "生成前に Runtime のライフサイクルを観測")
        return
    outcomes["G02"] = ("保留", "標準・追加の選択候補を観測。重複時の選択実体は手順に従う") if {
        "sample.basalt", "nested/sample.basalt", "duplicate.basalt"
    } <= set(models) else ("FAIL", "標準または追加ルートの選択候補がありません")

    initial = run("managed_default")
    unchanged = run("managed_cache_hit", output="basalt/changed-downstream")
    custom = run("managed_custom", prompt="日本語で短い挨拶を一つ返してください。", sampling="custom")
    greedy = run("managed_greedy", sampling="greedy")
    if all(success(row) for row in (initial, custom, greedy)):
        outcomes["G04"] = ("保留", "日英の入力と3経路で本文・reasoning 型を確認。実機で本文を確認する")
    else:
        outcomes["G04"] = ("FAIL", "基本テキスト生成に失敗")
    release_rows = [row for row in new_operations(initial, "memory") if row[1] == "release"]
    outcomes["G07"] = ("PASS", "後続GPUノードなしで出力前の所有VRAM解放を確認") if (
        success(initial) and release_rows and any("owned_vram_mib=0" in row[-1] for row in release_rows)
    ) else ("FAIL", "結果確定前のGPU返却を確認できません")
    if (success(unchanged) and "2" in unchanged["result"]["cached_nodes"]
            and not new_operations(unchanged, "chat") and not new_operations(unchanged, "control")):
        outcomes["G09"] = ("保留", "下流フィールドのみの変更で推論・制御0。残りの無効化条件は手順に従う")
    else:
        outcomes["G09"] = ("FAIL", "標準キャッシュの再利用を確認できません")
    model_directory = trial.directory / "models" / "basalt"
    private_json(model_directory / "equivalent.json", {
        "version": 2, "models": [{"model": "sample.basalt", "alias": "profile-metadata"}],
    })
    equivalent = run("same_settings_profile", profile="equivalent.json", seed=11)
    pids = [row["pid"] for row in equivalent["before"]["runtime"] if row["phase"] == "Ready"]
    later = [row["pid"] for row in equivalent["after"]["runtime"] if row["phase"] == "Ready"]
    outcomes["G05"] = ("PASS", "別Profileの同一実効値で同じ管理子を再利用") if (
        success(equivalent) and pids and later and pids[-1] == later[-1] and not new_operations(equivalent, "config")
    ) else ("FAIL", "同一実効値で管理子の再利用を確認できません")

    changed = run("managed_context", context=config["change_context"])
    if success(changed) and new_operations(changed, "config"):
        outcomes["G06"] = ("保留", "コンテキスト変更による新規構成と出力を確認。旧子回収は証跡で照合")
    else:
        outcomes["G06"] = ("FAIL", "指定コンテキストでの構成切替に失敗")
    if config.get("second_model"):
        duplicate = run("managed_duplicate", model="duplicate.basalt")
        actual = new_operations(duplicate, "config")
        expected = config["second_model"].stat()
        if success(duplicate) and actual and actual[-1][2:4] == [str(expected.st_dev), str(expected.st_ino)]:
            outcomes["G02"] = ("PASS", "両ルートとサブフォルダを列挙し、重複名で先頭追加ルートの実体を選択")
        else:
            outcomes["G02"] = ("FAIL", "重複名で先頭追加ルートのモデル実体を確認できません")
        run("managed_second_model", model="second.basalt")
    if config.get("profile"):
        selected = config["profile"].name
        inherited = run("profile_inherited", profile=selected)
        explicit = run("profile_override", profile=selected, context=config["change_context"])
        outcomes["G03"] = ("保留", "継承と明示上書きの生成を観測。Loader 独立性を証跡で照合") if (
            success(inherited) and success(explicit)) else ("FAIL", "指定Profileの継承または明示上書きに失敗")
    bad_model = model_directory / "invalid.basalt"
    bad_model.write_bytes(b"B-2 acceptance invalid model fixture")
    private_json(model_directory / "mismatched.json", {"models": [{"model": "invalid.basalt"}]})
    mismatch = run("mismatched_profile", profile="mismatched.json")
    if success(mismatch) or new_operations(mismatch, "config"):
        outcomes["G03"] = ("FAIL", "別モデル用 Profile を拒否できません")
    invalid = run("invalid_model", model="invalid.basalt")
    recovered = run("after_invalid", seed=9)
    outcomes["G13"] = ("保留", "無効モデルからの回復を確認。通信異常と所有境界は追加証跡が必要") if (
        not success(invalid) and success(recovered)) else ("FAIL", "無効モデルの拒否または次回回復に失敗")
    if interrupt:
        work = api.graph("sample.basalt", profile="default", prompt="List 1000 short items.", max_tokens=4096, seed=12)
        cancelled = observations["mid_inference_cancel"] = trial.submit(work, interrupt=True)
        resume = run("after_cancel", seed=13)
        outcomes["G12"] = ("PASS", "中断、本文非採用、次の生成とGPUの回復を観測") if (
            cancelled["interrupt_dispatched"] and cancelled["result"].get("interrupted")
            and not cancelled["result"].get("text_present") and success(resume)
        ) else ("保留", "推論中断または回復の成立を完全には捕捉できません")
    outcomes["G14"] = ("保留", "本試験の終了時の記録と別実行の B-1 G01〜G10 を照合してください")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("preflight", "run"))
    parser.add_argument("settings", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--external", action="store_true")
    parser.add_argument("--interrupt", action="store_true", help="試験専用 ComfyUI で長い推論を明示的に中断")
    args = parser.parse_args()
    os.umask(0o077)
    if os.geteuid() == 0 or not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        parser.error("通常ユーザーと Linux pidfd が必要です")
    args.output.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="b2-result-", dir=args.output))
    record, observations = {}, {}
    outcomes = {key: ("未実施", "別手順または未着手") for key in CASES}
    work = Path(tempfile.mkdtemp(prefix="b2-trial-"))
    trial = None
    try:
        home = work / "home"
        home.mkdir()
        env = child_environment(home)
        config, record = preflight(args.settings, env, external=args.external)
        record["preflight"] = "完了"
        if args.action == "run":
            trial = Trial(work, config, env, record)
            with trial:
                exercise(trial, outcomes, observations, args.interrupt)
    except (OSError, ValueError, KeyboardInterrupt, Held, BasaltError, subprocess.SubprocessError) as error:
        record["run_error"] = str(error) if isinstance(error, (Held, BasaltError)) else type(error).__name__
        print(record["run_error"])
    finally:
        termination = record.get("termination", {})
        if trial and trial.host and (trial.host.poll() is None or termination.get("remaining_owned_processes")):
            print(f"試験用作業領域を保全 {work}")
        else:
            shutil.rmtree(work)
        write_report(directory, record, observations, outcomes)
        print(f"証跡 {package(directory)}")
    return 1 if "run_error" in record or any(status == "FAIL" for status, _ in outcomes.values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
