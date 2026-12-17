"""G01–G10, in the order defined by the B-1 acceptance document."""

import concurrent.futures
import os
import secrets
import signal
import socket
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

from . import evidence, linux
from .trial import Failed, Held, confirm, http_get, require


def phase(reply, expected):
    require(reply.get("ok") and reply["state"]["phase"] == expected, f"Runtime が {expected} に達しませんでした")
    return reply["state"]


def error(reply, expected):
    require(not reply.get("ok") and reply.get("error") == expected, f"Runtime のエラー分類が {expected} ではありません")


def only_basalt_listener(trial, state):
    listeners = linux.owned_listeners([trial.child], (state["port"],))
    matching = [item for item in listeners if trial.child.pid in item["owners"] or item["port"] == state["port"]]
    require(len(matching) == 1 and matching[0]["address"] == linux.LOOPBACK
            and matching[0]["port"] == state["port"] and trial.child.pid in matching[0]["owners"],
            "Basalt の単一ループバック待受を確認できません")


def ready(trial, reply=None):
    state = phase(trial.ask("start") if reply is None else reply, "Ready")
    require(state["mode"] == "managed" and state["selected"] == trial.conf["model_id"] and
            len(state["models"]) == 1, "対象モデルの登録を確認できません")
    model = state["models"][0]
    require(model["phase"] == "Unloaded" and model["loaded"] is False and model["loading"] is False,
            "対象モデルが lazy Unloaded ではありません")
    require(state.get("pid") and state.get("port") and trial.track_child(state["pid"], state["port"]),
            "Basalt の PID と試験用起動ファイルを照合できません")
    only_basalt_listener(trial, state)
    trial.snapshot("ready")
    return state


def stopped(trial):
    require(linux.wait_for(trial.child_gone, 4) and not trial.launch_dirs()
            and (not trial.supervised or trial.supervisor_gone()),
            "Basalt のプロセス・リスナーまたは起動一時ファイルが残りました")


def explicit_stop(trial):
    phase(trial.ask("stop"), "Stopped")
    phase(trial.ask("status"), "Stopped")
    require(trial.listening(), "明示停止後に ComfyUI が応答しません")
    code, _ = trial.get("/")
    trial.run.event("comfy_http_after_stop", status=code)
    require(code == 200, "明示停止後に ComfyUI が HTTP 応答を維持しませんでした")
    trial.snapshot("stopped")
    stopped(trial)


def atexit_clean(trial):
    window = trial.logs()["runtime"]
    trial.run.event("exit_runtime", records=window)
    ready_index = max((i for i, row in enumerate(window) if row["phase"] == "Ready"), default=-1)
    require(ready_index >= 0 and [row["phase"] for row in window[ready_index + 1:]] == ["Stopping", "Stopped"],
            "Ready 後の Runtime 終了ログに Stopping と Stopped がそろいません")


def g01(run):
    with run.trial(ipc=False) as trial:
        before = {(row.pid, row.start_ticks) for row in run.services()["basalt"]}
        trial.snapshot("before")
        trial.start()
        code, listing = trial.get("/object_info", 32 * 1024 * 1024)
        logs = trial.logs()
        trial.run.event("node_listing", status=code, count=len(listing) if isinstance(listing, dict) else None,
                        diagnostics=logs)
        require(code == 200 and isinstance(listing, dict) and listing,
                "ComfyUI の /object_info からノード一覧を取得できません")
        require(logs["plugin_imported"], "ComfyUI のログで対象パッケージのインポート成功を確認できません")
        snap = trial.snapshot("normal_registration")
        spawned = {(row.pid, row.start_ticks) for row in run.services()["basalt"]} - before
        require(not spawned and not trial.active_supervisors() and not logs["test_socket_enabled"] and not snap["launch_directories"] and
                not snap["unix_inodes"] and not snap["socket_path_exists"] and
                all(item["port"] == trial.port for item in snap["tcp"]),
                "通常起動に Basalt プロセス・追加待受または試験ソケットが現れました")
    return "対象の読込と /object_info、試験ソケット・Basalt 新規待受なし、専用 Python を確認"


