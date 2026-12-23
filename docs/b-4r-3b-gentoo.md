# B-4R-3B　Gentoo での Managed テキスト単発生成

**[G03〜G07 段階受入 5/5 PASS](b-4r-3b-gentoo-record.md)。** 以下は試験時の手順。 [3A の段階受入](b-4r-3a-gentoo-record.md) で使ったホストは終了済み。新しい ComfyUI ホストを1回だけ起動し、G03 から G07 まで同じシェル、ホスト、ログ、モデルと Profile で進める。各コマンドは1件だけ投入する。本文と所有状態はユーザーが毎回確認する。B-4R 全体の正式受入は別途行う。

## 1　対象固定と起動

一般ユーザーの Bash で実行する。対象は [ドラフト PR #6](https://github.com/un-nyapo/ComfyUI-Basalt/pull/6) の **3B 準備完了報告の公開 HEAD**。3A の SHA は比較用。照合エラーなら進めない。

```bash
umask 077
STAGE=b4r3b
R2=99b9b2fe27a4cd6a50b871cf2a2133f431a78ef4
A3=f5433d554b5d2382c9feec0441ade8cf13833254
b4r3b_source() {
  read -erp '既存 ComfyUI-Basalt の絶対パス > ' SOURCE || return 1
  read -erp 'ComfyUI の絶対パス > ' COMFY || return 1
  read -rp '3B 公開 SHA > ' TARGET || return 1
  [[ $SOURCE = /* && $COMFY = /* && -f $COMFY/main.py && $TARGET =~ ^[0-9a-f]{40}$ ]] || return 1
  git -C "$SOURCE" status --short --branch || return 1
  git -C "$SOURCE" worktree list || return 1
  git -C "$SOURCE" fetch https://github.com/un-nyapo/ComfyUI-Basalt.git refs/heads/codex/b-4r-memory || return 1
  [[ $(git -C "$SOURCE" rev-parse FETCH_HEAD) = "$TARGET" ]] || return 1
  git -C "$SOURCE" merge-base --is-ancestor "$A3" "$TARGET" || return 1
  git -C "$SOURCE" diff --name-status "$R2" "$TARGET" || return 1
  git -C "$SOURCE" diff --exit-code "$R2" "$TARGET" -- . \
    ':!docs/b-4r.md' ':!docs/b-4r-3a-gentoo.md' ':!docs/b-4r-3a-gentoo-record.md' \
    ':!docs/b-4r-3b-gentoo.md' ':!tools/b4r3a.py' ':!tools/b4r3b.py' \
    ':!tests/test_b4r3a.py' ':!tests/test_b4r3b.py' || return 1
  git -C "$SOURCE" cat-file -e "$TARGET:tools/b4r3b.py" || return 1
  echo '3B SHA 照合済み'
}
b4r3b_source
```

「3B SHA 照合済み」と差分を確認後、以下を 3A と同じ実パスに合わせる。Qwen4-35B-A3B-Unbound NVFP4 v1.4 と Profile は旧 B-3 の準備済みルートを再利用する。`$COMFY/extra_model_paths.yaml` にある `basalt` ルートは自動読込。別の YAML を使った場合だけ `EXTRA` に指定する。同名ファイルの優先順、Profile のモデル参照先、追加 custom_nodes 内の Bridge 重複も確認する。

```bash
BASE="$COMFY"
PY="$COMFY/.venv/bin/python"
MODELS="$BASE/models"
OUTPUT="$BASE/output"
EXTRA=()  # 必要時のみ EXTRA=(--extra-model-paths-config /abs/extra.yaml)
CONFIG="$HOME/.config/comfyui-basalt/server.json"
MODEL=text.basalt
PROFILE=b3-load.json
read -erp 'B-3 で準備した basalt ルートの絶対パス > ' B3ROOT
PACK="$B3ROOT/$MODEL"
PORT=8218
BRIDGE="$SOURCE"
ls -ld "$PY" "$CONFIG" "$BASE/custom_nodes" "$MODELS" "$OUTPUT" "$PACK" "$B3ROOT/$PROFILE"
stat -Lc 'model device=%d inode=%i bytes=%s' "$PACK"
"$PY" -V
git -C "$COMFY" rev-parse HEAD
grep -E '^(MemTotal|MemAvailable|SwapTotal):' /proc/meminfo
nvidia-smi
```

1. この公開 HEAD の [3A 手順の STEP 1 と STEP 2](b-4r-3a-gentoo.md#trial-setup) だけ を順に実行する。STEP 0 は上記で置換済み。通常ノードを試験用 base にリンクし、Bridge だけを対象 worktree に限定する。`$RUN` が新規の `b4r3b-*`、Managed、stop_on_exit 有効、Manager 有効、pinned memory 無効、同時実行数1を確認する。Firefox・Steam・Xorg は維持し、他のジョブを投入しない。
2. STEP 2 後半で、Loader の required は model・profile・context_length・kv_cache、optional は vision・memory_policy として照合する。列挙に上記2件があり、既定 Auto、環境記録の初期状態 Stopped・世代0、ホスト PID・起動時刻、ComfyUI 0.47.0、Basalt 0.7.3、GPU とモデル実体が 3A 条件と合うことを確認する。失敗時は投入しない。
3. [3A STEP 4](b-4r-3a-gentoo.md#trial-review) の `b4r_inspect` と `b4r_snap`、[STEP 7](b-4r-3a-gentoo.md#trial-stop) の `b4r_stop_host` は **関数定義だけ** を同じ Bash で先に読み込む。G01・G02 や終了コマンドは実行しない。

## 2　ケースごとの投入と判定

[収集器](../tools/b4r3b.py) は 3A のテキストグラフと観測を使う。Context 8192、KV int8、Vision off、同じプロンプト・Sampling、画像・履歴・Memory Control なし。証跡用の SaveText 保存名は毎回変わる。

```bash
b4r3b_case() {
  [[ -s "$E/environment.json" && $PWD = "$BRIDGE" && $RUN = /tmp/b4r3b-* ]] || return 1
  "$PY" -B -m tools.b4r3b "$1" "$RUN" --expected-sha "$TARGET" \
    --host-pid "$HOST" --comfy-root "$COMFY" --port "$PORT" \
    --model "$MODEL" --profile "$PROFILE" "${@:2}" || return 1
  b4r_inspect "$1"
}
```

**各ブロックを別々に実行する。** `manual review required` は機械照合を通過した段階。`--confirm Gxx` は直前のケースについて下表と共通確認をすべて終えた合図。失敗・不明・計測不能・HOLD・非ゼロ終了・メモリ圧迫時は次を実行せず §3 へ。同じケースの再送や、ホストを再起動して途中からの再開はしない。

| ケース | Policy / Seed | 必須の Bridge POST（順に各1回） | 終了時の確認 |
| --- | --- | --- | --- |
| G03 | Keep / 21 | Load → Chat | 新規起動、世代1、Ready / Awake、external_sleep=false、所有 GPU 保持 |
| G04 | Keep / 22 | Chat | 同じ PID・世代で再生成、Awake と保持を継続。実時間を記録 |
| G05 | Sleep / 22 | Chat → Sleep | 同じ PID・世代、Ready / Asleep、external_sleep=true、所有 GPU 返却 |
| G06 | Unload / 23 | Wake → Chat → Unload | 同じ PID・世代、Ready / Unloaded、所有 GPU 返却。external_sleep の実測値を記録 |
| G07 | Auto / 24 | Load → Chat → Auto の返却経路 | 再起動要否を下記と照合。所有 GPU 返却、正常出力 |

表にない Load・Wake・Chat・Sleep・Unload は0回。G07 の Auto は全体 Sleep を優先し、必要なら Unload、最後に所有サーバー停止。各経路の理由、送信有無、成功と返却を分ける。Basalt 内部の復元を Bridge POST に加算しない。

### G03

```bash
b4r3b_case G03
```

Keep の GPU 保持は正常。Load の実効設定、Awake と所有セッションの使用量を確認する。Keep の間は別の GPU ジョブを開始しない。

### G04

```bash
b4r3b_case G04 --confirm G03
```

生成条件の変更は Seed だけ。Loader キャッシュの実測と Generate 再実行を照合する。短い連続生成の全体観測時間と Chat 時間を別々に記録し、性能に合否閾値を設けない。

### G05

```bash
b4r3b_case G05 --confirm G04
```

保存名を除いて G04 から Policy だけを変える。`$RUN/G04.json` と `$RUN/G05.json` は手元で比較し、Seed 22 のまま Loader と Generate が再評価され、サーバー再起動や Wake なしに Chat が送信されたことを確認する。

### G06

```bash
b4r3b_case G06 --confirm G05
```

[Runtime の _managed_generate と _explicit_release](../basalt_bridge/runtime.py) では、全体 Sleep から Wake 後に Chat を行い、明示 Unload でモデル解放を照合する。サーバー、待受、PID、世代が残り得る。Unloaded だけから external_sleep を推定しない。

### G07

```bash
b4r3b_case G07 --confirm G06
```

G06 の after と G07 の before が一致すること。Unloaded で external_sleep=false なら同一所有者のまま Load。true が残る場合だけ、旧所有者の停止・GPU 返却（旧世代の returned Stopped）→ 新世代の起動・同一構成確認 → Load の順で照合する。旧セッション・待受・GPU 行の消失も確認する。Policy 変更だけによる再起動は不合格。所有不明からの続行はしない。末尾の Auto 返却を旧世代の返却と混同しない。

### 全ケースの共通確認

- `$E/Gxx/summary.json` の identity、before／after、events、owner_before／owner_after と `before.json`、`tracked.json`、`after.json` を照合する。ホストと Managed の PID・起動時刻、世代、待受、モデル、実際の対象 SHA、前回末尾からの POST 連番を確認する。旧世代、別 GPU、ComfyUI 自身や他の拡張の使用分も区別する。
- `api.json` の success、automated 全項目、Seed・画像0、各制御結果、Chat HTTP 200、summary の reviewable、cached_nodes、Generate（2）の非キャッシュ、本文ありを照合し、ローカルの保存本文を毎回目視する。文章の一致や相違は条件にしない。
- `samples.jsonl` の MemAvailable、GPU 別空き、PID 別 compute と Bridge の release／returned を突き合わせる。Keep は Awake と所有使用量の維持、他はモデル状態と所有使用量の解放を確認する。全体の空きの完全一致は不要。3A STEP 4 の帰属・観測限界も適用する。
- 標本採取後の待ちは0.5秒。`timing.observation_s` は最初から最後の標本まで、`mean_interval_s` は実平均間隔、`chat_s` は Bridge の Chat 記録。制御の `control_estimates_s` は POST と応答の各ログ位置を初めて越えた標本の時間差で、同一標本内や欠落時は未取得。推定値を API 実測や性能保証に使わない。

## 3　停止・回収・提出

明示 Sleep／Unload の拒否・未達は、代替回復で GPU が戻っても FAIL。R-2 は応答喪失時に要求状態を再照合するが、制御結果の証跡不足は本手順では HOLD。自動再送しない。API 結果、最後の状態、回復経路、未取得箇所を記録する。異常時は手元で host.log、キュー、OOM、GPU を確認し、処理中は終端を待つ。元の試行と証跡を保持する。

**Keep での途中終了時も同じ手順。** ホストがアイドルで所有確認できたら必要に応じて `b4r_snap G04-extra --pid "$HOST"`（実施ケースに合わせて新しい名前）で終了前の保持を記録する。手動の解放要求は送らない。

```bash
b4r_stop_host
```

3A STEP 7 の関数は起動時刻・ログと pidfd を照合し、試験ホストだけに SIGTERM を送って起動シェルで wait する。確認不能時はシグナルを送らない。既に終了していれば終了コードと残留を確認する。監督の回収を待ってから別途実行する。

```bash
b4r_snap exit
"$PY" -m json.tool "$E/exit.json"
nvidia-smi
find "$E" -type f
```

同一ブートで追跡した全世代のプロセス、所有待受、GPU Compute の残留0と観測成功を確認する。残留や追跡漏れなら保留し、外部や PID 番号だけを頼りに停止しない。追跡 snapshot が一つもなければ回収判定不能と記録する。

`$E/notes.txt` に実測環境、各ケースの本文目視・キャッシュ・POST・時間・メモリ・所有状態・判定、途中終了理由、代替回復と終了回収を記入する。[3A STEP 7](b-4r-3a-gentoo.md#trial-stop) 末尾のアーカイブ作成ブロックを再利用する。共有前に個人パス・GPU UUID・boot ID 等は対応を保つ別名にし、秘密情報・生ログ・設定・グラフ・本文・reasoning は含めない。原本は非公開で保管する。
