# B-2 実装・検証記録

開始点は main の `992d9615befaa5267e0c73e6ddfa7ea7fe881c45`。B-1 正式受入で使った `70a23a0dd0804f434583d153ca3f24842a43296a` を含む。開始時点の GPU 不要回帰は Linux / Python 3.12.14 で 70 件成功。

B-2 の正式受入は先行 HEAD `e601be31352e262002bc0f5dcfc26ebdcdd303f1` と最終試験 HEAD `bff175dd161ab2070b8c0ea879b1ec139fe3d84f` の累積で G01〜G14 がすべて PASS。最終試験 HEAD の GPU 不要テストは115件成功し、CI は push・pull_request 各7ジョブが成功した。[正式受入記録と検証環境](b-2-acceptance-record.md)

## 工程

1. B-2A。ComfyUI V3 登録とモデル探索、配布 JSON v2 の許可項目、選択ごとの不変 ModelSpec。B-1 の試験専用入口は明示有効化を維持する。
2. B-2B。B-1 の認証済み Readiness・LaunchPlan・所有子の停止を再利用する。既存子の運用中観測、固定 HTTP 操作、直列 Generate、Managed Auto の確保・返却と中断を検証する。
3. B-2C。ComfyUI 標準キャッシュ、CI、Gentoo 実機手順・証跡ツールを整備する。実機受入は独立して判定する。

## 固定点と確認事項

2026-12-16 UTC に ComfyUI の `7f20a415bf002e077efb04698fe8e49bf610a01c` と `48fda4d98b8af6057f294cc2e41f2d1750149455` を照合。いずれも `comfyui_version.py` の版は指示書どおり 0.47.0 / 0.49.0。検証対象はリリースタグの先端とは別の指定コミット。両コミットの `nodes.py:load_custom_node` は V1 の早期 return がある。 `folder_paths.py` のルート順と `comfy_api/latest/_io.py` の `Combo`、`DynamicCombo`、`Int` を確認した。

Frontend 1.61.13 のタグは `bbd4f88a9dd8e0f91d7b027d3f44b578b170e560`。追加確認点は `1082394b04f364e9298afc4a00741fff05ecc423`。1.61.13 の `src/core/graph/widgets` に Dynamic Combo と fixed Seed 制御がある。ブラウザでの保存・復元と API 化は実行検証を別に記録する。

Basalt 0.7.3 と 0.8.0 の固定点は指示の `7bfd9828d1e3884098b591988b09e1d44c4429a0` と `bb70ebecd4fa0a0413aceaa42922f36b3fe810b7`。`serve/config.py:load_config_file` に従い、モデルエントリーが共通 engine 設定を上書きし、参照は JSON の配置場所から解決する。KV は `serve/service_core.py:model_entry` のモデル別能力と登録時検証、GPU 対応は `docs/configuration/gpus.md` と実装で確認する。生成レスポンス、中断、VRAM/RAM の観測は後続の実装時に検証する。

## 実装の要点

