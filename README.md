# ComfyUI-Basalt

BasaltをComfyUIの外部推論エンジンとして利用するカスタムノードの開発プロジェクトです。テキスト生成、プロンプト拡張、画像認識、キャプション、自動タグ付け、会話履歴を使った推論を想定しています。初期の実機対象はGentoo Linux上のRTX 5070 Tiです。

**B-1 正式受入済み。** Managed の遅延起動・停止、External の読取接続、状態・能力の観測を実装しました。2026-12-16 の Gentoo 実機回帰で G01〜G10 がすべて PASS しました。現在利用できる入口は受入試験用です。PR #2 はマージ待ちで、次工程は B-2 の設計です。[正式受入記録](docs/b-1-server-management.md#b-1-正式受入記録)

- **Simple by default.** 標準構成はModel LoaderとGenerateの2ノードを目指します。
- **Powerful when needed.** 詳細な生成・モデル設定を必要に応じて選べるようにします。
- **Complexity stays inside.** サーバー起動やメモリ調整は、判断に必要な情報を取得できる範囲で自動化します。

## 開発資料

- [基本設計・機能仕様](docs/design.md)
- [内部アーキテクチャ](docs/architecture.md)
- [上流API・互換性調査](docs/upstream-compatibility.md)
- [B-1 サーバー管理基盤・Gentoo 実機受入記録と手順](docs/b-1-server-management.md)
- [テスト・実機受入方針](docs/testing.md)
- [ロードマップと工程ごとの受入条件](docs/roadmap.md)
- [事前実機検証記録](docs/preflight.md)
- [開発規約](AGENTS.md)

上流プロジェクトとライセンスの参照先です。[Basalt](https://github.com/jesdga95/basalt) · [ComfyUI](https://github.com/Comfy-Org/ComfyUI) · [LICENSE](LICENSE)
