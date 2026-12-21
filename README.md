# ComfyUI-Basalt

BasaltをComfyUIの外部推論エンジンとして利用するカスタムノードの開発プロジェクトです。テキスト生成、プロンプト拡張、画像認識、キャプション、自動タグ付け、会話履歴を使った推論を想定しています。初期の実機対象はGentoo Linux上のRTX 5070 Tiです。

**B-2 は Gentoo 実機で正式受入済みです。** G01〜G14 は累積で全件 PASS。Basalt Model Loader と Basalt Generate で基本テキスト推論を行います。Managed は独立 Basalt の遅延起動と Auto GPU 返却、External は既設 Basalt への読み取りとユーザーが要求した推論を備えます。[B-2 正式受入記録](docs/b-2-acceptance-record.md) · [PR #3](https://github.com/un-nyapo/ComfyUI-Basalt/pull/3)

**B-3A の段階レビューは合格しました。** Basalt Generate の `image_1` 以降に画像を接続すると、全端子の全フレームを一つのリクエストで処理します。Managed の Loader では `vision` の既定値 `auto` が Profile と画像の有無から起動構成を選びます。[B-3A の利用条件と検証](docs/b-3a-vision.md)

**B-3B の段階レビューは合格しました。** 画像ごとに独立したキャプションや分類結果が必要な場合は、Basalt Batch Generate の `images` に IMAGE バッチを接続します。フレーム順に生成し、出力を標準 list で返します。[B-3B の使い方と検証](docs/b-3b-batch.md)

**B-3 は Gentoo 正式受入済みです。** G01〜G18 は全18件 PASS で、[PR #4](https://github.com/un-nyapo/ComfyUI-Basalt/pull/4) が main に反映されました。会話を続けるには Generate の `messages` を次の Generate へ接続します。Basalt Messages で System や few-shot の各ターンを組み立てられます。[会話ワークフロー](examples/b-3-conversation-workflow.json) · [API サンプル](examples/b-3-conversation-api.json) · [Gentoo 正式受入記録](docs/b-3-gentoo-record.md)

B-1 のサーバー管理・終了回収は正式受入済みです。2026-12-16 の Gentoo で G01〜G10 がすべて PASS し、PR #2 で `main` に反映されました。[正式受入記録](docs/b-1-server-management.md#b-1-正式受入記録)

- **Simple by default.** 標準構成はModel LoaderとGenerateの2ノードを目指します。
- **Powerful when needed.** 詳細な生成・モデル設定を必要に応じて選べるようにします。
- **Complexity stays inside.** サーバー起動やメモリ調整は、判断に必要な情報を取得できる範囲で自動化します。

## B-2 の対応環境

対応下限は **ComfyUI 0.47.0、ComfyUI Frontend 1.61.13、Basalt 0.7.3** です。実機は Gentoo Linux／RTX 5070 Ti で、共有 GPU は ComfyUI の同時ワークフロー数1で検証しました。未検証の将来版は互換性の保証対象外です。[実機環境と固定コミット](docs/b-2-acceptance-record.md#対応下限と実機検証環境) · [GPU 不要 CI の確認範囲](docs/b-2-acceptance-record.md#gpu-不要の検証と-ci-の固定点)

## 基本テキスト生成

ComfyUI の `custom_nodes` にこのリポジトリを配置し、B-1 と同じ保護された [サーバー設定](docs/b-1-server-management.md#実装と設定) を用意します。Managed では `models/basalt` または `extra_model_paths.yaml` の `basalt` ルートに既存の `.basalt` を置きます。Loader でモデルを選び、Generate の `model` に接続し、`prompt` と必要に応じて `system_prompt` を設定します。本文は `text`、構造化された思考は `reasoning` から取得します。[サンプルワークフロー](examples/b-2-text-workflow.json)

Managedの既定メモリ方針は `Auto`。そのまま Loader と Generate で利用できます。モデルを維持したいときは Loader の `memory_policy` で `Keep` を選び、共有GPUを使う後続処理前に `Basalt Memory Control` で解放するよう配線できます。B-4CはドラフトPR #5で実装・検証中です。[メモリ方針と明示制御](docs/b-4c-implementation.md)

## 開発資料

- [基本設計・機能仕様](docs/design.md)
- [内部アーキテクチャ](docs/architecture.md)
- [上流API・互換性調査](docs/upstream-compatibility.md)
- [B-1 サーバー管理基盤・Gentoo 実機受入記録と手順](docs/b-1-server-management.md)
- [B-2 Gentoo 実機受入手順](docs/b-2-acceptance.md)
- [テスト・実機受入方針](docs/testing.md)
- [ロードマップと工程ごとの受入条件](docs/roadmap.md)
- [事前実機検証記録](docs/preflight.md)
- [開発規約](AGENTS.md)

上流プロジェクトとライセンスの参照先です。[Basalt](https://github.com/jesdga95/basalt) · [ComfyUI](https://github.com/Comfy-Org/ComfyUI) · [LICENSE](LICENSE)
