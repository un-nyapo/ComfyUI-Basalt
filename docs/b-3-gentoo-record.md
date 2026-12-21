# B-3 Gentoo 正式受入記録

**B-3 は Gentoo 正式受入済み。G01〜G18 は18/18 PASS、FAIL・保留0件。** ユーザーは G15 の最終補足試験を確認し、保留解除と正式受入を承認した。受入対象は `56f3d0433384285da8c44d6de4d5d8a27847c104`。PR #4 の文書追コミット後もこの SHA が試験対象。PR #4 は main の `464685e5e32bdc69645c8a42a82594a4858a3145` に統合済み。[PR #4](https://github.com/un-nyapo/ComfyUI-Basalt/pull/4) · [項目別結果](b-3-gentoo-results.tsv) · [承認済み受入手順](https://github.com/un-nyapo/ComfyUI-Basalt/blob/56f3d0433384285da8c44d6de4d5d8a27847c104/docs/b-3-gentoo.md)

## 受領証跡と確認範囲

2026-12-18 の Gentoo 実機試験。初回返却の B-3 API 35件と snapshot 11件すべてで Bridge SHA が一致した。G15 の最終補足 API 1件と B-1／B-2 の環境記録でも同じ SHA を確認した。以下のハッシュをアーカイブ本体から再計算し、添付の SHA256 と照合した。

| アーカイブ | SHA256 | 内容 |
| --- | --- | --- |
| `b3-return.T2PUhvEQ.tar.gz` | `0f3ffcdfb286a03cec22851aafc022ba246ae78d9d97d1495fc86d937baa8003` | API・snapshot、合成画像に対する応答、後続 GPU 生成 PNG、External 前後状態、G17 の終了観測 |
| `b1-result-g6dx42xc.tar.gz` | `00f4ade88a5afda685f66ddae4acc9f9002a8194ff1c85668f4f6ba46a7a0586` | B-1 選択回帰 G05〜G10 |
| `b2-result-ccvbieu5.tar.gz` | `61687694c70a7b7ae7ddc03541be8cc61e07d5b52550ae94aa166b69ee9687b2` | B-2 補足回帰、環境・個別観測・自動判定 |

環境記録は Gentoo Base System 2.18、カーネル `7.3.1-gentoo`、NVIDIA RTX 5070 Ti（16,303 MiB、ドライバ `620.70.06`）、RAM 64 GiB 級。ComfyUI 0.47.0 `7f20a415bf002e077efb04698fe8e49bf610a01c`、Frontend 1.61.13、Basalt 0.7.3 `7bfd9828d1e3884098b591988b09e1d44c4429a0`。ComfyUI と Basalt の Python はそれぞれ 3.13.18 と 3.14.10。External の health は Qwen4-35B-A3B-Unbound v1.4 の画像対応を示す。Managed の API 証跡では GPU 0、Context 8192、KV `int8` を確認した。設定・グラフの実ファイルは利用者の試験環境に留まる。

API の各区間で、ログのオフセット、POST 連番、Chat 入力との対応、期待 Seed と画像数を出力済みの自動フラグと別に照合した。連続性異常は0件。初回返却は G16 初回と G17-running を除く33件で自動検証全項目が成功し、G15 の最終補足も6/6成功した。JSON の `output_nodes` は出力ノード数であり、バッチの回答数は Chat 回数と保存テキストの件数で照合した。

## 動作と GPU の判定

- **認識・履歴・順序。** 保存された本文から、G02 の赤い正方形1個、G05 の異サイズ2枚（赤い正方形、黄色い長方形の順）、G06 の赤1・青2・緑3の一括認識、G07／G08 の3件の独立認識、G09 の `MINT` 継続、G10 の過去画像の色・個数、G11 の few-shot と自画像だけの各回答を照合した。G03 は履歴画像の再送、off の拒否、同じ PID・世代での Wake と、Profile／Loader の優先順位を確認した。G12 は下流変更だけで POST 0件、Seed・画像・履歴の各変更で Chat 1件。G04 の Gentoo 手順にある off と17枚上限の拒否は、ともに Chat 0・出力0。既知の非 Vision 専用モデルを使う追加ケースは実機未実施で、能力未広告の拒否と不正テンソルは固定 CPU 回帰の範囲。
- **G13・G14。** boot ID、PID と起動時刻、親子関係、待受所有、GPU UUID を照合した。G13 は Load 1 → Chat 3 → Sleep 1 → 確認済み返却1。Basalt の GPU 子 PID 38059 は実行中 14,476 MiB、返却後は対象 GPU の compute 行から消えた。G14 の GPU 子 PID 40542 は 14,528 MiB から同様に消失。ComfyUI PID 39747 は同一起動世代のまま、後続画像生成は API 成功・Chat 0、PNG は 512×512。SD1.5 の使用はユーザー報告。後続処理後の compute 行は ComfyUI の 2,444 MiB だけで、追跡対象の Basalt 子孫に別 GPU の使用行もない。snapshot の `MemAvailable` は G13 で前／中／後 55,920,576／42,378,452／28,508,796 KiB、G14 で 55,518,564／42,313,100／28,424,836 KiB。ホスト全体の RAM 観測であり、プロセス別 GPU 行と Runtime の `owned_vram_mib=0` を GPU 判定に使った。
- **G16。** 初回は HTTP 400、POST 0。試験設定 `external.json` の権限が `0600` でなかったことはユーザー報告。設定修正後の G16-retry は3フレーム、Seed 161／162／163、Bridge 制御 POST 0。本文3件の認識内容を確認した。前後の待受と health は同じ External PID 45460、`loaded=true`、`status=ok`。バッチ中の登録 ID・Vision・Greedy 能力の変更は固定 CPU 回帰の範囲。
- **G17。** アイドル・処理中ともに、終了前の各4プロセスの PID／起動時刻と各2待受を照合し、終了後の snapshot で追跡対象のプロセス・待受・GPU compute 行が空になった。処理中の Basalt GPU 子 PID 50470 は終了前 14,366 MiB。G17-ready の `127` は `wait` をパイプで実行した際の記録で、実際のホスト終了コードは未確認。回収は独立 snapshot で判定した。G17-running の API `unverified` は意図的なホスト終了により終端を取得できなかったためで、終了コード `143` と snapshot で回収を判定した。試験専用 UNIX ソケットのパス長超過はユーザー報告。この終了試行はソケットを使わずに実施し、ソケット経路は同じ SHA の B-1 補足で確認した。