- `basalt` の既存ルートを維持し、標準 `models/basalt` を追加する。Profile は `basalt_profiles` の追加ルートに続けてモデルルートを探索する。JSON の配置場所を基点に選択モデルと同じ実体を解決し、1 MiB、重複キー、値の範囲を検査する。選択時と生成前後の再解決・実体の照合を行う。巨大ファイルを全読込しないため、通常の編集や置換を対象とする。ファイルを同時に悪意を持って差し替える環境での排他的なファイル固定は保証しない。
- Profile 名やメタデータは LaunchPlan から除き、実効ロード構成が一致した管理子を再利用する。標準キャッシュでは Profile 内容とファイル識別情報・モデル実体・LaunchPlan の情報を使う。インストールの実行ファイル、Python、仮想環境設定、`serve/` の Python/テンプレートのファイル情報を観測する。外部共有ライブラリなどの全依存は網羅しない。サーバー設定の切替には ComfyUI 再起動が必要。ComfyUI のキャッシュは無効な Dynamic Combo の枝も入力シグネチャに含め得る。送信には選択中の枝だけを使う。
- External Combo を維持した。1.61.13 と 1.61.21 の `loadSerialisedNode.ts` は通常の再読込で既存値を保持し、無効値リセット時に先頭値へ戻す経路を持つ。先頭は送信不能な案内値にしたため、この経路で別の実モデルへ切り替わらない。スキーマの一覧取得は最大 0.75 秒、推論直前に登録 ID を再確認する。信頼できるモデルリビジョンがないので Loader fingerprint で再評価を要求する。
- ComfyUI 2版の `execution.py:validate_inputs` は標準 INT/FLOAT/STRING をカスタム検証前に変換する。公式サーバーの prompt handler で Basalt ノードの生リテラルを検査し、誤型を標準検証で拒否させる。リンク値はノードの実行境界で型を調べる。
- 両 Basalt 固定点の `serve/config.py:SAMPLING_KEYS`、`serve/api/openapi.py`、`serve/service_think.py`、`src/program/serve/request_prefill.cpp` と `src/models/qwen4exp/decode/verify/sampling.cpp` を参照。Greedy は両方の temperature を 0 とし、サーバーが thinking 用温度を公開スキーマで示すことを確認する。Seed 0 はそのまま送る。構造化本文と reasoning を保持し、上限到達をログに記録する。空の user 文字列は user メッセージとして渡し、モデル固有の拒否は HTTP エラーとして扱う。
- Managed の Readiness は B-1 の認証、所有、初回 Unloaded を維持する。運用時は `serve/service_status.py:v1_status` と `serve/router.py:swap_status` の活動、スケジューラー、外部 Sleep フラグを照合する。`serve/router.py:sleep_control` と `serve/service_load.py` の仕様に従う。全体 Sleep 後に Unload が保持フラグを残す場合、次回は旧子の停止と GPU 返却を確認してから新規構成に進む。
- ロード・Wake 300秒、生成900秒、Sleep・Unload 120秒、活動の収束とGPU返却の確認15秒。HTTP 直結・固定ルート・認証に加え、Managed POST は接続されたソケットの受理側 inode が所有子にあることを確認する。中断と期限はソケットを解除する。接続後の障害で推論を自動再送しない。明示停止・監督喪失・生成完了が競合するときは出力を抑止する。
- GPU は `src/program/gpu_select.cpp:visible_gpus/apply_gpus` と `docs/configuration/gpus.md` に沿い、NVIDIA GPU UUID と Torch の UUID を照合する。冷間 Load の必要量が不明な場合は選択 GPU の ComfyUI 管理モデルを先に退避し、ドライバーから見た VRAM と RAM の余裕を計測する。Basalt のモデルプランが最終的な適合を判定する。Wake では直前の所有 VRAM 観測値を使う。Sleep は Basalt の 8192 MiB の RAM 余裕に加え、`MemAvailable` と利用可能な cgroup 上限を確認する。HTTP とプロセス単位 VRAM の双方で返却を確認する。推論結果の利用可否と後処理の成否は独立に検査する。

## GPU不要の検証

| ケース | 方法と確認範囲 |
| --- | --- |
| B-1 既存回帰 | `python -B -m unittest discover -v`。既存70件を維持。V1 の空マッピングを前提にした入口テストを V3 入口へ変更した。 |
| A01〜A05 | `python -B -m unittest tests.test_models -v`。探索順、更新、Profile、External ID。 |
| B01〜B13 | `python -B -m unittest tests.test_generate -v`。生成契約、実子とHTTPダブル、GPUマッピング、Sleep/Wake、Unload、切替、通信断、停止競合と回復。 |
| C01〜C03 | `python -B -m unittest tests.test_b2_acceptance -v`。証跡、チェックサム、試験リスナー所有、本文の非格納。 |
| 実ComfyUI CPU | `python -B -m tests.upstream_cpu /path/to/ComfyUI`。両固定コミットで V3 スキーマ、API の bool Seed 拒否、通常の実行・祖先 fingerprint、下流のみの変更、同一入力の別ノード ID、Profile・モデル更新/欠落、同一構成の停止後のキャッシュを確認。Basalt の起動・HTTP は模擬子、NVIDIA メモリはテストダブル。 |
| 実Basalt Python | 両固定コミットで `python -B -m unittest serve.tests.test_config serve.tests.test_thinking_temperature serve.tests.test_startup -q`。各99件中97件成功、ネイティブエンジンを要する2件はスキップ。実 Basalt 0.7.3 mock-engine と ComfyUI の External API をつなぎ、Default/Custom/Greedy と反復時の再推論を確認した。 |
| Gentoo | GPU、実モデル、NVIDIA ドライバーの Sleep、実メモリ仲介・回復は [G01〜G14 の実機手順](b-2-acceptance.md) で判定する。 |

