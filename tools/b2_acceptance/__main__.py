"""Run B-2 observations in an isolated Gentoo ComfyUI and package redacted evidence."""

import argparse
import json
import os
import platform
import signal
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from basalt_bridge.config import read_settings
from basalt_bridge.generation import MAX_TOKENS
from basalt_bridge.integration.memory_observation import read_ram
from basalt_bridge.integration.models import KV_FORMATS, MAX_CONTEXT, profile_load_settings
from basalt_bridge.types import BasaltError
from tools.b1_acceptance import evidence, linux
from tools.b1_acceptance.__main__ import defer_interrupts, interrupt, python_info
from tools.b1_acceptance.trial import Held, child_environment, private_json

from . import api
from .operations import OperationLog
from .checks import _events, _resource_hold, _returned, _returned_at, _routes, _successful, managed_graph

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
# Delimit the cases whose full PASS criteria can be established by this runner.
AUTOMATED = {"G02", "G05", "G07", "G12"}
SUPPLEMENT = {"A": ("G02", "G06", "G09"), "B": ("G03", "G13")}


def _path(data, name, *, executable=False):
    value = data.get(name)
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise Held(f"{name} に絶対パスを指定してください")
    path = Path(value)
    if executable and (not path.is_file() or not os.access(path, os.X_OK)):
        raise Held(f"{name} に実行可能な Python を指定してください")
    return path if executable else path.resolve(strict=True)


def _integer(data, name, default, minimum, maximum):
    value = data.get(name, default)
    if type(value) is not int or not minimum <= value <= maximum:
        raise Held(f"{name} に {minimum}〜{maximum} の整数を指定してください")
    return value


def _model_settings(data, config, *, prefix=""):
    context = _integer(data, prefix + "context_length", 0, 0, MAX_CONTEXT)
    kv = data.get(prefix + "kv_cache", "auto")
    if not isinstance(kv, str) or kv not in ("auto", *KV_FORMATS):
        raise Held(f"{prefix}kv_cache の値を確認してください")
    profile = config.get(prefix + "profile")
    model = config[prefix + "model"]
    options = profile_load_settings(profile, model) if profile else {}
    # B-2 replays its original text-only load settings.
    options.pop("vision", None)
    return {"profile": options, "context": context, "kv": kv,
            "effective_context": context or options.get("max-context")}



