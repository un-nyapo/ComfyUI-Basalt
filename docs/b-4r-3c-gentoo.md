# B-4R-3C　Gentoo での Managed Memory Control

**[G08a〜G13 段階受入 8/8 PASS](b-4r-3c-gentoo-record.md)。終了回収も PASS。** 以下は[実機対象 SHA に固定した試験時の手順](https://github.com/un-nyapo/ComfyUI-Basalt/blob/687b3c785aabeb6925dffc6a184beafc6d0d83ad/docs/b-4r-3c-gentoo.md)。記録公開後のブランチ先端は試験対象と異なる。[3B の記録](b-4r-3b-gentoo-record.md) と同じ通常環境で、試行専用の新規 ComfyUI ホストを1回だけ起動する。G08a から G13 まで同じ Bash、ホスト、ログ、モデル、Profile を使う。

## 1　新しい Bash で対象を固定する

一般ユーザーで開始する。各ブロックの成功と表示を確認して進む。異常・不明・メモリ圧迫時は以降の投入を止めて §5 へ。再送・別ジョブ・手動解放・意図的な枯渇・Manager の更新は行わない。

```bash
umask 077
STAGE=b4r3c
R2=99b9b2fe27a4cd6a50b871cf2a2133f431a78ef4
B3TEST=273203faabb0d41b5255a0bff56f45995a24e2cd
START=92473617cae8d757e51308daae74af0c64150983
b4r3c_source() {
  read -erp 'Bridge の既存リポジトリの絶対パス > ' SOURCE || return 1
  read -erp 'ComfyUI の絶対パス > ' COMFY || return 1
  read -rp '独立レビュー済み 3C 公開 SHA > ' TARGET || return 1
  [[ $SOURCE = /* && $COMFY = /* && -f $COMFY/main.py && $TARGET =~ ^[0-9a-f]{40}$ ]] || return 1
  git -C "$SOURCE" status --short --branch || return 1
  git -C "$SOURCE" worktree list || return 1
  git -C "$SOURCE" fetch https://github.com/un-nyapo/ComfyUI-Basalt.git refs/heads/codex/b-4r-memory || return 1
  [[ $(git -C "$SOURCE" rev-parse FETCH_HEAD) = "$TARGET" ]] || return 1
  git -C "$SOURCE" merge-base --is-ancestor "$R2" "$B3TEST" || return 1
  git -C "$SOURCE" merge-base --is-ancestor "$B3TEST" "$START" || return 1
  git -C "$SOURCE" merge-base --is-ancestor "$START" "$TARGET" || return 1
  git -C "$SOURCE" diff --name-status "$R2" "$TARGET" || return 1
  git -C "$SOURCE" diff --exit-code "$R2" "$TARGET" -- . ':!docs' ':!tests' ':!tools' || return 1
  git -C "$SOURCE" diff --exit-code "$START" "$TARGET" -- . \
    ':!docs/b-4r-3a-gentoo.md' ':!docs/b-4r-3c-gentoo.md' ':!tests/upstream_cpu.py' \
    ':!tests/test_b4r3c.py' ':!tools/b4r3c.py' ':!tools/b4r3c_fixture.py' || return 1
  git -C "$SOURCE" cat-file -e "$TARGET:tools/b4r3c_fixture.py" || return 1
  echo '3C SHA 照合済み'
}
b4r3c_source
```

「3C SHA 照合済み」と試験・文書のみの差分を確認する。worktree 一覧から停止済みの試験用 detached checkout を選び、パスと元 SHA を手元に控える。通常運用の checkout は切り替えない。旧 RUN 配下の checkout しかない場合は更新せず、下の関数の代わりに `BRIDGE="$SOURCE"` を指定し、§2 の 3A STEP 1 で対象 SHA が異なる場合の新規 detached 作成を利用する。

```bash
b4r3c_update() {
  local status
  read -erp '既存の試験用 detached worktree の絶対パス > ' BRIDGE || return 1
  [[ $BRIDGE = /* ]] || return 1
  BRIDGE=$(realpath -e "$BRIDGE") || return 1
  [[ $BRIDGE != */b4r3[ab]-* && $(git -C "$BRIDGE" rev-parse --show-toplevel) = "$BRIDGE" ]] || return 1
  [[ $(git -C "$BRIDGE" rev-parse --path-format=absolute --git-common-dir) = \
     "$(git -C "$SOURCE" rev-parse --path-format=absolute --git-common-dir)" ]] || return 1
  [[ $(git -C "$BRIDGE" rev-parse --abbrev-ref HEAD) = HEAD ]] || return 1
  status=$(git -C "$BRIDGE" status --porcelain --untracked-files=all) || return 1
  [[ -z $status ]] || { printf '%s\n' "$status"; return 1; }
  git -C "$BRIDGE" switch --detach "$TARGET" || return 1
  [[ $(git -C "$BRIDGE" rev-parse HEAD) = "$TARGET" ]] || return 1
  git -C "$BRIDGE" status --short --branch
}
b4r3c_update
```

変更・未追跡ファイルがあれば停止する。reset、clean、強制切替はしない。

## 2　実効環境と新規ホスト

3B と同じ値に合わせる。旧 B-3 のモデルルートと既存の Managed 設定（0600、専用 Python、stop_on_exit=true）を再利用する。自動読込の `extra_model_paths.yaml` 以外に必要な YAML だけを EXTRA に指定する。

```bash
BASE="$COMFY"
PY="$COMFY/.venv/bin/python"
MODELS="$BASE/models"
OUTPUT="$BASE/output"
EXTRA=()
CONFIG="$HOME/.config/comfyui-basalt/server.json"
MODEL=text.basalt
PROFILE=b3-load.json
read -erp '旧 B-3 の basalt ルートの絶対パス > ' B3ROOT
PACK="$B3ROOT/$MODEL"
PORT=8218
ls -ld "$PY" "$CONFIG" "$BASE/custom_nodes" "$MODELS" "$OUTPUT" "$PACK" "$B3ROOT/$PROFILE"
stat -Lc 'model device=%d inode=%i bytes=%s' "$PACK"
"$PY" -V
git -C "$COMFY" rev-parse HEAD
cat /etc/gentoo-release
uname -r
lscpu | grep '5950X'
grep -E '^(MemTotal|MemAvailable|SwapTotal):' /proc/meminfo
nvidia-smi
```

Gentoo／XFCE、Ryzen 9 5950X、RAM 64 GiB、swap なし、RTX 5070 Ti 16 GB、NVIDIA 620.70.06、Python 3.13.18、ComfyUI 0.47.0（`7f20a415bf002e077efb04698fe8e49bf610a01c`）、Basalt 0.7.3（`7bfd9828d1e3884098b591988b09e1d44c4429a0`）を照合する。Firefox、Steam、Xorg、通常拡張を維持。Qwen4-35B-A3B-Unbound NVFP4 v1.4 の実体、Profile 内の参照、同名ファイルの優先順、全 custom_nodes ルートに旧 Bridge や同名 fixture がないことを確認する。

1. **この SHA の** [3A STEP 1](b-4r-3a-gentoo.md#trial-setup) だけを実行する。STEP 0 は §1 で置換済み。新しい `/tmp/b4r3c-XXXXXXXX`、空の evidence、専用 base・ctl、Bridge 実体と SHA、Managed 設定・Basalt 実体を照合する。過去の RUN を引き継がない。
2. 次のリンクを作成する。通常の custom_nodes には追加しない。

```bash
[[ $STAGE = b4r3c && $RUN = /tmp/b4r3c-???????? && $NODES = "$RUN/base/custom_nodes" &&
   $E = "$RUN/evidence" && ! -e $LOG && ! -e $E/environment.json ]] &&
  ln -sT -- "$BRIDGE/tools/b4r3c_fixture.py" "$NODES/b4r3c_fixture.py"
```

3. [3A STEP 2](b-4r-3a-gentoo.md#trial-setup) の起動ブロックだけを実行し、起動完了を待つ。新しい host.log、試験リンク各1件、通常拡張、Manager 有効、pinned memory 無効、同時実行数1、loopback 待受、キューが空であることを確認する。停止用に同じシェルで [STEP 4 の b4r_snap](b-4r-3a-gentoo.md#trial-review) と [STEP 7 の b4r_stop_host](b-4r-3a-gentoo.md#trial-stop) の **関数定義だけ** を読み込む。停止コマンドは §5 まで実行しない。
4. 3A STEP 2 後半のログ・初期状態・環境記録ブロックを **1回だけ** 実行する。`trial.private_json` は排他作成。既存ファイル、取得不能、重複読込、設定不一致なら中止する。Loader の required に model、profile、context_length、kv_cache、optional に vision、memory_policy、既定 Auto、両選択名の列挙、初期 Managed / Stopped・世代0、ホスト PID・起動時刻、版、GPU、モデルの device・inode を照合する。3A STEP 3 以降のケースは投入しない。

```bash
grep -E 'b4r3c_fixture|ComfyUI-Basalt|IMPORT FAILED|Manager|pinned' "$LOG"
"$PY" -B - "$PORT" <<'PY'
import sys
from tools.b2_acceptance import api
port = int(sys.argv[1])
for name in ("BasaltMemoryControl", "B4R3CSource", "B4R3CList", "B4R3CReceive"):
    code, data = api.call(port, "/object_info/" + name)
    if code != 200 or name not in data:
        raise SystemExit("missing " + name)
    print(name, data[name]["output_is_list"], data[name]["output_node"])
code, queue = api.call(port, "/queue")
if code != 200 or queue["queue_running"] or queue["queue_pending"]:
    raise SystemExit("check queue")
PY
```

## 3　1件ずつ投入

[収集器](../tools/b4r3c.py) は各ケースのディレクトリを排他作成する。G08a 以外は直前の確認指定・機械照合済み証跡・同一ホスト・状態と所有・POST 連番を必要とする。次の関数を定義する。

```bash
b4r3c_case() {
  local answer
  [[ $STAGE = b4r3c && $PWD = "$BRIDGE" && $RUN = /tmp/b4r3c-???????? &&
     $E = "$RUN/evidence" && -s $E/environment.json ]] || return 1
  read -rp "直前の確認完了後、投入する $1 を入力 > " answer || return 1
  [[ $answer = "$1" ]] || return 1
  "$PY" -B -m tools.b4r3c "$1" "$RUN" --expected-sha "$TARGET" \
    --host-pid "$HOST" --comfy-root "$COMFY" --port "$PORT" \
    --model "$MODEL" --profile "$PROFILE" "${@:2}" || return 1
  "$PY" -m json.tool "$E/$1/summary.json"
  "$PY" -m json.tool "$E/$1/api.json"
  "$PY" -m json.tool "$E/$1/after.json"
  less "$E/$1/samples.jsonl"
  "$PY" -m json.tool --no-ensure-ascii "$RUN/$1-local.json"
}
```

**各ブロックは別々に実行し、毎回 §4 を完了してから次へ。** 初回は §2 の確認後に限る。`manual review required` は機械照合済みの意味。HOLD・非ゼロ・未取得・不整合時は §5 へ。確認の省略や一括実行はしない。

| ケース | 入力／Seed | Control | 必須の Bridge POST（順に各1回） | 後続到達・終了時 |
| --- | --- | --- | --- | --- |
| G08a | trial-G08a | Sleep | なし | Stopped、世代0 |
| G08b | trial-G08b | Unload | なし | 同上 |
| G08c | trial-G08c | Shutdown | なし | 同上 |
| G09 | Keep / 31 | Sleep | Load → Chat → Sleep | 世代1、Ready / Asleep、external_sleep=true |
| G10 | Keep / 31 | Sleep | なし | 同じ所有者・世代、Asleep 維持 |
| G11 | Keep / 32 | Unload | Wake → Chat → Unload | 同じ所有者・世代、Ready / Unloaded、external_sleep は実測 |
| G12 | Keep / 33 | Sleep | Load → Chat → Sleep | Ready / Asleep、external_sleep=true、3件受取 |
| G13 | Keep / 34 | Shutdown | Wake → Chat | Stopped、世代維持、ホスト存続 |

### G08a

```bash
b4r3c_case G08a
```

Loader・Generate を通らない STRING → Control → 受取。起動・登録・Managed PID・待受・所有 GPU 使用がないこと、入力と受取の一致を以下の2件でも個別に確認する。

### G08b

```bash
b4r3c_case G08b --confirm G08a
```

### G08c

```bash
b4r3c_case G08c --confirm G08b
```

### G09

```bash
b4r3c_case G09 --confirm G08c
```

以降は同じテキスト設定で context=8192、KV int8、Vision off、画像0。初回だけ起動・登録・実効構成を照合。生成直後の Awake・external_sleep=false と Control による Sleep を分ける。

### G10

```bash
b4r3c_case G10 --confirm G09
```

G09 からノード6の label のみ変更。1・2 のキャッシュ、5・6 の実行、G09 と同じ本文、POST なしの解放再確認が必須。

### G11

```bash
b4r3c_case G11 --confirm G10
```

Unload 後の external_sleep を status、returned、後続の3点で確認する。G12 の前に値を記録する。

### G12

```bash
b4r3c_case G12 --confirm G11
```

生成1回 → 標準 STRING list 作成 → Control 1回 → list 受取1回。本文に付けた `0|`、`1|`、`2|` の順序・内容・件数を照合する。G11 で false なら同一所有者。true が残った場合だけ [Runtime](../basalt_bridge/runtime.py) に従い旧世代の停止・解放確認後に世代を1つ進め、再登録した同一構成で Load する。旧所有者の残留や理由不明な再起動は認めない。

### G13

```bash
b4r3c_case G13 --confirm G12
```

Shutdown は Runtime の所有プロセス停止。Shutdown 用 POST は存在しない。旧 PID・監督・セッション・待受・Compute の消失、ホスト自身の PID・起動時刻・待受の継続、後続出力の取得を確認し、§5 へ。

## 4　毎回の照合

- **自動**　`api.json` の outcome、automated 全項目と `summary.json` の reviewable、result、events、trace を見る。履歴のグラフ・キャッシュ・唯一の出力6、POST 連番・経路・応答、Seed・画像数、操作前後の Runtime 状態、所有と GPU 返却を照合する。G08 と G10 は Chat 0件。G10 は既に Asleep でも release・returned を要する。表にない POST、代替回復、証跡欠落は通さない。
- **順序の根拠**　[試験専用 fixture](../tools/b4r3c_fixture.py) は対象 prompt ID で製品の execute と memory_control をそのまま呼び、同じ host.log に単調時計・ノード ID・Runtime 保持状態を記録する。5 の enter（入力と操作）→ call（対象操作）→ done（Runtime 正常復帰）→ return（Control 出力）→ 6 の receive を各1回、時刻とバイト位置の両方で照合。生成時は Chat 成功後に enter。稼働時は call と done の間に必要な制御・所有 GPU 解放確認・returned が入る。G12 は直前の list も含め、各要素の SHA-256 列を履歴の受取値と比較する。追加の状態照会・Sleep・待機をグラフに入れない。
- **ユーザー確認**　`$RUN/Gxx.json` の接続と実効設定、`$RUN/Gxx-local.json` の本文・識別子、ログのエラーや他の投入がないことを毎回手元で確認する。履歴とこのローカルファイルは非提出。before・tracked・after の各 JSON でホスト、監督、Managed PID・起動時刻・世代・待受を追い、samples.jsonl の MemAvailable・GPU 空き・Compute と release、returned を突き合わせる。ホストや他の拡張、外部 Graphics を所有量に含めない。G08 の子や待受の変化、帰属不明、GPU 計測不能は保留。
- **限界**　後続時点の状態は Runtime の直近の確定値。OS・GPU の同時測定ではない。外部標本は投入前・完了後と採取後約0.5秒間隔で、短い処理の順序、瞬間ピーク、未観測の一過性プロセスまでは証明できない。ログ記録の時間的影響もある。順序保証は Control を通る直列依存だけ。独立分岐、迂回路、部分実行の対象外ノード、性能、Vision／Batch は対象外。

## 5　停止・回収・提出

異常時も元の RUN は保持する。処理中はキューとログで終端を待ち、再投入しない。失敗した要求、再現条件、観測事実、推測、未取得を分ける。ホストがアイドルで所有を確認できたら、G13 の確認後または途中中止時に次を1回実行する。対象を確認できなければシグナルを送らない。

```bash
b4r_stop_host
```

起動シェルで pidfd による試験ホスト限定の SIGTERM、wait、exit-code.txt の記録を確認する。監督回収を待って別に実行する。終了前に確認した Managed ポートも追加で調べる。

```bash
b4r3c_exit() {
  local ports p args=()
  [[ $STAGE = b4r3c && $E = "$RUN/evidence" && $RUN = /tmp/b4r3c-???????? ]] || return 1
  ports=$("$PY" -B - "$E" <<'PY'
from pathlib import Path
import sys
from tools.b4r3c import CASES, read
root = Path(sys.argv[1])
ports = set()
for case in CASES:
    path = root / case / "summary.json"
    if path.exists():
        report = read(path)
        for key in ("before", "after"):
            state = report.get(key) or {}
            if state.get("port"):
                ports.add(state["port"])
print(*sorted(ports))
PY
  ) || return 1
  for p in $ports; do args+=(--listen-port "$p"); done
  b4r_snap exit "${args[@]}" || return 1
  "$PY" -m json.tool "$E/exit.json"
  "$PY" -B -c 'import sys; from pathlib import Path; from tools.b4r3c import verify_exit; verify_exit(Path(sys.argv[1]))' "$E"
}
b4r3c_exit
nvidia-smi
find "$E" -type f
```

全件実施時は計24件の snapshot から同一 boot ID・SHA の PID と start_ticks の和集合が exit の追跡一覧に一致し、観測成功、残留プロセス・待受・Compute が各0件であることを確認する。途中終了時は取得分だけ回収し、不足で verify_exit が止まる。追跡元が一つもなければ回収判定不能。残留時は個別 PID だけで停止しない。

```bash
(set -C; printf '%s\n' '実測環境・版・モデル・通常拡張・共存・実効設定' \
  G08a G08b G08c G09 G10 G11 G12 G13 '終了コード・残留・異常・未取得' > "$E/notes.txt")
vi "$E/notes.txt"
"$PY" -B -c 'import sys; from pathlib import Path; from tools.b4r3c import prepare_share; print(prepare_share(Path(sys.argv[1])))' "$RUN"
find "$RUN/share/evidence" -type f
```

notes にケースごとの本文目視結果、キャッシュ、実行順と回数、状態・所有・GPU、判定と中止理由を記す。**提出用コピーを全件目視**する。prepare_share は新規 share に指定ファイルだけを複製し、Bridge パスと UUID・boot ID・本文ダイジェスト等を別名化する。自由記述の匿名化は保証しない。個人パス・認証情報・生成文・reasoning・設定・生ログ・履歴・グラフを含めず、残った識別情報は対応を保ってコピー側だけで置換する。非公開原本は手元に保管。完全時は4件＋8×6件の52ファイル。途中終了時は不足を明記する。

```bash
(
  set -Ce
  cd "$RUN/share"
  archive="../${RUN##*/}.tar.gz"
  files=()
  for f in evidence/{environment.json,notes.txt,exit.json,exit-code.txt} \
    evidence/{G08a,G08b,G08c,G09,G10,G11,G12,G13}/{api.json,summary.json,before.json,tracked.json,after.json,samples.jsonl}; do
    if [[ -f $f && ! -L $f ]]; then files+=("$f"); fi
  done
  tar -czf - -- "${files[@]}" > "$archive"
  tar -tzf "$archive"
  cd ..
  archive=${archive##*/}
  sha256sum "$archive" > "$archive.sha256"
  sha256sum -c "$archive.sha256"
)
```

一覧・件数と SHA-256 検証の成功を確認し、アーカイブと検証ファイルを /tmp 外へ退避する。共有は確認済みの2ファイルに限定する。
