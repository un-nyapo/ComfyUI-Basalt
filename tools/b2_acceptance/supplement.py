"""Gentoo-only checks for the remaining model, cache and KV conditions."""

import time

from basalt_bridge.config import read_settings
from basalt_bridge.integration.http import BasaltClient, ReadRoute
from basalt_bridge.integration.models import KV_FORMATS, _normalize_profile
from basalt_bridge.types import BasaltError
from tools.b1_acceptance import evidence, linux
from tools.b1_acceptance.trial import Failed, Held, require

from . import api
from .checks import _events, _resource_hold, _returned, _returned_at, _routes, _successful, managed_graph

BASELINE_BASALT = "7bfd9828d1e3884098b591988b09e1d44c4429a0"
INCOMPATIBLE_KV = "f32"
GROUP_A = ("G02", "G06", "G09")


def file_identity(path):
    info = path.stat()
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def effective(load):
    settings = dict(load["profile"])
    if load["context"]:
        settings["max-context"] = load["context"]
    if load["kv"] != "auto":
        settings["kv"] = load["kv"]
    return settings


def distinct_models(a, b):
    first, second = file_identity(a), file_identity(b)
    if first[:2] == second[:2]:
        return False
    # A byte-for-byte copy is not a different model. Only equal-sized files need hashing.
    if first[2] == second[2] and evidence.fingerprint(a) == evidence.fingerprint(b):
        return False
    if first != file_identity(a) or second != file_identity(b):
        raise Held("モデル実体が確認中に変化しました")
    return True


def prerequisites(config, selected, basalt_sha):
    reasons = {}
    for key in selected:
        if not config.get("profile"):
            reasons[key] = "動作確認済みの基準配布 Profile を profile に指定してください"
        elif (config["baseline"]["effective_context"] is not None
              and config["max_tokens"] >= config["baseline"]["effective_context"]):
            reasons[key] = "基準 Context に max_tokens が収まりません"
    group = set(selected) & set(GROUP_A)
    if group and not group.intersection(reasons):
        message = None
        if not config.get("second_model") or not config.get("second_profile"):
            message = "異なるモデルと Gentoo で動作確認済みの配布 Profile を second_model、second_profile に指定してください"
        elif not distinct_models(config["model"], config["second_model"]):
            message = "A と B に内容が異なるモデルを指定してください"
        elif config["second"]["effective_context"] is not None and config["max_tokens"] >= config["second"]["effective_context"]:
            message = "モデル B の Context に max_tokens が収まりません"
        if message:
            reasons.update(dict.fromkeys(group, message))
        else:
            config["paired"] = [effective(config[key]) for key in ("baseline", "second")]
            config["model_identities"] = [file_identity(config[key]) for key in ("model", "second_model")]
    if "G03" in selected and basalt_sha != BASELINE_BASALT:
        reasons.setdefault("G03", "登録時のドライランを確認した Basalt 0.7.3 の固定 SHA が必要です")
    return reasons


def submit(trial, observations, name, graph, **kwargs):
    observations[name] = row = {}
    return trial.submit(graph, capture=row, **kwargs)


def owned_listener(snapshot, pid, port):
    matches = [row for row in snapshot["listeners"] if row["port"] == port]
    return len(matches) == 1 and matches[0]["owners"] == [pid] and matches[0]["address"] == "127.0.0.1"


def configuration(row, expected, *, output_id="2"):
    if row["operations"] is None or _resource_hold(row):
        raise Held("生成区間の操作証跡またはメモリ条件が揃いません")
    configs = _events(row, "config")
    post = _routes(row)
    require(_successful(row) and output_id not in row["result"]["cached_nodes"]
            and post.count(api.CHAT) == 1, "必要な再推論が1回成立しません")
    if len(configs) != 1 or not row["after"]["runtime"]:
        raise Held("新しい実効構成または Runtime の証跡を取得できません")
    actual = configs[0]
    require(actual[1:] == [str(value) for value in expected], "モデル実体または実効 GPU・Context・KV が一致しません")
    snapshot = row["after"]
    generation = int(actual[0])
    states = [state for state in snapshot["runtime"]
              if state["generation"] == generation and state["phase"] == "Ready" and state["pid"] and state["port"]]
    if not states or not _returned(row) or snapshot["memory"]["compute_mib"] is None:
        raise Held("新しい PID・世代、返却記録または VRAM 計測が揃いません")
    state = states[0]
    require(_returned(row)[:2] == [str(generation), str(state["pid"])]
            and _returned_at(snapshot, _returned(row)), "新しい世代の GPU 返却を確認できません")
    child = next((p for p in snapshot["observed_processes"] if p["pid"] == state["pid"]), None)
    if child is None or snapshot["runtime"][-1]["phase"] == "Stopped":
        raise Held("起動した PID の開始時刻と所有リスナーを採取できません")
    require(owned_listener(snapshot, state["pid"], state["port"]), "新しい試験用リスナーの所有が一致しません")
    return state, child


