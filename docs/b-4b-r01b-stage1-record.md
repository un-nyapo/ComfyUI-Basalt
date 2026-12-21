# Gentoo 第1段階の受入記録

**Gemma 4 12B の Basalt 単体プローブは3/3 PASS。NVML計量互換性修正の実機確認も成功。** ユーザーの証跡レビューによる判定。Bridge 受入HEADは `7cba32cd892a7977f07d3365d0ef91d597ca3849`、Basalt 0.7.3 は `7bfd9828d1e3884098b591988b09e1d44c4429a0`。Gentoo／XFCE、RTX 5070 Ti 16 GiB、ドライバ620.70.06、Context 4096、KV FP8、Vision off。対象は単体プローブの起動・採取と終了回収。

受領した `r01b-stage1-gemma4.tar.gz` は添付チェックサムと一致した。SHA-256 は `4c76c55fbf89d2b23d3f7a83b94ed6e15eb7b0c7fc79caadbacc7db412eaafe0`。3件の JSONL と終了コードを読み取り、対象HEAD、実行中サンプル、`complete / supported`、終了コード0、GPU回収確認、欠落なしを照合した。

| 試行 | プローブ所要秒 | RAM実空きの最大減少 MiB | VRAM実空きの最大減少 MiB | 所有PIDのGPU最大 MiB | 回収 |
| --- | ---: | ---: | ---: | ---: | --- |
| 03 | 2.27 | 207.8 | 230.1 | 222 | 成功 |
| 04 | 2.21 | 213.3 | 230.1 | 222 | 成功 |
| 05 | 2.24 | 153.1 | 232.2 | 222 | 成功 |

所要時間は `owned_probe` から `native_plan` まで。空き減少は `before` と実行中の最小値の差。RAM圧力とcgroupイベント増分は観測されなかった。NVML総容量17,094,934,528バイトとCUDA総容量16,664,559,616バイトの差430,374,912バイト（410.4375 MiB）は、R03で前回観測したシステム予約量と一致した。

GPU used 13,620,388,096、reserve 1,073,741,824、Host total 2,013,265,920、KV bytes 0、KV full 553,648,128バイト。verdictは `fits`、`reclaimed=0`。これらの計画値は3回一致した。CUDA free と host available は各試行の観測値。所有PIDの222 MiBはこのプローブの観測値で、実モデルのロード・推論や別のモデルの費用は次の試験で測る。[第2段階の手順](b-4b-r01b-stage2.md)
