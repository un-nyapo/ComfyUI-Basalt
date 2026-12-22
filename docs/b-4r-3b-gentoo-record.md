# B-4R-3B　Gentoo 段階受入記録

**G03〜G07 は 5/5 PASS、FAIL 0件、保留0件。終了回収も PASS。** 2026-12-22（JST）の実機試験について、ユーザーが全5件の生成本文を目視し、提出資料の独立レビューを経て 3B の段階受入を承認した。[3A](b-4r-3a-gentoo-record.md) に続く部分受入で、B-4R 全体の正式受入は未了。

- [ドラフト PR #6](https://github.com/un-nyapo/ComfyUI-Basalt/pull/6) の R-2 承認 SHA は `99b9b2fe27a4cd6a50b871cf2a2133f431a78ef4`。
- [3B 実機手順と試験対象](https://github.com/un-nyapo/ComfyUI-Basalt/blob/273203faabb0d41b5255a0bff56f45995a24e2cd/docs/b-4r-3b-gentoo.md) は `273203faabb0d41b5255a0bff56f45995a24e2cd`。R-2 からの差分は文書と試験用ファイルのみ。
- `b4r3b-9Pxo2IHI.tar.gz` の SHA-256 を再計算し、添付の検証ファイルと申告値 `03e0eef82c34a86aea21c91c41cca25beed9cb6115e73af1fabdd888d152417a` に一致することを確認した。

## 環境と事前確認

Gentoo Linux 7.3.1-gentoo、XFCE、Ryzen 9 5950X、RAM 64 GiB、swap なし。RTX 5070 Ti 16 GB、NVIDIA 620.70.06、Power Limit 250 W。Python 3.13.18、ComfyUI 0.47.0（`7f20a415bf002e077efb04698fe8e49bf610a01c`）、Basalt 0.7.3（`7bfd9828d1e3884098b591988b09e1d44c4429a0`）。通常カスタムノード、Manager 有効、pinned memory 無効、Firefox・Steam・Xorg 共存。

Managed のテキスト単発生成。Qwen4-35B-A3B-Unbound NVFP4 v1.4（`text.basalt`、Profile `b3-load.json`）。初回の実効構成で GPU 0、Context 8192、KV int8、Vision off を確認し、モデルの device・inode が環境記録と一致した。デスクトップ条件とモデル配布版はユーザー記録による。

ユーザー報告では、`environment.json` の排他的作成時に `FileExistsError` が発生した。既存ファイルを上書きせず、ホスト・起動時刻、初期 Runtime、版、GPU、モデル実体の一致を確認して継続した。提出された初期状態は Managed / Stopped、世代0で、G03 開始時と一致した。

## 独立照合とケース別結果

提出34ファイルは環境・メモ・終了記録の4件と、各ケースの API、summary、before、tracked、after、samples の各6件。匿名化された値の対応、対象 SHA、ホストと Managed の PID・起動時刻、待受所有、ログ位置、前ケース終了状態と次ケース開始状態を照合した。G03 で起動した Managed サーバーは G07 まで同じ PID・起動時刻・世代1で継続した。

| ケース | Policy / Seed | Bridge POST の連番と順序 | 終了時のモデル | external_sleep | 所有 VRAM（MiB） | 本文目視 |
| --- | --- | --- | --- | --- | ---: | --- |
| G03 | Keep / 21 | 1 Load → 2 Chat | Awake | false | 14,370 | PASS |
| G04 | Keep / 22 | 3 Chat | Awake | false | 14,370 | PASS |
| G05 | Sleep / 22 | 4 Chat → 5 Sleep | Asleep | true | 0 | PASS |
| G06 | Unload / 23 | 6 Wake → 7 Chat → 8 Unload | Unloaded | false | 0 | PASS |
| G07 | Auto / 24 | 9 Load → 10 Chat → 11 Sleep | Asleep | true | 0 | PASS |

全件で API 成功、画像0、出力2件、本文あり、Generate 実行、Chat と各制御の HTTP 200、終了時 Ready を確認した。POST 1〜11 に欠落・重複なし。本文目視と G05 の入力変更範囲はユーザー確認に基づく。生成本文と実行グラフは提出対象外。

- G03・G04 の所有 GPU 保持は Keep の期待動作。G04 は Loader だけがキャッシュされ、再 Load や Wake はなかった。
- G05 は Seed 22 を維持し、生成条件の変更は Policy のみ。Loader と Generate が再評価され、再起動なしで Sleep に成功した。Sleep 前の所有 VRAM は 14,370 MiB。
- G06 は Wake 後に生成し、明示 Unload に成功した。サーバーと待受が残り、外部スリープは解除されていた。G07 は同じサーバーで必要な Load を1回行い、Auto の Sleep で所有 VRAM を 14,422 MiB から 0 MiB に戻した。
- 所有量は Managed セッションの GPU Compute 行と照合し、ComfyUI 自身の使用分を除外した。G05〜G07 は Bridge の release・returned と終了時の所有 GPU 解放が一致した。

## 全164標本の再集計

| ケース | 標本数 | 全体観測（秒） | 平均間隔（秒） | Chat 記録（秒） | 最低 MemAvailable（KiB） | 最低空き VRAM（MiB） | 末尾空き VRAM（MiB） |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| G03 | 66 | 38.611 | 0.594 | 0.890 | 41,781,592 | 648 | 648 |
| G04 | 3 | 1.123 | 0.561 | 0.095 | 42,069,388 | 651 | 651 |
| G05 | 15 | 8.311 | 0.594 | 0.094 | 28,491,200 | 639 | 15,052 |
| G06 | 11 | 5.602 | 0.560 | 0.084 | 28,590,588 | 634 | 15,047 |
| G07 | 69 | 40.617 | 0.597 | 0.169 | 28,420,752 | 635 | 15,100 |

全体観測は先頭と末尾の標本時刻差、平均間隔はその差を標本数−1で割った値。最低値は観測範囲に限り、瞬間ピークは不明。Chat は Bridge の記録時間。G04 のシェル実時間はユーザー記録で 1.830 秒。

POST と制御応答の各ログ位置を初めて越えた標本の時間差から、G03 Load 約31.8秒、G05 Sleep 約7.2秒、G06 Wake 約3.6秒・Unload 約0.6秒、G07 Load 約32.4秒・Sleep 約6.6秒と推定した。標本間隔とログ出力の影響を受けるため、正確な API 処理時間や性能保証には使えない。

## 終了回収 PASS と未試験範囲

ユーザーは所有確認済みの試験ホストへ SIGTERM を送信した。終了コード143。前後・追跡記録から集計した PID と起動時刻の組7件が同一ブートの終了観測の追跡一覧と一致した。残留プロセス、所有リスナー、所有 GPU Compute はすべて0件。終了後の MemAvailable は 52,226,148 KiB、GPU 全体の使用量は 612 MiB。

外部スリープが残った場合の再起動、フォールバック、意図的な OOM、中断、Memory Control、画像生成は今回の実機試験では未実施。
