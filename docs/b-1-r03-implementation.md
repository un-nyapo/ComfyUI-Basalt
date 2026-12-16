# B-1 R03 Managed 終了監督の実装記録

開始 HEAD は `2d7279f3edf880e96210f03795a034a615356dba`。承認済みの案Bを実装し、R05 の修正を反映した `70a23a0dd0804f434583d153ca3f24842a43296a` で Gentoo 実機回帰を完了した。G07 を含む全10件が PASS。R04 の正式受入と過去の結果はそれぞれの実施 HEAD に紐づく。[承認設計](b-1-r03-design.md) · [B-1 正式受入記録](b-1-server-management.md#b-1-正式受入記録) · [実機結果の履歴](b-1-r03-r04.md#r04-の正式受入)

## 所有と起動

- Managed の明示起動で設定・専用 Python・ポート候補を検証してから、`stop_on_exit=true` の場合に監督を1試行につき1プロセス起動する。既存の専用 Python と Basalt ランチャー、鍵、Readiness、ポート照合を使用する。External と `stop_on_exit=false` は従来の経路を使う。
- Runtime と監督は、匿名 UNIX ソケットとプロセス pidfd を使う。Runtime は監督自身が渡した pidfd を直接の子と照合する。監督は自分の直接の子を起動許可待ちにして、その pidfd を reap 前に取得する。IPC は試行 ID、メッセージ種別、長さ、FD 個数、FD 種別、所有 UID、親子・セッション関係を照合する。不要・不正な受信 FD は閉じる。
- Runtime は予備の Basalt pidfd、保護ディレクトリ FD、監督の終了を待つスレッドを確保してから実行許可を返す。許可パイプの書き端は監督だけが所有する。許可前の EOF で待機子は終了し、許可後は同じ PID のまま Basalt を実行する。長時間のハンドシェイクは Runtime の状態ロックの外で行い、停止要求が起動を取り消せる。
- 監督は専用ディレクトリを作り、Runtime がディレクトリ FD を保持してから鍵と起動ファイルを作る。Runtime と監督の双方が確認した所有リスナー inode は、同じ保護された追記ファイルに保存する。回収時はその記録と残留を照合する。鍵は API の認証に使い、監督の終了証跡には含めない。

## 停止と非常時回収

通常の Runtime 停止、`atexit`、ホスト pidfd の終了通知、制御チャネル喪失は、監督による同じ子の停止へ合流する。監督が所有 pidfd に TERM、必要時に KILL を送り、`wait` とリスナー・セッションの解放確認を行う。解放後は専用ディレクトリ FD から既知の保護ファイルのみを取り除く。試行 ID を公開世代番号と別に管理し、監督喪失による状態更新は、そのハンドルが現行の子である場合に限る。停止結果を確認できなければ所有情報を保持して再起動を止める。

非常時は、ホストが監督の pidfd で実終了を確認してから、引継ぎ済みの Basalt pidfd に限って回収を試みる。監督の終了や通信断で古い Ready は失効する。監督とホストの同時喪失、カーネルが終了させられないプロセス、所有を確認できない子孫は保証範囲外。PID・ポート・名前からの自動引継ぎや、プロセスグループへの一括停止は行わない。一時ファイルや待受が判定不能な場合は保全して報告する。

## GPU 不要の検証

`python -B -m unittest discover -v` に R03 の失敗注入・実子テストを追加した。許可前後の監督喪失、ホストの起動途中の SIGKILL、FD の個数・種別・対象・試行の不一致と切断、停止と起動の競合、失効済みの試行からの通知、停止の重複、共有 inode、プロセス・スレッド・FD・保護ファイルの解放、明示停止のみの経路を確認する。模擬 ComfyUI・Basalt で G01〜G10 の入口と証跡を通し、G07・G08 では監督自身の回収と試験ツールによる復旧を個別に記録できることを確認した。実測の RAM・VRAM と監督の GPU 使用の観測は [B-1 正式受入記録](b-1-server-management.md#起動途中の-sigterm-補足観測) を参照。

## R05 の修正と検証

基準 HEAD `e76afc52443689e9d7d807df3f4d3aa3bd8f7ca6` に対する追加レビュー。監督あり・直接起動の両経路で、子の生成直後に停止を要求すると `Stopping` が `Starting` に逆戻りし、世代が進むことを再現した。実行許可直前に停止した場合の `arm` 送信と、FD 1100超の IPC を使った起動失敗も再現した。

- 子を取得した後は、状態ロック内でまず停止側が参照する所有ハンドルを保持する。起動要求の取消を再確認してから `Starting` と世代を公開する。取消済みなら停止側が保持したハンドルを回収する。実行許可の非ブロッキング送信も停止要求と直列化する。プロセス生成と IPC 待機は状態ロックの外に置く。
- 監督 IPC のハンドシェイク、exec の完了確認、監督側のイベント待機に `poll()` を使う。期限、取消、EOF、ホスト pidfd の通知、異常 FD の扱いを維持する。高い FD 番号をホストと監督に割り当て、Ready、状態照会、停止、監督と保護ファイルの回収まで検証する。
- 回帰テストは同期イベントで生成直後・許可直前の停止を再現する。待機子への pidfd 引渡し前にホストへ SIGTERM を送る試行では、Basalt が実行されず、監督と起動用ファイルが回収されることを GPU 不要の実子テストで確認した。Cloud の CPython 3.12.14 と 3.13.5 で既存65件と追加5件がそれぞれ成功した。

実機受入 HEAD `70a23a0dd0804f434583d153ca3f24842a43296a` の GitHub Actions は Linux / Python 3.10、3.12、3.13 で push と pull request の各3ジョブ、合計6ジョブが成功した。[push の実行記録](https://github.com/un-nyapo/ComfyUI-Basalt/actions/runs/49817759972) · [pull request の実行記録](https://github.com/un-nyapo/ComfyUI-Basalt/actions/runs/49817773638)

## 実機回帰受入

2026-12-16 の Gentoo 実機回帰は全10件 PASS。[B-1 正式受入記録](b-1-server-management.md#b-1-正式受入記録)

再試験では対象コミットをチェックアウトし、`expected_sha` を使っている場合はそのコミットに合わせる。前回の設定を再利用し、事前確認と G01〜G10 を通常ユーザーで実行する。

```sh
python3 -B -m tools.b1_acceptance preflight "$B1_SETTINGS" --output ./b1-results-r03
python3 -B -m tools.b1_acceptance run "$B1_SETTINGS" --output ./b1-results-r03
```

- **G07。** ツールが試験用 CLI ホストに SIGTERM を送り、実終了と、監督がホスト終了を検出して所有 Basalt を停止・回収した記録を確認する。試験用リスナー、保護ファイル、監督の残留なしが必要。試験ツール自身の事後救済は別の証跡であり、G07 の合格根拠には使わない。普段の起動が systemd やラッパーなら、CLI 試行に加えて設定した起動形態も試す。
- **G08。** 独立した二つの試行で、表示されたホスト PID に対してそれぞれ `KILL` と入力して承認する。`stop_on_exit=false` の試行では残留・非引継ぎ・試験ツールによる安全な復旧を確認する。既定値の試行では、監督がホストだけの強制終了を検知して自動回収することを確認する。
- **証跡。** 起動前・Ready・停止後のプロセス構成、RAM、VRAM、リスナーを収集する。監督の RSS、GPU 計算プロセス一覧、GPU デバイス FD を Ready 時に確認する。監督からの停止結果は試験ツールの所有者限定ソケットで、送信プロセスの資格情報と試行 ID を照合して記録する。ツールの救済は別イベントとして保存する。
- **提出。** 終了時に表示される `run` の `b1-result-*.tar.gz` を添付する。例えば G07・G08 の再試験には `--only G07 G08` を使う。 [既存の実機受入手順書](b-1-server-management.md#受入ツールで実施)

### 起動途中の SIGTERM 補足観測

通常の G07 は Ready からの停止を判定する。下記は別の試験ホストと出力先で登録中の停止を観測する補足試行。事前確認済みの `B1_SETTINGS` を使い、リポジトリのルートで実行する。監督と Basalt の親子関係・待受を照合したうえで、受入ツールの pidfd から試験ホストだけに SIGTERM を送る。Ready が先に成立した場合はタイミング未捕捉として扱う。補足試行の結果は、保存済みの G07 判定と別に扱う。

```sh
python3 -B - run "$B1_SETTINGS" --only G07 --output ./b1-results-r05-startup <<'PYTHON'
import signal
from concurrent.futures import ThreadPoolExecutor

from tools.b1_acceptance import checks, linux
from tools.b1_acceptance.__main__ import main
from tools.b1_acceptance.trial import Held, require


def observe_startup(run):
    run.event("supplementary_startup_sigterm")
    with ThreadPoolExecutor(max_workers=1) as pool, run.trial() as trial:
        trial.start()
        pending = pool.submit(trial.ask_raw, "start")

        def registering():
            if pending.done():
                raise Held("登録中の SIGTERM は未捕捉")
            state = trial.ask_raw("status").get("state", {})
            if (state.get("phase") == "Starting" and state.get("pid") and state.get("port")
                    and trial.track_child(state["pid"], state["port"])):
                code, body = checks.http_get(state["port"], "/health", json_limit=65536)
                if (code == 503 and isinstance(body, dict) and isinstance(body.get("startup"), dict)
                        and body["startup"].get("state") == "starting"):
                    return state

        state = linux.wait_for(registering, 120, interval=0.03)
        if not state or pending.done():
            raise Held("登録中の SIGTERM は未捕捉")
        run.event("registration_observed", state=state)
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
        raise Held("補足観測で登録中の SIGTERM と監督の回収を確認。通常の G07 は別試行")


checks.CHECKS["G07"] = observe_startup
raise SystemExit(main())
PYTHON
```

成功時も補足観測のため `report.md` は保留、終了コードは2になる。出力されたアーカイブの `G07.json` で、`supplementary_startup_sigterm`、登録中の状態、ホスト終了コード `-15`、`supervisor_recovery` の `cause=host_exit` と `released=true`、停止後の待受・プロセス・保護ファイルの消失を確認する。Ready 先行や PID 照合不能を捕捉成功に含めず、試験ツールの事後救済は回収結果と区別する。Cloud の模擬試験と Gentoo 実機の両方で、登録中の SIGTERM と監督自身による回収、救済シグナル送信なしを確認した。[Gentoo の補足観測結果](b-1-server-management.md#起動途中の-sigterm-補足観測)