## G15 の最終補足と保留解除

ネイティブ Managed は Seed 151／152 の第2 Chat で中断し、出力0・第3 Chat なし。Bridge が所有 GPU 0 MiB・Asleep を確認した後、同一ホストで明示的に再実行し3件すべて成功した。起動直後に一度あった SIGTERM 相当の終了はユーザー報告で、送信元は未特定。新規試行の中断・回復に成功した。ネイティブ試行は中断・返却、Managed の不正応答後の GPU 返却は固定 CPU 回帰で検証した。

初回の External ループバック fixture では、HTTP 200 の第2応答を `invalid_response`／`invalid_utf8=true` と診断し、Request ID `chatcmpl-000000000000000000000002` を保存した。Bridge の記録は Chat 2件、制御 POST 0、出力0で、明示的な再実行も3件すべて成功した。この試行だけはサーバー側ルート一覧が未取得だった。

最終補足は 2026-12-18 18:15 UTC、固定 SHA でループバック fixture の失敗ケース1回を実施した。受領した2ファイルを独立に照合した。サーバー側は `POST /v1/chat/completions` 計2件、その他の POST 0件、第2 Chat 直後に `GET /v1/status` 1件。API JSON は Seed 154／155、各画像1、POST 連番1／2でログ連続性に異常がなく、試験の自動検証6項目と一致した。第2応答の Request ID は承認 SHA の fixture が生成する2件目の ID と一致し、`invalid_response`、`invalid_utf8=true`、`output_nodes=0` を確認した。ユーザー承認により G15 の保留を解除した。[G15 の手順](b-3-gentoo.md#g15-安全な中断と第2フレーム失敗)

| 最終補足の受領ファイル | 受領時に計算した SHA256 |
| --- | --- |
| `G15-fixture-final.json` | `b42b04f2b585e524d929691aba56f6afe4d8c77786edff19ad60a7d02b36e9fa` |
| `G15-fixture-final-routes.txt` | `c4a82858772d8c6b5a0c7d16c793e2414aef212305990df4f5182cfdf3102232` |

補足の範囲は CPU fixture の失敗時ルートと対応する API 記録。Managed の中断・GPU 返却、External 推論、異常応答後の再実行は初回返却の証跡で判定した。非 Vision 専用モデルの実機追加試験は未実施。G17-ready のホスト終了コードと保存済み GUI／API JSON 実ファイルは未取得。

## GUI と補足回帰

- **GUI ユーザー目視 14/14 PASS。** 旧ワークフロー読み込み、`text`／`reasoning` の既存接続と末尾の `messages`、テキスト生成、型付き Messages 接続と継続、Autogrow 端子の追加・削除、Batch 3出力と3件生成、保存・再読込、API 形式 JSON 出力。保存済み GUI／API JSON 自体は添付外。固定 CPU Frontend の保存・再読込・API export は別に検証済み。
- **B-1 選択回帰は6/6 PASS。** G05〜G10 の実行記録・回収結果を照合。FAIL／保留は0、G01〜G04 は今回の選択外。従来の [B-1 正式受入](b-1-server-management.md#b-1-正式受入記録) とは別の実行。
- **B-2 補足回帰は自動 PASS 3（G05、G07、G12）、FAIL 0、保留8、未実施3（G08、G10、G11）。** Default／Custom／Greedy の生成、同じ PID・世代の再利用と再 Load 0、下流キャッシュで POST 0、GPU 返却、中断・再開、無効モデル後の復旧は個別観測で確認。試験ホスト終了コード0、救済シグナルなし、所有プロセス残留0。[B-2 の既存正式受入記録](b-2-acceptance-record.md)
- **固定 CPU／mock。** 受入対象 SHA の GitHub Actions は全14ジョブ成功。証跡レビュー時に同 SHA で Vision と External 診断の対象テスト10件を再実行し、全件成功した。ComfyUI 0.47.0／0.49.0、Basalt 0.7.3／0.8.0 の固定試験は実機結果と区別する。能力拒否、reasoning の非再送、External のフレーム前確認、異常 UTF-8 後の診断と回収などの境界を補う。[push CI](https://github.com/un-nyapo/ComfyUI-Basalt/actions/runs/50253030634) · [PR CI](https://github.com/un-nyapo/ComfyUI-Basalt/actions/runs/50253038716)
