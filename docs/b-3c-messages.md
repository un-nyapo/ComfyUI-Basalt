# B-3C 会話履歴と Gentoo 受入

B-3B-R01 の承認 HEAD は `3c717cd7958dc1d88d62b9060cd98788892c099b`。B-3C-R01 は再レビューで PASS、B-3C は工程承認済み。Gentoo 統合受入の試験対象は `56f3d0433384285da8c44d6de4d5d8a27847c104`。[ドラフト PR](https://github.com/un-nyapo/ComfyUI-Basalt/pull/4)

## 会話を組み立てる

- **Basalt Messages** は任意の `messages` を受け、選択した role の1ターンを追加する。user は複数の IMAGE を端子順・フレーム順に一つのターンへ追加できる。system は先頭への設定か置換、assistant は user の次に追加する。空白だけの手動ターンには画像付き user が必要。ノードは履歴値を返すだけで、サーバーに接続しない。
- **Basalt Generate** は既存の `text` と `reasoning` を index 0 と 1 に保ち、`messages` を index 2 に返す。履歴へのリンクは任意。空または空白だけの System Prompt は履歴を継承し、それ以外はその分岐に限り先頭 System を置き換える。新規 user は画像パートの後に Prompt を置く。空以外の Prompt は空白も含めて本文として扱う。
- 入力が末尾 user で終わる場合は、新規 Prompt と画像を空にするとその user に回答する。末尾 user と新規 user の重複はエラー。末尾 assistant の後に続けるには新規 user が必要。履歴なし、または system のみの場合は従来どおり空の Prompt でも空 user を送る。
- **Basalt Batch Generate** は接続した各画像に同じ入力履歴から独立して回答する。各フレームの Seed は基準値から32ビットで加算し、3つの出力 list の同じインデックスが同じフレームを指す。外側の ComfyUI list は標準の論理実行単位で扱う。
- `messages` は実際に送った各ターンと応答本文を含む不変の実行時の値。生成した reasoning は別の出力に残す。PNG の参照は履歴の分岐間で共有し、同じ workflow を開き直した場合は再実行で履歴を構築する。上流による本文中のタグの取り扱いは固定版の確認結果を参照。[上流の会話処理](upstream-compatibility.md#b-3c-の会話履歴)

### 制限

新規画像は従来どおり最大16枚。各 Chat で再送する過去画像も数え、合計16出現まで。同じ PNG への参照は実行中の保持量では一度だけ数える。画像1枚は16,777,216ピクセル／32 MiB、履歴と新規画像の保持上限は67,108,864ピクセル／64 MiB。実送信 JSON は画像ありで64 MiB、画像なしで2 MiB、応答は2 MiBまで。履歴画像だけを送る場合も Vision 対応が必要で、Managed auto では dynamic を選ぶ。

出力履歴は先頭の任意 System を含め最大34メッセージ、UTF-8 本文は合計10 MiBまで。Chat に送る時点で応答1件分を確保するため、最大33メッセージ、本文8 MiBで事前検査する。これは従来の2 Mi文字の入力がUTF-8で最大8 MiBとなることと、2 MiBの応答上限に基づく。JSON の実バイト上限は別途適用する。最大16フレームで新たに保持する応答は通信量換算で最大32 MiB。上限超過、文脈不足、能力不一致はエラーとして扱う。

応答本文と reasoning は各 Chat の完了時点で UTF-8 として表現できることを確認する。妥当な文字列はそのまま保持する。不正な文字列は応答エラーとなり、バッチでは残りの Chat を中止して既存の GPU 返却または External 診断へ進む。

## 固定版の回帰

- `python -B -m unittest discover -v` で役割、合成順序、分岐、履歴保持上限、送信サイズ、途中失敗、中断、返却を確認する。
- `python -B -m tests.upstream_cpu /path/to/ComfyUI --chromium /path/to/chromium` は 0.47.0／0.49.0 の API、Frontend 1.61.13／1.61.21、旧グラフと会話サンプル、履歴だけの Vision、バッチ分岐、R01、B-2 受入ツールの補足回帰を確認する。ブラウザ試験を省略する場合は `--chromium` を省く。
- `python -B -m tests.upstream_basalt /path/to/Basalt` は 0.7.3／0.8.0 の実上流 mock とアダプターを検証する。画像の意味認識と GPU 実測は Gentoo の判定に含める。

## Gentoo 統合受入

証跡レビューは G01〜G18 のうち17件 PASS、G15 の External fixture 側ルート証跡のみ保留とした。GUI はユーザー目視14件が PASS。[証跡レビュー](b-3-gentoo-record.md) · [Gentoo 正式受入手順](b-3-gentoo.md)
