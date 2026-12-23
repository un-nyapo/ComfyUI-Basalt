# B-4R-3C　Gentoo 段階受入記録

**G08a〜G13 は 8/8 PASS、FAIL 0件、保留0件。終了回収も PASS。** 2026-12-23（JST）にユーザーが実機を操作し、生成本文とリストを目視確認した。提出資料の独立レビューを経てユーザーが 3C の段階受入を承認した。[B-4R](b-4r.md) 全体の正式受入は未了。

- [ドラフト PR #6](https://github.com/un-nyapo/ComfyUI-Basalt/pull/6) の R-2 承認 SHA は `99b9b2fe27a4cd6a50b871cf2a2133f431a78ef4`。
- [3B](b-4r-3b-gentoo-record.md) の実機対象は `273203faabb0d41b5255a0bff56f45995a24e2cd`、3C 準備開始は `92473617cae8d757e51308daae74af0c64150983`。
- [3C 実施時の手順と試験対象](https://github.com/un-nyapo/ComfyUI-Basalt/blob/687b3c785aabeb6925dffc6a184beafc6d0d83ad/docs/b-4r-3c-gentoo.md) は `687b3c785aabeb6925dffc6a184beafc6d0d83ad`。記録の公開 SHA は、この実機対象を親として本ファイルを追加した文書コミットの SHA。
- 提出物は `b4r3c-1SUYubvS.tar.gz` と同名の `.sha256`。独立レビューでの確認に加え、Codex も SHA-256 を再計算し、検証ファイルと申告値 `d22d11440492495a080f433245443dcc656e8ab59d188f856dee6475ee0f6b3f` との一致を確認した。

## 環境と事前確認

Gentoo Linux 7.3.1-gentoo、XFCE、Ryzen 9 5950X、RAM 64 GiB、swap なし。RTX 5070 Ti 16 GB、NVIDIA 620.70.06、Power Limit 300 W。3B は 250 W で、性能比較の条件は一致しない。

Python 3.13.18、ComfyUI 0.47.0（`7f20a415bf002e077efb04698fe8e49bf610a01c`）、Basalt 0.7.3（`7bfd9828d1e3884098b591988b09e1d44c4429a0`）。通常カスタムノード、Manager 有効、pinned memory 無効、同時実行数1。Firefox・Steam・Xorg 共存。ユーザー報告では実機 Python での 3A・3B・3C 回帰試験は 34/34 成功。

Managed、`stop_on_exit=true`。Qwen4-35B-A3B-Unbound NVFP4 v1.4（`text.basalt`、Profile `b3-load.json`）。初回起動時のモデルの device・inode は環境記録と一致し、Context 8192、KV int8、Vision off を確認した。

## 独立照合とケース別結果

Codex は提出52ファイル（環境・確認メモ・終了記録・終了コードと各ケース6件）を照合した。環境記録・API 記録・確認メモで版と SHA を確認し、同じホスト・ログで前ケースの終了状態と次の開始状態、所有情報、POST 連番のつながりを確認した。全件で API と実行履歴は成功。Bridge POST は 1〜11 で欠落・重複なし。Managed 起動は世代1の1回のみ。

実機対象版の `check_operations` は全件成功。各 trace で Control は1回、入力と出力、後続受取でダイジェスト列が一致した。G09〜G13 は所有 VRAM 0 MiB の確認、`returned`、Control 正常復帰、後続受取の順。本文・リストの目視、ローカルファイルの比較、外部コマンドの補足確認はユーザー報告による。

| ケース | Policy / Seed | Bridge POST（連番順） | 受入結果 |
|---|---|---|---|
| G08a Sleep | — | なし | 未起動・世代0を維持。登録・Chat なし。入力値を維持して後続到達。 |
| G08b Unload | — | なし | 未起動・世代0を維持。登録・Chat なし。入力値を維持して後続到達。 |
| G08c Shutdown | — | なし | 未起動・世代0を維持。登録・Chat なし。入力値を維持して後続到達。 |
| G09 Sleep | Keep / 31 | 1 Load → 2 Chat → 3 Sleep | 入力時 Awake、Sleep 前の所有 VRAM 14,312 MiB。返却後 Asleep、`external_sleep=true`。本文目視 PASS。 |
| G10 Sleep | Keep / 31 | なし | Loader と Generate はキャッシュ。追加 Chat なし。Control は再実行し、GPU 返却を再確認。Asleep 維持。G09 と G10 のローカル出力は `cmp` で完全一致。 |
| G11 Unload | Keep / 32 | 4 Wake → 5 Chat → 6 Unload | 入力時 Awake。返却後 Unloaded、`external_sleep=false`。同じ Managed サーバー・世代1を維持。本文目視 PASS。 |
| G12 Sleep | Keep / 33 | 7 Load → 8 Chat → 9 Sleep | 入力時 Awake、Sleep 前の所有 VRAM 14,330 MiB。3要素を1回の Control と Sleep POST 1回で処理。返却後 Asleep、`external_sleep=true`。本文・リスト目視 PASS。 |
| G13 Shutdown | Keep / 34 | 10 Wake → 11 Chat | 入力時 Awake。Shutdown 専用 POST なし。Stopping → GPU 解放 → returned → Stopped → Control 正常復帰 → 後続到達。世代1を維持。本文目視 PASS。 |

G12 は試験用 fixture で標準 STRING list を作成した。接頭辞 0、1、2 の内容と順序をユーザーが目視し、リスト作成、Control 入力、Control 出力、後続受取の4点で3要素のダイジェスト列が完全に一致した。

G13 後は Managed サーバー、監督、子プロセス、Managed の待受と所有 GPU Compute が消失した。ComfyUI ホストとその待受は継続した。ユーザーは外部からも `ps`、`ss`、`nvidia-smi` で補足確認した。

## 全183標本の再集計

| ケース | 標本数 | 観測秒 | 最低 MemAvailable（KiB） | 最低空き VRAM（MiB） | Control call → done（ms） |
|---|---:|---:|---:|---:|---:|
| G08a | 3 | 0.724 | 57,646,812 | 14,982 | 0.146 |
| G08b | 3 | 0.710 | 57,336,708 | 14,989 | 0.146 |
| G08c | 3 | 0.723 | 58,845,396 | 14,976 | 0.144 |
| G09 | 79 | 46.665 | 32,655,980 | 612 | 6929.893 |
| G10 | 3 | 0.877 | 32,683,568 | 15,000 | 143.675 |
| G11 | 11 | 5.923 | 32,293,804 | 647 | 980.205 |
| G12 | 69 | 40.513 | 31,956,264 | 629 | 6953.188 |
| G13 | 12 | 6.256 | 31,841,340 | 628 | 1332.840 |

右端は試験専用 fixture の単調時計で Runtime Control の `call` から `done` までを測った値で、HTTP API 単体の処理時間とは異なる。外部標本の最低値や標本から推定した制御時間は観測間隔に依存する。標本間の真の使用量ピークは特定できず、各観測値は性能を保証しない。

## 終了回収 PASS と未試験範囲

ユーザーが試験ホストの所有を確認して SIGTERM を送り、終了コードは 143。Codex は全24スナップショットから PID と起動時刻の組7件を集計し、終了追跡一覧との完全一致を確認した。残留プロセス、待受、GPU Compute は追跡対象で各0件。提出証跡で `verify_exit` を再実行し PASS。

終了証跡の MemAvailable は 58,840,984 KiB、ユーザーの補足確認時は 58,823,832 KiB。GPU 全体の使用量はどちらも 661 MiB。

今回の受入は Managed テキスト生成と直列依存経路上の Memory Control に限り、未起動時、上流キャッシュ時、同型 STRING の標準 list を含む。独立分岐との実行順や、部分実行で対象外の Control の実行は保証しない。IMAGE、BASALT_MESSAGES、Vision、Batch の実機確認は対象外。B-4R-3D・3E・3F・R-4 は未実施で、B-4R 全体の正式受入は未了。
