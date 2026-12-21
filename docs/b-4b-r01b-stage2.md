# Gentoo 第2段階 — Basalt 単独でのロードとメモリ遷移

第1段階はユーザー承認済み。第2段階では専用の監督付き Lazy Basalt をループバックで起動し、既存の所有・認証検証経由で冷間 Load → 固定の初回テキスト推論 → Sleep → Wake → Unload → 冷間 Load → Shutdown を採取する。ComfyUI は起動しない。通常Runtimeのネイティブ計画機能は無効。ここでいう冷間はエンジン未ロードを指す。ファイルのハッシュを採取するためOSページキャッシュは残る。[第1段階の受入記録](b-4b-r01b-stage1-record.md) · [第1段階の準備](b-4b-r01b-gentoo.md)

## 事前評価と保留

- プローブで使った Basalt ソースSHA、バイナリ・pack・shipped profiles、物理UUID、ドライバ、Context、KV、RAM reserve、Vision off が一致する第1段階の `probe-NN.jsonl` を使う。起点はチェックサム確認済みの完了ログ。
- 採取中の床は従来どおりRAM 16 GiB、VRAM 2 GiB。現在のNVML実空きと、第1段階で記録したCUDA実空きの小さい方で負荷予算をふるいにかける。回収量や予約領域は実空きに加えない。本試験の保守的な事前ふるいは RAM の `host.total`、GPU の `used + reserve + max(0, kv.full - kv.bytes)`。KV の配置上の重複を区別できない場合もふるいは保守側。実行許可には別途レビューされた同一構成の Load／初回推論／Wake と Sleep の観測に基づく上限も必要。ファイルサイズやプローブの一時費用は上限に使わない。
- **受入済みの Gemma 4 12B は現条件で保留。** 計画の `used + reserve` とVRAM床だけで16,841,613,568バイトを要し、今回の運用時空きに収まる根拠がない。未配置KVも保守的に加えると17,395,261,696バイトとなりNVML総容量を超える。これは試験の保留条件で、モデルの実Loadや推論の拒否を実機で確認した結果ではない。床は維持し、独立した根拠が揃う別の確認済み軽量モデルを候補にする。そのモデルについて第1段階から対応する計画を取得する。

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

このコマンドは事前評価を記録する。 `incomplete / preflight_only` は計画のふるいを通過したこと、`incomplete / plan_and_safety_floor_do_not_fit` は保留を表す。実行に進む場合は、レビュー済みの数値を記載した0600のJSONを永続ディレクトリ内に用意する。キーは `stage1_sha256`、`source_sha256`（別途取得した同一構成の観測証跡のSHA-256）、`cold_ram_bytes`、`cold_vram_bytes`（Load・初回推論・Wakeの増加分の上限）、`sleep_ram_bytes`。用意できない場合は保留し、計画値から上限を作らない。

```bash
stage2 stage2-01 --execute --bounds "$REVIEWED_BOUNDS" --bounds-evidence "$BOUND_SOURCE"
```

各操作前後とHTTP処理中にNVMLとBridge RAM・cgroupを採取し、所有PIDと開始時刻、フェーズ、空き減少と所有VRAMピーク、初回Chatのトークン数、Sleep／Unload／Shutdownの返却を記録する。プローブ自身のコンテキスト費用は第1段階の所有PID観測、ロード時の増加はLoadフェーズ、初回推論の増加はChat直前からの差で比較する。計画のKV bytes・per_token・fullとトークン数は別欄。認証済みの所有ソケットで、Load・Chat・Wake・再Loadの直後に上流 `/metrics` のGPU別KV backingとトークン数を採取する。NVML差分には一時領域・allocator予約・KVが混在する。上流が対応しない場合のKV backingは `null` とし、残差の内訳は未分離とする。NVMLとCUDAは独立の計量点。Wakeは復元と同一要求内の冷間フォールバックを起こし得るため、PID交代の証跡があれば区別し、判断できない場合は未確定とする。

終了コード0は規定のサンプルと最終回収が揃った採取。短い処理で実行中のサンプルを採れない、期限を超える、余裕不足の場合は未完了（3）または安全中止（2）を記録する。操作の自動再送は0件。中止時も所有プロセスの停止・回収を確認する。初回の採取をレビューしてから同じ設定で最大3回。失敗・中止分も新しいファイル名で残す。返却物はJSONLと終了コード、レビュー済み上限がある場合はパスを含まないJSONのみ。

```bash
(cd "$RUN" && tar -czf r01b-stage2.tar.gz -- stage2-*.jsonl stage2-*.exit \
  && sha256sum r01b-stage2.tar.gz > r01b-stage2.tar.gz.sha256)
```

`r01b-stage2.tar.gz` と対応する `.sha256` を返却する。設定原本・モデル・生成本文・キーは試験機に留める。