調査ソースは上記固定コミットの [ComfyUI 0.47.0 指定点](https://github.com/Comfy-Org/ComfyUI/tree/7f20a415bf002e077efb04698fe8e49bf610a01c)、[0.49.0 指定点](https://github.com/Comfy-Org/ComfyUI/tree/48fda4d98b8af6057f294cc2e41f2d1750149455)、[Basalt 0.7.3 指定点](https://github.com/jesdga95/basalt/tree/7bfd9828d1e3884098b591988b09e1d44c4429a0)、[0.8.0 指定点](https://github.com/jesdga95/basalt/tree/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7) を参照する。

Chromium のヘッドレス試験を両 Frontend 版の配布アセットで実行した。BASALT_MODEL の型接続、Dynamic Combo の Custom 子ウィジェット、Seed 0・fixed の既定、4種類の標準制御の選択肢、グラフ保存・再読込での Custom と fixed の復元を確認した。実 Basalt 0.8.0 mock-engine でも External の3経路と試験専用 ComfyUI の受入ツール実行を確認した。

## PR #3 再レビュー R01〜R04

再レビュー開始点は `1d4d143c00a7d3dcb50c196deba5c8be82c618f0`。基準 main は冒頭の固定点。再レビュー時は上記の固定版を候補に用い、正式対応下限は Gentoo 実機受入で確定した。[対応下限と実機検証環境](b-2-acceptance-record.md#対応下限と実機検証環境)

- **R01。** HTTPの送信を試みた時点を記録し、送信前の失敗と送信後の可能性がある失敗を区別する。送信後は元の中断や期限から独立した最大4秒の期限で `GET /v1/status` を読み、観測結果と状態不明の診断を記録する。元の例外の型・インスタンスとエラー種別は保持する。両固定Basaltの `serve/handler.py:end_headers` が返す `X-Request-Id` と、`serve/handler_chat.py:_openai` が収集後に送る完全な非ストリーム終端応答のID・モデルが一致すれば、その応答自体を終了根拠にできる。 `serve/monitor.py:begin` のIDは別系統で、`serve/service_status.py:v1_status` の件数は共有集計。完全な照合済み応答が無ければ、稼働数0でも当該リクエストの終了は不明とする。追加のPOSTや再送、停止、他者のリクエスト本文・履歴の取得は行わない。
- **R02。** Managed Auto は退避前のRAM確認に続けて、退避後のドライバー可視VRAMとcgroupを考慮したRAMを採取してログへ記録する。退避によってRAMの余裕が失われた場合も、Load／Wakeの前に拒否する。
- **R03。** GentooではPREのUnbound v1.4 NVFP4と配布Profileを正常系の基準にする。試験用Profileには製品の同じ解析で得た許可値を使う。同一実効値の比較、Contextのみの変更、別モデルのProfile、通常および中断用の上限を受入設定として扱う。
- **R04。** 操作区間を追記ログのバイト位置で採取し、POSTの連番で欠落を照合する。ログの置換・切り詰め、不完全行、欠落した連番では完全な証跡として扱わない。G05は同じPID・世代に加えWakeとLoadの内訳を照合し、安全な代替後に必要なLoadを区別する。G09は前後の生成を対照にして区間内のPOST 0件を確認する。G12は中断後のRuntime状態と所有VRAMを採取し、再生成の直前にも確認する。

追加のGPU不要試験は `python -B -m unittest discover -v` で実行する。 `tests.test_external_recheck` は送信前、ComfyUI中断、タイムアウト、切断、異常応答、終了確認可否、External非干渉を、`tests.test_memory` は退避前と退避後のメモリ条件を、`tests.test_b2_acceptance` はProfile継承、100件超のログ、証跡欠落、G05/G09/G12の判定を検証する。実ComfyUIのCPUジョブで標準の `InterruptProcessingException` を同じExternal試験に使用する。実Basaltの2版では前掲の上流3テスト群と、`python -B -m tests.upstream_basalt /path/to/basalt` でmock-engineの終端応答と読取再確認を検証する。実GPUの条件と保留の判定は [Gentoo実機手順](b-2-acceptance.md) を参照。