def preflight(settings, env, *, external=False, selected=(), observations=None):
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
    config["max_tokens"] = _integer(data, "max_tokens", 1024, 1, MAX_TOKENS)
    config["interrupt_max_tokens"] = _integer(data, "interrupt_max_tokens", config["max_tokens"], 1, MAX_TOKENS)
    recorded.update(max_tokens=config["max_tokens"], interrupt_max_tokens=config["interrupt_max_tokens"])
    if selected and evidence.command(["git", "status", "--porcelain", "--", "__init__.py", "basalt_bridge",
                                           "tools", "tests"], cwd=ROOT) != "":
        raise Held("製品コードと試験ツールが対象 HEAD と一致するチェックアウトが必要です")
    if selected == ("G13",):
        return config, recorded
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
    for key, extension in (("model", ".basalt"), ("second_model", ".basalt"), ("profile", ".json"), ("second_profile", ".json")):
        if (key not in data or (key.startswith("second_") and (data[key] is None or
                (selected and not set(selected) & set(SUPPLEMENT["A"]))))):
            continue
        # Preserve the configuration's named position for its relative model refs.
        if not isinstance(data[key], str):
            raise Held(f"{key} のファイル形式とパスを確認してください")
        original = Path(data[key])
        if not original.is_absolute() or original.suffix.lower() != extension or not original.is_file():
            raise Held(f"{key} のファイル形式とパスを確認してください")
        config[key] = original if extension == ".json" else original.resolve(strict=True)
    if ((not selected or set(selected) & set(SUPPLEMENT["A"])) and not config.get("second_model")
            and any(data.get(key) is not None for key in ("second_profile", "second_context_length", "second_kv_cache"))):
        raise Held("2種類目の設定には second_model が必要です")
    config["baseline"] = _model_settings(data, config)
    if config.get("second_model"):
        config["second"] = _model_settings(data, config, prefix="second_")
    if not selected and "change_context" in data:
        config["change_context"] = _integer(data, "change_context", None, 1, MAX_CONTEXT)
    if selected:
        from .supplement import prerequisites
        config["supplement"] = True
        observations["prerequisites"] = prerequisites(config, selected, evidence.sha(basalt))
        if "G03" in selected and "G03" not in observations["prerequisites"]:
            source_clean = evidence.command(["git", "status", "--porcelain", "--untracked-files=no",
                                            "--", "serve", "src"], cwd=basalt) == ""
            observations["kv_upstream_source_clean"] = source_clean
            if not source_clean:
                observations["prerequisites"]["G03"] = "対応 KV のドライランを確認した上流ソースと一致しません"
    initial_ram = read_ram().available // 1024**2
    gpus = evidence.gpu_rows("gpu", ("index", "uuid", "driver_version", "memory.free", "memory.total"))
    if initial_ram < 8192 or not gpus:
        raise Held("NVIDIA GPU と 8192 MiB 以上の利用可能 RAM を確認してください")
    services = linux.related(basalt, comfy, linux.processes())
    if any(services.values()):
        raise Held("既存の ComfyUI/Basalt を検出しました。管理元で停止と資源を確認してから再実行してください")
    sources = {key: config[key] for key in ("model", "profile", "second_model", "second_profile") if key in config}
    recorded.update(basalt_sha=evidence.sha(basalt), basalt_environment=version,
                    ram_available_with_cgroup_mib=initial_ram, gpus=gpus,
                    baseline_load=config["baseline"], second_load=config.get("second"),
                    changed_context=config.get("change_context"),
                    inputs={key: {"type": path.suffix.lower(), "device": path.stat().st_dev, "inode": path.stat().st_ino,
                                  "size": path.stat().st_size, "mtime_ns": path.stat().st_mtime_ns,
                                  "ctime_ns": path.stat().st_ctime_ns} for key, path in sources.items()})
    return config, recorded


def package(directory):
    return evidence.archive(directory, prefix="b2-result-", files={
        "environment.json", "results.json", "observations.json", "report.md",
    })


