# B-2 Gentoo 実機受入手順

PR のレビュー後、通常ユーザーの端末で実施する。独立した ComfyUI と Basalt、既存のテキスト対応 `.basalt`、十分な GPU・RAM を用意する。初回候補は ComfyUI `7f20a415bf002e077efb04698fe8e49bf610a01c`、Frontend 1.61.13、Basalt `7bfd9828d1e3884098b591988b09e1d44c4429a0`。起動構成は Linux/NVIDIA、pidfd、共有 GPU 上で ComfyUI の同時ワークフロー数 1。対象ヘッドはドラフト PR で確認する。

## 自動採取

1. [設定例](../tools/b2_acceptance.example.json) をコピーし、`expected_sha`、両方の root と専用 Python、モデル実体を設定する。必要に応じて実モデルが許容する `change_context`、既存の別 `.basalt` の絶対パス `second_model`、選択モデル用の配布 JSON v2 の絶対パス `profile` を指定する。Profile 内の相対参照は元の配置場所で有効にしておく。
2. 設定ファイルを `chmod 600` で保護する。他の ComfyUI/Basalt の状態と共有 GPU の利用状況を確認する。ツールは専用の一時ベースディレクトリ・ループバックの試験ポート・試験ホストを作る。
3. リポジトリのルートで次を実行する。中断試行を含める場合は `run` に `--interrupt` を付ける。長い応答を使い、試験ホスト自身のジョブの生成開始を観測できた場合だけ中断を送る。

```sh
python3 -B -m tools.b2_acceptance preflight "$B2_SETTINGS" --output ./b2-results
python3 -B -m tools.b2_acceptance run "$B2_SETTINGS" --output ./b2-results
```

External は別試行にする。設定に `external_server_settings` と既設の `external_model_id` を追加し、同じコマンドに `--external` を付ける。External 用サーバー設定は B-1 と同形式で、鍵のファイルは 0600。受入対象をオペレーターが管理し、推論と読み取りを許可してから実行する。異常確認では専用の試験設定で誤った鍵、未使用ポート、未登録 ID を個別に試す。

## ブラウザと残りの確認

既存の本番インスタンスと区別できる試験起動を使い、標準の `models/basalt` と必要な `extra_model_paths.yaml` を指定する。[ブラウザ用ワークフロー](../examples/b-2-text-workflow.json) を読み込み、Loader のモデルを実ファイル名に選び直す。[API 例](../examples/b-2-text-api.json) は同じ2出力を標準 Save Text に接続する。`sample.basalt` は試験ツールが使う名前。手動試行では自分の選択と出力先を確認する。

| ID | 自動採取と手動判断 |
| --- | --- |
| G01 | ブラウザ上で Basalt Model Loader と Basalt Generate を追加し、Loader までで管理子・ロード・VRAM 確保が0。API のノード登録結果とプロセス差分を照合する。 |
| G02 | 標準と追加ルート、サブフォルダ、同じルート相対名の再現を確認する。追加ルートの順序を記録し、異なる実体のファイル識別情報と選択側の実体を照合する。 |
| G03 | 配布 Profile と同実体のモデルを選ぶ。片方の Loader の Context/KV を変更しても別の Loader の継承値が維持されること、異なるモデル向け・欠落 Profile や無効な KV が拒否されることを確認する。配布ファイルの項目名と有効ロード値だけを記録する。 |
| G04 | 日本語と英語の本文、Default/Custom/Greedy、reasoning の別出力を確認する。本文の空白やタグが必要な例で保持を確認する。 |
| G05 | 同じ実効値の別 Profile と、同じ構成のキャッシュ非ヒット推論を試す。プロセス/PID・起動世代・Load/Wake/Sleep の回数を照合する。 |
| G06 | Context 変更と戻し、可能なら2モデルの交互実行。旧 PID・リスナーと所有 VRAM が解消されてから新構成が起動する。別モデルがなければその部分は保留。 |
| G07 | 後続GPUノードがなくても、Sleep または代替回収の状態と Basalt のプロセス単位 VRAM の返却が成立してから出力する。 |
| G08 | 既に使える標準の画像生成ワークフローの CLIP Text Encode へ Basalt の本文を接続する。同じ物理 GPU を使用し、一度画像生成してモデルが管理キャッシュに載った状態から実行する。ComfyUI モデルの退避、Basalt の確保・返却、後続GPU処理の順と成功を確認する。 |
| G09 | キャッシュ有効の状態で、LLM Seed・Prompt・System Prompt・有効 Sampling・実効ロード設定・モデル実体・Profile 内容を順に変える。画像側の Seed だけを変えたときの Basalt 推論・起動・Load・Wake・Sleep が0。モデルファイルの置換は試験コピーで行うか、試験用リンクを別の既存ファイルへ切り替える。同構成での停止後の実験は同一 ComfyUI ホストの B-1 試験入口から停止し、再実行の実行回数を比較する。 |
| G10 | 型接続、標準 Combo、Dynamic Combo、文字列ウィジェットと外部接続を確認する。Seed の fixed/increment/decrement/randomize、0と4294967295、保存・再読込、非選択の Custom 値を確認する。External で一時切断・再接続して保存した ID の扱いも確認する。 |
| G11 | External の登録 ID、正常生成、再推論、認証不良・到達不能・未登録 ID の理由を確認する。試験 External のサービス側で制御 POST 0、サーバーや所有子への信号0を照合する。 |
| G12 | 生成中の中断、本文の不採用、復帰した GPU と次回生成を確認する。捕捉可能なら起動・Load・後処理の途中でも観測する。 |
| G13 | 試験用の不正ファイルや、試験サービスの停止で通信障害を発生させる。生成の自動再送、別サービスへの操作、本文採用がなく、所有子とGPUの状態が収束する。 |
| G14 | 下記 B-1 回帰と、B-2 で生成・Sleep 後の試験ホストの終了連動を両方確認する。試験による救済の有無と、監督自身の終了・回収を区別する。 |

B-1 回帰は [B-1 実機手順](b-1-server-management.md#受入ツールで実施) と [R03 の補足観測](b-1-r03-implementation.md#実機回帰受入) に従う。B-1 設定の HEAD も対象ドラフトの HEAD へ合わせる。B-1 と B-2 の試験アーカイブを別に返却する。

手動観測を含め、各 ID の PASS / FAIL / 保留 / 未実施と根拠を記録する。アーカイブと隣の `.sha256` を添え、必要な場合は手動の確認結果を ID ごとに共有する。自動採取はファイル識別情報、版、PID・世代・操作、VRAM/RAM、型と判定を格納する。生ログ、設定の秘密、入力・出力本文はアーカイブ外。試験用残留が検出されたら表示された試験作業領域と PID の照合を行い、管理元を確認してから回収する。
