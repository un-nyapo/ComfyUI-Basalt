# Gentoo 第1段階 — 環境確認と Basalt 単体プローブ

第1段階は通常ユーザーで固定版の native `--gpu-plan` を実行し、計画とプローブ自身の負荷・終了を採取する。ロードや推論、Auto、Sleep／Wake、Checkpoint 常駐、Vision は後続段階。通常の Runtime の計画経路は無効のまま。証跡から適用容量範囲や変動幅を決めるのはレビュー後とする。[実装と全段階](b-4b-r01b.md)

[第1段階の合格記録](b-4b-r01b-stage1-record.md) · [第2段階の手順](b-4b-r01b-stage2.md)

## 1. 既存の試験環境を使う

- B-3 と同じ Gentoo、RTX 5070 Ti 16 GiB、約64 GiB RAM、swap なし、通常ユーザー。既存の Basalt インストールと専用 Python をそのまま使う。第1段階では ComfyUI のソースチェックアウトも ComfyUI・Basalt サーバーの起動も不要。キューを止め、新しい画像処理・推論を始めない状態で実施する。XFCE を切り替える必要はない。
- 初回は B-3 と同じ Basalt 0.7.3 `7bfd9828d1e3884098b591988b09e1d44c4429a0` のビルドと既存ソースを使用。後に 0.8.0 `bb70ebecd4fa0a0413aceaa42922f36b3fe810b7` を試す場合は専用インストールと保存先を別にする。ツールはソース SHA、実行バイナリの版と SHA-256 を記録する。元ソースとインストールの対応は既存のビルド記録から確認する。
- 既存の **動作確認済みの軽量テキスト用 `.basalt`** と、その pack で確認済みの context／KV を使用する。B-3 基準の35B Vision pack を最初の試行に使わない。適切な pack が手元にない場合は段階1を保留する。pack のサイズは必要 RAM／VRAM の判定に使わない。
- 開始時の実空きは RAM 40 GiB・VRAM 8 GiB 以上。プローブ観測中に RAM が開始値から4 GiB超、VRAM が2 GiB超減る、cgroup 圧力境界が変わる、または観測できない場合は停止する。公式の安全余裕や中止値は引き下げない。意図的な OOM は行わない。GPU UUID は単一物理 GPU を確認して自動設定される。指定したい場合は `--uuid` に既知の物理 UUID を渡す。

## 2. 第1段階を実行する

B-3 で使った `BRIDGE_SOURCE` と Python（`COMFY_PY` など）を再利用する。 `B3_MANAGED_SETTINGS` は既存の0600の `managed.json` または B-2 受入設定を指す。第1段階の正式手順では `--comfy-root` を省略する。既存設定内の `comfy_root` も単体プローブでは参照されず、証跡の `comfy_sha` は `null` になる。設定が手元にない場合は、下記の `INSTALL_ARGS` を既存の `BASALT_ROOT`、`BASALT_PY` で置き換える。モデル保存先の変更や `models/` 配下の追跡ファイル削除がある既存の ComfyUI は、その状態で利用を続けられる。

```bash
APPROVED_SHA='<R03 修正後の公開HEADを貼り付け>'
B4_SOURCE='/path/to/the/existing/Basalt/source'
B4_TEXT_PACK='/path/to/the/existing/light-text.basalt'
B4_CONTEXT=2048  # 例。選んだ pack で確認済みの値
B4_KV=int8       # 例。選んだ pack で確認済みの値
B4_PARENT='/persistent/test-area/b4-acceptance'
INSTALL_ARGS=(--settings "$B3_MANAGED_SETTINGS")
# 設定ファイルがない場合
# INSTALL_ARGS=(--root "$BASALT_ROOT" --python "$BASALT_PY")

umask 077
RUN="$B4_PARENT/r01b/$APPROVED_SHA/$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p -- "$RUN" || exit 1
git -C "$BRIDGE_SOURCE" fetch origin || exit 1
git -C "$BRIDGE_SOURCE" worktree add --detach "$RUN/bridge" "$APPROVED_SHA" || exit 1
cd "$RUN/bridge" || exit 1

# セッション種別のラベルは idle または xfce を選択する。
if "$COMFY_PY" -B -m tools.b4_probe probe "${INSTALL_ARGS[@]}" \
    --expected-sha "$APPROVED_SHA" --basalt-source "$B4_SOURCE" \
    --model "$B4_TEXT_PACK" --context "$B4_CONTEXT" --kv "$B4_KV" \
    --seconds 30 --tag xfce --output "$RUN/probe-01.jsonl"; then
    PROBE_STATUS=0
else
    PROBE_STATUS=$?
fi
printf '%s\n' "$PROBE_STATUS" > "$RUN/probe-01.exit"
```

