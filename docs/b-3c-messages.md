# B-3C 会話履歴と Gentoo 受入

B-3B-R01 の承認 HEAD は `3c717cd7958dc1d88d62b9060cd98788892c099b`。B-3C の段階レビューを経てから Gentoo 統合受入を実施する。[ドラフト PR](https://github.com/un-nyapo/ComfyUI-Basalt/pull/4)

## 会話を組み立てる

- **Basalt Messages** は任意の `messages` を受け、選択した role の1ターンを追加する。user は複数の IMAGE を端子順・フレーム順に一つのターンへ追加できる。system は先頭への設定か置換、assistant は user の次に追加する。空白だけの手動ターンには画像付き user が必要。ノードは履歴値を返すだけで、サーバーに接続しない。
- **Basalt Generate** は既存の `text` と `reasoning` を index 0 と 1 に保ち、`messages` を index 2 に返す。履歴へのリンクは任意。空または空白だけの System Prompt は履歴を継承し、それ以外はその分岐に限り先頭 System を置き換える。新規 user は画像パートの後に Prompt を置く。空以外の Prompt は空白も含めて本文として扱う。
- 入力が末尾 user で終わる場合は、新規 Prompt と画像を空にするとその user に回答する。末尾 user と新規 user の重複はエラー。末尾 assistant の後に続けるには新規 user が必要。履歴なし、または system のみの場合は従来どおり空の Prompt でも空 user を送る。
- **Basalt Batch Generate** は接続した各画像に同じ入力履歴から独立して回答する。各フレームの Seed は基準値から32ビットで加算し、3つの出力 list の同じインデックスが同じフレームを指す。外側の ComfyUI list は標準の論理実行単位で扱う。
- `messages` は実際に送った各ターンと応答本文を含む不変の実行時の値。生成した reasoning は別の出力に残す。PNG の参照は履歴の分岐間で共有し、同じ workflow を開き直した場合は再実行で履歴を構築する。上流による本文中のタグの取り扱いは固定版の確認結果を参照。[上流の会話処理](upstream-compatibility.md#b-3c-の会話履歴)

### 制限

新規画像は従来どおり最大16枚。各 Chat で再送する過去画像も数え、合計16出現まで。同じ PNG への参照は実行中の保持量では一度だけ数える。画像1枚は16,777,216ピクセル／32 MiB、履歴と新規画像の保持上限は67,108,864ピクセル／64 MiB。実送信 JSON は画像ありで64 MiB、画像なしで2 MiB、応答は2 MiBまで。履歴画像だけを送る場合も Vision 対応が必要で、Managed auto では dynamic を選ぶ。

出力履歴は先頭の任意 System を含め最大34メッセージ、UTF-8 本文は合計10 MiBまで。Chat に送る時点で応答1件分を確保するため、最大33メッセージ、本文8 MiBで事前検査する。これは従来の2 Mi文字の入力がUTF-8で最大8 MiBとなることと、2 MiBの応答上限に基づく。JSON の実バイト上限は別途適用する。最大16フレームで新たに保持する応答は通信量換算で最大32 MiB。上限超過、文脈不足、能力不一致はエラーとして扱う。

## 固定版の回帰

- `python -B -m unittest discover -v` で役割、合成順序、分岐、履歴保持上限、送信サイズ、途中失敗、中断、返却を確認する。
- `python -B -m tests.upstream_cpu /path/to/ComfyUI --chromium /path/to/chromium` は 0.47.0／0.49.0 の API、Frontend 1.61.13／1.61.21、旧グラフと会話サンプル、履歴だけの Vision、バッチ分岐、R01、B-2 受入ツールの補足回帰を確認する。ブラウザ試験を省略する場合は `--chromium` を省く。
- `python -B -m tests.upstream_basalt /path/to/Basalt` は 0.7.3／0.8.0 の実上流 mock とアダプターを検証する。画像の意味認識と GPU 実測は Gentoo の判定に含める。

## Gentoo 統合受入

ComfyUI と Basalt の専用 Python を分離し、共有 GPU は標準の直列ワークフロー実行で試験する。対象の Bridge SHA、ComfyUI／Frontend／Basalt の版、GPU・RAM、モデルの配布版、Profile の非機密設定、Vision の実効値を記録する。テキスト比較用の既存モデルと、確認済みの Vision 対応モデルを用意する。実機の一括比較には色・形・個数の異なる合成画像を使い、ファイル名・画像数・寸法を別途記録する。

ComfyUI を通常手順で起動し、Bridge の INFO ログをセッション単位で保存する。[会話ワークフロー](../examples/b-3-conversation-workflow.json) を読み込んで Loader を既存モデルに合わせる。API 試験では [サンプル JSON](../examples/b-3-conversation-api.json) のモデル名を変更するか、Frontend から試験グラフを API 形式で保存する。次のコマンドは2 Chat のサンプルを再現し、時刻・Chat順・Seed・画像数・送信バイト数・GPU返却と前後の VRAM／RAM を記録する。各試験で新しい出力ファイル名を使う。バッチや障害の試験では `--chats` と `--expect` をシナリオに合わせる。

```sh
python -B -m tools.b3_acceptance /path/to/conversation-api.json G09-evidence.json \
  --expected-sha "$(git rev-parse HEAD)" --comfy-root /path/to/ComfyUI \
  --log /path/to/comfyui-session.log --port 8188 --chats 2
```

| ID | 試験 | 合格条件 |
| --- | --- | --- |
| G01 | 従来の B-2 グラフと API | テキスト・reasoning が既存 index にあり、Vision off で生成できる。 |
| G02 | 単一画像 | 1 Chat で画像内容に即した本文と reasoning を返す。 |
| G03 | auto／off／dynamic | Profile 優先、Loader 上書き、履歴のみで dynamic、off 拒否、同一構成再利用を照合する。 |
| G04 | 非対応と上限 | 非対応モデル、不正 IMAGE、過大な画像または履歴を明示拒否する。 |
| G05/G06 | Autogrow と IMAGE バッチ一括 | 異サイズ・異なるバッチ長を一つに送り、端子・フレーム順で各画像の内容を回答から識別できる。 |
| G07/G08 | 専用バッチと外側 list | 独立した回答・履歴・Seed の対応と、ComfyUI の list 連結順、短い入力の再利用を確認する。 |
| G09/G10 | テキスト会話と画像会話 | System 継承・置換、末尾 user への応答、ロール拒否、過去画像の再言及を確認する。 |
| G11/G12 | 分岐とキャッシュ | 元履歴の維持、構造化 reasoning の分離、画像・履歴・Seed 変更時の再生成、下流だけの変更時の再利用を確認する。 |
| G13/G14 | GPU 確保・返却 | バッチ全体の確保と返却が各1回。Vision 後の VRAM／RAM、対象プロセスの残留と後続 GPU 処理を確認する。 |
| G15/G16 | 途中失敗・中断と External | 2件目の失敗や中断で後続 Chat と部分出力が止まり、再実行で復帰する。External は画像対応とフレームごとの送信前確認を照合し、制御 POST は0件。 |
| G17/G18 | 終了と UI | 所有子・待受の回収、所有外の無影響、旧グラフと新ノードの接続・保存・再読込・API 化を確認する。 |

終了や故障注入は試験専用のセッションで行い、所有子・ポート確認は [B-1](b-1-server-management.md)、従来テキストの回帰と障害の補足確認は [B-2](b-2-acceptance.md) と併用する。JSON 記録の終了コードは API の結果、Chat 回数、ログの連続性を示す。認識内容、上流に送った画像の対応、返却、目視の受入判定は表の条件と照合して記録する。ユーザー画像・本文・API キーや、入力を含む ComfyUI の生エラーイベントは共有用証跡から外す。
