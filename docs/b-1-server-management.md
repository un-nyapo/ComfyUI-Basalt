# B-1 サーバー管理基盤

**B-1 正式受入済み。** R03・R05 適用後の Gentoo 実機回帰で G01〜G10 がすべて PASS し、PR #2 で `main` に反映した。B-1 の製品ノード登録は0件。[PR #2](https://github.com/un-nyapo/ComfyUI-Basalt/pull/2) · [受入条件](roadmap.md#b-1-実装対象と境界)

## B-1 正式受入記録

2026-12-16、ユーザーが Gentoo 実機で回帰試験を実施し、ChatGPT による証跡レビューを経て B-1 を正式受入とした。事前確認は成功。本試験は **PASS 10件、FAIL 0件、保留 0件、未実施 0件**。

| 固定点・実機環境 | 確認値 |
| --- | --- |
| 対象 PR・実機受入 HEAD | [PR #2](https://github.com/un-nyapo/ComfyUI-Basalt/pull/2)、[`70a23a0dd0804f434583d153ca3f24842a43296a`](https://github.com/un-nyapo/ComfyUI-Basalt/commit/70a23a0dd0804f434583d153ca3f24842a43296a) |
| 基準 `main` | `b02dd1d576aefd6a96bee7f63458772173ea72a3` |
| OS・カーネル | Gentoo Linux、`7.3.1-gentoo` |
| Basalt | 0.7.3、`7bfd9828d1e3884098b591988b09e1d44c4429a0`、Python 3.14.10 |
| ComfyUI | 0.47.0、`7f20a415bf002e077efb04698fe8e49bf610a01c`、Python 3.13.18、Frontend 1.61.13、PyTorch 2.11.0+cu130 |
| 試験構成 | CLI で起動、独立した Python 環境、クリーンな対象チェックアウト |

| 証跡 | アーカイブ名 | SHA-256 |
| --- | --- | --- |
| 本試験 G01〜G10 | `b1-result-vamkrlbi.tar.gz` | `a5e7d6669eb195b484845c75af426a2fe4188ed8acbe535e1dfe5860b8a4e38e` |
| 起動途中の SIGTERM 補足観測 | `b1-result-yw2vdnc6.tar.gz` | `1b3e5fa847d75075429660b3259587d6f19c35ddfdfc4706c1bb24257d6b937c` |

### 本試験 G01〜G10

| 項目 | 判定 | 実機での確認 |
| --- | --- | --- |
| G01 | PASS | ComfyUI 起動・ノード一覧照会で Basalt の新規待受がなく、Python 環境も独立。 |
| G02 | PASS | 無認証は401、正しい鍵で Ready、モデルは `Unloaded`。同一構成の PID・世代・ポートを再利用。初回起動3.433秒、再利用0.081秒。 |
| G03 | PASS | 固定ポートの競合は `port`、auto は別ポートで Ready。管理外サービスの PID・待受・応答を維持。 |
| G04 | PASS | 明示停止後も ComfyUI は応答。登録中の停止では旧起動要求が `cancelled` となり、最終状態は `Stopped`。 |
| G05 | PASS | 単体 Python は EOF で終了コード `0`。`atexit` で `Stopping`、`Stopped` を記録し、残留なし。 |
| G06 | PASS | 実 ComfyUI への SIGINT で通常終了。Runtime の停止と Basalt・TCP・UNIX 待受の終了を確認。 |
| G07 | PASS | Ready の CLI ホストが SIGTERM で終了（`-15`）。監督自身が Basalt を停止・回収し、監督と試験用待受も終了。 |
| G08 | PASS | ホスト単体の SIGKILL（`-9`）後、既定設定では監督自身が自動回収。`stop_on_exit=false` では Basalt が継続稼働し、新規 Runtime は旧子を引き継がず非干渉を維持。残留した試験用 Basalt は受入ツールが所有を再確認して回収。 |
| G09 | PASS | 試験用の独立 Basalt に対する External 読取は Ready。認証異常は `authentication`、接続異常は `unreachable`、停止拒否は `permission`。サーバーの PID・モデル・設定を維持。 |
| G10 | PASS | 無効な Python、ホストと同一の Python 環境、無効モデルはいずれも `config`。正常設定に戻すと Ready に達し、停止・回収も成功。 |

### 起動途中の SIGTERM 補足観測

別試行で Runtime が `Starting`、モデルが `Registering` の間に試験ホストへ SIGTERM を送り、終了コード `-15` と監督自身による回収を確認した。補足アーカイブの G07 は観測専用手順に従い「保留」と表示される。本試験の G07 は Ready からの停止を対象に PASS と判定した。[補足観測手順](b-1-r03-implementation.md#起動途中の-sigterm-補足観測)

本試験の G07、G08 の既定設定、補足観測では、監督の結果がいずれも `cause=host_exit`、`released=true`、`term_sent=true`、`kill_sent=false` で、受入ツールによる救済シグナルの送信は0件だった。本試験と補足観測の全試行で最終回収と試験ディレクトリ削除が成功した。本試験では起動前・Ready・停止後の RAM と VRAM を記録した。監督の RSS は観測時に約22 MiB で、GPU Compute プロセスへの登録と GPU デバイスの利用はいずれも検出されなかった。

### レビュー指摘の完了記録

| 指摘 | レビュー・検証 | 受入状態 |
| --- | --- | --- |
| R01 管理外待受との所有判定 | B-1 コードレビュー PASS。旧 inode の残留、停止直後のポート再利用と管理外待受への非干渉を GPU 不要テストで確認。 | 対応済み。G03・G04 の実機回帰 PASS。 |
| R02 専用 Python の検証 | B-1 コードレビュー PASS。同一環境の拒否と、基底実行ファイルを共有する独立 venv の許可を GPU 不要テストで確認。 | 対応済み。G01・G10 の実機回帰 PASS。 |
| R03 Managed の終了連動 | 設計レビュー承認済みの案Bを実装。起動許可前後、監督喪失、世代・所有・回収を GPU 不要テストで検証。 | G07・G08 の実機回帰 PASS。起動途中の SIGTERM でも監督自身の回収を観測。 |
| R04 強制終了の観測・回収 | 終了判定、失敗時の証跡と所有確認済みの回収経路を修正し、回帰テスト5件で確認。 | 当時の正式受入を維持。R03・R05 適用後も G08〜G10 が PASS。 |
| R05 停止と起動公開の競合・高い FD 番号 | R03 実装レビューの2指摘に対応。決定的な同期と FD 1100超を使う GPU 不要テストで修正を確認。 | G04 の登録中停止を含め実機回帰 PASS。高い FD 番号の検証は自動テストで実施。 |

実機受入 HEAD では Cloud の CPython 3.12.14 と 3.13.5 で GPU 不要テストがそれぞれ70件成功し、GitHub Actions の push・pull request 各3ジョブ、合計6ジョブが成功した。[自動テストと CI](b-1-r03-implementation.md#r05-の修正と検証) · [第1回の FAIL・保留と R04 再試験の履歴](b-1-r03-r04.md)

### B-2 での B-1 回帰

PR #3 の最終実機試験 HEAD `bff175dd161ab2070b8c0ea879b1ec139fe3d84f` では、B-1 通常回帰が全10件 PASS。別試行で登録中の SIGTERM と監督自身による回収、救済シグナルの送信なし、残留なしを確認した。これらは B-2 G14 の根拠に含める。[B-2 正式受入記録と証跡](b-2-acceptance-record.md#最終補足)

## 実装と設定

| 層 | ファイルと責務 |
| --- | --- |
| ComfyUI パッケージ | `__init__.py` は空のノードマッピングを公開する。通常のインポートで Runtime の生成、設定ファイルの読込、Basalt の起動、試験リスナーの生成を行う経路はない。 |
| Runtime | `basalt_bridge/runtime.py` は単一サーバーの状態、要求の共有、起動世代、再利用と停止を管理する。 `types.py` に不変のモデル指定と観測型、 `config.py` にバックエンド設定を置く。 |
| Integration | `integration/process.py` は子の環境、起動 JSON、所有ハンドルと回収を扱う。 `integration/http.py` は指定した接続先への読み取り、 `integration/observation.py` は Basalt 応答の解釈を担当する。 |
| 監督 | `integration/supervised.py` は Runtime 側のハンドル、`integration/supervisor.py` は監督・FD転送・子の解放を扱う。 [R03 実装記録](b-1-r03-implementation.md) |
| 試験入口 | `basalt_bridge/testing.py` は単体 Python と ComfyUI 内の固定操作を同じ Runtime に接続する。 |

B-1 のホスト側は CPython 3.10 以上と標準ライブラリ。Managed と ComfyUI 内試験入口の対象は Linux。Managed は `pidfd_open`、`pidfd_send_signal` と自プロセスのネットワーク名前空間の `/proc` を使う。Basalt 専用 Python の要件は実際に使う Basalt の版に従う。調査版は 3.12 以上。

設定ファイルの既定は `${XDG_CONFIG_HOME:-$HOME/.config}/comfyui-basalt/server.json`。絶対パスの `COMFYUI_BASALT_CONFIG` で変更できる。JSON は標準ライブラリで解釈でき、Linux ユーザー単位の設定を ComfyUI のデータ・ワークフロー、公開 Settings API と独立して保護できる。設定ディレクトリを0700、ファイルを0600で作る。設定と鍵は現在の実効 UID が所有する通常ファイルとし、ファイルの symlink は拒否する。既定ファイルがない場合は未設定の Managed として扱い、実行パスの検証は明示起動時に行う。ファイル変更後はホストを起動し直す。試験モデル指定は `start` ごとに読む。

Managed の設定例。ポートは `"auto"` が既定で、整数 1–65535 も指定できる。ホスト終了時の監督による自動停止は `true` が既定。

```json
{
  "mode": "managed",
  "basalt_root": "/opt/basalt",
  "basalt_python": "/opt/basalt/.venv/bin/python",
  "managed_port": "auto",
  "stop_on_exit": true
}
```

External の設定例。鍵が不要なサーバーでは `external_key_file` を省略する。ネットワーク越しで認証する場合は HTTPS を使う。基底 URL には通常のパスプレフィックスを指定できる。URL のユーザー情報、クエリ、フラグメントは拒否する。

```json
{
  "mode": "external",
  "external_url": "https://basalt.example.net",
  "external_key_file": "/home/operator/.config/comfyui-basalt/external.key"
}
```

鍵ファイルはトークン1行。保存先と権限を確認して、シェル履歴に残らない方法で入力する。Managed の鍵は起動試行ごとに乱数から生成し、JSON と共に0700の一時ディレクトリ内に0600で作る。CLI に渡すのは鍵ファイルの絶対パス。External には OS 操作を持たせず、ループバックの場合も権限は同じ。

## 起動、状態、終了

- Basalt のルート、`bin/basalt`、専用 Python、モデル実体を検証する。専用 Python の実行パスでは venv の symlink を保持する。子だけの cwd と環境を作り、親側の Python 検索パスや venv の PATH エントリーを外す。CUDA、GPU 可視性、ライブラリ探索の環境は継承する。
- 新規の Managed 起動要求では、同じ cwd・子環境で専用 Python を `-I -B -c` で実行する。上限3秒（起動期限内）、標準出力上限16 KiBで、`sys.prefix` と `sys.exec_prefix` の実ディレクトリの device/inode をホストと照合する。基底実行ファイルを共有する独立 venv は利用できる。実行失敗・同じ環境は `config`、期限超過は `deadline`、形式不正・出力超過は `invalid_response` として Basalt 起動前に返す。インポート、読取照会、稼働中の同一構成の再利用ではこの検証プロセスを起動しない。auto の候補選び直しでは同じ起動要求の検証結果を使う。
- 起動 JSON v2 は `ModelSpec` から生成する。モデルは1件、エイリアスを明示し、Vision は `off`、totals の永続化を無効にする。任意指定は `gpu`（単一カードの番号）、`max_context`、`kv` のみ。配布 JSON を使う場合はこの3項目を確認して必要な値を転記する。エイリアスは英数字で始まる128文字以内の英数字・ドット・アンダースコア・ハイフン。既定の起動は以下の引数列で、shell を使わない。

  ```text
  bin/basalt serve --config <絶対パス> --python <専用Python> --host 127.0.0.1 --port <正のポート> --lazy --api-key-file <保護ファイル>
  ```

- 空きポートの候補を取得してから bind する間に競合が発生し得る。固定ポートは競合エラー。auto は合計3試行を上限とし、競合した候補に所有子のリスナーが成立していない場合のみ、回収を確認して次のポートを選ぶ。プロセスの生存とリスナーの socket inode を照合してから HTTP 確認を行う。
- Managed の最小遷移は `Stopped → Starting → Ready → Stopping → Stopped`。接続先の Basalt 識別、無認証・誤キーでの401、正しいキーでの保護 API 応答、登録結果、選択したモデルが `Unloaded` で `loaded=false` かつ `loading=false` を確認する。 `startup.state=ready` と `startup.failed` の照合を行う。途中の503、途中の200および接続待ちを起動期限内で繰り返す。
- External は `Disconnected → Connecting → Ready`。Ready は読取経路が使える状態を表す。全体の `external_sleep` はモデルの `Asleep` と独立した観測値。応答を確認できない場合や必須項目が矛盾する場合は `Unknown` または分類付きの `Error`。観測時刻は単調時計で、準備・再利用・状態取得で必要な現在の応答を調べる。停止・子の消失・観測失敗後の結果に古い能力や Ready は含めない。
- 同一実効構成の重複要求は1件の確認結果を共有する。再利用時にも生存と認証を確認する。構成の比較にはモデル実体の device/inode、サイズと時刻、生成 JSON、実行ファイル・専用 Python と環境を使う。変更時は明示停止を求める。起動中の停止では世代を失効させ、待機者は `cancelled` となる。
- 既定では監督が、`stop_on_exit=false` の場合は Runtime が、所有する直接の子に pidfd で SIGTERM を送り、15秒以内の wait 後、必要な場合は SIGKILL と3秒の wait を行う。回収後、同じ Linux セッションの生存プロセスと、起動中に照合したリスナーの inode の残留を最大3秒確認する。同じポートを別のリスナーが使う場合は、セッション外の生存プロセスの fd と inode を照合する。PID の開始時刻とセッションを前後で比較し、待受一覧も再確認する。元の inode が残る場合や管理外だと確認できない場合は停止エラーとしてハンドルを保持する。管理外と確認できた待受は維持し、固定ポートでは次回の起動時に競合を返す。セッション番号やプロセスグループでの一括シグナル送信は行わない。回収成功後に接続を失効させ、一時ディレクトリを削除する。
- Runtime の明示停止と Python の `atexit` は同じ停止処理を使う。既定では監督がホストのプロセス pidfd も監視し、ホストが終了した場合は同じ回収手順に入る。ComfyUI のシグナルハンドラーやイベントループは変更しない。`stop_on_exit=false` の場合は監督を起動せず、次のホストプロセスから前回の子は管理できない。監督喪失時の予備回収と保証範囲は [R03 実装記録](b-1-r03-implementation.md#停止と非常時回収) を参照。
- Runtime ログはモード、段階、世代、PID、ポート、モデル状態、失敗分類と回復の手掛かりを記録する。Basalt の stdout/stderr は `DEVNULL` に接続する。パイプを詰まらせず、上流の未検査の本文や鍵が通常ログに入る経路を避ける。調査版のエンジンログはモデルメタデータの識別子による `~/.cache/basalt/<id>/engine.log` に追記され得る。同一ユーザー・同一モデルを複数の Basalt で使う場合はログやキャッシュの重複を避ける運用で試験し、既存キャッシュを削除しない。

HTTP は接続2秒、読み取りの無通信2秒、1要求全体4秒、本文2 MiB、起動全体120秒を既定とする。状態照会の予算は12秒。DNS の待機時間と並列数も制限する。TLS の証明書とホスト名を検証し、HTTP リダイレクト、環境のプロキシおよび URL 上書きは使わない。補助照会は1経路最大0.5秒。

| 上流の経路 | B-1 の用途 |
| --- | --- |
| `GET /health` | Basalt 識別、起動中か、Managed での認証とロード状態の補助確認。 |
| `GET /v1/status` | 認証、登録進行・失敗、選択モデルとロード状態、全体 Sleep。 |
| `GET /v1/models` | 登録 ID、モデル状態、入力モダリティ、Reasoning effort の観測。 |
| `GET /openapi.json` / `GET /props` | 広告されるルート・能力の観測。欠落や期限超過は不明として保持する。広告だけで動作や制御権限を認定しない。 |

## 試験入口

以下は Bash の例。 `B1_ROOT` はチェックアウトの絶対パス、`HOST_PY` は試験する ComfyUI 用または単体用 Python の絶対パス。ComfyUI に読み込ませる場合は、チェックアウトを対象 ComfyUI の `custom_nodes/ComfyUI-Basalt` として配置する。既存チェックアウトや既存ノードを上書きする前に、試験用の独立した ComfyUI 配置を選ぶ。

```sh
umask 077
TRIAL_DIR=$(mktemp -d /tmp/basalt-b1.XXXXXX)
export COMFYUI_BASALT_CONFIG="$TRIAL_DIR/server.json"
export COMFYUI_BASALT_TEST_CONFIG="$TRIAL_DIR/model.json"
export COMFYUI_BASALT_TEST_SOCKET_DIR="$TRIAL_DIR/ipc"
mkdir -m 700 "$COMFYUI_BASALT_TEST_SOCKET_DIR" "$TRIAL_DIR/occupant"
```

`server.json` を上の例から作り、Managed では次の内容を `model.json` に保存する。両方を0600にする。External ではモデル指定を使用しない。

```json
{
  "model_id": "unbound",
  "path": "/models/actual-file.basalt",
  "gpu": 0,
  "max_context": 8192,
  "kv": "int8"
}
```

単体 Python の対話入口。

```sh
cd "$B1_ROOT"
"$HOST_PY" -B -m basalt_bridge.testing standalone
```

標準入力に `status`、`start`、`status`、`stop` を1行ずつ入力し、JSON の結果を確認する。EOF（端末では通常 Ctrl+D）で通常終了。 `status` は Readiness の照会だけを行い、未起動の子は生成しない。

実際の ComfyUI では試験用の環境変数を渡して通常の起動コマンドでホストを起動する。起動後に別端末から同じ試験用ディレクトリを指定して操作する。

```sh
cd "$B1_ROOT"
"$HOST_PY" -B -m basalt_bridge.testing send status
"$HOST_PY" -B -m basalt_bridge.testing send start
"$HOST_PY" -B -m basalt_bridge.testing send status
"$HOST_PY" -B -m basalt_bridge.testing send stop
```

`COMFYUI_BASALT_TEST_SOCKET_DIR` が設定された場合に限り、所有者専用ディレクトリに UNIX ドメインソケットを開く。既存のソケットパスは上書きしない。ソケットは0600とし、接続 UID を検証する。許可するメッセージは引数なしの3操作のみ。起動パス・モデル・URL・認証は事前設定から取得する。試験用 HTTP、ComfyUI API、製品 UI やノードは追加しない。通常起動に戻す際は試験用変数を環境から外す。

## Gentoo 実機受入

合否と対象 SHA は [B-1 正式受入記録](#b-1-正式受入記録) を参照。再試験には既存の Basalt、ComfyUI および有効な `.basalt` ファイルを使用する。通常ユーザーで対象のチェックアウトに入り、CPython 3.10 以上と Linux の pidfd が使える端末で実行する。[R03 実装後の回帰受入手順](b-1-r03-implementation.md#実機回帰受入)

### 受入ツールで実施

```sh
cd /absolute/path/to/ComfyUI-Basalt
umask 077
B1_SETTINGS=$(mktemp /tmp/b1-settings.XXXXXX.json)
cp tools/b1_acceptance.example.json "$B1_SETTINGS"
"${EDITOR:-vi}" "$B1_SETTINGS"
python3 -B -m tools.b1_acceptance preflight "$B1_SETTINGS"
python3 -B -m tools.b1_acceptance run "$B1_SETTINGS"
```

設定ファイルは実効 UID の所有で0600にする。既存ファイルを再利用する場合はコピーを省き、設定を編集する。各パスは絶対パスを指定する。venv の Python は `bin/python` のパスを使う。必要に応じて `gpu`（カード番号）、`max_context`、`kv`、共有可能な `model_revision`、対象コミットの40桁 `expected_sha` を指定する。試験用ポートは既定で自動選択する。固定する場合は1〜65535の異なる整数で、通常ユーザーで bind できるポートを指定する。 `min_available_mib` は試験に進む前に必要な MemAvailable の下限で、モデル本体の推論時メモリ見積もりとは独立する。

既存 ComfyUI の `main.py` だけを私有の一時ディレクトリへコピーし、同じソースツリーから残りのモジュールを読み込む。試験用のベースディレクトリには対象チェックアウトへのカスタムノードリンク1件を置く。暗黙の `extra_model_paths.yaml`、普段のカスタムノード、モデル探索、ワークフロー、キャッシュは試験用ディレクトリと分離する。試験はループバックでのみ待ち受ける。PyTorch・Frontend は既設 Python の配布パッケージを使う。別のローカル Frontend を採用している場合は `frontend_root` を指定できる。必要な場合は `comfy_flags` に `--cpu`、`--lowvram`、`--novram`、`--normalvram`、`--highvram`、`--disable-smart-memory`、`--disable-dynamic-vram` を配列で指定する。普段のコマンドや停止操作のうち共有できる情報は、レビュー時に結果と一緒に伝える。

事前確認はソース SHA、版、Linux・GPU・メモリ、指定ポート、関連プロセスと待受を採取する。成功すると端末と `report.md` に「事前確認 成功」を表示する。GPU・ドライバー・VRAM は `nvidia-smi`、CUDA Toolkit は PATH 上の `nvcc` で確認し、取得できない値は JSON の `null` になる。既存 Basalt が見つかった場合は管理元で資源を確認して再実行する。既存 ComfyUI が見つかった場合は同時実行の余裕を確認して進む。試験ツールで通常サービスを停止しない。

| 操作が必要な箇所 | 端末での操作 |
| --- | --- |
| G06 | 前景 ComfyUI の Ctrl+C と同じ SIGINT を試験用ホストだけにツールが送る。利用者が Ctrl+C を押すと受入ツール自身の中断になる。 |
| G07・CLI | 全起動形態で実施する。試験ホストだけにツールが SIGTERM を送り、ホスト pidfd で終了を検出した監督自身の停止・回収を確認する。 |
| G07・systemd | `launch_form: "systemd"` と `systemd_unit: "b1-acceptance.service"` を設定。表示される専用ランチャーを別名 user ユニットの `ExecStart=` に指定し、普段と同じ停止方針で起動する。案内に沿って、別端末でその試験ユニットだけに `systemctl --user stop b1-acceptance.service` を実行する。 `systemctl --user show` の MainPID、cgroup と終了ステータスも観測する。 |
| G07・ラッパー | `launch_form: "wrapper"`。表示される専用ランチャーを試験専用ラッパーの起動先に指定し、普段の方法で起動・停止する。停止の帰属が判定できない場合は保留とし、共有可能な終了コードと監督側ログをレビュー時に添える。 |
| G08 | `stop_on_exit=false` と既定設定の二試行で、表示された試験ホストを確認してそれぞれ `KILL` と入力する。所有・開始時刻・実行ファイルを照合してホストだけに SIGKILL を送る。自動停止無効時は非引継ぎ・安全な復旧、既定値では監督による自動回収を確認する。 |

G04 は登録完了が先に起きた試行を記録して保留にする。対象を選んで独立した結果ディレクトリへ再実行できる。

```sh
python3 -B -m tools.b1_acceptance run "$B1_SETTINGS" --only G04 G07 --output ./b1-results
python3 -B -m tools.b1_acceptance archive ./b1-results/b1-result-XXXXXXXX
```

`environment.json`、`report.md`、`results.json`、試験ごとの JSON が結果ディレクトリに作られる。試験別 JSON は操作応答、Runtime ログの構造化項目、プロセスと待受、測定、回収を逐次保存する。終了時に端末へ表示する `b1-result-*.tar.gz` を ChatGPT に添付する。部分実施・Ctrl+C 後にもアーカイブが生成される。ホスト自体の強制終了などで生成されなかった場合は `archive` で取得済みの証跡をまとめる。終了コードは選択した全試験が PASS なら0、FAIL を含む場合は1、保留・未実施または事前確認中断は2、操作中の Ctrl+C は130。 `preflight` は事前確認完了なら0。

生ログ、全コマンドライン、全環境、保護ファイル、鍵は添付用アーカイブの対象外。回収できない場合は試験用作業領域を保持してそのパスを端末に出す。普段のサービスと区別して下記の「終了で残留したとき」に従う。私有の作業領域や生ログは添付せず、PID、開始時刻、セッション、回収結果は共有用 JSON で確認する。

### 受入条件と個別操作の参照

以下の例は実機用の変数 `BASALT_ROOT`、`BASALT_PY`、`COMFY_ROOT`、`HOST_PY`、`MODEL`、`B1_ROOT` が設定済みとする。

```sh
git -C "$B1_ROOT" rev-parse HEAD
git -C "$BASALT_ROOT" rev-parse HEAD
git -C "$COMFY_ROOT" rev-parse HEAD
"$BASALT_ROOT/bin/basalt" --version
ls -l "$BASALT_ROOT/bin/basalt" "$BASALT_PY" "$HOST_PY"
"$BASALT_PY" -VV
"$HOST_PY" -VV
"$HOST_PY" -c 'import torch; print("PyTorch", torch.__version__, "CUDA", torch.version.cuda)'
"$HOST_PY" -c 'import importlib.metadata as m; print("Frontend", m.version("comfyui-frontend-package"))'
cat "$COMFY_ROOT/comfyui_version.py"
cat /etc/gentoo-release
uname -sr
nvidia-smi --query-gpu=index,name,driver_version,memory.total,memory.used --format=csv
nvcc --version
stat -Lc 'model=%n size=%s mtime=%Y device=%d inode=%i' -- "$MODEL"
```

ソース管理外のインストールでは判明している配布版と情報源を記録し、分からない SHA は未確認とする。Frontend を起動フラグで指定している場合は実際に使った版も記録する。普段の ComfyUI 起動コマンド、起動形態、テストに使った起動コマンド、モデルの配布リビジョン、参照した配布 JSON のファイル名と転記した項目を記録する。JSON のハッシュは必要に応じて取得できる。モデル全量のハッシュ取得は任意。 `nvcc` が PATH にない場合は実際の Toolkit のパス・版を確認する。

起動前、Ready、停止後ごとに以下を記録する。ComfyUI の PID、Ready に含まれる Basalt の PID・ポート、同じセッションのプロセス・リスナーをそれぞれ追跡する。同じポートに別の待受が現れた場合は、観測できる範囲で PID と socket inode を照合する（例は `ss -H -ltnep`）。秘密情報を含み得る全環境や全コマンドラインを採取せず、共有用証跡から不要な個人パスと管理外プロセスの行を省く。

```sh
date -Is
ps -eo user,pid,ppid,pgid,sid,stat,comm --forest
ss -H -ltnp
ss -H -lxnp
nvidia-smi --query-gpu=index,memory.used,memory.total --format=csv
nvidia-smi --query-compute-apps=pid,used_gpu_memory --format=csv
awk '/^MemAvailable:/ {print}' /proc/meminfo
```

単体・ComfyUI の各回では新しい試験ホストを起動し、もともと存在する Basalt とリスナーを記録しておく。ComfyUI は試験専用のポート・配置を使い、下の操作は同じ試験用ディレクトリに対して実行する。 `start` の結果は JSON と Runtime ログを保存し、API キーや保護ファイルの内容は証跡に含めない。

| ID | 操作と判定 |
| --- | --- |
| G01 | 試験ソケット変数を外した ComfyUI を起動し、 `curl --noproxy '*' -fsS "http://127.0.0.1:$COMFY_PORT/object_info" >/dev/null` を実行。読み込みと一覧が成功し、前後で Basalt の新規子・試験用 UNIX ソケット・Basalt リスナーは0。 |
| G02 | 試験モードの ComfyUI で最初に `send status` が `Stopped`、次に `send start` を2回。PID、世代、ポートが一致し、 `Ready`、対象 ID、 `Unloaded`、 `loaded=false`、 `loading=false`。 `ss` は127.0.0.1の単一 TCP ポート。 `curl --noproxy '*' -sS -o /dev/null -w '%{http_code}\n' "http://127.0.0.1:$BASALT_PORT/v1/status"` は401。鍵付きの成功は同じ Runtime の Ready で確認する。VRAM と MemAvailable を前・Ready・後で記録する。 |
| G03 | 隔離した試験用ポートで別サービスを起動する。例は空の専用ディレクトリで `"$HOST_PY" -m http.server "$OCCUPIED_PORT" --bind 127.0.0.1 --directory "$TRIAL_DIR/occupant"` を別端末で実行。管理設定をその固定ポートにしてホストを起動し、 `start` が `port` で失敗することを確認。 `auto` に変更してホストを再起動し、別ポートで Ready になるか競合理由が返ることを確認。どちらの前後でも別サービスの PID と HTTP 応答を確認する。候補取得後の競合と、正常回収直後の同一ポート再利用は C08 / C12 の実子テストで補う。 |
| G04 | ComfyUI で `send start` 後に `send stop`。ComfyUI は応答を維持し、Runtime が `Stopped` に達し、子・同セッションの稼働中の子孫・Basalt が所有した試験 TCP リスナー・一時ファイルが消える。同じポートを管理外サービスが再利用した場合はそのサービスの待受と応答を維持する。ソケット操作はホスト生存中のため引き続き利用できる。別の試行で、登録中の `start` に別端末から `send stop` を発行し、古い要求が Ready にならないことを確認する。登録が先に終わった場合はその試行結果を記録する。 |
| G05 | `printf 'start\n' \| "$HOST_PY" -B -m basalt_bridge.testing standalone` を実行。 `Ready` の後、EOF による通常終了で `Stopping` と `Stopped` が記録される。子・子孫・リスナー・一時ファイルの終了を確認する。 |
| G06 | Gentoo の実際の ComfyUI の試験モードで Ready にしてから、採用した通常終了操作を行う。前景の CLI では Ctrl+C を使う。Runtime の停止ログ、ComfyUI の終了、子・子孫・TCP と試験用 UNIX リスナーの終了を確認する。 |
| G07 | Ready の試験 CLI ホストだけに SIGTERM を送り、ホストの終了、監督自身の回収、監督・Basalt・試験リスナー・保護ファイルの解放を確認する。事後救済は判定に使わない。systemd またはラッパーを採用している場合は、CLI 試行に加えて採用している停止操作とその帰属を確認する。 |
| G08 | 試験ホストだけを SIGKILL する。既定値では監督の自動回収を確認する。`stop_on_exit=false` では旧子と待受・一時ファイルを観測し、新規ホストでの非引継ぎと試験ツールによる所有済みの子の復旧を確認する。 |
| G09 | 既設の試験 Basalt に対して External モードで `start` と `status`。有効認証では Ready、無効認証では `authentication`、待受のない試験ポートでは `unreachable`。各設定変更後にホストを再起動。 `stop` は `permission`。既存サーバーの PID、公開 API の応答と対象モデルの状態を前後で比較する。 |
| G10 | `basalt_python` を存在しない絶対パスと ComfyUI 自身の Python（`HOST_PY`）に順に指定する。各試行でホストを起動し直し、`start` が `config` となって Basalt の子・鍵が生成されないことを確認。ホストを有効設定で再起動し、今度は試験モデルに無効なパスを指定して同じ判定を確認。有効な試験モデルに直して `start` が Ready、停止後に残留がないことを確認する。 |

### 終了で残留したとき

- ComfyUI と切り離して、起動前に記録した管理外サービス、Ready 時の PID・親子関係・セッション、 `ss` の待受、有効 UID、プロセスの開始時刻と実行ファイルを照合する。名前やポートだけで対象を選ばない。強制終了の試験前に `ps -p "$BASALT_PID" -o pid,ppid,sid,lstart,comm` と `readlink "/proc/$BASALT_PID/exe"` の結果を保存しておく。
- 試験専用の systemd ユニットが所有している場合はそのユニットの停止・回収を使う。手動の場合は、照合できた試験 Basalt 本体に限り停止を要求し、子孫とリスナーを再確認する。PID 再利用を避けるため、長い間隔を空けて記録済み PID にシグナルを送らない。特定できない場合は稼働サービスの管理者に確認する。 `pkill` やプロセスグループ全体へのシグナルは使わない。
- 残留ルートとリスナーが終了したら、専用試験ソケットパスと、その起動のものと確認した `/tmp/comfyui-basalt-*` の個別ディレクトリだけを片付ける。Runtime から停止を再試行できる場合は先に `stop` を使う。鍵を表示せず、既存の Basalt キャッシュをそのまま使う。
- G07 で既存の起動経路による停止連動を確認できない場合は保留する。systemd の専用サービス cgroup でホストと Basalt をまとめる運用は残留を抑えられるが、シグナル順序や `TimeoutStopSec` を実測する必要がある。ホストに通常終了を要求するラッパーは起動方法に固有の終了経路なので、CLI と区別する。内部監督の有効性は G07 の CLI 再試験で判定する。

## GPU不要の検証と限界

```sh
python -B -m unittest discover -v
```

2026-12-16 JST の Cloud Linux 検証では、R01/R02 反映後に CPython 3.12.14 と 3.13.5 でそれぞれ40件成功、失敗0、skip 0。

受入ツール追加後、同じ Cloud Linux の CPython 3.12.14 と 3.13.5 で製品40件と受入ツール6件を確認した。受入ツールの検証には既存の Basalt ダブル、模擬 ComfyUI と実子プロセスを用い、設定拒否、ポートの非干渉、試験選択・再実行、失敗・中断時の証跡保持、確認済み PID の強制終了・復旧、判定集計、アーカイブ、秘密の除外を検証した。G01–G10 の実機判定は Gentoo 上の証跡で行う。

R04 では終了コードの取得遅延・不一致、UNIX ソケット観測エラー、同一セッションと TCP リスナーの残留、事前確認成功の表示に対する回帰テスト5件を追加した。

テストには模擬 HTTP、プロセス操作のダブル、通常終了と競合・回収を検査する Linux の実子プロセスを使用する。GPU、実モデル、ComfyUI、Basalt のインストールはテストに不要。CI は Linux の Python 3.10、3.12、3.13 で同じコマンドを実行する。

| 条件 | 検証箇所 |
| --- | --- |
| C01 / C17 | `test_entry` の通常インポート、ComfyUI 型の独立ホストでのソケットの有効化、固定操作、設定境界。 |
| C02 / C03 | `test_runtime` の明示起動、現時点の再照会、並行結果の共有、モデル実体とロード設定の変更検出。 |
| C04 / C05 / C06 | 起動中の503と200、登録失敗。R02 は実 venv、ホストと同一の環境、共有基底の別 venv、欠落・非 Python、検証期限・異常応答、Basalt の未起動と親環境の保持。C02/C03 で読取および再利用時の検証呼出し回数を確認。空・不正 JSON と起動引数も従来どおり検証。 |
| C07 / C08 / C09 / C10 | 早期終了と期限、回収後の再試行、固定・autoの競合、別 HTTP、認証無視と誤キー、所有ハンドル喪失と非干渉。 |
| C11 / C12 / C13 / C14 | 欠損と矛盾、補助照会、穏当・強制停止、残留子孫、停止と起動の競合、単体 Python の通常終了。R01 は回収直後の同一ポート取得、別サービスの非干渉、固定・auto の次回起動、既知 inode 残留と待受再観測での変化を検証。 |
| C15 / C16 | External 正常・401・到達不能・非対応、OS 操作と POST の不在、ファイル権限、秘密情報の非露出と清掃。 |
| C18 | `.github/workflows/b-1-tests.yml` の GPU 不要 CI。公開 HEAD のチェック結果は PR に記録する。 |
| HTTP 回帰 | `test_http` のリダイレクト、プロキシと環境の無効化、過大・不正応答、ヘッダー／本文の部分送信、DNS 期限。 |

上流ソースと調査時の確認は [上流調査のB-1追記](upstream-compatibility.md#b-1での追加確認) を参照。R03・R05 の自動テストと実機検証は [R03 実装記録](b-1-r03-implementation.md) と [B-1 正式受入記録](#b-1-正式受入記録) に記載した。

## B-2 から使う入口

`basalt_bridge.runtime.get_runtime()` でホストプロセスに共通の Runtime を取得し、現在の読み取り状態は `status()`、明示的な Managed 起動・再利用は `ensure_ready(ModelSpec(...))`、External 接続は `ensure_ready()` を呼ぶ。停止は Managed の `stop()`。B-1 の返り値は起動世代付きの `RuntimeState`。B-2 のモデル探索、ロード、切替、生成操作は B-1 の範囲外。