初回で `complete` と回収確認が揃った場合は、同じ設定で別ファイル名に変えて最大3回採取する。短時間で native 実行中を採れなかった場合は `incomplete` を残す。再試行は負荷と所有回収を確認した上でファイル名を変える。すべての試行で未完了の場合もそのまま返却する。容量拒否、正常非対応、安全中止、回収未確認が出たら後続段階に進まず、その証跡を先に返却する。

## 3. 判定と返却

`end.outcome` と `plan_status` は独立。 `complete` は、起動前、native PID の実行中、終了後の RAM・NVML、計画 JSON と所有 GPU 回収の証跡が揃った状態を指す。 `complete / capacity_refused` と `complete / unsupported` も計測として成立する。運用上の入場許可やロード成功を表す値は含めない。

| 終了コード | 証跡の分類 |
| --- | --- |
| 0 | `complete`。 `plan_status` は `supported`、`capacity_refused`、`unsupported` のいずれか。 |
| 3 | `incomplete`。時間切れや不足フェーズを記録。補助 sampler の観測窓が正常に終わった場合も、外部操作・終了・回収は別証跡が必要なためこの分類。 |
| 2 | `observation_unavailable`、`safety_stop`、`recovery_unverified`、`interrupted`、その他の `failed` を `end` で区別。回収未確認時は GPU と所有 PID を確認してから再試行する。 |

`native_plan` は verdict・理由、物理 GPU、CUDA free／total、used／reserve／reclaimed、weights・KV・workspace・runtime・vision・experts、host の内訳を含む。容量拒否の計画も保存し、正常非対応で上流が返さない内訳は `null` のまま扱う。記録できる既知の理由だけを保存し、未分類の自由記述、標準エラー、モデル・インストールのパス、環境変数、キー、プロンプト、cgroup の実パスは書き出さない。cgroup は試行内で一意の番号を用いる。候補のファイルは内容の SHA-256 と統計値で照合するため、測定前に一度読む。この試行ではファイルを読んだ後の空きを採取する。OS のキャッシュ操作は行わない。

NVML 観測不能時は `nvml_error` に失敗時のフェーズと分類を残す。 `api_failure` はライブラリ・API が利用できない場合や API の失敗、`uuid_mismatch` は同じハンドルで取得した物理 UUID の不一致、`memory_accounting` はメモリ計量の不整合、`process_observation` はプロセス一覧・PID・開始時刻を確証できない場合。取得できる場合は API 名と NVML ステータス、計量不整合の場合は `total/free/used/reserved` をバイトで記録する。回収未確認が最終判定になった場合も、途中の `nvml_error` で原因を確認できる。

NVML と Bridge RAM の採取時刻および直近の実行中サンプル番号が示すのは、同じ時点に近い観測。CUDA 計画内部の計量と同時刻とは限らず、ピークを取り逃す可能性がある。adaptive expert cache の通常使用で VRAM の安全余裕に達した場合も `safety_stop` として採取し、OOM や Load 異常は別の上流エラーや cgroup 事象が確認できた場合だけ判定する。

同じ `RUN` にある **`probe-*.jsonl` と `probe-*.exit` のみ**返却する。フィールドを確認し、B-3 と同様に SHA-256 を添える。設定・モデル・チェックアウト・生ログは試験機に留める。 `end` 行がないファイルは採取が完了していない。失敗・再試行も削除せず別ファイルで添える。

```bash
(cd "$RUN" && tar -czf r01b-stage1.tar.gz -- probe-*.jsonl probe-*.exit \
  && sha256sum r01b-stage1.tar.gz > r01b-stage1.tar.gz.sha256)
```

返却物は `r01b-stage1.tar.gz` と `r01b-stage1.tar.gz.sha256`。適用容量、NVML と CUDA の量の差、adaptive 配置の許容変動はこの証跡のレビューで扱う。


## 後続の ComfyUI 統合試験で確認する事項

統合試験では、固定SHAと実際に実行する ComfyUI・custom nodes のコードを照合する。同じ HEAD 上で既存環境を調べる場合は、読み取り専用の `git status --short` と `git diff --name-status HEAD` で追跡ファイルの差分を確認する。 `models/` の変更は、固定SHAに含まれるモデル保存先の目印ファイルの削除など、実行に使われない差分として確認できたものだけを別記する。実行コード、読み込む設定、未追跡の custom node エントリ、実際のモデル探索先は別途照合する。区別できない差分があれば固定SHAの試験用 worktree と既存のモデル保存先を使う。この検証方式は統合試験前に確定する。既存環境の設定変更や `git reset` は不要。
