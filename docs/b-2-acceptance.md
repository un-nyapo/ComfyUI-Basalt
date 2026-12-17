# B-2 Gentoo 実機受入手順

PR #3 の G01〜G14 は Gentoo で正式受入済み。以下は通常ユーザーの端末で再試験する場合の手順。[B-2 正式受入記録](b-2-acceptance-record.md)

基準モデルは事前実機検証で動作確認した Qwen4-35B-A3B-Unbound v1.4 の Basalt 向け NVFP4（IQ4_NL PLE）と、手元の配布 JSON v2 Profile。正式受入で使用した版は ComfyUI `7f20a415bf002e077efb04698fe8e49bf610a01c`、Frontend 1.61.13、Basalt `7bfd9828d1e3884098b591988b09e1d44c4429a0`。独立した Python 環境、Linux pidfd、NVIDIA GPU と ComfyUI の同時ワークフロー数 1 を用いる。[事前実機検証](preflight.md)

G02・G03・G06・G09・G13・G14 を再試験する場合は、最終補足のグループ・項目を選択できる。[最終補足の手順](b-2-final-acceptance.md)

## 事前確認と実行

1. [設定例](../tools/b2_acceptance.example.json) をコピーし、`expected_sha` を再レビュー対象の PR HEAD に合わせる。両方の root と専用 Python、`model` と対応する配布 `profile` の絶対パスを指定し、設定を `chmod 600` で保護する。Profile の相対参照は配布 JSON の配置場所で解決できる状態にする。
2. 通常試行は配布 Profile の許可値（GPU、Context、KV）を試験領域に写し、`context_length: 0` と `kv_cache: "auto"` で継承する。明示上書きが必要ならこの2項目を設定する。同一実効値の試行は同じ許可値と上書き、異なるProfile名とメタデータを使う。
3. `change_context` は基準と異なり、モデルと実機で対応が分かっている値を指定する。G06 はこの値だけを上書きする。2種類目を試すときは `second_model` と `second_profile` を指定し、必要に応じて `second_context_length` と `second_kv_cache` を設定する。安全に実施できる値や対応Profileが無い区間は保留になる。
4. 通常の `max_tokens` の既定値は1024。中断試行も同じ基準Profileを使い、`interrupt_max_tokens`（省略時は `max_tokens`）を設定できる。既知のコンテキストにプロンプトと出力が収まる上限を選ぶ。短時間で完了し中断を捕捉できない場合は保留。Profile未指定の確認はLoaderの既定値を別に採取する。基準Profileのない状態での実推論は自動実行しない。
5. 他の ComfyUI／Basalt と共有GPUの利用状況を確認する。ツールは一時ベースディレクトリ、ループバックの試験ポート、試験ホストを作る。既存サービスは各管理元で確認する。メモリ不足時は安全な空き容量を確保してから再試行する。

リポジトリのルートで順に実行する。中断を含める回は3行目自体が `run` であり、2行目とは別の証跡を作る。

```sh
python3 -B -m tools.b2_acceptance preflight "$B2_SETTINGS" --output ./b2-results
python3 -B -m tools.b2_acceptance run "$B2_SETTINGS" --output ./b2-results
python3 -B -m tools.b2_acceptance run "$B2_SETTINGS" --interrupt --output ./b2-results
```

External は別試行にする。設定に `external_server_settings` と既設の `external_model_id` を追加する。External 用の `server.json` と鍵にはB-1と同じ権限を適用する。受入対象はオペレーターが管理し、対象サービスの読み取りと推論を許可した範囲で実行する。認証不良、未使用ポート、未登録IDは試験専用設定で個別に確認する。

```sh
python3 -B -m tools.b2_acceptance preflight "$B2_SETTINGS" --external --output ./b2-results
python3 -B -m tools.b2_acceptance run "$B2_SETTINGS" --external --output ./b2-results
```

## 自動判定と手動確認

手動試行は独立した試験起動に [ブラウザ用ワークフロー](../examples/b-2-text-workflow.json) を読み込み、Loader のモデルと基準Profileを選び直す。[API例](../examples/b-2-text-api.json) も同じ2出力を標準 Save Text に接続する。 `sample.basalt` は試験領域の名前。通常出力の保存先を確認する。

