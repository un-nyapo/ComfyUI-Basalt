# B-4R-3A　Gentoo での Managed Auto 初回生成と再生成

**[G01・G02 段階受入 PASS](b-4r-3a-gentoo-record.md)。** 3A 実施時の原本は受入記録から参照できる。この版は [3B](b-4r-3b-gentoo.md) と起動・確認・終了手順を共用する。3B の対象固定と投入は 3B 手順に従う。

[R-2](b-4r.md) の承認 SHA は `99b9b2fe27a4cd6a50b871cf2a2133f431a78ef4`。試験対象には、この手順を含む [ドラフト PR #6](https://github.com/un-nyapo/ComfyUI-Basalt/pull/6) の準備完了報告にある公開 SHA を固定する。旧 PR #5 は使用しない。実行・目視はユーザーが行う。

[前回の記録](b-3-gentoo-record.md) の ComfyUI 0.47.0、Basalt 0.7.3 は参考値。想定は Gentoo／XFCE、5950X、RTX 5070 Ti 16 GB、RAM 64 GiB、Swap なし、Qwen4-35B-A3B-Unbound NVFP4、Context 8192、KV int8、Vision off。実測値を別途残す。Firefox、Steam、外部 Graphics はそのまま。他の高負荷 GPU 処理や別ジョブは並行しない。

同じ一般ユーザーの Bash で STEP ごとに実行する。失敗、対象違い、OOM や異常なメモリ圧迫、所有・返却・重要証跡の未確認時は投入を止め、診断を残して STEP 7 へ。再送、手動解放、外部プロセス停止、意図的なメモリ枯渇は行わない。やり直しは新しい試行に分ける。

## STEP 0　既存環境・パス・SHA 確認

既存の Bridge リポジトリと ComfyUI は絶対パス。入力する SHA は40桁。作業中の checkout、既存のリンク、設定を切り替えない。

```bash
umask 077
STAGE=b4r3a
R2=99b9b2fe27a4cd6a50b871cf2a2133f431a78ef4
b4r_check_source() {
  read -erp '既存 ComfyUI-Basalt の絶対パス > ' SOURCE || return 1
  read -erp 'ComfyUI の絶対パス > ' COMFY || return 1
  read -rp '3A 公開 SHA > ' TARGET || return 1
  [[ $SOURCE = /* && $COMFY = /* && -f "$COMFY/main.py" && $TARGET =~ ^[0-9a-f]{40}$ ]] || return 1
  git -C "$SOURCE" status --short --branch || return 1
  git -C "$SOURCE" worktree list || return 1
  git -C "$SOURCE" fetch https://github.com/un-nyapo/ComfyUI-Basalt.git refs/heads/codex/b-4r-memory || return 1
  [[ $(git -C "$SOURCE" rev-parse FETCH_HEAD) = "$TARGET" ]] || return 1
  git -C "$SOURCE" merge-base --is-ancestor "$R2" "$TARGET" || return 1
  git -C "$SOURCE" diff --name-status "$R2" "$TARGET" || return 1
  git -C "$SOURCE" diff --exit-code "$R2" "$TARGET" -- . \
    ':!docs/b-4r-3a-gentoo.md' ':!tools/b4r3a.py' ':!tests/test_b4r3a.py' || return 1
  echo 'SHA 照合済み'
}
b4r_check_source
```

「SHA 照合済み」と準備用3ファイルだけの差分を確認する。FETCH_HEAD が進んでいたら対象を自動更新しない。以下の例を通常の起動コマンドと既存の受入用設定に合わせる。Python は venv のまま指定する。`MODEL` と `PROFILE` は Loader の選択名（ルート相対）。`PACK` は実際に選ばれる既存リンクまたはモデルファイル。Profile なしなら `default`。追加ルートにある既存の B-3 用リンクも利用できる。

```bash
BASE="$COMFY"                         # 普段の --base-directory
PY="$COMFY/.venv/bin/python"
MODELS="$BASE/models"                 # 普段の --models-directory
OUTPUT="$BASE/output"                 # 普段の --output-directory
EXTRA=()                              # 例 EXTRA=(--extra-model-paths-config /abs/extra.yaml)
CONFIG="$HOME/.config/comfyui-basalt/server.json"  # 既存 0600 の Managed 設定
MODEL='text.basalt'                   # 要確認
PROFILE='text.json'                   # 要確認
PACK="$MODELS/basalt/$MODEL"          # 追加ルートなら変更
PORT=8218                             # 空きループバックポート
BRIDGE="$SOURCE"                      # 既存の対象 worktree があればその絶対パス
ls -ld "$PY" "$CONFIG" "$BASE/custom_nodes" "$MODELS" "$OUTPUT" "$PACK"
find "$BASE/custom_nodes" -maxdepth 1 -iname '*basalt*' -ls
stat -Lc 'model device=%d inode=%i bytes=%s' "$PACK"
"$PY" -V
git -C "$COMFY" rev-parse HEAD
cat /etc/gentoo-release
grep -E '^(MemTotal|MemAvailable|SwapTotal):' /proc/meminfo
nvidia-smi
```

`$COMFY/extra_model_paths.yaml` は自動読込。追加指定だけを `EXTRA` に入れる。全設定の `custom_nodes` 追加ルートにも別名・旧版 Bridge がないか、同名モデル・Profile の探索優先順と Profile 内のモデル参照先も確認する。重複時は試験用の追加パス設定で旧 Bridge のみ除外し、通常のモデルパスと拡張を維持できるまで起動しない。空きポート、通常のメモリ余裕、対象モデルの配布版を確認する。個人パスを含む端末表示は手元だけに保つ。

<a id="trial-setup"></a>

## STEP 1　試験環境準備

既存の [Managed 設定](b-1-server-management.md) を読み取る。`basalt_root` と専用 `basalt_python`、`stop_on_exit=true` を確認する。設定がなければ [B-3 の managed.json 作成例](b-3-gentoo.md#2-起動と実行) だけを新しい専用パスに適用し `CONFIG` を合わせる。起動は以下の STEP 2 を使う。

```bash
b4r_prepare() {
  [[ -x $PY && -f $PACK && -d $BASE/custom_nodes && -d $MODELS && -d $OUTPUT ]] || return 1
  local stage=${1:-b4r3a}
  [[ $stage = b4r3a || $stage = b4r3b || $stage = b4r3c ]] || return 1
  RUN=$(mktemp -d "/tmp/$stage-XXXXXXXX") || return 1
  echo "$RUN"
  if [[ $(git -C "$BRIDGE" rev-parse HEAD) != "$TARGET" ]] ||
     [[ -n $(git -C "$BRIDGE" status --porcelain --untracked-files=all) ]]; then
    BRIDGE="$RUN/bridge"
    git -C "$SOURCE" worktree add --detach "$BRIDGE" "$TARGET" || return 1
  fi
  cd -P "$BRIDGE" || return 1
  BRIDGE=$PWD
  E="$RUN/evidence"
  LOG="$RUN/host.log"
  NODES="$RUN/base/custom_nodes"
  mkdir -p "$NODES" "$E" "$RUN/ctl" || return 1
  export COMFYUI_BASALT_CONFIG="$CONFIG" COMFYUI_BASALT_TEST_SOCKET_DIR="$RUN/ctl"
  "$PY" -B - "$TARGET" "$PORT" <<'PY' || return 1
import sys
from pathlib import Path
from tools.b3_acceptance import approved_checkout
from tools.b1_acceptance import evidence, linux
from basalt_bridge.config import load_server_config
approved_checkout(sys.argv[1])
linux.loopback_candidate(int(sys.argv[2]))
cfg = load_server_config()
if cfg.mode.value != "managed" or not cfg.stop_on_exit:
    raise SystemExit("Managed + stop_on_exit required")
root = Path(cfg.basalt_root)
print(root, cfg.basalt_python, cfg.managed_port, evidence.sha(root))
PY
  local node
  for node in "$BASE"/custom_nodes/* "$BASE"/custom_nodes/.[!.]*; do
    [[ -e "$node" || -L "$node" ]] || continue
    [[ ${node##*/} != ComfyUI-Basalt && ! -f "$node/basalt_bridge/runtime.py" ]] || continue
    ln -s -- "$node" "$NODES/" || return 1
  done
  ln -s "$BRIDGE" "$NODES/ComfyUI-Basalt" || return 1
  [[ ! -e "$OUTPUT/${RUN##*/}" ]] || return 1
  readlink -f "$NODES/ComfyUI-Basalt"
  git status --short --branch
}
b4r_prepare "${STAGE:-b4r3a}"
```

`$RUN` は短いソケット名を確保する試行専用領域。通常のカスタムノードはリンクし、Bridge だけを対象の実体に限定した。元のモデル、Profile、出力先を利用する。試験用 base の user／temp は分離する。Manager での更新や自動導入が保留中なら事前に確認し、試験中は変更しない。再起動前に必要な証跡を退避する。

## STEP 2　ComfyUI 起動

```bash
b4r_start() {
  [[ $(readlink -f "$NODES/ComfyUI-Basalt") = "$BRIDGE" ]] || return 1
  "$PY" -B -c 'import sys; from tools.b3_acceptance import approved_checkout; approved_checkout(sys.argv[1])' "$TARGET" || return 1
  (set -C; printf 'B3 acceptance Bridge SHA %s\n' "$TARGET" > "$LOG") || return 1
  (
    cd "$COMFY" || exit 1
    exec "$PY" -B -u -X "pycache_prefix=$RUN/pycache" main.py \
      --base-directory "$RUN/base" --models-directory "$MODELS" "${EXTRA[@]}" \
      --output-directory "$OUTPUT" --disable-pinned-memory --enable-manager \
      --listen 127.0.0.1 --port "$PORT" --disable-auto-launch --max-concurrent-workflows 1
  ) >>"$LOG" 2>&1 &
  HOST=$!
  TICKS=$(awk '{print $22}' "/proc/$HOST/stat")
  printf 'host=%s start_ticks=%s log=%s\n' "$HOST" "$TICKS" "$LOG"
}
b4r_start
```

ログ先頭は B-3 収集器の識別形式。起動完了を待って以下を実行する。`host.log` で通常拡張の読込、Manager、試験リンクの成功が1件、同名や別名の重複なしを確認する。起動失敗・別ホストへの接続時は投入しない。

```bash
grep -E 'ComfyUI version|frontend version|ComfyUI-Basalt|IMPORT FAILED|test control|To see the GUI' "$LOG"
"$PY" -B - "$HOST" "$PORT" "$PACK" "$E" "$MODEL" "$PROFILE" <<'PY'
import re, sys
from pathlib import Path
from tools.b1_acceptance import evidence, linux, trial
from tools.b2_acceptance import api
from tools.b4r3a import status
from basalt_bridge.config import load_server_config
pid, port = map(int, sys.argv[1:3])
host = linux.proc(pid)
if not host or not any(pid in r["owners"] and r["port"] == port for r in linux.owned_listeners([host])):
    raise SystemExit("wrong host")
state = status(host)
if not state or state["mode"] != "managed" or state["phase"] != "Stopped" or state["generation"] != 0:
    raise SystemExit("expected fresh Managed Runtime")
loader = api.call(port, "/object_info/BasaltModelLoader")[1]["BasaltModelLoader"]
required = loader["input"]["required"]
optional = loader["input"]["optional"]
for key, choice in zip(("model", "profile"), sys.argv[5:7], strict=True):
    spec = required[key]
    choices = spec[0] if isinstance(spec[0], list) else spec[1]["options"]
    print(key, choices)
    if choice not in choices:
        raise SystemExit("check the basalt root and Loader choices")
if not {"context_length", "kv_cache"} <= required.keys() or not {"vision", "memory_policy"} <= optional.keys():
    raise SystemExit("wrong Managed Loader schema")
policy = optional["memory_policy"][1]["default"]
if policy != "Auto":
    raise SystemExit("wrong default")
root = Path(load_server_config().basalt_root)
raw = evidence.command([str(root / "bin/basalt"), "--version"], cwd=root)
version = re.search(r'\bv?(\d+\.\d+\.\d+[A-Za-z0-9.+_-]*)\b', raw or "")
info = Path(sys.argv[3]).stat()
env = dict(host=pid, start_ticks=host.start_ticks, initial=state, default_policy=policy,
           comfy=evidence.version(api.call(port, "/system_stats")[1]["system"].get("comfyui_version")),
           basalt_sha=evidence.sha(root), basalt_version=version[1] if version else None,
           gpu=evidence.gpu_rows("gpu", ("index", "name", "uuid", "driver_version", "memory.total")),
           model_dev=info.st_dev, model_inode=info.st_ino, model_bytes=info.st_size)
print(env)
trial.private_json(Path(sys.argv[4]) / "environment.json", env)
PY
```

版が未取得なら起動ログ・実行元の版表示で補足し、取得不能は明記する。別端末で必要に応じて `watch -n 1 'free -h; nvidia-smi'`。ホストや所有者の確認が取れない場合はシグナルを送らない。

## STEP 3　G01 実行

[補助処理](../tools/b4r3a.py) は [B-3 G01](../tools/b3_fixtures.py) の旧形式 Loader → Generate → SaveText 2本を使う。Context と KV は両ケースで明示し、Vision off。`memory_policy` を省略し Auto 既定値を通す。画像・履歴・Control なし。API グラフは `$RUN` 直下で非提出。B-3 の画像用 G02 は送らない。

```bash
b4r_case() {
  [[ -s "$E/environment.json" && $PWD = "$BRIDGE" ]] || return 1
  "$PY" -B -m tools.b4r3a "$1" "$RUN" --expected-sha "$TARGET" \
    --host-pid "$HOST" --comfy-root "$COMFY" --port "$PORT" \
    --model "$MODEL" --profile "$PROFILE" "${@:2}"
}
b4r_case G01
```

1回だけ投入する。失敗・タイムアウトでも重ねて実行しない。`manual review required` は次の照合が必要という意味。`HOLD` や非ゼロ終了なら G02 を実行しない。

<a id="trial-review"></a>

## STEP 4　G01 結果・GPU 返却確認

```bash
b4r_inspect() {
  local dir="$E/$1"
  "$PY" -m json.tool "$dir/summary.json"
  "$PY" -m json.tool "$dir/api.json"
  "$PY" -m json.tool "$dir/after.json"
  less "$dir/samples.jsonl"
  less "$OUTPUT/${RUN##*/}/$1-text"*.txt
}
b4r_inspect G01
```

`less` は q で閉じる。本文と reasoning は通常出力先の試行別サブディレクトリでローカル確認だけを行う。

1. `summary.identity` の承認・対象 SHA、実体パス、ホスト PID・起動時刻、モデル・Profile 名を照合。`environment.json` と `config` の device／inode、GPU、Context 8192、KV int8、`vision` の off を照合する。`default_policy` と旧グラフの省略、実際の返却操作で Auto を確認する。未取得の内部設定は推定しない。
2. `api.json` の `outcome=success`、`automated` 全項目、`summary.json` の `reviewable=true`、`result.text_present`、`cached_nodes` に Generate の `2` がないこと、正常な本文を確認。`events` を offset 順に読み、新規 Starting → Ready／Unloaded、Load 1 → Awake → Chat 1（Seed 11、画像0、HTTP 200）→ 返却、重複送信なしを照合。外部描画プロセスの有無と生成可否も記録する。
3. 下表で最終 `returned` の世代・PID・モデル状態・`external_sleep` と `after` を照合する。`after` は所有者専用ソケットの status で、稼働中の所有サーバーでは Runtime が Basalt の状態と待受を照合する。`release`、`tracked.json`、`before.json`／`after.json` と時系列も突き合わせる。**返却が不明ならここで終了し STEP 7 へ。**
4. `samples.jsonl` の `offset` と `sequence` は採取開始時のログ位置・POST 連番。操作開始・終了の間にある標本を探す。`available_kib` はホスト MemAvailable、`free_mib` は GPU UUID 別空き、`compute` は試験ホスト系統の PID 別使用 MiB。`tracked.json` の PID、start_ticks、PPID、session で Basalt PID と同じセッションの子孫を区別し、ComfyUI 自身・他の拡張・外部描画を帰属させない。別 GPU と旧世代の残留も確認する。返却前後の所有使用量の減少・行の消失、モデル状態、Bridge の返却確認が整合すること。デスクトップ変動分の完全一致や個別 PID の厳密な 0 MiB を独自条件にしない。`N/A`、追跡不能、モデル残留の疑い、矛盾は保留。
5. 初回・末尾の標本に加え採取後 0.5 秒待って次を採る。実間隔は `elapsed_s` の差。`min_available_kib`／`min_free_mib` は観測最低値で瞬間ピークは不明。境界をまたぐ標本や短い Chat の取り逃しは未取得。`eviction` は退避処理後の推定費用 bytes・利用可能 RAM bytes・空き VRAM MiB。完全退避の成否までは示さない。`prepare`／`sleep check` の RAM は cgroup 等を考慮した値。`chat_finish` は HTTP と秒数。他の所要時間は標本による区間か未取得と記録する。

| 最終状態 | 確認する返却と所有 | G02 の復帰 |
| --- | --- | --- |
| Asleep | 全体 Sleep、external_sleep=True、Ready、所有 PID・待受継続 | 同じ世代で Wake 1、Load 0 |
| Unloaded | Unload または再照合で解放、Ready、所有 PID・待受継続 | 通常は同じ世代で Load 1。external_sleep=True が残れば旧所有者の停止・返却後に新世代で Load 1 |
| Stopped | 最後の所有サーバー停止、返却確認、旧セッション・待受終了 | 新世代で起動・Load 1 |

Sleep 以外も照合対象。`post` と `control`、`reconcile`（ram、通信失敗等）、その後の状態を分けて記録する。Sleep 前の RAM 判定で POST がない場合と送信後の拒否・応答喪失を区別する。理由不明は「未取得」。HTTP 単独で返却を判断しない。標本が不足したら、同じホストがアイドルの間に `tools.b3_acceptance snapshot` で再観測できる。

```bash
b4r_snap() {
  local args=() f
  local files=("$E"/G0?/{before,tracked,after}.json)
  if [[ ${STAGE:-} = b4r3c ]]; then
    files=("$E"/{G08a,G08b,G08c,G09,G10,G11,G12,G13}/{before,tracked,after}.json)
  fi
  for f in "${files[@]}"; do
    [[ -s $f ]] && args+=(--previous "$f")
  done
  "$PY" -B -m tools.b3_acceptance snapshot "$E/$1.json" --expected-sha "$TARGET" \
    --listen-port "$PORT" "${args[@]}" "${@:2}"
}
# 必要時のみ。毎回別名にする
# b4r_snap G01-extra --pid "$HOST"
```

## STEP 5　G02 実行

G01 の本文、GPU 返却、所有、実効構成、メモリ余裕、証跡を確認できたときだけ以下を実行する。途中でホストを再起動せずメモリ解放も行わない。Seed 12 と保存名以外は同じ。`--confirm-g01` はこの目視確認を意味する。

```bash
if read -rp 'G01 の確認完了時だけ G02 と入力 > ' next_case && [[ $next_case = G02 ]]; then
  b4r_case G02 --confirm-g01
fi
```

## STEP 6　G02 結果・GPU 返却確認

```bash
b4r_inspect G02
```

STEP 4 の各項目を繰り返す。G01 の `after` と G02 の `before`、同一ホスト・起動時刻、POST 連番の連続性、上表に応じた世代・PID・待受を照合する。再起動時は旧所有者の `returned Stopped` と新世代末尾の返却を区別する。再利用時は G01 の `config` と `vision` を参照する。Bridge からの Wake または Load は必要な1回だけ。Basalt 内部の復元・再ロードを Bridge POST に加算しない。Generate 再実行、Chat 新規1回（Seed 12、画像0）、正常な本文と再返却を確認する。文章の違いは問わない。

<a id="trial-stop"></a>

## STEP 7　証跡回収・安全な終了

G01 だけでも失敗時でも実施する。エラー時は `host.log`、キュー・OOM の有無、最後の所有状態と GPU を手元で確認し、取得不能は保留と記す。処理中は追加投入せず終端を確認する。次は [B-3 の CLI 終了](b-3-gentoo.md) と同じく試験ホスト単体に SIGTERM を送り、起動シェルで wait する。PID 再利用対策に既存 pidfd を使う。対象を確認できないときは送信しない。既に終了した場合は wait と終了後観測だけを行う。

```bash
# STEP 4 未到達時は先に b4r_snap の関数定義だけを実行
b4r_stop_host() {
  "$PY" -B - "$HOST" "$TICKS" "$LOG" <<'PY' || return 1
import signal, sys
from pathlib import Path
from tools.b1_acceptance import linux
pid = int(sys.argv[1])
row = linux.proc(pid)
if row and row.live:
    if row.start_ticks != int(sys.argv[2]) or not Path(f"/proc/{pid}/fd/1").samefile(sys.argv[3]):
        raise SystemExit("host changed")
    handle = linux.Owned(row)
    try:
        if not handle.send(signal.SIGTERM, exact=True):
            raise SystemExit("signal not sent")
    finally:
        handle.close()
PY
  if wait "$HOST"; then rc=0; else rc=$?; fi
  (set -C; printf '%s\n' "$rc" > "$E/exit-code.txt")
}
b4r_stop_host
```

待受・監督の回収を待って別に実行する。ホスト異常終了で過去 snapshot が1件もない場合は追跡不能と記録する。残留時はその状態を保存し、外部や PID 番号だけを頼りに停止しない。

```bash
b4r_snap exit
"$PY" -m json.tool "$E/exit.json"
nvidia-smi
find "$E" -type f
```

終了コードと、同じ boot ID の追跡プロセス・リスナー・GPU 行の消失を確認する。`exit.json` の観測可否も確認する。追跡漏れや残留は保留。以下を手元で記入する。版、パス等の非公開部分は共有用の別名に置換し、本人だけが持つ対応表で照合できるようにする。生ログ・設定・鍵・モデル・グラフ・履歴・プロンプト・本文・reasoning は提出しない。

```bash
(set -C; cat > "$E/notes.txt" <<'TXT'
実測環境・版・実行元・通常拡張・外部 Graphics・モデル配布版・Profile・実効設定 =
G01 本文目視・退避/起動/Load/Chat/返却の回数、順序、成否、時間・代替理由と結果 =
G01 各区間の RAM/VRAM・所有 PID 群、世代と返却根拠・不足 =
G02 実施有無・復帰経路・同じ項目の観測と不足 =
終了、残留、異常・中止理由・未取得項目 =
TXT
)
vi "$E/notes.txt"
```

`$E` の全ファイルを提出前に確認し、共有可能な観測だけを残した上で以下を実行する。アーカイブと検証ファイルを `/tmp` 外へ保管する。通常環境への書き戻しは不要。新規 worktree の整理は証跡確認後、今回追加したものだけを対象にする。

```bash
(
  set -Ce
  cd "$RUN"
  archive="${RUN##*/}.tar.gz"
  shopt -s nullglob
  files=(evidence/environment*.json evidence/notes.txt evidence/exit*.{json,txt}
         evidence/G0?-extra*.json evidence/G0?/{api,summary,before,tracked,after}.json
         evidence/G0?/samples.jsonl)
  tar -czf - -- "${files[@]}" > "$archive"
  sha256sum "$archive" > "$archive.sha256"
  sha256sum -c "$archive.sha256"
  tar -tzf "$archive"
)
```
