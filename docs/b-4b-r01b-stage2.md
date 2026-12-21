# Gentoo 第2段階 — Basalt 単独でのロードとメモリ遷移

**工程状況。** ネイティブ計画はB-4基本機能から分離した独立課題。通常Runtimeで無効、第2段階は未実施・保留。手順と証跡を再開時の参照資料として保持する。[独立課題の再開条件](b-4c-implementation.md#独立課題として保留したネイティブ計画)

第1段階はユーザー承認済み。第2段階では専用の監督付き Lazy Basalt をループバックで起動し、既存の所有・認証検証経由で冷間 Load → 固定の初回テキスト推論 → Sleep → Wake → Unload → 冷間 Load → Shutdown を採取する。ComfyUI は起動しない。通常Runtimeのネイティブ計画機能は無効。ここでいう冷間はエンジン未ロードを指す。ファイルのハッシュを採取するためOSページキャッシュは残る。[第1段階の受入記録](b-4b-r01b-stage1-record.md) · [第1段階の準備](b-4b-r01b-gentoo.md)

## 事前評価と保留

- プローブで使った Basalt ソースSHA、バイナリ・pack・shipped profiles、物理UUID、ドライバ、Context、KV、RAM reserve、Vision off が一致する第1段階の `probe-NN.jsonl` を使う。起点はチェックサム確認済みの完了ログ。
- 採取中の床は従来どおりRAM 16 GiB、VRAM 2 GiB。現在のNVML実空きと、第1段階で記録したCUDA実空きの小さい方で負荷予算をふるいにかける。回収量や予約領域は実空きに加えない。本試験の保守的な事前ふるいは RAM の `host.total`、GPU の `used + reserve + max(0, kv.full - kv.bytes)`。KV の配置上の重複を区別できない場合もふるいは保守側。実行許可には操作を覆う別の上限が必要。初回の出典と反復向け実測の条件は下に示す。ファイルサイズやプローブの一時費用は上限に使わない。
- **受入済みの Gemma 4 12B は現条件で保留。** 計画の `used + reserve` とVRAM床だけで16,841,613,568バイトを要し、今回の運用時空きに収まる根拠がない。未配置KVも保守的に加えると17,395,261,696バイトとなりNVML総容量を超える。これは試験の保留条件で、モデルの実Loadや推論の拒否を実機で確認した結果ではない。床は維持し、独立した根拠が揃う別の確認済み軽量モデルを候補にする。候補の採取済み計画が同じ実効構成なら再利用する。

## 実行と返却

第1段階と同じシェル変数 `BRIDGE_SOURCE`、`B4_PARENT`、`B4_SOURCE`、`B4_TEXT_PACK`、`B4_CONTEXT`、`B4_KV`、`COMFY_PY`、`INSTALL_ARGS` を使う。既存設定から Basalt のインストール・Python を再利用できる。 `STAGE1_LOG` に検証したJSONL、`APPROVED_SHA` にレビュー対象の公開HEADを指定する。

```bash
umask 077
RUN="$B4_PARENT/r01b-stage2/$APPROVED_SHA/$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p -- "$RUN"
git -C "$BRIDGE_SOURCE" fetch origin &&
git -C "$BRIDGE_SOURCE" worktree add --detach "$RUN/bridge" "$APPROVED_SHA" || exit 1
cd "$RUN/bridge" || exit 1

stage2() {
  local name="$1" rc=0
  shift
  "$COMFY_PY" -B -m tools.b4_probe stage2 "${INSTALL_ARGS[@]}" \
    --expected-sha "$APPROVED_SHA" --basalt-source "$B4_SOURCE" \
    --model "$B4_TEXT_PACK" --context "$B4_CONTEXT" --kv "$B4_KV" \
    --stage1-log "$STAGE1_LOG" --seconds 120 --tag xfce \
    --output "$RUN/$name.jsonl" "$@" || rc=$?
  printf '%s\n' "$rc" > "$RUN/$name.exit"
}
stage2 stage2-preflight
```

このコマンドは事前評価だけを記録する。 `incomplete / preflight_only` は計画のふるいを通過、`incomplete / plan_and_safety_floor_do_not_fit` は保留。既存のB-2／B-3証跡と上流のガードの限界を確認してから実行範囲を決める。Gemma 4 12Bは現在も保留で、現時点でレビュー済みの初回ロード候補は未確定。[候補の判断根拠](b-4b-r01b-stage2-review.md)

### 初回採取

レビュー済みの予算を0600のJSONとして証拠と同じ永続ディレクトリに保存する。フィールドは `basis: "source_reviewed"`、`stage1_sha256`、`source_sha256`（レビューした上流ソース・同一構成の補足証跡をまとめた根拠ファイルのSHA-256）、`operations`。 `operations` のキーは `startup`、`shutdown`、指定した範囲の全操作名。各値は `ram_bytes` と `vram_bytes`（その操作の前からの追加上限）。根拠ファイルには到達する上流分岐、実効構成、費用の同時生存、ガードが対象とする資源、計量点・残差、失敗時のShutdown費用を記載する。ハッシュ照合は根拠の取り違えを防ぐ。予算の妥当性はレビューで確認する。

```bash
stage2 stage2-first-load --execute --initial-through load \
  --bounds "$INITIAL_BUDGET" --bounds-evidence "$INITIAL_SOURCE"
```

初回は許可した範囲を1回だけ採取する。 `load` ではLazy登録、冷間Load、Shutdownと所有回収。 `chat`、`sleep`、`wake`、`unload`、`cold_reload` の順で、増やす操作に根拠が揃ったときだけ再レビューして範囲を延ばす。初回上限に後続操作の既往実測は不要。未承認の操作はその試行の対象外。RAM16 GiBとVRAM2 GiBに加えて、確認済みの操作追加量とShutdown用の余裕を確保する。床・回収余裕に抵触したら所有Shutdownを行う。未確認の費用を仮定で埋めない。

### 反復・検証

全操作と最終回収を覆う実測のレビュー後、 `basis: "measured"`、`stage1_sha256`、`source_sha256`（レビュー根拠のSHA-256）、`cold_ram_bytes`、`cold_vram_bytes`（Load・初回推論・Wakeを覆う）、`sleep_ram_bytes` を持つ0600のJSONを用意する。サンプルの最大値だけで取り逃しを埋められない場合は反復を保留する。初回ロードまでの完了ログは、全範囲の反復へ自動移行しない。

```bash
stage2 stage2-01 --execute --bounds "$REVIEWED_BOUNDS" --bounds-evidence "$BOUND_SOURCE"
```

各操作前後とHTTP処理中にNVMLとBridge RAM・cgroupを採取し、所有PIDと開始時刻、フェーズ、空き減少と所有VRAMピーク、初回Chatのトークン数、Sleep／Unload／Shutdownの返却を記録する。プローブ自身のコンテキスト費用は第1段階の所有PID観測、ロード時の増加はLoadフェーズ、初回推論の増加はChat直前からの差で比較する。計画のKV bytes・per_token・fullとトークン数は別欄。認証済みの所有ソケットで、Load・Chat・Wake・再Loadの直後に上流 `/metrics` のGPU別KV backingとトークン数を採取する。NVML差分には一時領域・allocator予約・KVが混在する。上流が対応しない場合のKV backingは `null` とし、残差の内訳は未分離とする。NVMLとCUDAは独立の計量点。Wakeは復元と同一要求内の冷間フォールバックを起こし得るため、PID交代の証跡があれば区別し、判断できない場合は未確定とする。

終了コード0は指定範囲で規定のサンプルと最終回収が揃った採取。短い処理で実行中のサンプルを採れない、期限を超える、余裕不足の場合は未完了（3）または安全中止（2）を記録する。操作の自動再送は0件。中止時も所有プロセスの停止・回収を確認する。全範囲の採取をレビューしてから同じ設定で最大3回。失敗・中止分も新しいファイル名で残す。返却物はJSONLと終了コード、レビュー済み上限がある場合はパスを含まないJSONのみ。

```bash
(cd "$RUN" && tar -czf r01b-stage2.tar.gz -- stage2-*.jsonl stage2-*.exit \
  && sha256sum r01b-stage2.tar.gz > r01b-stage2.tar.gz.sha256)
```

`r01b-stage2.tar.gz` と対応する `.sha256` を返却する。設定原本・モデル・生成本文・キーは試験機に留める。
