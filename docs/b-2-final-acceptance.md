# B-2 Gentoo 最終補足試験

対象は [PR #3](https://github.com/un-nyapo/ComfyUI-Basalt/pull/3) で先行試験から引き継いだ6項目。以下の手順で取得した証跡を含め、Gentoo の累積 G01〜G14 は正式受入済み。[累積結果・対応下限・証跡](b-2-acceptance-record.md)

## 準備

- PR の追コミットを含むクリーンなチェックアウトを使う。成功済みの B-2 と B-1 の設定ファイルを再利用し、`expected_sha` を実行するコミットの SHA に更新する。設定はリポジトリ外に置き、所有者だけに読み書きを許す。B-2 は [設定例](../tools/b2_acceptance.example.json) を使える。
- 実機試験は従来どおり、通常ユーザー、Gentoo、Linux pidfd、独立した Python 環境で実施する。基準は ComfyUI 0.47.0（`7f20a415bf002e077efb04698fe8e49bf610a01c`）、Frontend 1.61.13、Basalt 0.7.3（`7bfd9828d1e3884098b591988b09e1d44c4429a0`）。基準 A は Qwen4-35B-A3B-Unbound v1.4 NVFP4、対応する配布 Profile は GPU 0、Context 8192、KV int8、試験の `max_tokens` は既定1024。従来の Managed 事前確認で通常の ComfyUI と Basalt の稼働、および GPU と RAM を確認する。
- A の追加指定は `second_model` と `second_profile` の絶対パス。B は A と内容が異なり、そのモデル・配布 Profile・Context・KV の組み合わせで Gentoo 実機の安全な動作が確認済みのものを使う。必要な場合だけ `second_context_length` と `second_kv_cache` に成功済みの値を指定する。空欄のままなら A は理由付きで保留になる。
- リポジトリルートで実行する。変数 `B2_SETTINGS` と `B1_SETTINGS` はそれぞれ手元の設定ファイルを指す。実機試験は試験専用の ComfyUI、待受、設定、作業領域を作る。既存モデルは読み取り用の参照を使い、試験用 Profile には配布元から取得した許可設定だけを写す。

## A　複数モデル・探索・キャッシュ

```sh
python3 -B -m tools.b2_acceptance preflight "$B2_SETTINGS" --group A --output ./b2-final-A
python3 -B -m tools.b2_acceptance run "$B2_SETTINGS" --group A --output ./b2-final-A
```

`--only G02`、`--only G06`、`--only G09` や組み合わせで再実行できる。G02 単独では重複名の推論を1回実行する。G06 と G09 は必要な対照も実行する。標準・追加ルートに作る重複名は個別の A と B を指す。device・inode とサイズを照合し、サイズが同じ場合は実体の SHA-256 も比較する。この確認は大きなモデルほど時間がかかる。追加ルートは ComfyUI の起動設定で登録され、Bridge が標準ルートを追加するため、この試行の優先実体は B。

実機試行では、配布 Profile A/B の実効 GPU・Context・KV を各実体別のエントリとして試験用 Profile にまとめる。G09 の A と B は同じ Profile 選択、同じ生成入力で、Loader のモデル選択だけを変更する。G06 の復帰は A のキャッシュを使わず所有プロセスを実際に切り替えられるよう別 Seed で行う。同一グラフに A/B の Loader とそれぞれの Generate を残し、出力分岐を指定して B と復帰 A を順に評価する。

## B　KV 拒否・通信異常

```sh
python3 -B -m tools.b2_acceptance preflight "$B2_SETTINGS" --group B --output ./b2-final-B
python3 -B -m tools.b2_acceptance run "$B2_SETTINGS" --group B --output ./b2-final-B
```

個別実行は `--only G03` または `--only G13`。G13 単独に必要な設定は `expected_sha`、`comfy_root`、`comfy_python`。

- **G03。** 固定 Basalt 0.7.3 は登録時の `--gpu-plan` でモデルのフラグを検査する。基準 Profile の実推論と返却を確認し、所有を照合した試験用 Basalt の `/v1/models` で基準 KV が広告され、候補 `f32` が広告外である場合に限り試す。起動元や広告を照合できない場合は保留。異常時と次回生成の直前に Runtime、所有プロセス・待受・VRAM を採取し、返却や終了を確認できた場合に限り正常 Profile で推論を再開する。GPU 不要試験では拒否判定と復帰のゲートを検証する。[Basalt のモデル登録](https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/serve/server.py#L243) · [登録時のドライラン](https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/serve/engine/vision.py#L60)
- **G13。** R01 の External は、専用のループバック HTTP で完全送信を捕捉してから切断・不正応答を返す。送信前異常には送信先限定の決定的な接続失敗を使う。送信後は再照会の期限と応答照合の可否、元の例外オブジェクトと実 ComfyUI の標準中断を確認する。共有稼働数が0でも当該リクエストの終端応答を照合できない場合は `Unknown` が必要。External 側の全ルートと Bridge の連番を照合し、制御 POST・プロセス操作が各0件となることを確認する。
- **G13 Managed。** 同じ専用 CPU フィクスチャで、返却不能時の明示エラーと復帰停止を確認する。別試行で試験用 ComfyUI が受けた通信異常の結果が公開されず、返却確認後の同一ワークフローでキャッシュを経由せず推論が1回行われることを確認する。GPU 返却可否には決定的なフィクスチャ計測を使う。実 GPU の計測範囲は実機 G07・G12 と補足の G03・G06 の証跡に記録する。

## C　B-1 回帰

```sh
python3 -B -m tools.b1_acceptance preflight "$B1_SETTINGS" --output ./b1-final
python3 -B -m tools.b1_acceptance run "$B1_SETTINGS" --output ./b1-final
python3 -B -m tools.b1_acceptance run "$B1_SETTINGS" --startup-sigterm --output ./b1-final-startup
```

通常の G01〜G10 と起動途中 SIGTERM はそれぞれ独立した試行。G08 の試験専用ホストには2回、表示された PID を確認して個別に `KILL` と入力する。CLI 通常終了、SIGTERM、SIGKILL、所有権・監督、External 非干渉の条件は B-1 の正式手順を適用する。通常回帰だけの再試験では既存の `--only` が使える。起動途中観測では、捕捉成功時も B-1 の G07 欄は補足として「保留」、終了コード2となる。証跡内の `startup_sigterm_observed`、監督結果、後処理を照合する。[B-1 正式条件](b-1-server-management.md#受入ツールで実施) · [起動途中の補足観測](b-1-r03-implementation.md#起動途中の-sigterm-補足観測)

## 判定と返却

| B-2 ID | 補足 PASS 条件と照合する証跡 | 保留条件 |
| --- | --- | --- |
| G02 | 標準・追加・サブフォルダの選択候補、重複名の候補2実体、生成時の device・inode と優先 B の一致 | 別実体や安全な Profile を用意できない、操作証跡が欠ける |
| G03 | 実モデルの広告外 KV の拒否、Load・Wake・Chat POST 0件、生成出力0件、所有・VRAM の安全確認後に通常 Profile で再生成 | 固定版・広告・エラー種別・返却を照合できない |
| G06 | A→B→A、各実効設定、PID・世代・ループバック待受、次の起動前の旧 Runtime 停止、旧プロセスと待受の回収、VRAM 返却、2 Loader の各分岐 | 安全に実行できる B、所有観測、構成・返却証跡のいずれかが不足 |
| G09 | 下流だけを変更した対照で Generate がキャッシュヒットし、バイト位置・POST 連番が連続して区間内の POST 0件。モデルだけを A→B に変更した区間で Generate が再評価され、正しい B への Chat POST 1件 | 対照となる推論や操作区間を照合できない。既存証跡との総合判定は返却後 |
| G13 | 専用フィクスチャで送信前後、終端未照合時の状態不明、期限、例外、中断、非公開・非キャッシュ・再送防止、Managed の安全経路、External 非干渉を確認 | 障害未捕捉、操作証跡不足、フィクスチャの回収不明 |
| G14 | 通常回帰 G01〜G10 が全 PASS。起動途中の捕捉、終了コード `-15`、監督の `cause=host_exit` と `released=true`、リスナー・プロセス・保護ファイル消失を別アーカイブで確認。B-2 生成後の終了は既存証跡も照合する | 承認待ち、Ready 先行、所有照合・監督自身の回収の証跡不足。試験ツールの救済成功だけでは監督条件は保留 |

期待条件への明確な不一致は FAIL。選択外や安全停止で未着手の項目は未実施。B-2 補足コマンドの終了コードは、対象がすべて PASS（事前確認だけなら実行可能）で0、FAIL または実行エラーで1、保留を含む場合は2、中断は130。B-2 の全体判定は先行証跡と組み合わせて行う。

提出は各 `run` のアーカイブと隣の `.tar.gz.sha256`。B-1 回帰・B-1 起動途中・B-2 補足をそれぞれの出力先に保存する。アーカイブには版と SHA、判定、モデルのファイル識別、Runtime・所有者と待受、RAM・VRAM、POST のバイト位置・連番、補足試験イベントを収める。API キー・プロンプト・生成本文・生ログ・通常のユーザー設定は提出アーカイブの対象外。中断時には取得済みの証跡と回収結果を保存する。作業領域の保全が表示された場合は回収状況を解決してから後続の実機試験を実行する。

## 先行証跡の照合

既存の判定は実施時の `e601be31352e262002bc0f5dcfc26ebdcdd303f1` に紐づける。B-2 の3つの Managed アーカイブ、手動 JSON、External 自動・補足アーカイブとブラウザ目視結果を使用する。External 2件の再計算値は自動が `68e1952e2ab7dead1c1ffbb0f37143c0a3d518a94288dc0cb85198441b30ecf9`、補足が `9ab063f7b4c01e49bb0d86948043c3c13d057a410ca07e3a51053d4134dc104c`。標準アクセスログが無効だった Basalt 0.7.3 は、外部状態・PID・世代・リスナー・VRAM と Bridge 側 POST 記録で照合済み。認証不良、到達不能、無効モデルからの復帰は先行証跡を用いる。

G09 は `manual-evidence.json` の `G09-2` が POST 連番15のままで、`G09-3`〜`G09-8` に推論 POST の再開がある。`G08-image-seed` は連番39のまま。既存の3アーカイブでも標準キャッシュの対照を確認した。手動 JSON に記録されたモデル入力は A の1実体で、先行試験時点ではモデル実体 A→B の無効化が未確認だった。G06 の Context 切替は `b2-result-c679ru0e.tar.gz` にあり、既存の B-2 生成後の通常終了は Managed アーカイブの `termination` に終了コード0・救済なし・所有プロセス残留なしとして記録されている。

追コミットの差分は受入ツール・試験フィクスチャ・手順に限る。`__init__.py`、`basalt_bridge/`、利用者向けワークフローの実行コードは既存証跡の HEAD と一致するため、確認済みの製品挙動を継承できる。補足結果は実施時の `bff175dd161ab2070b8c0ea879b1ec139fe3d84f` に紐づけて累積判定した。[試行ごとの記録](b-2-acceptance-record.md#固定点と証跡)

## 試験ツールの改善事項

B-1／B-2 受入ツールの事前確認では、JSON の構文エラーと重複キーが同じ無効 JSON の診断にまとまり、利用者が修正箇所を特定しにくい。今後は設定の種別、構文エラーか重複キーか、取得できる行・列を端末の診断に表示する。構文違反と重複キーの拒否は維持し、鍵や設定本文を診断や提出証跡に含めない。B-2 の正式受入とは独立した受入ツールの改善事項として扱う。
