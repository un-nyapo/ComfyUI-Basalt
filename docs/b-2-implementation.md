# B-2 実装・検証記録

開始点は main の `992d9615befaa5267e0c73e6ddfa7ea7fe881c45`。B-1 正式受入で使った `70a23a0dd0804f434583d153ca3f24842a43296a` を含む。開始時点の GPU 不要回帰は Linux / Python 3.12.14 で 70 件成功。

## 工程

1. B-2A。ComfyUI V3 登録とモデル探索、配布 JSON v2 の許可項目、選択ごとの不変 ModelSpec。B-1 の試験専用入口は明示有効化を維持する。
2. B-2B。B-1 の認証済み Readiness・LaunchPlan・所有子の停止を再利用する。既存子の運用中観測、固定 HTTP 操作、直列 Generate、Managed Auto の確保・返却と中断を検証する。
3. B-2C。ComfyUI 標準キャッシュ、CI、Gentoo 実機手順・証跡ツールを整備する。実機受入は独立して判定する。

## 固定点と確認事項

2026-12-16 UTC に ComfyUI の `7f20a415bf002e077efb04698fe8e49bf610a01c` と `48fda4d98b8af6057f294cc2e41f2d1750149455` を照合。いずれも `comfyui_version.py` の版は指示書どおり 0.47.0 / 0.49.0。検証対象はリリースタグの先端とは別の指定コミット。両コミットの `nodes.py:load_custom_node` は V1 の早期 return がある。 `folder_paths.py` のルート順と `comfy_api/latest/_io.py` の `Combo`、`DynamicCombo`、`Int` を確認した。

Frontend 1.61.13 のタグは `bbd4f88a9dd8e0f91d7b027d3f44b578b170e560`。追加確認点は `1082394b04f364e9298afc4a00741fff05ecc423`。1.61.13 の `src/core/graph/widgets` に Dynamic Combo と fixed Seed 制御がある。ブラウザでの保存・復元と API 化は実行検証を別に記録する。

Basalt 0.7.3 と 0.8.0 の固定点は指示の `7bfd9828d1e3884098b591988b09e1d44c4429a0` と `bb70ebecd4fa0a0413aceaa42922f36b3fe810b7`。`serve/config.py:load_config_file` に従い、モデルエントリーが共通 engine 設定を上書きし、参照は JSON の配置場所から解決する。KV は `serve/service_core.py:model_entry` のモデル別能力と登録時検証、GPU 対応は `docs/configuration/gpus.md` と実装で確認する。生成レスポンス、中断、VRAM/RAM の観測は後続の実装時に検証する。
