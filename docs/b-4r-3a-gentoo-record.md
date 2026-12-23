# B-4R-3A　Gentoo 段階受入記録

**G01・G02 と終了回収は PASS。** 2026-12-22（JST）の実機試験について、ユーザーが生成本文を目視し、提出資料の独立レビューを経て 3A の段階受入を承認した。B-4R 全体の正式受入は未了。

- [ドラフト PR #6](https://github.com/un-nyapo/ComfyUI-Basalt/pull/6) の R-2 承認 SHA は `99b9b2fe27a4cd6a50b871cf2a2133f431a78ef4`。
- [実機手順と試験対象](https://github.com/un-nyapo/ComfyUI-Basalt/blob/f5433d554b5d2382c9feec0441ade8cf13833254/docs/b-4r-3a-gentoo.md) は `f5433d554b5d2382c9feec0441ade8cf13833254`。R-2 からの差分は手順、収集器、試験のみ。
- `b4r3a-yqZSbbc8.tar.gz` の SHA-256 を再計算し、添付の検証ファイルと申告値 `f5cb82c9987807419a567b9f34ab666b28eba872b70ca5bfb50b91e2888406e7` に一致した。

## 環境と確認範囲

Gentoo Linux 7.3.1-gentoo、XFCE、Ryzen 9 5950X、RAM 64 GiB、swap なし。RTX 5070 Ti 16 GB、NVIDIA 620.70.06、Power Limit 250 W、Graphics Clock 180〜2407 MHz。Python 3.13.18、ComfyUI 0.47.0（`7f20a415bf002e077efb04698fe8e49bf610a01c`）、Basalt 0.7.3（`7bfd9828d1e3884098b591988b09e1d44c4429a0`）。通常カスタムノードをリンクし、Manager 有効、pinned memory 無効。Firefox・Steam・Xorg が共存した。

Managed、Qwen4-35B-A3B-Unbound NVFP4 v1.4（`text.basalt`、`b3-load.json`）、Context 8192、KV int8、Vision off。旧形式 Loader で `memory_policy` を省略し、既定の Auto を使用した。デスクトップ条件、配布版、入力の省略と本文目視はユーザー記録に基づく。実効構成は初回のモデルの device・inode、GPU、Context、KV、Vision と環境記録を照合した。本文とグラフは提出対象外。

## 独立照合

提出16ファイルの環境・メモ・終了記録と各ケースの API、summary、前後・追跡 snapshot、全標本を照合した。対象 SHA、同一ブート、ホストと Managed の PID・起動時刻、待受所有、世代、ログ位置と POST 連番が整合した。両ケースとも API 成功、画像0、出力2件、Generate 再実行、本文あり、Chat と各制御の HTTP は 200。

| 項目 | G01 初回 PASS | G02 再生成 PASS |
| --- | --- | --- |
| 開始状態 | Stopped、世代0 | G01 終了状態を継続 |
| Seed・キャッシュ | 11、なし | 12、Loader のみ |
| Bridge POST 順（各1回） | 1 Load → 2 Chat → 3 Sleep | 4 Wake → 5 Chat → 6 Sleep |
| 送信なし | Wake、Unload | Load、Unload |
| 本文目視 | PASS | PASS |
| Chat 記録時間 | 0.925 秒 | 0.089 秒 |
| 全体観測時間 | 46.371 秒 | 12.167 秒 |
| 標本数・平均間隔 | 79 件・0.595 秒 | 22 件・0.579 秒 |
| 最低観測 MemAvailable | 27,516,748 KiB | 27,325,052 KiB |
| 最低観測空き VRAM | 630 MiB | 630 MiB |
| Sleep 前 → 返却後の所有 VRAM | 14,430 → 0 MiB | 14,430 → 0 MiB |
| 返却後の空き VRAM | 15,103 MiB | 15,103 MiB |
| 終了状態 | Ready / Asleep、世代1、external_sleep=true | 同じ PID・世代・状態 |

観測時間は末尾と先頭の標本時刻差、平均間隔はその差を標本数−1で割った値。最低値は標本から再計算した。瞬間ピークは不明。Managed セッションの GPU 使用行の消失と Bridge の返却記録を照合し、ComfyUI 自身の使用分を除外した。POST と制御応答のログ位置をそれぞれ初めて越えた標本間の差から、Load 約33秒、Wake 約4秒、Sleep 約7秒と推定した。これらは標本間隔やログ出力の影響を受ける参考値で、正確な API 時間や性能保証には使えない。

## 終了回収 PASS と未試験範囲

手順による SIGTERM でホストは終了コード143。前後・追跡記録にある PID と起動時刻の組6件が終了観測の追跡一覧と一致し、残留プロセス、所有リスナー、所有 GPU Compute はすべて0件。終了後の MemAvailable は 54,793,224 KiB、GPU 全体の使用量は 603 MiB。3A ホストは終了済み。

画像モデル退避、フォールバック、意図的な OOM、中断、長時間反復、明示 Policy は 3A では実機未実施。
