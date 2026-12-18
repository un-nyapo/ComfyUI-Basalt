# B-3B Basalt Batch Generate

B-3A 段階レビュー対象 `535dd87f6d3e0047919bd4381246ba4858634e08` を基準とする。[B-3 のドラフト PR](https://github.com/un-nyapo/ComfyUI-Basalt/pull/4)

## 使い方

- `BasaltBatchGenerate` は必須の `images` に1つの IMAGE バッチを受け取る。モデル、Prompt、System Prompt、Max Tokens、Sampling、Seed の設定は Generate と共通。1〜16枚をフレーム順に独立した Chat へ送る。同一の画像や同一回答も各フレームに対応して残す。
- 基準 Seed が `4294967295` の3枚バッチは、`4294967295`、`0`、`1` の順に実行する。標準 Seed ウィジェットで基準を1ずつ変える場合、実行間で一部のフレーム Seed が重なる。
- 出力は `text`、`reasoning`、`messages` の順。同じインデックスが同じ画像を指す。1枚でも各出力は1要素の標準 list。B-3C では各フレームの会話が共通の入力履歴から分岐し、そのフレームの画像と応答本文を追加する。[B-3C の会話仕様](b-3c-messages.md)
- 外側の ComfyUI list は標準 mapping に従う。例えば2枚バッチと1枚バッチの list なら結果は先の2枚、後の1枚の順に連結され、Seed はバッチごとに基準値から始まる。Managed の GPU 確保・返却はそれぞれの論理実行に対して行う。

## 制限と失敗時の扱い

画像の検証・PNG 変換・保持上限は B-3A と共通。最大16枚、16,777,216 pixels／32 MiB PNG（1枚）、67,108,864 pixels／64 MiB PNG（合計）。1 Chat は1枚で、実 UTF-8 JSON は64 MiBまで、応答は既存の2 MiBまで。各バッチが保持する回答本文と reasoning は最大16応答、応答の通信量にして最大32 MiBから得られる範囲。会話出力は既存の PNG・プロンプト・応答本文を共有する。[B-3A の画像上限](b-3a-vision.md#画像と通信の上限)

全 Chat の送信サイズを先に検証し、実送信 JSON は1件ずつ組み立てる。Managed Auto はフレーム間でモデルを保持し、全件成功と最終 GPU 返却を確認してから全出力を返す。失敗・中断が発生した時点で後続 Chat を止め、自動再送を行わず既存の回復経路を使う。全件公開の単位は各論理実行で、外側 list の実行と出力連結は ComfyUI の標準動作に従う。

External では各フレームの Chat 直前に `/v1/models` で対象 ID の登録とそのモデル自身の画像入力対応を確認する。Greedy では同じタイミングに `/openapi.json` の `thinking_temperature` を確認する。送信前確認で拒否した場合、そのフレーム以降の Chat を中止し、バッチは結果を返さない。送信を試みた後の失敗は、該当フレームの応答識別子と読み取り結果で診断する。確認と送信は別の HTTP リクエストなので、その間に外部オペレーターが構成を変更する可能性は残る。[上流のルーティング](upstream-compatibility.md#b-3b-r01-の送信前確認)

## 検証

- `python -B -m unittest discover -v` は Managed の GPU 準備・返却回数、Seed の折り返し、全件事前検証、途中失敗・中断・モデル変更・返却未確認を検証する。External は通常と Greedy の全フレームを試し、1件目の成功後に対象 ID、画像対応、または Greedy 対応が失われる各ケースで、2件目以降の Chat が0件となることを照合する。復旧後の再実行に加え、送信後の再確認が失敗した Chat のみに帰属することも確認する。
- `python -B -m tests.upstream_cpu /path/to/ComfyUI` は 0.47.0／0.49.0 の実 API で、3出力の順序、外側 list、標準キャッシュ、失敗・中断・返却未確認で後続に出力が渡らないこと、復旧後の再実行を確認する。Playwright 環境の `--chromium /path/to/chromium` は Frontend の IMAGE 接続と保存・再読込も確認する。[上流の固定点と参照箇所](upstream-compatibility.md#b-3b-の固定版確認)
- B-3 の Gentoo 統合試験で各画像の認識、Seed の折り返し、バッチ単位の GPU 確保・返却、後続 GPU 処理を確認した。G15 は、最終補足の CPU fixture で第2 Chat 直後の状態照会と制御 POST 0件を照合し、PASS。[Gentoo 正式受入記録](b-3-gentoo-record.md)
