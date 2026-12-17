# B-3A Vision と Generate の画像入力

B-2 統合後の `main` `8ea96f3acf1a2a79d4dca835ba5954448fa75791` を基準とする。B-3A では従来の Basalt Model Loader と Basalt Generate で単一画像や複数画像を扱える。フレーム別推論は B-3B の専用 Batch Generate、会話履歴は B-3C の対象。[ロードマップ](roadmap.md#b-3-の工程)

## 利用方法

- Generate の `image_1` に IMAGE を接続すると、次の端子が現れる。端子番号の昇順、各 IMAGE の B 軸順に展開し、全画像を同じ user メッセージに入れる。Prompt が空でなければ画像の後ろに送る。API では `images.image_1` などを IMAGE 出力にリンクする。
- 例えば `image_1` が3枚、`image_2` が2枚なら、指定 Seed の1 Chatで5枚を処理する。解像度の組み合わせは自由。外側に ComfyUI の list がある場合は標準 mapping が論理実行を分け、短い list の末尾を再利用する。GPU 確保と返却は各論理実行に対応する。
- Managed Loader の `vision` は `auto` が既定。Loader の明示 `off`／`dynamic`、Profile の明示値、画像の有無の順に適用する。Profile に指定がなければ、画像ありで `dynamic`、画像なしで `off`。CPU／番号指定の Profile を使う場合は Loader で `off` または `dynamic` を明示する。
- 同じモデルでも実効 Vision が変わると、GPU 返却を確認して所有子を切り替える。Vision 対応モデルで `dynamic` を明示すると、テキストと画像を交互に処理する際も同じ起動構成を使える。External は選択した登録モデル自身の画像能力を確認し、既設サーバーの運用設定に従う。
- モデルの画像能力と、複数枚や各解像度を処理するための文脈容量は個別に確認する。HTTP 400 で拒否されたときはモデル対応と Loader の Context を確認する。HTTP 413 では接続先の本文上限を確認する。

## 画像と通信の上限

| 対象 | 上限 |
| --- | ---: |
| 論理実行の新規画像と、1 Chat の画像パート | 各16 |
| 画像1枚 | 16,777,216 pixels、PNG 32 MiB |
| 論理実行が保持する画像の合計 | 67,108,864 pixels、PNG 64 MiB |
| Vision Chat の実 UTF-8 JSON（Base64 込み） | 64 MiB |
| テキスト Chat の送信と全レスポンス | 既存の 2 MiB |

RGB の浮動小数テンソル `[B,H,W,3]` を受け取り、各値が有限かつ 0〜1 であることを確認する。CPU に1フレームずつ移し、255倍した値を最近傍に丸める。ちょうど中間なら偶数を選ぶ。元の寸法で8-bit RGB PNGにし、inline `data:image/png;base64,` として設定済みの Basalt に送る。変換した画像は Bridge のメモリで扱う。ユーザーの画像・プロンプトやキーを含まない Bridge ログでは、操作経路、HTTP ステータス、起動世代を確認できる。

固定版の ComfyUI は実行エラーの履歴イベントの `current_inputs` にプロンプトやテンソルの文字列表現を含める。試験では合成プロンプトがイベントに現れることを確認した。Bridge が生成した PNG／Base64 はその入力一覧の外にある。実機証跡の共有には合成画像と公開可能なプロンプトを用い、イベントの生データの代わりに状態、回数、エラー分類を記録する。Basalt と ComfyUI が管理するログやキャッシュはそれぞれの設定に従う。

## 検証

- GPU 不要の回帰は `python -B -m unittest discover -v`。画像変換を含む実 ComfyUI の確認は `python -B -m tests.upstream_cpu /path/to/ComfyUI`。Playwright を入れた検証環境では `--chromium /path/to/chromium` を追加すると Frontend の保存・再読込と API 出力も確認できる。
- ComfyUI は 0.47.0／0.49.0、Frontend は 1.61.13／1.61.21。CPU では旧API、単一・複数端子、異解像度、B 軸順、外側 list と短い list の末尾再利用、Seed、標準キャッシュ、構成による画像拒否を試験する。Fixture は合成画像の PNG ダイジェストで順序を照合する。
- Basalt 0.7.3／0.8.0 の固定版で `python -B -m tests.upstream_basalt /path/to/basalt`。実上流のアダプターが画像パートの順序を保つこと、テキスト専用 mock が画像能力を広告しないときに Bridge が送信前に拒否することを確認する。[固定 SHA と参照箇所](upstream-compatibility.md#b-3a-の固定版確認)

## Gentoo 実機受入で確認する項目

正式な受入手順と採取ツールは B-3C で確定する。B-3A に関わる実機項目は旧テキスト経路、単一画像と複数画像の内容認識、モデル別 Vision 能力と Context、Auto の構成切替と所有子の回収、推論前後の VRAM／RAM、後続 GPU 処理、External の非干渉。比較には色・形・個数が明確に異なる合成画像を使い、1 Chat に含まれる全画像を回答から識別できるかを確認する。対象 SHA、上流とモデルの版、画像数とサイズ、Chat 回数と Seed、構成と返却、失敗の種別を記録する。
