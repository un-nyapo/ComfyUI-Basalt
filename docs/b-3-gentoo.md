# Gentoo での B-3 正式受入

正式受入対象の Bridge SHA は `56f3d0433384285da8c44d6de4d5d8a27847c104`。G01〜G18 の返却証跡は別の記録で判定する。補足試験も同じ SHA のクリーンな worktree で実施する。[証跡レビュー](b-3-gentoo-record.md) · [ドラフト PR #4](https://github.com/un-nyapo/ComfyUI-Basalt/pull/4)

## 1. 試験用のチェックアウトとデータ

次の変数を既存のインストールと再レビュー結果に合わせる。通常環境の custom nodes、Profile、モデル、ポート、キャッシュには変更を加えず、試験専用の base directory を利用する。ComfyUI 用と Basalt 用の Python は既存の専用環境を使う。試験用ポートは既存サービスと重ならない値を選び、標準の直列実行で試験する。

```bash
APPROVED_SHA='56f3d0433384285da8c44d6de4d5d8a27847c104'
BRIDGE_SOURCE='/path/to/ComfyUI-Basalt'
COMFY_ROOT='/path/to/ComfyUI'
COMFY_PY='/path/to/ComfyUI/.venv/bin/python'
BASALT_ROOT='/path/to/basalt'
BASALT_PY='/path/to/basalt/.venv/bin/python'
VISION_PACK='/path/to/vision-capable.basalt'
TEXT_PACK='/path/to/text-capable.basalt'
EXTERNAL_ID='Externalサーバーが広告するVision対応ID'
PORT=8218

# 古いブランチ名ではなく承認済みコミットをチェックアウトする。
git -C "$BRIDGE_SOURCE" fetch origin
git -C "$BRIDGE_SOURCE" cat-file -e "${APPROVED_SHA}^{commit}" || exit 1
RUN=$(mktemp -d "${TMPDIR:-/tmp}/basalt-b3.XXXXXXXX")
umask 077
git -C "$BRIDGE_SOURCE" worktree add --detach "$RUN/bridge" "$APPROVED_SHA" || exit 1
BRIDGE="$RUN/bridge"
test "$(git -C "$BRIDGE" rev-parse HEAD)" = "$APPROVED_SHA" || exit 1
test -z "$(git -C "$BRIDGE" status --porcelain --untracked-files=all)" || exit 1
mkdir -p "$RUN/comfy/custom_nodes" "$RUN/comfy/models/basalt" "$RUN/evidence"
ln -s "$BRIDGE" "$RUN/comfy/custom_nodes/ComfyUI-Basalt"
ln -s "$VISION_PACK" "$RUN/comfy/models/basalt/vision.basalt"
ln -s "$TEXT_PACK" "$RUN/comfy/models/basalt/text.basalt"

cd "$BRIDGE"
"$COMFY_PY" -B -m tools.b3_fixtures "$RUN/cases" --input-dir "$RUN/comfy/input" \
  --model vision.basalt --text-model text.basalt --external-id "$EXTERNAL_ID"
```

Loader の API 設定は各 JSON の `"1"."inputs"` にある。モデルは `model`、Profile は `profile`、Vision は `vision`、文脈／KV の明示上書きは `context_length`／`kv_cache`。Profile が必要な場合は試験用 `$RUN/comfy/models/basalt/` に JSON v2 のコピーを置き、対応する `models` 行の `model` を実ファイルへの絶対パスにする。配布 Profile の相対パスのままコピーすると別のファイルを指し得る。必要な場合は fixtures コマンドに `--profile vision.json --text-profile text.json` を追加する。G03 の auto/off/dynamic を比べる3ケースは Profile が `default`。G03 の Profile 優先ケースは後述のとおり別に設定する。External 用 JSON の Loader は登録 ID のみを使用する。

合成 PNG は固定寸法・固定画素で生成する。必要なグラフは `$RUN/cases` に揃う。GUI の再現には [従来テキスト](../examples/b-2-text-workflow.json)、[会話](../examples/b-3-conversation-workflow.json)、[画像バッチ](../examples/b-3-batch-workflow.json) を使い、Loader のモデル名を試験用に設定する。画像バッチのグラフは3枚の合成 PNG を使用する。

| 画像 | 寸法 | 期待される認識 |
| --- | --- | --- |
| red.png | 256×256 | 白地に赤い正方形1個 |
| blue.png | 256×256 | 白地に青い円2個 |
| green.png | 256×256 | 白地に緑の三角形3個 |
| wide.png | 384×256 | 白地に黄色い横長の長方形1個 |
| strip.png | 768×256 | 赤・青・緑の3画像を左から連結した帯。256×256 の3タイルに分割すると同じ順序になる |

## 2. 起動と実行

試験用 `$RUN/managed.json` の `basalt_root` と `basalt_python` を上記の実パスに設定する。`managed_port` は `"auto"`、`stop_on_exit` は `true` を使用する。External 時は別の `$RUN/external.json` に `mode: "external"` と `external_url`、必要な場合のみ `external_key_file` を設定する。設定ファイルの詳細は [B-1 のサーバー設定](b-1-server-management.md#実装と設定)。設定ファイルやキーは証跡に含めない。

次の例で Managed 設定を作れる。External の鍵が必要な場合は、鍵を1行だけ保存した0600ファイルの絶対パスを `external_key_file` に指定する。

```bash
"$COMFY_PY" -B - "$RUN/managed.json" "$BASALT_ROOT" "$BASALT_PY" <<'PY'
import json
import sys
from pathlib import Path
Path(sys.argv[1]).write_text(json.dumps(dict(mode="managed", basalt_root=sys.argv[2],
    basalt_python=sys.argv[3], managed_port="auto", stop_on_exit=True)) + "\n")
PY
```

以下の関数は現在の試験ホストを停止した後の別セッションにも使える。ケース間で同一プロセスを使うのは表で明記した比較だけ。独立ケースの予想 Chat 回数は新しいセッションを前提とする。ホストごとに新規ログを使う。`$RUN` 内で起動する通常のワークフローは、試験対象以外をキューに入れない。

```bash
start_trial() {
  LOG="$RUN/$1.log"
  CONFIG="$RUN/$2.json"
  CONTROL="$RUN/control-$1"
  test "$(git -C "$BRIDGE" rev-parse HEAD)" = "$APPROVED_SHA" || return 1
  test -z "$(git -C "$BRIDGE" status --porcelain --untracked-files=all)" || return 1
  mkdir -m 0700 "$CONTROL" || return 1
  (set -C; printf 'B3 acceptance Bridge SHA %s\n' "$APPROVED_SHA" > "$LOG") || return 1
  (
    cd "$COMFY_ROOT" || exit 1
    export COMFYUI_BASALT_CONFIG="$CONFIG"
    export COMFYUI_BASALT_TEST_SOCKET_DIR="$CONTROL"
    exec "$COMFY_PY" -B main.py --base-directory "$RUN/comfy" \
      --listen 127.0.0.1 --port "$PORT" --disable-auto-launch \
      --disable-all-custom-nodes --whitelist-custom-nodes ComfyUI-Basalt
  ) >>"$LOG" 2>&1 &
  HOST_PID=$!
  printf 'trial host PID %s\n' "$HOST_PID"
}

case_run() {
  local case="$1" count="$2"
  shift 2
  (cd "$BRIDGE" && "$COMFY_PY" -B -m tools.b3_acceptance \
    "$RUN/cases/$case.json" "$RUN/evidence/$case.json" \
    --expected-sha "$APPROVED_SHA" --comfy-root "$COMFY_ROOT" \
    --log "$LOG" --port "$PORT" --host-pid "$HOST_PID" --chats "$count" "$@")
}

start_trial managed-01 managed
# Ready がログに表示された後
case_run G01 1 --seeds 11 --image-counts 0
```

証跡ツールは承認 SHA、未変更のチェックアウト、セッションログ先頭の SHA、指定した ComfyUI PID の待受所有を照合する。自動判定は API の終端状態、Chat POST 回数・連番、指定された Seed・画像数に限る。終了コードが0でも認識内容、GPU 返却、終了回収、GUI は別に照合する。

## 3. 所有 PID と GPU の照合

ComfyUI 側で試験専用ソケットを有効にしたので、別端末から次を実行できる。読み取った Runtime 状態のモード・世代・PID・ポートを記録する。Managed の制御は試験専用ソケットの所有子に対してだけ行う。

```bash
cd "$BRIDGE"
export COMFYUI_BASALT_TEST_SOCKET_DIR="$CONTROL"
"$COMFY_PY" -B -m basalt_bridge.testing send status
```

初回 Chat 前、Chat 実行中、返却後を別ファイルに記録する。試験中の `OWNER_PID` と `BASALT_PORT` は Runtime 状態、または専用ログの `managed Ready` の同じ世代から採る。実行中に status が一時的に取得できないときはログの PID から採取し、返却後に世代を照合する。短い処理で実行中の計測を取り逃した場合は長めの Prompt・Max Tokens で専用セッションをやり直す。

```bash
snap() {
  local name="$1"
  shift
  (cd "$BRIDGE" && "$COMFY_PY" -B -m tools.b3_acceptance snapshot \
    "$RUN/evidence/$name.json" --expected-sha "$APPROVED_SHA" "$@")
}

snap G13-before --pid "$HOST_PID" --listen-port "$PORT"
# 別端末で case_run G13 を開始し、Chat 実行中に記録
snap G13-during --pid "$HOST_PID" --pid "$OWNER_PID" \
  --listen-port "$PORT" --listen-port "$BASALT_PORT"
snap G13-after --pid "$HOST_PID" --previous "$RUN/evidence/G13-during.json" \
  --listen-port "$PORT" --listen-port "$BASALT_PORT"
# G17 の終了後は終了直前の snapshot を指定し、ホスト PID の再指定は省く。
snap G17-after --previous "$RUN/evidence/G17-during.json" \
  --listen-port "$PORT" --listen-port "$BASALT_PORT"
```

- 同じ boot ID の PID と `start_ticks`、PPID、セッションを突き合わせる。ComfyUI 配下の監督、Runtime が報告した Basalt 本体、その子孫と同じセッションのプロセスを追う。待受ポートはソケット inode と PID を照合する。PID が再利用されていれば旧プロセスと分けて記録する。
- `compute_by_session` は NVIDIA の compute PID・GPU UUID・使用 MiB を試験プロセスと照合したもの。実行中に Basalt 側の GPU PID を捉え、返却後はその PID 群と子孫で選択 GPU の保持が解消したことを確認する。プロセスが Sleep で生存しても GPU 0 MiB と待受の継続は両立する。G17 では PID／待受の終了も必要。ComfyUI 自身の GPU 使用量は Basalt 分から分ける。
- `compute_observation_available=false`、GPU 使用量 `N/A`、旧 PID と子孫を追跡できない場合は保留。単独の `memory_before`／`memory_after` はマシン全体の前後値。PID 未指定で得た空リストだけで GPU 残留を判定しない。前後の RAM、GPU UUID、Bridge の `returned` 記録、後続の GPU 処理も併せて確認する。
- 既存の [B-1 G05〜G10](b-1-server-management.md) で通常停止・終了・想定するサービス停止の所有権を再確認する。B-1／B-2 の設定例（[B-1](../tools/b1_acceptance.example.json)・[B-2](../tools/b2_acceptance.example.json)）を `$RUN/b1.json`・`$RUN/b2.json` にコピーし、ComfyUI と Basalt の既存パス、既存テキストモデルと Profile を入力する。B-2 の `expected_sha` は同じ承認 SHA に固定する。試験ホストを終了してから、承認済み worktree で別セッションとして実行する。

```bash
cd "$BRIDGE"
"$COMFY_PY" -B -m tools.b1_acceptance run "$RUN/b1.json" --output "$RUN/evidence/b1"
"$COMFY_PY" -B -m tools.b2_acceptance run "$RUN/b2.json" --output "$RUN/evidence/b2" --interrupt
```

## 4. G01〜G18 実行表

回数は **実送信された Chat POST**。制御 POST は別に確認する。表のコマンドは上記 `case_run` で実行する。角括弧で示す Seed／画像数は送信順。手動の判定は自動結果に追記し、意味認識が不十分なら「成功応答あり」でも PASS にしない。

| ID | コマンドと期待値 | 自動判定と目視条件 |
| --- | --- | --- |
| G01 | `case_run G01 1 --seeds 11 --image-counts 0` | 旧形式で成功し、本文と reasoning を保存。以前の B-2 ワークフローも GUI で開いて出力0／1を確認。Vision off。 |
| G02 | `case_run G02 1 --seeds 21 --image-counts 1` | 赤い正方形1個と認識。本文・reasoning が別ファイル。 |
| G03 | `case_run G03-auto 1 --seeds 31 --image-counts 1`、`case_run G03-off 0 --expect execution_error`、`case_run G03-dynamic 1 --seeds 33 --image-counts 1` | 新規画像なしでも履歴の青い円を再送し、auto は dynamic。off は拒否。dynamic は成功。auto → off 拒否 → dynamic の順で実行し、同一実効値では既存世代を再利用する。Profile の比較は下記。 |
| G04 | `case_run G04-off 0 --expect execution_error` と `case_run G04-limit 0 --expect execution_error` | off で画像を拒否し、17枚のバッチを画像上限で拒否。必要なら既知の非 Vision モデルの Loader を dynamic にした別ケースで、ロードまたは Chat の前に能力拒否を確認。CPU の不正テンソル検証も照合。 |
| G05 | `case_run G05 1 --seeds 51 --image-counts 2` | 256×256 の赤い正方形、384×256 の黄色い横長長方形の順に区別。 |
| G06 | `case_run G06 1 --seeds 61 --image-counts 3` | 2枚バッチと1枚バッチを1 Chat に展開。赤の1、青の2、緑の3を順どおり識別。 |
| G07 | `case_run G07 3 --seeds 4294967295,0,1 --image-counts 1,1,1` | 3回答の対応と32ビット折り返し。保存ファイルはそれぞれの画像だけを説明。 |
| G08 | `case_run G08 3 --seeds 81,81,81 --image-counts 1,1,1` | 標準 Split Image into List of Tiles の3要素。赤→青→緑、論理実行ごとに同じ基準 Seed。 |
| G09 | `case_run G09 2 --seeds 91,92 --image-counts 0,0` | 最初の応答に MINT、続く応答が先の指定を再現。System 継承を確認。末尾 user に追記を衝突させる別ケースは下記。 |
| G10 | `case_run G10 2 --seeds 101,102 --image-counts 1,1` | 2回目に画像端子なし。過去画像だけで Vision を適用し、1回目の色と2回目の個数が正しい。 |
| G11 | `case_run G11-follow 6 --seeds 111,112,113,114,114,114 --image-counts 1,1,1,1,1,1` | 3つの会話を次の Generate に接続。各回答が共通の few-shot（オレンジ色の星2個）と自分の画像だけを区別する。別フレームの画像が混ざらない。reasoning の非再送は固定版の回帰結果も照合。 |
| G12 | 同じ新規ホストで `case_run G12-warm 1 --seeds 21 --image-counts 1` → `case_run G12-downstream 0` → `case_run G12-seed 1 --seeds 121 --image-counts 1` → `case_run G12-image 1 --seeds 21 --image-counts 1` → `case_run G12-history 1 --seeds 21 --image-counts 1` | 下流のファイル名変更だけでは再送しない。Seed・画像・履歴の変更は各1回。失敗後の非キャッシュは G15 の再実行で確認。 |
| G13 | `case_run G13 3 --seeds 131,132,133 --image-counts 1,1,1` と前・中・後 snapshot | 初回 Load または Wake 合計1回、Chat の途中で追加の GPU 確保・返却は0回、最後に返却確認1回。実行中の PID と前後の GPU/RAM を照合。 |
| G14 | `case_run G14 1 --seeds 141 --image-counts 1` と前・中・後 snapshot | 緑の三角形3個。返却後に試験環境で通常使う GPU ワークフローを1件キューに入れ、成功を確認。所有 PID 群と別 GPU の残留を照合。 |
| G15 | 下記の中断・第2フレーム失敗手順 | 中断後の後続 Chat なし、出力0件、回復後の全件成功。故障 fixture では該当試行の診断と無再送。 |
| G16 | External セッションで `case_run G16 3 --seeds 161,162,163 --image-counts 1,1,1` | 実オペレーター管理サーバーで画像認識と各フレームの処理。Bridge の制御 POST 0を確認。途中の能力変更は固定版 R01 fixture で照合し、稼働サービスの能力は切り替えない。 |
| G17 | `case_run G17-ready 1 --seeds 171 --image-counts 1` 後に所有状態を記録し、通常の終了。新しい試験ホストでは `case_run G17-running 1 --seeds 172 --image-counts 1 --expect interrupted` の Chat 中に同じ終了操作 | 終了中に API ごと停止したケースは API が終端を返さないため自動状態は保留になり得る。終了直前の所有 PID 群と待受が消え、所有外のサービスへの停止操作がないことを別に確認。 |
| G18 | `case_run G18 1 --seeds 181 --image-counts 1`。旧テキスト・会話・画像バッチの workflow を GUI で読み込む | 黄色の横長長方形1個。画像端子の追加・削除、Messages の型付き接続、Batch 3出力、保存・再読込と API JSON を目視確認。 |

### G03 Profile と G09 ロールの補足

G03 は試験用 JSON v2 Profile を2つ作り、同じモデル・GPU・Context・KV 値で `models` の対象行の `vision` だけを `"off"`／`"dynamic"` にする。`G03-profile.json` の `1.inputs.profile` を off Profile、`vision` を `"auto"` として **0 Chat／execution_error** を採取する。次に別の JSON コピーで Loader `vision: "dynamic"` を指定し、Profile は同じまま **1 Chat／Seed 34／画像1** を確認する。別名で保存し、証跡の上書きを避ける。逆方向は dynamic Profile を選び Loader を off にした場合に **0 Chat**。有効な Profile や GPU 設定を用意できない場合は該当組合せを保留にする。

G09 のロール拒否は `G03-auto.json` の最後の Generate に空でない Prompt を指定し、末尾 user と衝突させる。別名で実行し、`--chats 0 --expect execution_error` を確認する。G10 の第2 Chat では新しい IMAGE 接続がない状態を API JSON から確認する。

### G15 安全な中断と第2フレーム失敗

**ネイティブ Managed 中断**。新しい試験ホストの状態で、長めの3枚ケースを開始する。

```bash
case_run G15 2 --seeds 151,152 --image-counts 1,1 \
  --expect interrupted --job-id-file "$RUN/g15.job"
```

別端末でこのケース専用ログの `Basalt chat input` に第2フレーム Seed 152 が現れ、第3フレーム Seed 153 がまだ出ていないことを確認したら、試験ジョブの UUID を指定して中断する。タイミングを取り逃した場合は該当試行を保留にし、新しいセッションと証跡名で再試行する。GPU 返却を確認してから同一グラフを別名にコピーし、`--chats 3 --seeds 151,152,153 --image-counts 1,1,1` で回復を確認する。

```bash
cd "$BRIDGE"
"$COMFY_PY" -B - "$PORT" "$RUN/g15.job" <<'PY'
import sys
from pathlib import Path
from tools.b2_acceptance import api
job = Path(sys.argv[2]).read_text().strip()
status, _ = api.call(int(sys.argv[1]), "/interrupt", {"prompt_id": job})
assert status == 200
PY
```

**決定的な第2フレーム失敗**。実サービスから離れたループバックの [既存 B-2 障害 fixture](../tools/b2_acceptance/fault_server.py) を使う。別端末で `"$COMFY_PY" -B -m tools.b2_acceptance.fault_server` を Bridge ルートから実行する。表示された URL を `FIXTURE_URL` とし、下の試験専用 External 設定で起動する。モデルは `sample`。fixture は第2 Chat だけに不正な Unicode の reasoning を返す。Chat の wire は HTTP 200、Bridge の判定は応答エラーになる。

```bash
printf '%s\n' test-external-secret > "$RUN/fixture.key"
"$COMFY_PY" -B - "$RUN/fixture.json" "$FIXTURE_URL" "$RUN/fixture.key" <<'PY'
import json
import sys
from pathlib import Path
Path(sys.argv[1]).write_text(json.dumps(dict(mode="external", external_url=sys.argv[2],
    external_key_file=sys.argv[3])) + "\n")
PY
start_trial external-fixture fixture
# Ready を確認してから実行
case_run G15-fixture 2 --seeds 154,155 --image-counts 1,1 --expect execution_error
cp "$RUN/cases/G15-fixture.json" "$RUN/cases/G15-fixture-recover.json"
case_run G15-fixture-recover 3 --seeds 154,155,156 --image-counts 1,1,1
```

第1回は `output_nodes=0`、Chat 2件、後続なし。`basalt_error=invalid_response`、`invalid_utf8=true`、`failed_request_id=chatcmpl-000000000000000000000002` を照合する。fixture を Ctrl+C で終了するとメソッドと固定ルートだけが表示される。第2試行に関連する読み取りと、制御 POST 0を確認する。Managed での不正応答後の GPU 回収は実 Basalt の応答を改変せず、固定 CPU 回帰と上のネイティブ中断・回復の結果を併記する。CPU fixture の成功をネイティブ GPU での故障注入成功として記録しない。

### G17 所有子を停止する

通常停止はいつもの方法を試験ホストだけに適用する。CLI でバックグラウンド起動したホストの停止試験は、[B-1 の CLI SIGTERM／通常終了手順](b-1-server-management.md#起動状態終了) と同じく試験ホスト単体へ SIGTERM を用いる。直前の `snap` で確認した PID・起動時刻を再照合してから `kill -TERM "$HOST_PID"` を実行する。起動シェルで `if wait "$HOST_PID"; then exit_code=0; else exit_code=$?; fi` を実行し、その後 `printf 'Exit status: %s\n' "$exit_code"` を試験別の証跡ファイルへ記録する。`wait` 自体をパイプの中で実行すると別のシェルが子を待つため終了コードを取得できない。終了操作の間に PID が変わった場合は保留にする。稼働中ケースで API ごと停止した場合、送信ツールが終端を取れなければ `unverified` として記録する。終了後 snapshot で、記録したホストと Basalt 子孫の起動時刻・セッション・待受を照合する。

## 5. 結果の記入と返却

新しい試行では [結果表の列](b-3-gentoo-results.tsv) を使い、`$RUN/evidence` に試行専用の表を作る。各行に `PASS`／`FAIL`／`保留`／`未実施`、対応する証跡ファイル名、自動検証と目視結果を記入する。承認 SHA、上流版、モデル名・版、変更した Profile の許可項目、GPU／RAM、OS、試験条件を同じディレクトリに記録する。認識に失敗した場合は対象の合成画像名と観察した誤りを記す。固定 CPU 回帰だけの項目や取得できなかった GPU 証跡は実機の PASS にしない。

返す範囲は記入済み結果表、試験条件、ツールが出力した JSON、共有可能な合成画像の結果・目視証跡、B-1／B-2 の別試験結果。通常の ComfyUI ログ、受入用設定、認証キー、`/history` のイベント全体は試験機に留める。証跡を整理してからアーカイブと SHA256 を作る。

```bash
tar -C "$RUN" -czf "$RUN/b3-acceptance.tar.gz" evidence
(cd "$RUN" && sha256sum b3-acceptance.tar.gz > b3-acceptance.tar.gz.sha256)
```
