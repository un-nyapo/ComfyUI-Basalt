# ComfyUI-Basalt

BasaltをComfyUIの外部推論エンジンとして利用するカスタムノードの開発プロジェクトです。テキスト生成、プロンプト拡張、画像認識、キャプション、自動タグ付け、会話履歴を使った推論を想定しています。初期の実機対象はGentoo Linux上のRTX 5070 Tiです。

**開発段階 B-0E。** この段階の成果物は設計資料と技術調査です。カスタムノード、インストール手順、動作済みワークフローは実装・検証後に公開します。

- **Simple by default.** 標準構成はModel LoaderとGenerateの2ノードを目指します。
- **Powerful when needed.** 詳細な生成・モデル設定を必要に応じて選べるようにします。
- **Complexity stays inside.** サーバー起動やメモリ調整は、判断に必要な情報を取得できる範囲で自動化します。

## 開発資料

- [基本設計・機能仕様](docs/design.md)
- [内部アーキテクチャ](docs/architecture.md)
- [上流API・互換性調査](docs/upstream-compatibility.md)
- [テスト・実機受入方針](docs/testing.md)
- [ロードマップとB-1開始条件](docs/roadmap.md)
- [事前実機検証記録](docs/preflight.md)
- [開発規約](AGENTS.md)

上流プロジェクトとライセンスの参照先です。[Basalt](https://github.com/jesdga95/basalt) · [ComfyUI](https://github.com/Comfy-Org/ComfyUI) · [LICENSE](LICENSE)