def switch(previous, current, row):
    old, old_process = previous
    new, _ = current
    require(new["generation"] > old["generation"] and new["pid"] != old["pid"], "切替時に新しい PID・世代を確認できません")
    snapshot = row["after"]
    runtime = snapshot["runtime"]
    started = next((i for i, state in enumerate(runtime)
                    if state["generation"] == new["generation"] and state["phase"] == "Starting"), None)
    if started is None:
        raise Held("切替時のライフサイクル記録が不足しています")
    if not any(state["phase"] == "Stopped" and state["generation"] == old["generation"] for state in runtime[:started]):
        raise Held("新しい起動より前の旧 Runtime 停止を照合できません")
    require(not any((p["pid"], p["start_ticks"]) == (old["pid"], old_process["start_ticks"])
                    or p["session"] == old["pid"] for p in snapshot["processes"]),
            "旧所有プロセスまたはセッションが残留しています")
    old_listeners = {entry["inode"] for entry in row["before"]["listeners"] if old["pid"] in entry["owners"]}
    require(not any(entry["inode"] in old_listeners for entry in snapshot["listeners"]),
            "旧リスナーが残留しています")


def group_a(trial, observations, outcomes, selected):
    config = trial.config
    expected_a, expected_b = [identity[:2] + list(_normalize_profile(options))
                              for identity, options in zip(config["model_identities"], config["paired"])]
    for key, expected in zip(("model", "second_model"), config["model_identities"]):
        if file_identity(config[key]) != expected:
            raise Held("事前確認後にモデル実体が変化しました")
    models = trial.call("/object_info/BasaltModelLoader")[1]["BasaltModelLoader"]["input"]["required"]["model"][1]["options"]
    if not {"sample.basalt", "duplicate.basalt", "nested/sample.basalt", "second.basalt"} <= set(models):
        if "G02" in selected:
            outcomes["G02"] = ("FAIL", "標準・追加ルートのモデル候補が揃いません")
        raise Held("モデル候補が揃わないため実推論を見送ります")
    observations["duplicate_candidates"] = {
        "standard": expected_a[:2], "extra": expected_b[:2], "expected_first": "extra",
    }
    # The extra path is installed by ComfyUI before the Bridge appends the standard root.
    a = api.graph("sample.basalt", profile="paired.json", max_tokens=config["max_tokens"])
    b = api.graph("duplicate.basalt", profile="paired.json", max_tokens=config["max_tokens"])
    duplicate_pass = ("PASS", "標準・追加・サブフォルダを列挙し、重複名は追加ルートの別実体 B を選択")
    if not set(selected) & {"G06", "G09"}:
        configuration(submit(trial, observations, "duplicate", b), expected_b)
        outcomes["G02"] = duplicate_pass
    else:
        first = submit(trial, observations, "baseline_A", a)
        try:
            state_a = configuration(first, expected_a)
        except Failed as error:
            raise Held("基準 A が成立せず比較できません。理由 " + str(error)) from None
        if "G09" in selected:
            cached = submit(trial, observations, "downstream_only", api.graph(
                "sample.basalt", profile="paired.json", max_tokens=config["max_tokens"], output="basalt/changed"))
            if cached["operations"] is None:
                raise Held("キャッシュ対照区間のログに欠落があります")
            a_cursor = cached["before"]["operation_cursor"]["post_sequence"]
            b_cursor = cached["after"]["operation_cursor"]["post_sequence"]
            if not (_successful(cached) and "2" in cached["result"]["cached_nodes"]
                    and a_cursor == b_cursor and not cached["operations"]):
                outcomes["G09"] = ("FAIL", "下流変更時のキャッシュヒットまたは POST 0 件を確認できません")
                raise Held("キャッシュ対照で異常を検出したため後続の生成を見送ります")
        other = submit(trial, observations, "model_only_B", b)
        state_b = configuration(other, expected_b)
        if "G02" in selected:
            outcomes["G02"] = duplicate_pass
        switch(state_a, state_b, other)
        if "G09" in selected:
            outcomes["G09"] = ("PASS", "下流変更の POST 0 件とモデルだけを変えた区間の再推論 1 件を確認")
        if "G06" in selected:
            # Both Loaders coexist. The B branch is executed with fresh Generate inputs,
            # then the other branch uses its own Loader to return to A without a cache hit.
            dual = api.graph("sample.basalt", profile="paired.json", max_tokens=config["max_tokens"], seed=1)
            dual["5"] = b["1"]
            dual["6"] = {"class_type": "BasaltGenerate", "inputs": b["2"]["inputs"] | {"model": ["5", 0], "seed": 2}}
            dual["7"] = {"class_type": "SaveText", "inputs": b["3"]["inputs"] | {"text": ["6", 0]}}
            dual["8"] = {"class_type": "SaveText", "inputs": b["4"]["inputs"] | {"text": ["6", 1]}}
            check_b = submit(trial, observations, "dual_loader_B", dual, targets=["7", "8"])
            if check_b["operations"] is None or _resource_hold(check_b):
                raise Held("2 Loader の B 分岐の証跡が揃いません")
            require(_successful(check_b) and "6" not in check_b["result"]["cached_nodes"]
                    and _routes(check_b).count(api.CHAT) == 1, "2 Loader の B 分岐で1回の推論が成立しません")
            returned_b = _returned(check_b)
            if not returned_b or not _returned_at(check_b["after"], returned_b):
                raise Held("2 Loader の B 分岐後に GPU 返却を確認できません")
            if _events(check_b, "config"):
                # If safe fallback required a restart, prove that it kept B's settings.
                state_b = configuration(check_b, expected_b, output_id="6")
            else:
                require(returned_b[:2] == [str(state_b[0]["generation"]), str(state_b[0]["pid"])],
                        "2 Loader の B 分岐で異なる所有構成を再利用しました")
            returned = submit(trial, observations, "dual_loader_return_A", dual, targets=["3", "4"])
            state_return = configuration(returned, expected_a)
            switch(state_b, state_return, returned)
            outcomes["G06"] = ("PASS", "A→B→A の実効構成・所有リスナー・旧子回収・VRAM 返却と 2 Loader の独立性を確認")