| ID | 自動採取・判定 | 手動確認と保留条件 |
| --- | --- | --- |
| G01 | V3スキーマ、生成前のRuntimeとPOSTを採取。 | ブラウザで2ノードを追加し、Loader評価まで遅延を確認する。 |
| G02 | 標準、追加、サブフォルダを列挙。別モデルと対応Profileがあれば重複名で先頭ルートの実体まで照合し、自動判定できる。 | 別の実体を用意できなければ重複実体の判定は保留。 |
| G03 | Profile未選択の既定値、配布Profileから得た値、別モデル用Profileの拒否を採取。 | 継承、明示上書きとLoader独立性、実モデルに不適合なKVの拒否を照合する。 |
| G04 | 日英プロンプトと3 Sampling経路、本文とreasoningの型・有無を確認。 | 実機で本文を読み、空白やタグの保持と構造化reasoningを確認する。 |
| G05 | 同じ実効値の別Profileで同じPID・世代でWakeし、再Load 0件なら自動PASS。 | 安全なUnloadや停止に伴う必要なLoadは保留。再Loadと必要な回復を区別する。 |
| G06 | 基準のままContextだけの変更を照合。設定済みなら2種類目も対応Profileで試行。 | 切替前後のPID・リスナーとVRAM、旧子回収後の起動、元の設定への復帰を確認する。 |
| G07 | 後続GPUノードなしの生成で、結果公開前のRuntime返却記録と所有VRAM 0 MiBを照合し、自動判定できる。 | VRAM、Runtime、操作ログのいずれかが欠けた場合は保留。 |
| G08 | 手動。 | 動作確認済みの画像生成ワークフローで、同じGPU上のComfyUIモデルをキャッシュした状態から Basalt の本文を CLIP Text Encode に接続する。事前退避、返却、後続GPU処理を確認する。 |
| G09 | POSTの連番とログ位置で区間を照合し、前後に推論が記録されたうえで、下流だけの変更でキャッシュヒットし推論・制御0件を確認する。 | 画像側Seedだけの変更、LLM Seed・Prompt・System Prompt・Sampling・設定・モデル・Profile変更時の再評価を確認する。欠落時は保留。 |
| G10 | 手動。 | 型接続、標準Combo、Dynamic Combo、文字列入力、4種類のSeed制御と値域、保存と再読込。Externalの接続・切断時の保存済みIDも確認する。 |
| G11 | 登録IDで2回推論、未知ID拒否とローカルPOSTの種類を採取。 | External側で制御・プロセス操作がないことを照合し、認証不良と到達不能を確認する。 |
| G12 | 対象ジョブを中断し、直後と復帰生成直前のRuntime・所有VRAMを採取する。返却を確認し、中断結果の非採用と復帰生成を証明できれば自動判定できる。 | 中断が間に合わなかった場合や返却確認が欠けた場合は保留。返却不明のまま復帰生成を開始しない。 |
| G13 | 試験領域の無効ファイルと基準構成への復帰を試す。 | 通信異常と所有境界を別に確認する。意図的なOOMは実施しない。 |
| G14 | B-2収集の終了時に試験ホスト・子の状態と救済の有無を採取。 | B-1のG01〜G10とB-2の生成後の終了を照合する。救済と監督自身の回収を区別する。 |

B-1回帰は [B-1実機手順](b-1-server-management.md#受入ツールで実施) と [R03の補足観測](b-1-r03-implementation.md#実機回帰受入) に従う。B-1設定のHEADも再レビュー対象に合わせ、B-1とB-2は別の証跡として返却する。

各IDの結果と根拠は `report.md` に記録される。該当する試験のアーカイブと隣の `.sha256` を、手動で確認した結果とともに共有する。アーカイブにはファイル識別情報、版、PID・世代、操作位置と連番、VRAM/RAM、状態と判定を含める。生ログ、設定の秘密、入力・出力本文は提出資料に含めない。試験プロセスが残留した場合は、表示された試験領域とPIDを照合して管理元から回収する。