class Trial:
    def __init__(self, directory, config, env, record, *, cpu_fixture=None):
        self.directory, self.config, self.env, self.record = directory, config, env, record
        self.port = linux.loopback_candidate()
        self.log = directory / "private-comfy.log"
        self.operations = OperationLog(self.log)
        self.host = self.handle = None
        self.observed = {}
        self.rescued = False
        self.cpu_fixture = cpu_fixture

    def __enter__(self):
        config = self.config
        custom = self.directory / "custom_nodes"
        script = self.directory / "main.py"
        shutil.copyfile(config["comfy_root"] / "main.py", script)
        tmp = self.directory / "tmp"
        tmp.mkdir()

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
                (model_dir / "second.basalt").symlink_to(config["second_model"])
            extra = {"trial": {"basalt": str(extra_model)}}
            if config.get("profile"):
                stage_profile(model_dir / "baseline.json", "sample.basalt", config["baseline"]["profile"])
                stage_profile(model_dir / "equivalent.json", "sample.basalt", config["baseline"]["profile"],
                              alias="acceptance-equivalent")
            if config.get("supplement") and config.get("paired"):
                private_json(model_dir / "paired.json", {"version": 2, "models": [
                    {"model": "sample.basalt", **config["paired"][0]},
                    {"model": "second.basalt", **config["paired"][1]},
                ]})
            if config.get("second_profile"):
                stage_profile(model_dir / "second.json", "second.basalt", config["second"]["profile"])
            server = private_json(self.directory / "server.json", {
                "mode": "managed", "basalt_python": str(config["basalt_python"]), "basalt_root": str(config["basalt_root"]),
            })
        paths = private_json(self.directory / "extra-model-paths.yaml", extra)
        self.env = dict(self.env, COMFYUI_BASALT_CONFIG=str(server), PYTHONPATH=str(config["comfy_root"]), TMPDIR=str(tmp))
        command = [str(config["comfy_python"]), "-B", "-s", str(script), "--listen", "127.0.0.1", "--port",
                   str(self.port), "--disable-auto-launch", "--base-directory", str(self.directory),
                   "--max-concurrent-workflows", "1", "--extra-model-paths-config", str(paths),
                   "--disable-all-custom-nodes"]
        if "external" in config or self.cpu_fixture is not None:
            command.append("--cpu")
        if self.cpu_fixture is not None:
            (custom / "acceptance_cpu.py").write_text(self.cpu_fixture, encoding="utf-8")
            command.extend(("--whitelist-custom-nodes", "ComfyUI-Basalt", "acceptance_cpu.py"))
        else:
            command.extend(("--whitelist-custom-nodes", "ComfyUI-Basalt"))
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
        with defer_interrupts() as pending:
            self.close()
        if pending:
            raise KeyboardInterrupt

    def snapshot(self):
        cursor = self.operations.scan(final=True)
        data = evidence.log_tail(self.log)
        family = linux.family(linux.processes(), (self.handle.identity,))
        self.observed.update((row.generation, row) for row in family)
        ports = {row["port"] for row in data["runtime"] if row["port"] is not None}
        listeners = linux.owned_listeners(family, ports | {self.port})
        return {"at": evidence.now(), "runtime": data["runtime"], "operation_cursor": cursor,
                "listeners": listeners,
                "processes": linux.records(family),
                "observed_processes": linux.records(self.observed.values()),
                "memory": evidence.memory({row.pid for row in self.observed.values()}), "versions": data["versions"]}

    def submit(self, workflow, *, interrupt=False, before=None, targets=None, capture=None):
        start = time.monotonic()
        before = before or self.snapshot()
        row = {"submitted_at": before["at"], "before": before}
        if capture is not None:
            capture.update(row)
        status, identifier = api.enqueue(self.call, workflow, targets=targets)
        row.update(http=status)
        if capture is not None:
            capture.update(row)
        observed = False
        if identifier and interrupt:
            def chat_started():
                current = self.operations.scan()
                rows = self.operations.between(before["operation_cursor"], current)
                return bool(rows and any(event["kind"] == "post" and event["fields"][2] == api.CHAT for event in rows))

            if linux.wait_for(chat_started, 60):
                code, _ = self.call("/interrupt", {"prompt_id": identifier})
                observed = code == 200
        execution = api.result(api.history(self.call, identifier, time.monotonic() + 1200),
                               include_rejection=capture is not None, targets=targets) if identifier else {}
        after = self.snapshot()
        operations = self.operations.between(before["operation_cursor"], after["operation_cursor"])
        row.update(elapsed_s=round(time.monotonic() - start, 3), result=execution,
                   interrupt_dispatched=observed, after=after, operations=operations)
        if capture is not None:
            capture.update(row)
        return row


def stage_profile(path, model, settings, *, alias=None):
    entry = {"model": model, **settings}
    if alias:
        entry["alias"] = alias
    private_json(path, {"version": 2, "models": [entry]})


def write_report(directory, record, observations, outcomes):
    report = ["# B-2 Gentoo 実機受入", "", f"- 対象 SHA `{record.get('bridge_sha', '不明')}`",
              f"- 事前確認 {record.get('preflight', '未完了')}",
              f"- 補足対象 {', '.join(record.get('selected', ())) or '従来試行'}", "",
              "| ID | 対象 | 判定範囲 | 判定 | 根拠 |", "| --- | --- | --- | --- | --- |"]
    for key, subject in CASES.items():
        status, reason = outcomes[key]
        boundary = ("補足判定" if key in record.get("selected", ()) else
                    "自動確定可" if key in AUTOMATED else "手動確認を含む")
        report.append(f"| {key} | {subject} | {boundary} | {status} | {reason} |")
    for name, content in (("environment", record), ("results", outcomes), ("observations", observations)):
        evidence.atomic(directory / (name + ".json"), json.dumps(content, ensure_ascii=False, indent=2) + "\n")
    evidence.atomic(directory / "report.md", "\n".join(report) + "\n")