def advertised_kv(trial, snapshot):
    state = snapshot["runtime"][-1]
    pid, port = state["pid"], state["port"]
    process = linux.proc(pid) if pid else None
    sample = next((row for row in snapshot["processes"] if row["pid"] == pid), None)
    if (not process or not sample or sample["start_ticks"] != process.start_ticks or not port
            or not owned_listener(snapshot, pid, port)):
        raise Held("対応 KV を照会する試験用 Basalt の所有を確認できません")
    directories = list((trial.directory / "tmp").glob("comfyui-basalt-*"))
    if len(directories) != 1:
        raise Held("試験専用の起動情報を一意に特定できません")
    launch = read_settings(directories[0] / "launch.json", "trial launch settings")
    model = launch["models"][0]["alias"]

    def verified():
        listeners = linux.owned_listeners([process], (port,))
        return linux.same(process) and owned_listener({"listeners": listeners}, pid, port)

    key = (directories[0] / "key").read_text().strip()
    client = BasaltClient(f"http://127.0.0.1:{port}", key, verify_peer=verified)
    code, payload = client.get(ReadRoute.MODELS, time.monotonic() + 4)
    rows = payload.get("data") if code == 200 and isinstance(payload, dict) else None
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict) or rows[0].get("id") != model:
        return None
    kv = rows[0].get("kv")
    supported = kv.get("supported") if isinstance(kv, dict) else None
    if isinstance(supported, list) and supported and all(isinstance(value, str) for value in supported):
        # Include only known names in the returned evidence. Unknown entries make the contract inconclusive.
        return supported if all(value in KV_FORMATS for value in supported) else None
    return None