def g02(run):
    with run.trial() as trial:
        trial.snapshot("before")
        trial.start()
        phase(trial.ask("status"), "Stopped")
        require(not trial.active_supervisors(), "未起動 status で監督が起動しました")
        first = ready(trial)
        second = phase(trial.ask("start"), "Ready")
        require(all(first[k] == second.get(k) for k in ("pid", "generation", "port", "selected", "models")),
                "同一構成で PID・世代・ポート・モデルが変わりました")
        only_basalt_listener(trial, first)
        code, _ = http_get(first["port"], "/v1/status")
        run.event("unauthenticated_status", status=code)
        require(code == 401, "無認証の保護 API が 401 を返しませんでした")
        explicit_stop(trial)
    samples = [event["memory"] for event in run.events if event.get("label") in ("before", "ready", "stopped")]
    if len(samples) != 3 or not all(value["vram_mib"] and "MemAvailable" in value["ram_kib"] for value in samples):
        raise Held("Managed 動作は確認済みです。VRAM または MemAvailable の測定に欠落があります")
    return "401、Runtime による正しい鍵の確認、Unloaded、同一 PID・世代・ポート、前・Ready・後の測定"


class Occupant(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        self.send_response(204)
        self.end_headers()


def g03(run):
    with HTTPServer((linux.LOOPBACK, 0), Occupant) as service:
        thread = Thread(target=service.serve_forever, daemon=True)
        thread.start()
        port = service.server_port
        owner = linux.proc(os.getpid())

        def check_occupant():
            rows = linux.owned_listeners([owner], (port,))
            listener = [row for row in rows if row["port"] == port and row["owners"] == [owner.pid]]
            require(len(listener) == 1, "別サービスの待受を所有確認できません")
            code, _ = http_get(port, "/")
            run.event("occupant", process=linux.records([owner])[0], listener=listener[0], status=code)
            require(code == 204, "別サービスの HTTP 応答が変わりました")
            return listener[0]

        try:
            original = check_occupant()
            for candidate in (port, "auto"):
                with run.trial(server={**run.managed, "managed_port": candidate}) as trial:
                    trial.snapshot("before")
                    trial.start()
                    result = trial.ask("start")
                    if candidate == "auto" and result["ok"]:
                        state = ready(trial, result)
                        require(state["port"] != port and state["pid"] != owner.pid, "別サービスを管理子として認識しました")
                        explicit_stop(trial)
                    else:
                        error(result, "port")
                        require(not trial.track_child() and not trial.launch_dirs(), "競合後に Basalt の残留があります")
                    trial.snapshot("after")
                require(check_occupant() == original, "別サービスの PID または待受が変わりました")
        finally:
            service.shutdown()
            thread.join()
    return "固定ポートは port、auto は別ポートで Ready または port、別サービスの PID・待受・応答を維持"


def g04(run):
    with run.trial() as trial:
        trial.snapshot("before")
        trial.start()
        ready(trial)
        explicit_stop(trial)
    with run.trial() as trial:
        trial.snapshot("before_registration")
        trial.start()
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        try:
            pending = executor.submit(trial.ask_raw, "start")
            observed = False
            while not pending.done():
                last = trial.ask_raw("status")
                state = last.get("state", {})
                # Runtime's Starting alone also covers interpreter validation and pre-bind.
                if state.get("phase") == "Starting" and state.get("port") and trial.track_child(
                    state.get("pid"), state["port"]
                ):
                    listeners = linux.owned_listeners([trial.child], (state["port"],))
                    if any(item["port"] == state["port"] and trial.child.pid in item["owners"] for item in listeners):
                        trial.child_listeners = [item for item in listeners if trial.child.pid in item["owners"]]
                        code, body = http_get(state["port"], "/health", json_limit=65536)
                        if (code == 503 and isinstance(body, dict) and isinstance(body.get("startup"), dict)
                                and body["startup"].get("state") == "starting"):
                            observed = True
                            run.event("registration_observed", reply=last, http_status=code)
                            result = trial.ask("stop")
                            phase(result, "Stopped")
                            break
                time.sleep(0.03)
            result = pending.result()
            run.event("registration_start_result", reply=result)
        finally:
            executor.shutdown(wait=False)
        if not observed and result.get("ok"):
            ready(trial, result)
            explicit_stop(trial)
            raise Held("明示停止は成功しました。登録が先に完了したため起動中停止を観測できませんでした")
        if not observed:
            raise Failed("登録中停止の前に起動要求が失敗しました")
        if result.get("ok"):
            # Ready-before-stop is an inconclusive race, unless Ready occurred in the cancelled generation
            # after Runtime published Stopping. The retained Runtime log shows the ordering.
            log = trial.logs()["runtime"]
            stop_index = next((i for i, row in enumerate(log) if row["phase"] == "Stopping"), len(log))
            require(not any(row["phase"] == "Ready" for row in log[stop_index:]),
                    "停止開始後に旧起動要求が Ready になりました")
            stopped(trial)
            raise Held("登録を観測しましたが停止が届く前に Ready へ遷移しました")
        error(result, "cancelled")
        phase(trial.ask("status"), "Stopped")
        trial.snapshot("registration_cancelled")
        stopped(trial)
    return "明示停止後も ComfyUI は応答し、登録中停止は旧要求を cancelled として回収"


def g05(run):
    with run.trial(comfy=False) as trial:
        trial.snapshot("before")
        trial.start()
        ready(trial)
        started = time.monotonic()
        trial.process.stdin.close()
        require(linux.wait_for(trial.host_released, 35), "単体 Python が EOF で終了しませんでした")
        run.event("host_stop", trigger="EOF", seconds=round(time.monotonic() - started, 3))
        trial.snapshot("after_eof")
        require(trial.exit_code() == 0, "単体 Python の通常終了コードが 0 ではありません")
        atexit_clean(trial)
        stopped(trial)
    return "EOF、終了コード 0、atexit の Stopping・Stopped と残留なし"


def g06(run):
    with run.trial() as trial:
        trial.snapshot("before")
        trial.start()
        ready(trial)
        started = time.monotonic()
        require(trial.checked_signal(signal.SIGINT), "試験 ComfyUI に SIGINT を安全に送信できません")
        require(linux.wait_for(trial.host_released, 35), "ComfyUI が SIGINT で通常終了しませんでした")
        run.event("host_stop", trigger="foreground_SIGINT", seconds=round(time.monotonic() - started, 3))
        trial.snapshot("after_sigint")
        require(trial.exit_code() == 0, "ComfyUI 通常終了の終了コードを確認できません")
        atexit_clean(trial)
        stopped(trial)
    return "実 ComfyUI の前景 SIGINT、通常終了、Runtime ログ、Basalt と TCP・UNIX 待受の終了"


def unit_status(unit):
    fields = ("MainPID", "ExecMainPID", "ExecMainCode", "ExecMainStatus", "ControlGroup", "Result")
    raw = evidence.command(["systemctl", "--user", "show", *(f"--property={key}" for key in fields), unit])
    return dict(line.split("=", 1) for line in (raw or "").splitlines() if "=" in line)


def in_unit(pid, group, unit):
    if not group.startswith("/") or not group.endswith("/" + unit):
        return False
    try:
        return any(line.split(":", 2)[-1] == group for line in
                   (linux.PROC / str(pid) / "cgroup").read_text().splitlines())
    except OSError:
        return False


def _g07(run, *, manual):
    with run.trial() as trial:
        trial.snapshot("before")
        trial.start(manual=manual)
        ready(trial)
        unit = run.conf.get("systemd_unit") if manual and run.conf["launch_form"] == "systemd" else None
        if unit:
            active = unit_status(unit)
            group = active.get("ControlGroup", "")
            if active.get("MainPID") != str(trial.host.pid) or not in_unit(trial.host.pid, group, unit):
                raise Held("設定の試験専用 user ユニットが試験 ComfyUI を所有していることを確認できません")
            run.event("systemd_ownership", main_pid=trial.host.pid, basalt_in_unit=in_unit(trial.child.pid, group, unit))
        if manual:
            prompt = (f"別端末で systemctl --user stop {unit} を実行してください。" if unit else
                      "別端末で試験専用ラッパーだけに普段と同じ停止操作を行ってください。")
            if not confirm(prompt, "stopped"):
                raise Held("普段の停止操作の確認待ちです")
        else:
            require(trial.checked_signal(signal.SIGTERM), "試験 ComfyUI に SIGTERM を安全に送信できません")
        exited = linux.wait_for(trial.host_released, 35)
        run.event("host_stop", trigger=run.conf["launch_form"] if manual else "SIGTERM")
        causes = ("host_exit", "supervisor_signal", "stop") if manual else ("host_exit",)
        recovered = trial.auto_recovered(causes=causes)
        trial.snapshot("after_adopted_stop")
        if unit:
            after = unit_status(unit)
            run.event("systemd_exit", **{key: int(after[key]) for key in (
                "ExecMainPID", "ExecMainCode", "ExecMainStatus") if after.get(key, "").isdecimal()})
        require(exited and (manual or trial.exit_code() == -signal.SIGTERM),
                "試験 ComfyUI の SIGTERM 終了またはリスナー解放を確認できません")
        require(recovered, "監督自身の Basalt 停止・回収を確認できません")
        check_supervisor_gpu(trial)


def g07(run):
    _g07(run, manual=False)
    if run.conf["launch_form"] != "cli":
        if not run.interactive:
            raise Held("普段の起動・終了形態を試すには対話端末が必要です")
        _g07(run, manual=True)
    return "CLI の SIGTERM 後に監督自身が Basalt を回収。試験用の待受と監督の終了を確認"


def startup_sigterm(run):
    """Supplementary observation of G07 while model registration is in progress."""
    run.event("supplementary_startup_sigterm")
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool, run.trial() as trial:
        trial.start()
        pending = pool.submit(trial.ask_raw, "start")

        def registering():
            if pending.done():
                raise Held("登録中の SIGTERM は未捕捉")
            state = trial.ask_raw("status").get("state", {})
            if (state.get("phase") == "Starting" and type(state.get("generation")) is int
                    and type(state.get("pid")) is int and type(state.get("port")) is int
                    and trial.track_child(state["pid"], state["port"])):
                code, body = http_get(state["port"], "/health", json_limit=65536)
                if (code == 503 and isinstance(body, dict) and isinstance(body.get("startup"), dict)
                        and body["startup"].get("state") == "starting"):
                    return state

        state = linux.wait_for(registering, 120, interval=0.03)
        if not state or pending.done():
            raise Held("登録中の SIGTERM は未捕捉")
        run.event("registration_observed", state={name: state[name] for name in ("phase", "pid", "port", "generation")})
        trial.snapshot("before_startup_sigterm", memory=False)
        if pending.done():
            raise Held("登録中の SIGTERM は未捕捉")
        require(trial.checked_signal(signal.SIGTERM), "試験ホストへの SIGTERM 送信に失敗")
        exited = linux.wait_for(trial.host_released, 35)
        run.event("host_stop", trigger="startup_SIGTERM", exit_code=trial.exit_code())
        recovered = trial.auto_recovered()
        trial.snapshot("after_startup_sigterm")
        if any(row["phase"] == "Ready" for row in trial.logs()["runtime"]):
            raise Held("Ready が先に成立したため登録中の判定は保留")
        require(exited and trial.exit_code() == -signal.SIGTERM and recovered,
                "ホストの終了または監督自身の回収を確認できません")
        run.event("startup_sigterm_observed")
        raise Held("補足観測で登録中の SIGTERM と監督の回収を確認。通常の G07 は別試行")


def check_supervisor_gpu(trial):
    sample = trial.supervisor_compute_gpu
    if sample is None or trial.supervisor_gpu_device is None:
        raise Held("監督の GPU プロセス・デバイス使用状況を取得できません")
    require(sample is False and trial.supervisor_gpu_device is False, "監督プロセスが GPU 資源を使用しました")


def _kill_trial_host(old):
    old.snapshot("before_sigkill")
    if not confirm(f"試験専用 ComfyUI PID {old.host.pid} だけを SIGKILL します。", "KILL"):
        raise Held("強制終了が承認されませんでした")
    started = time.monotonic()
    sent = None
    failure = None
    try:
        try:
            sent = old.checked_signal(signal.SIGKILL)
        except OSError as error:
            failure = {"type": type(error).__name__, "errno": error.errno}
        finally:
            old.run.event("host_signal", trial=old.directory.name, signal="SIGKILL",
                          pid=old.host.pid, sent=sent, error=failure)
        if sent:
            linux.wait_for(old.host_reaped, 10)
    finally:
        stop = old.observe_host_exit("after_sigkill")
        old.run.event("host_stop", trigger="SIGKILL", seconds=round(time.monotonic() - started, 3))
    require(sent is True, "試験 ComfyUI への SIGKILL 送信を確認できません")
    require(stop["host_alive"] is False, "試験 ComfyUI 本体の終了を確認できません")
    require(stop["exit_code"] == -signal.SIGKILL, "試験 ComfyUI の終了コード -SIGKILL を確認できません")
    if stop["errors"]:
        raise Held("強制終了後の残留観測に失敗しました。項目別の証跡を保存しました")
    if not old.supervised and stop["basalt_alive"] is not True:
        raise Held("自動停止無効時の残留を観測できず、復旧経路を確認できません")


def g08(run):
    if not run.interactive:
        raise Held("強制終了の確認には対話端末が必要です")
    # Keep the R04 residual and non-adoption checks exercising the direct-child path.
    with run.trial(server={**run.managed, "stop_on_exit": False}) as old:
        run.event("forced_exit_variant", stop_on_exit=False)
        old.snapshot("before")
        old.start()
        ready(old)
        _kill_trial_host(old)
        before = old.snapshot("residual_before_restart")
        with run.trial(port=run.available("comfy_port")) as new:
            new.start()
            phase(new.ask("status"), "Stopped")
            phase(new.ask("stop"), "Stopped")
            new.snapshot("fresh_runtime_no_adoption")
            after = old.snapshot("residual_after_restart")
            active_before = {(row["pid"], row["start_ticks"]) for row in before["processes"]}
            active_after = {(row["pid"], row["start_ticks"]) for row in after["processes"]}
            prior_inodes = {item["inode"] for item in old.child_listeners}
            sockets_before = {item["inode"] for item in before["tcp"]} & prior_inodes
            sockets_after = {item["inode"] for item in after["tcp"]} & prior_inodes
            if active_before - active_after or sockets_before != sockets_after:
                raise Held("再起動中に旧プロセスの状態が変わり、比較結果を確定できません")
            require(not new.launch_dirs(), "再起動後の読取・停止が新しい Basalt を生成しました")
    with run.trial() as trial:
        run.event("forced_exit_variant", stop_on_exit=True)
        trial.snapshot("before")
        trial.start()
        ready(trial)
        _kill_trial_host(trial)
        recovered = trial.auto_recovered()
        trial.snapshot("after_supervised_sigkill")
        require(recovered, "SIGKILL 後に監督自身の Basalt 回収を確認できません")
        check_supervisor_gpu(trial)
    return "既定設定の自動回収と、自動停止無効時の残留・非引継ぎ・試験専用の復旧を確認"


def external(run, port, key_file):
    return run.trial(comfy=False, server={
        "mode": "external", "external_url": f"http://{linux.LOOPBACK}:{port}", "external_key_file": str(key_file),
    })


def g09(run):
    # A private Managed Runtime owns the fixture. Each External Runtime has read authority only.
    with run.trial(comfy=False) as fixture:
        fixture.snapshot("before_fixture")
        fixture.start()
        first = ready(fixture)
        port = first["port"]
        directories = fixture.launch_dirs()
        require(len(directories) == 1, "独立 Basalt の試験用鍵ファイルを特定できません")
        key = directories[0] / "key"
        wrong = fixture.directory / "wrong.key"
        wrong.write_text(secrets.token_urlsafe(32) + "\n", encoding="ascii")
        wrong.chmod(0o600)
        files = {path.name: (path.stat().st_ino, path.stat().st_mtime_ns)
                 for path in (key, directories[0] / "launch.json")}
        with external(run, port, key) as client:
            client.start()
            state = phase(client.ask("start"), "Ready")
            status = phase(client.ask("status"), "Ready")
            require(state["mode"] == status["mode"] == "external" and state["models"] == status["models"]
                    == first["models"] and "pid" not in state and "port" not in state,
                    "External 読み取り時の対象モデルまたは所有情報が不正です")
            error(client.ask("stop"), "permission")
        with external(run, port, wrong) as client:
            client.start()
            error(client.ask("start"), "authentication")
            error(client.ask("stop"), "permission")
        # Bound but not listening, so the port cannot be taken by another service during the check.
        with socket.socket() as vacant:
            vacant.bind((linux.LOOPBACK, 0))
            with external(run, vacant.getsockname()[1], key) as client:
                client.start()
                error(client.ask("start"), "unreachable")
                error(client.ask("stop"), "permission")
        last = phase(fixture.ask("status"), "Ready")
        require(linux.same(fixture.child, exact=True) and last == first and files == {
            path.name: (path.stat().st_ino, path.stat().st_mtime_ns)
            for path in (key, directories[0] / "launch.json")
        }, "External 試験中に Basalt の PID・モデル状態・試験用設定が変わりました")
        fixture.snapshot("fixture_after_external")
        phase(fixture.ask("stop"), "Stopped")
        stopped(fixture)
        fixture.snapshot("fixture_stopped_by_owner")
    return "独立 Basalt で Ready、authentication、unreachable、permission、PID・モデル・設定維持を確認"


def g10(run):
    for label in ("missing_python", "comfy_python", "missing_model"):
        managed = dict(run.managed)
        model = dict(run.model)
        if label == "missing_python":
            managed["basalt_python"] = str(run.workspace / "invalid-python")
        if label == "comfy_python":
            managed["basalt_python"] = run.conf["comfy_python"]
        if label == "missing_model":
            model["path"] = str(run.workspace / "invalid.basalt")
        with run.trial(server=managed, model=model) as trial:
            run.event("invalid_case", case=label)
            trial.snapshot("before")
            trial.start()
            error(trial.ask("start"), "config")
            snap = trial.snapshot("after_invalid")
            logs = trial.logs()["runtime"]
            require(not any(row["mode"] == "managed" and row["pid"] is not None for row in logs)
                    and not trial.track_child() and not trial.active_supervisors() and not snap["launch_directories"],
                    "無効設定で Basalt の子または起動一時ファイルが生成されました")
    with run.trial() as trial:
        trial.snapshot("before_valid")
        trial.start()
        ready(trial)
        explicit_stop(trial)
    return "無効 Python・同一 Python 環境・無効モデルは config、正常設定では Ready と停止回収"


CHECKS = dict(zip((f"G{i:02}" for i in range(1, 11)),
                  (g01, g02, g03, g04, g05, g06, g07, g08, g09, g10)))