def _reuse_result(previous, current):
    if any(row["operations"] is None for row in (previous, current)):
        return "保留", "操作記録に欠落があり再Loadを判定できません"
    if _resource_hold(current):
        return "保留", "メモリ観測または空き容量が不足し、同一構成の生成を実施できません"
    prior = _returned(previous)
    subsequent = _returned(current)
    if not prior or not subsequent:
        return "保留", "前後のGPU返却状態と起動世代を比較できません"
    routes = _routes(current)
    if not _successful(current) or routes.count(api.CHAT) != 1:
        return "FAIL", "同一実効値で1回の推論が成立しません"
    if prior[2] == "Stopped" or (prior[2] == "Unloaded" and "/v1/unload" in _routes(previous)):
        needs_restart = prior[2] == "Stopped" or prior[3] == "True"
        expected_instance = (prior[0:2] != subsequent[0:2]) if needs_restart else (prior[0:2] == subsequent[0:2])
        if routes.count("/v1/load") == 1 and expected_instance:
            return "保留", "安全のための前回のUnloaded／停止に伴う必要なLoadを確認。Sleepからの再利用は未確認"
        return "FAIL", "安全フォールバック後のLoad回数または起動世代が整合しません"
    if (prior[2] == "Asleep" and prior[:2] == subsequent[:2] and not _events(current, "config")
            and routes.count("/wake") == 1 and "/v1/load" not in routes):
        return "PASS", "同一実効値の別Profileで同一PID・世代をWakeし、再Loadは0件"
    return "FAIL", "同一PID・世代のWakeと不要な再Load 0件を確認できません"


def _cache_result(first, cached, following):
    if any(row["operations"] is None for row in (first, cached, following)):
        return "保留", "操作記録に欠落があり推論・制御0件を判定できません"
    if _resource_hold(first, cached, following):
        return "保留", "メモリ条件によりキャッシュ対照試行が成立しません"
    if _routes(first).count(api.CHAT) != 1 or _routes(following).count(api.CHAT) != 1:
        return "保留", "前後の生成でPOST計数が機能することを確認できません"
    if (_successful(cached) and "2" in cached["result"]["cached_nodes"]
            and not _routes(cached) and not _events(cached, "config")
            and not _events(cached, "returned")
            and cached["before"]["operation_cursor"]["post_sequence"] == cached["after"]["operation_cursor"]["post_sequence"]):
        return "保留", "下流のみの変更でキャッシュヒット、推論・制御0件。残りの無効化条件は手動確認"
    return "FAIL", "キャッシュヒット時の推論・制御0件を確認できません"


def _interrupt_case(trial, observations, config):
    limit = config["interrupt_max_tokens"]
    context = config["baseline"]["effective_context"]
    if context is not None and limit >= context:
        return "保留", "中断用max_tokensが基準コンテキスト以上です。収まる値で再試行してください"
    workflow = managed_graph(config, prompt="List 1000 short items.", max_tokens=limit, seed=12)
    cancelled = observations["mid_inference_cancel"] = trial.submit(workflow, interrupt=True)
    pre_resume = observations["after_interrupt_before_resume"] = trial.snapshot()
    returned = _returned(cancelled)
    if (cancelled["operations"] is None or pre_resume["operation_cursor"]["issues"] or not returned
            or not _returned_at(cancelled["after"], returned) or not _returned_at(pre_resume, returned)):
        return "保留", "中断直後と次回生成前のGPU返却・Runtime状態を確認できません。再生成は見送ります"
    if (cancelled["after"]["operation_cursor"]["post_sequence"] != pre_resume["operation_cursor"]["post_sequence"]):
        return "保留", "中断後から再生成直前までの間に別のPOSTを検出しました"
    if not cancelled["interrupt_dispatched"] or not cancelled["result"].get("interrupted"):
        return "保留", "安全な返却は確認しました。推論中の中断は捕捉できませんでした"
    if cancelled["result"].get("success") or cancelled["result"].get("text_present"):
        return "FAIL", "中断した推論の出力が採用されました"
    if _routes(cancelled).count(api.CHAT) != 1:
        return "FAIL", "中断区間の推論POSTが1件と一致しません"
    resume = observations["after_cancel"] = trial.submit(managed_graph(config, seed=13), before=pre_resume)
    if resume["operations"] is None or _resource_hold(resume):
        return "保留", "復帰生成の操作証跡またはメモリ条件が揃いません"
    if _successful(resume) and _routes(resume).count(api.CHAT) == 1:
        return "PASS", "中断と出力非採用、再生成前のRuntimeと所有VRAM返却、1回の復帰生成を確認"
    return "FAIL", "返却を確認した後の復帰生成が成立しません"