def group_kv(trial, observations):
    config = trial.config
    good = managed_graph(config, seed=30)
    baseline = submit(trial, observations, "kv_baseline", good)
    identity = file_identity(config["model"])
    effective_kv = _normalize_profile(effective(config["baseline"]))[-1]
    configuration(baseline, identity[:2] + list(_normalize_profile(effective(config["baseline"]))))
    supported = advertised_kv(trial, baseline["after"])
    observations["kv_capability"] = {"advertised": supported, "candidate": INCOMPATIBLE_KV}
    if not supported or effective_kv not in supported or INCOMPATIBLE_KV in supported:
        raise Held("基準実体の広告から安全な不適合 KV 条件を確認できません")
    if file_identity(config["model"]) != identity:
        raise Held("対応確認後に基準モデル実体が変化しました")
    bad = managed_graph(config, seed=31, kv=INCOMPATIBLE_KV)
    observations["kv_attempted_load"] = bad["1"]["inputs"]["kv_cache"]
    rejected = submit(trial, observations, "kv_rejection", bad)
    if not rejected["result"] or rejected["operations"] is None or _resource_hold(rejected):
        raise Held("KV 拒否区間の操作証跡またはメモリ条件が揃いません")
    result = rejected["result"]
    require(not result.get("success") and result.get("published_outputs") == 0
            and "2" not in result["cached_nodes"] and api.CHAT not in _routes(rejected)
            and "/v1/load" not in _routes(rejected) and "/wake" not in _routes(rejected),
            "不適合な KV で出力公開、キャッシュ再利用、ロードまたは推論を観測しました")
    if result.get("rejection") not in {"kv_unsupported", "registration"}:
        raise Held("実モデルの KV 拒否と観測されたエラーを照合できません")
    snapshot = observations["kv_before_recovery"] = trial.snapshot()
    after = rejected["after"]
    if (snapshot["operation_cursor"]["issues"] or snapshot["operation_cursor"]["post_sequence"]
            != after["operation_cursor"]["post_sequence"]):
        raise Held("KV 拒否後に別の POST または操作証跡の欠落を検出しました")
    for point in (after, snapshot):
        processes = point["processes"]
        compute = point["memory"]["compute_mib"]
        owners = {str(row["pid"]) for row in point["observed_processes"] if row["pid"] != trial.host.pid}
        if (not point["runtime"] or compute is None or
                any(row["pid"] in owners and row["used_gpu_memory"] != "0" for row in compute)):
            raise Held("KV 拒否後の Runtime・所有 VRAM を確認できません。復帰生成を見送ります")
        returned = _returned(rejected)
        state = point["runtime"][-1]
        if not ((returned and _returned_at(point, returned)) or
                (state["phase"] in ("Stopped", "Error") and state["pid"] is None
                 and all(row["pid"] == trial.host.pid for row in processes)
                 and all(row["port"] == trial.port for row in point["listeners"]))):
            raise Held("KV 拒否後の所有プロセス・待受の安全を確認できません。復帰生成を見送ります")
    if file_identity(config["model"]) != identity:
        raise Held("KV 拒否後に基準モデル実体が変化しました")
    recovered = submit(trial, observations, "kv_recovery", managed_graph(config, seed=31), before=snapshot)
    configuration(recovered, identity[:2] + list(_normalize_profile(effective(config["baseline"]))))
    return "PASS", "広告外の KV をロード前に拒否し、出力なし・回収を照合。正常 Profile で再推論"


def exercise_selected(trial, outcomes, observations, selected):
    group = [key for key in GROUP_A if key in selected and outcomes[key][0] == "未実施"]
    if group:
        for key in group:
            outcomes[key] = ("保留", "複数モデル試験中に停止")
        try:
            group_a(trial, observations, outcomes, group)
        except (Held, Failed) as error:
            for key in group:
                if outcomes[key] == ("保留", "複数モデル試験中に停止"):
                    outcomes[key] = ("FAIL" if isinstance(error, Failed) else "保留", str(error))
            return
    if "G03" in selected and outcomes["G03"][0] == "未実施":
        outcomes["G03"] = ("保留", "KV 拒否試験中に停止")
        try:
            outcomes["G03"] = group_kv(trial, observations)
        except (Held, Failed) as error:
            outcomes["G03"] = ("FAIL" if isinstance(error, Failed) else "保留", str(error))
        except BasaltError as error:
            outcomes["G03"] = ("保留", f"KV 能力照会を完了できませんでした ({error.code.value})")
