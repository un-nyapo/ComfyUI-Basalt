# B-2 正式受入記録

**B-2 正式受入済み。** 最終証跡の ChatGPT レビューを経て、ユーザーが累積結果を承認した。Gentoo の B-2 G01〜G14 は全14件 PASS。B-1 通常回帰は G01〜G10 の全10件 PASS、起動途中 SIGTERM の補足観測も成功した。受入対象は [PR #3](https://github.com/un-nyapo/ComfyUI-Basalt/pull/3) の基本テキスト推論。PR はドラフトで最終レビュー待ち。[Gentoo 実機受入条件](b-2-acceptance.md) · [最終補足の条件と手順](b-2-final-acceptance.md)

## 固定点と証跡

| 固定点 | Bridge SHA |
| --- | --- |
| 基準 `main` | [`992d9615befaa5267e0c73e6ddfa7ea7fe881c45`](https://github.com/un-nyapo/ComfyUI-Basalt/commit/992d9615befaa5267e0c73e6ddfa7ea7fe881c45) |
| 先行実機試験 | [`e601be31352e262002bc0f5dcfc26ebdcdd303f1`](https://github.com/un-nyapo/ComfyUI-Basalt/commit/e601be31352e262002bc0f5dcfc26ebdcdd303f1) |
| 最終実機試験と補足ツールの CI | [`bff175dd161ab2070b8c0ea879b1ec139fe3d84f`](https://github.com/un-nyapo/ComfyUI-Basalt/commit/bff175dd161ab2070b8c0ea879b1ec139fe3d84f) |

先行 HEAD から最終試験 HEAD までの差分は受入ツール・テスト・手順に限り、`__init__.py`、`basalt_bridge/`、サンプルワークフローの内容は一致する。確認済みの製品挙動を継承し、各試行の判定と実施 HEAD は元の証跡に紐づける。ブラウザ目視の判定はユーザー確認に基づく。[実行コードを含むコミット間の差分](https://github.com/un-nyapo/ComfyUI-Basalt/compare/e601be31352e262002bc0f5dcfc26ebdcdd303f1...bff175dd161ab2070b8c0ea879b1ec139fe3d84f)

### 先行試験と手動確認

全件を先行実機試験 HEAD（`e601be31352e262002bc0f5dcfc26ebdcdd303f1`）に紐づける。2026-12-17 JST に採取した。

| 証跡 | SHA-256 | 確認範囲 |
| --- | --- | --- |
| `b2-result-ql5irjtu.tar.gz` | `10d91c808ec58821211964ead6967d8c0a143214f1610b51193eb2c0a9f604ec` | Managed の基準試行、構成再利用、返却、キャッシュ対照、無効モデルと復帰 |
| `b2-result-iyaxoo6u.tar.gz` | `c1c407a40de0f7d71b4267ad6a4231991d6dc283b82d6939d5f76109daa77f16` | Managed の基準試行、生成中の中断と安全な復帰 |
| `b2-result-c679ru0e.tar.gz` | `ec2edf72b2e284bd46668638380c66533f93bed723cfbcfe9d56a794258b5e3a` | Managed の基準試行、Context 8192→4096 の変更と再推論 |
| `manual-evidence.json` | `812bdac2ea68d24f719c8d5929bc38dac77025d750da444555a5108819f82438` | Managed ブラウザ目視に対応するチェックポイント、キャッシュ、後続 GPU 処理 |
| `b2-result-b5kestxm.tar.gz` | `68e1952e2ab7dead1c1ffbb0f37143c0a3d518a94288dc0cb85198441b30ecf9` | External の同条件2回の生成、未知 ID の拒否、Bridge 側の操作区間 |
| `b2-external-supplement-1797518194478920523.tar.gz` | `9ab063f7b4c01e49bb0d86948043c3c13d057a410ca07e3a51053d4134dc104c` | External の認証異常・到達不能、所有側の非干渉、ブラウザの接続・切断と ID 保持 |

### 最終補足

全件を最終実機試験 HEAD（`bff175dd161ab2070b8c0ea879b1ec139fe3d84f`）で実施。2026-12-18 JST（2026-12-17 UTC）に採取し、ユーザーが提出時の SHA-256 の一致を確認した。

| 証跡 | SHA-256 | 確認範囲 |
| --- | --- | --- |
| `b2-result-k3z5qtxp.tar.gz` | `5b5e7b846fa3ce96b621c50463cd03a626c6e9e604c4350e253816541d26d549` | B-2 補足 G02・G03・G06・G09・G13 がすべて PASS |
| `b1-result-_rbazt0t.tar.gz` | `d82ba392edbc77b2dfe4dba11f8dcddf16691a48edcbfe714a883b072549e71e` | B-1 通常回帰 G01〜G10 がすべて PASS |
| `b1-result-s9q1vk3p.tar.gz` | `292d873e3a2dcbe3833ae721c3ad2f81c98001e763d424a9b276a0f9615aac49` | B-1 起動途中 SIGTERM の捕捉と監督による自動回収 |

## 累積判定

| ID | 判定 | 主な判定根拠 |
| --- | --- | --- |
| G01 | PASS | 先行 Managed とブラウザで V3 の2ノード、型、出力順を確認。ComfyUI 起動、ノード列挙、Loader の評価で Basalt の新規起動や POST は発生せず、初回 Generate で遅延起動。 |
| G02 | PASS | 先行で標準・追加・サブフォルダを列挙。最終補足の `duplicate_candidates` と `model_only_B` で、同名の別実体から先行ルートである追加側の B が選ばれ、生成時の device・inode が一致。 |
| G03 | PASS | 先行で既定値、配布 Profile の継承・明示上書き、別モデル用 Profile の拒否を確認。最終補足でモデルが広告しない `f32` を登録時に拒否。POST 連番は3のまま、生成出力0件、Generate のキャッシュ採用なし。所有プロセス・待受・VRAM の安全を確認し、正常な `int8` へ戻して再推論。 |
| G04 | PASS | 先行 Managed とブラウザで日英の基本テキスト、Default／Custom／Greedy、本文と構造化 reasoning の出力、本文の空白・タグの保持を確認。 |
| G05 | PASS | 先行 Managed の `same_settings_profile` で同じ実効値の別 Profile を使用。同一 PID・世代の Wake と、追加の Load 0件を確認。 |
| G06 | PASS | 先行の `managed_context` で基準モデルの Context だけを変更。最終補足で A（GPU 0・8192・int8）→B（GPU 0・4096・fp8）→A の実効構成、PID・世代・待受、次の起動前の旧子回収、VRAM 返却、2つの Loader 分岐の独立性を確認。 |
| G07 | PASS | 先行 Managed の後続 GPU ノードなしの生成で、結果公開前の Runtime の返却記録、所有 VRAM 0 MiB を照合。 |
| G08 | PASS | 先行のブラウザ目視と `G08-before`・`G08-generate` で、同じ GPU の ComfyUI モデル退避、Basalt の GPU 返却、後続の画像処理成功を確認。 |
| G09 | PASS | 先行の手動・自動対照で、下流と画像側 Seed の変更では POST 0件、LLM Seed・Prompt・System Prompt・Sampling・設定・Profile の変更では再推論。最終補足の `downstream_only` はバイト位置 9913→9997、POST 連番3のまま。モデル実体のみを A→B に変更した区間は同連番3→6で、Chat POST は連番5の1件、Generate のキャッシュ採用なし。 |
| G10 | PASS | 先行の Managed・External ブラウザで、型接続、標準 Combo／Dynamic Combo、文字列入力、4種類の Seed 制御と値域、保存・再読込を確認。External の切断後も保存済み ID を保持。 |
| G11 | PASS | 先行 External 自動・補足で同条件の生成2回、未知 ID・誤認証・未使用ポートの拒否を確認。制御 POST 0件、PID・世代・待受・生成後の VRAM を維持。Basalt 標準アクセスログが無効の構成では、外部側の所有・資源観測を Bridge 側 POST 記録と照合。 |
| G12 | PASS | `b2-result-iyaxoo6u.tar.gz` で送信後の中断、結果非採用、中断直後と再生成直前の Runtime・所有 VRAM の返却、復帰生成1回を確認。 |
| G13 | PASS | 先行で無効モデルの拒否・復帰と External の誤認証・到達不能を確認。最終補足は試験専用 CPU フィクスチャで、送信前後の区別、送信後に4秒の予算内で読取再確認1回、終端未照合時の `Unknown`、元の例外と標準中断、External の制御・プロセス操作0件を確認。Managed の失敗時は出力公開・誤キャッシュ・自動再送がなく、模擬返却確認後にだけ同一ワークフローで再推論。返却不能時は明示エラーで復帰を停止。 |
| G14 | PASS | B-2 Managed 生成後の通常終了（終了コード0、救済なし、残留なし）、B-1 通常回帰10件と起動途中 SIGTERM を累積。G07 と G08 の既定設定、および補足観測で監督自身の回収を確認。 |

起動途中の B-1 G07 は `Starting` で登録中の状態を捕捉し、ホストの終了コード `-15`、監督の `cause=host_exit`・`released=true`・`term_sent=true`・`kill_sent=false`、残留なし、試験ディレクトリ削除を確認した。補足アーカイブの G07 欄はツール仕様どおり「保留」で、通常回帰 G07 の PASS を維持する。試験ツールの救済シグナルは送信されていない。G08 の自動停止無効時に行った事後救済は、残留観測と非引継ぎに続く別経路として記録した。[B-1 回帰の判定条件](b-1-r03-implementation.md#実機回帰受入)

## 対応下限と実機検証環境

B-2 の対応下限は **ComfyUI 0.47.0、ComfyUI Frontend 1.61.13、Basalt 0.7.3**。下記固定点の試験範囲を正式受入とし、互換性は版番号と、利用する機能の能力・応答契約で判断する。未検証の将来版は互換性の保証対象外。

| 項目 | Gentoo 実機の構成 |
| --- | --- |
| OS・起動形態 | Gentoo Linux（Base System 2.18、`7.3.1-gentoo`、systemd）、CLI の試験起動、Linux pidfd |
| CPU・RAM・GPU | Ryzen 9 5950X、64 GB、NVIDIA GeForce RTX 5070 Ti 16 GB（16,303 MiB）、ドライバー 620.70.06、CUDA Toolkit 13.4.59 |
| ComfyUI | 0.47.0、[`7f20a415bf002e077efb04698fe8e49bf610a01c`](https://github.com/Comfy-Org/ComfyUI/commit/7f20a415bf002e077efb04698fe8e49bf610a01c)、CPython 3.13.18、PyTorch `2.11.0+cu130` |
| ComfyUI Frontend | 実機パッケージ `1.61.13`、対応するソースタグ [`bbd4f88a9dd8e0f91d7b027d3f44b578b170e560`](https://github.com/Comfy-Org/ComfyUI_frontend/commit/bbd4f88a9dd8e0f91d7b027d3f44b578b170e560) |
| Basalt | 0.7.3、[`7bfd9828d1e3884098b591988b09e1d44c4429a0`](https://github.com/jesdga95/basalt/commit/7bfd9828d1e3884098b591988b09e1d44c4429a0)、独立した CPython 3.14.10 |
| モデル・実行範囲 | 基準 Qwen4-35B-A3B-Unbound v1.4 NVFP4。基準実効値は GPU 0、Context 8192、KV int8。通常の Max Tokens は1024。共有 GPU は ComfyUI の同時ワークフロー数1。G13 の通信異常は専用 CPU フィクスチャで検証。 |

## GPU 不要の検証と CI の固定点

最終試験 HEAD では、Cloud の `python -B -m unittest discover` が115件成功。GitHub Actions（`ubuntu-latest`）では push・pull_request 各7ジョブ、計14ジョブが成功した。CPU での API・キャッシュ・障害注入と模擬エンジンの結果は、Gentoo のネイティブ推論と GPU 計測から独立して記録する。[push CI](https://github.com/un-nyapo/ComfyUI-Basalt/actions/runs/50085112908) · [pull_request CI](https://github.com/un-nyapo/ComfyUI-Basalt/actions/runs/50085133551)

| 各イベントのジョブ | 環境と固定点 |
| --- | --- |
| Linux 単体・結合（3） | CPython 3.10／3.12／3.13、GPU 不要 |
| ComfyUI CPU（2） | CPython 3.12、CPU Torch、Basalt 子と GPU メモリのテストダブル。0.47.0 `7f20a415bf002e077efb04698fe8e49bf610a01c`（Frontend 依存 1.61.13）、0.49.0 `48fda4d98b8af6057f294cc2e41f2d1750149455`（Frontend 依存 1.61.21） |
| Basalt mock（2） | CPython 3.12、上流 Python テストと mock-engine。0.7.3 `7bfd9828d1e3884098b591988b09e1d44c4429a0`、0.8.0 `bb70ebecd4fa0a0413aceaa42922f36b3fe810b7` |

Frontend のソース参照点は、1.61.13 が実機表のタグ、1.61.21 が [`1082394b04f364e9298afc4a00741fff05ecc423`](https://github.com/Comfy-Org/ComfyUI_frontend/commit/1082394b04f364e9298afc4a00741fff05ecc423)。ブラウザの事前実行記録と CI の CPU 実行範囲は実装・検証記録を参照する。[B-2 実装・検証記録](b-2-implementation.md)

B-3 の実装着手は、PR #3 の最終レビュー、ユーザーによるマージと `main` への反映、B-3 の設計レビューとユーザーによる受入範囲の確定を経て行う。[ロードマップ](roadmap.md#b-2-完了と-b-3-への引継ぎ)