def exercise(trial, outcomes, observations, interrupt):
    config = trial.config

    def run(name, **kwargs):
        if "external" in config:
            model = kwargs.pop("model", config["external_id"])
            workflow = api.graph(model, max_tokens=config["max_tokens"], **kwargs)
        else:
            workflow = managed_graph(config, **kwargs)
        row = observations[name] = trial.submit(workflow)
        return row

    schemas = {name: trial.call("/object_info/" + name)[1].get(name)
               for name in ("BasaltModelLoader", "BasaltGenerate")}
    observations["schemas"] = {name: bool(data) for name, data in schemas.items()}
    before = observations["before_generate"] = trial.snapshot()
    loader, generated = schemas.values()
    if not loader or loader["output"] != ["BASALT_MODEL"] or not api.legacy_generate_outputs(generated):
        outcomes["G01"] = ("FAIL", "V3 型または出力順の照合に失敗")
        return
    if "external" in config:
        first, repeat = run("external_first"), run("external_repeat")
        unknown = run("external_unknown", model="bridge-acceptance-unknown-unregistered")
        if any(row["operations"] is None for row in (first, repeat, unknown)):
            outcomes["G11"] = ("保留", "Externalの操作記録に欠落があります")
        elif (all(_successful(row) and "2" not in row["result"]["cached_nodes"]
                  and _routes(row) == [api.CHAT] for row in (first, repeat))
              and unknown["http"] == 400 and not _routes(unknown)):
            outcomes["G11"] = ("保留", "登録ID・反復・未知IDとローカルの操作記録を確認。外部側の監査と認証失敗は手動確認")
        else:
            outcomes["G11"] = ("FAIL", "External の応答、再推論、権限または未知ID拒否を確認できません")
        return

    inputs = loader["input"]["required"]
    profile_widget = inputs["profile"][1]
    observations["profile_default"] = profile_widget.get("default", profile_widget["options"][0]) == "default"
    outcomes["G01"] = ("保留", "実APIで2ノードと遅延起動を観測。ブラウザ確認待ち")
    if before["operation_cursor"]["issues"]:
        outcomes["G01"] = ("保留", "起動前のログの連続性を確認できません")
    elif before["runtime"] or before["operation_cursor"]["post_sequence"]:
        outcomes["G01"] = ("FAIL", "生成前に Runtime のライフサイクルまたはPOSTを観測")
        return
    if not observations["profile_default"]:
        outcomes["G03"] = ("FAIL", "Profile未指定の既定値を確認できません")
    models = inputs["model"][1]["options"]
    outcomes["G02"] = ("保留", "標準・追加の選択候補を観測。異なる実体の重複選択は保留") if {
        "sample.basalt", "nested/sample.basalt", "duplicate.basalt"
    } <= set(models) else ("FAIL", "標準または追加ルートの選択候補がありません")

    if not config.get("profile"):
        for key in ("G03", "G04", "G05", "G06", "G07", "G09", "G12", "G13", "G14"):
            if outcomes[key][0] != "FAIL":
                outcomes[key] = ("保留", "基準Profile未指定。Loaderの既定値のみ確認し、Profileなしの実推論は見送った")
        return

    baseline_context = config["baseline"]["effective_context"]
    if baseline_context is not None and config["max_tokens"] >= baseline_context:
        for key in ("G04", "G05", "G06", "G07", "G09", "G12", "G13", "G14"):
            outcomes[key] = ("保留", "基準Contextに通常試験のmax_tokensが収まりません。生成を見送った")
        return
    initial = run("managed_default")
    if not _successful(initial):
        status = "保留" if _resource_hold(initial) or initial["operations"] is None else "FAIL"
        outcomes["G04"] = (status, "基準構成の推論が成立しません。メモリ条件と操作記録を確認してください")
        for key in ("G05", "G06", "G07", "G09", "G12", "G13", "G14"):
            outcomes[key] = ("保留", "基準構成が成立しないため後続試行を見送った")
        return

    unchanged = run("managed_cache_hit", output="basalt/changed-downstream")
    custom = run("managed_custom", prompt="日本語で短い挨拶を一つ返してください。", sampling="custom")
    greedy = run("managed_greedy", sampling="greedy")
    if _resource_hold(custom, greedy):
        outcomes["G04"] = ("保留", "メモリ観測または空き容量が不足し、一部のSamplingを実施できません")
    elif all(_successful(row) for row in (custom, greedy)):
        outcomes["G04"] = ("保留", "日英の入力と3経路で本文・reasoning 型を確認。実機で本文を確認する")
    else:
        outcomes["G04"] = ("FAIL", "CustomまたはGreedyのテキスト生成に失敗")
    returned = _returned(initial)
    if initial["operations"] is None or not returned or initial["after"]["memory"]["compute_mib"] is None:
        outcomes["G07"] = ("保留", "初回生成の操作記録またはGPU観測が揃いません")
    elif _returned_at(initial["after"], returned):
        outcomes["G07"] = ("PASS", "後続GPUノードなしで結果公開前の返却記録と所有VRAMを確認")
    else:
        outcomes["G07"] = ("FAIL", "GPU返却記録と生成直後のRuntimeまたは所有VRAMが整合しません")
    outcomes["G09"] = _cache_result(initial, unchanged, custom)

    equivalent = run("same_settings_profile", profile="equivalent.json", seed=11)
    outcomes["G05"] = _reuse_result(greedy, equivalent)

    change_context = config.get("change_context")
    initial_context = config["baseline"]["effective_context"]
    if change_context is None or initial_context is None or change_context == initial_context:
        outcomes["G06"] = ("保留", "基準の実効Contextと異なる、対応確認済みの変更先を指定してください")
    elif change_context <= config["max_tokens"]:
        outcomes["G06"] = ("保留", "変更先Contextに通常試験のmax_tokensが収まりません")
    else:
        changed = run("managed_context", context=change_context)
        configurations = _events(changed, "config")
        original_config = _events(initial, "config")
        if not original_config or _resource_hold(changed) or changed["operations"] is None:
            outcomes["G06"] = ("保留", "変更後のメモリ条件または操作記録が揃いません")
        elif (_successful(changed) and configurations
              and configurations[-1][1:] == original_config[-1][1:4] + [str(change_context), original_config[-1][5]]):
            outcomes["G06"] = ("保留", "基準Profileを維持しContextだけを変更。旧子回収と実効値は証跡で照合")
        else:
            outcomes["G06"] = ("FAIL", "指定コンテキストでの構成切替に失敗")
    second_context = config.get("second", {}).get("effective_context")
    from .supplement import distinct_models

    if (config.get("second_model") and config.get("second_profile")
            and distinct_models(config["model"], config["second_model"])) and (
        second_context is None or config["max_tokens"] < second_context
    ):
        duplicate = run("managed_duplicate", second=True, model="duplicate.basalt")
        actual = _events(duplicate, "config")
        expected = config["second_model"].stat()
        if duplicate["operations"] is None or _resource_hold(duplicate):
            outcomes["G02"] = ("保留", "重複名試行の操作記録またはメモリ条件が揃いません")
        elif _successful(duplicate) and actual and actual[-1][1:3] == [str(expected.st_dev), str(expected.st_ino)]:
            if outcomes["G02"][0] != "FAIL":
                outcomes["G02"] = ("PASS", "標準・追加・サブフォルダを列挙し、重複名で先頭ルートの実体を選択")
        else:
            outcomes["G02"] = ("FAIL", "重複名の優先実体を確認できません")
        alternate = run("managed_second_model", second=True)
        if _resource_hold(alternate) or alternate["operations"] is None:
            if outcomes["G06"][0] != "FAIL":
                outcomes["G06"] = ("保留", "2種類目の生成に必要なメモリ条件または操作記録が揃いません")
        elif not _successful(alternate):
            outcomes["G06"] = ("FAIL", "2種類目のモデルが指定Profileで生成できません")
    elif config.get("second_model"):
        observations["second_model_note"] = (
            "2種類目の基準ProfileがないかContextにmax_tokensが収まらないため実推論は見送った"
        )

    # A wrong Profile exercises Loader validation without loading the wrong model.
    model_directory = trial.directory / "models" / "basalt"
    bad_model = model_directory / "invalid.basalt"
    bad_model.write_bytes(b"B-2 acceptance invalid model fixture")
    stage_profile(model_directory / "mismatched.json", "invalid.basalt", config["baseline"]["profile"])
    mismatch = run("mismatched_profile", profile="mismatched.json")
    if _successful(mismatch) or _routes(mismatch) or _events(mismatch, "config"):
        outcomes["G03"] = ("FAIL", "別モデル用 Profile が拒否されませんでした")
    elif outcomes["G03"][0] != "FAIL":
        outcomes["G03"] = ("保留", "基準Profileと別モデル用Profileの拒否を観測。実効値とLoader独立性は手動確認")

    # Use an isolated bad pack and keep the approved load options for the trial.
    stage_profile(model_directory / "invalid.json", "invalid.basalt", config["baseline"]["profile"])
    invalid = run("invalid_model", model="invalid.basalt", profile="invalid.json")
    recovered = run("after_invalid", seed=9)
    if _resource_hold(invalid, recovered) or any(row["operations"] is None for row in (invalid, recovered)):
        outcomes["G13"] = ("保留", "異常試行と復帰の操作記録またはメモリ条件が揃いません")
    elif not _successful(invalid) and api.CHAT not in _routes(invalid) and _successful(recovered):
        outcomes["G13"] = ("保留", "無効モデルから基準構成への回復を確認。通信異常と所有境界は手動確認")
    else:
        outcomes["G13"] = ("FAIL", "無効モデルの拒否または次回回復に失敗")
    if interrupt:
        outcomes["G12"] = _interrupt_case(trial, observations, config)
    else:
        outcomes["G12"] = ("未実施", "--interrupt 未指定")
    outcomes["G14"] = ("保留", "試験ホストの終了観測と別実行のB-1 G01〜G10を照合してください")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("preflight", "run"))
    parser.add_argument("settings", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    choose = parser.add_mutually_exclusive_group()
    choose.add_argument("--group", nargs="+", choices=SUPPLEMENT, help="最終補足試験 A または B")
    choose.add_argument("--only", nargs="+", choices=tuple(key for group in SUPPLEMENT.values() for key in group))
    choose.add_argument("--external", action="store_true")
    parser.add_argument("--interrupt", action="store_true", help="試験専用 ComfyUI で長い推論を明示的に中断")
    args = parser.parse_args()
    selected = tuple(dict.fromkeys(args.only or [key for group in args.group or () for key in SUPPLEMENT[group]]))
    if selected and args.interrupt:
        parser.error("最終補足試験と --interrupt は別の試行です")
    os.umask(0o077)
    if os.geteuid() == 0 or not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        parser.error("通常ユーザーと Linux pidfd が必要です")
    args.output.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="b2-result-", dir=args.output))
    record = {"bridge_sha": evidence.sha(ROOT), "selected": selected}
    observations = {}
    outcomes = {key: ("未実施", "別手順または未着手") for key in CASES}
    work = Path(tempfile.mkdtemp(prefix="b2-trial-"))
    trials = []
    prior_signals = {sig: signal.signal(sig, interrupt) for sig in (signal.SIGTERM, signal.SIGHUP)}
    try:
        home = work / "home"
        home.mkdir()
        env = child_environment(home)
        if "G13" in selected:
            from .faults import exercise_faults
            fault_config, versions = preflight(args.settings, env, selected=("G13",))
            record.update(versions)
            if args.action == "run":
                outcomes["G13"] = ("保留", "障害注入の途中で停止")
                outcomes["G13"] = exercise_faults(work, fault_config, env, observations, ROOT)
                if outcomes["G13"][0] == "FAIL" or observations.get("faults", {}).get("cleanup_unverified"):
                    raise Held("G13 の異常または回収未確認のため後続試行を停止しました")
        managed = tuple(key for key in selected if key != "G13")
        if not selected or managed:
            config, versions = preflight(args.settings, env, external=args.external, selected=managed,
                                         observations=observations)
            record.update(versions)
        record["preflight"] = "完了"
        if args.action == "preflight":
            for key, reason in observations.get("prerequisites", {}).items():
                print(f"{key} {reason}")
        elif not selected or managed:
            from .supplement import exercise_selected
            for key, reason in observations.get("prerequisites", {}).items():
                outcomes[key] = ("保留", reason)
            batches = (
                [(name, tuple(key for key in managed if key in group and outcomes[key][0] == "未実施"))
                 for name, group in SUPPLEMENT.items()]
                if selected else [("original", ())]
            )
            for name, keys in batches:
                if selected and not keys:
                    continue
                path = work / f"comfy-trial-{name}"
                path.mkdir()
                trial_record = record.setdefault("managed_trials", {}).setdefault(name, {}) if selected else record
                trial = Trial(path, config, env, trial_record)
                trials.append((name, keys, trial))
                try:
                    with trial:
                        if selected:
                            exercise_selected(trial, outcomes, observations, keys)
                        else:
                            exercise(trial, outcomes, observations, args.interrupt)
                except Held as error:
                    for key in keys:
                        if outcomes[key][0] == "未実施":
                            outcomes[key] = ("保留", str(error))
                    raise
                if any(outcomes[key][0] != "PASS" for key in keys):
                    break
    except (OSError, ValueError, KeyError, KeyboardInterrupt, Held, BasaltError, subprocess.SubprocessError) as error:
        record["run_error"] = str(error) if isinstance(error, Held) else type(error).__name__
        record["held_error"] = isinstance(error, Held)
        print(record["run_error"])
        if isinstance(error, Held) and "preflight" not in record:
            applicable = selected or ({"G11"} if args.external else CASES.keys() - {"G11"})
            for key in applicable:
                if outcomes[key][0] == "未実施":
                    outcomes[key] = ("保留", record["run_error"])
    finally:
        with defer_interrupts():
            preserve = bool(observations.get("faults", {}).get("cleanup_unverified"))
            for name, keys, trial in trials:
                trial.record["operation_cursor"] = trial.operations.scan(final=True)
                if selected:
                    observations.setdefault("operation_records", {})[name] = trial.operations.records
                if trial.operations.issues:
                    trial.record["operation_log_issues"] = trial.operations.issues
                    for key in keys if selected else AUTOMATED:
                        if outcomes[key][0] == "PASS":
                            outcomes[key] = ("保留", "操作証跡の連続性を確認できません")
                termination = trial.record.get("termination", {})
                if trial.host and (trial.host.poll() is None or not termination
                                   or termination.get("remaining_owned_processes")):
                    preserve = True
            if preserve:
                print(f"試験用作業領域を保全 {work}")
            else:
                shutil.rmtree(work)
            write_report(directory, record, observations, outcomes)
            print(f"証跡 {package(directory)}")
        for sig, handler in prior_signals.items():
            signal.signal(sig, handler)
    if record.get("run_error") == "KeyboardInterrupt":
        return 130
    if any(status == "FAIL" for status, _ in outcomes.values()):
        return 1
    if "run_error" in record:
        return 2 if selected and record.get("held_error") else 1
    if selected and (observations.get("prerequisites") or
                     (args.action == "run" and any(outcomes[key][0] != "PASS" for key in selected))):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
