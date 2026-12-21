# B-4B-R01B 第2段階のレビュー対応

第1段階の3/3 PASS、NVML計量互換性修正、計画に非対応で推論可能なモデルを含める正式受入条件は承認済み。調査開始HEADは `3c2de356e5803b82fe77f2f0958b904dced874f8`。対象は Basalt 0.7.3 `7bfd9828d1e3884098b591988b09e1d44c4429a0` と 0.8.0 `bb70ebecd4fa0a0413aceaa42922f36b3fe810b7`。以下のメモリ計画・GPU列挙・Gemmaの確保・RAMガード・Sleep/Wakeの参照実装は、挙げた比較箇所で両版のソースが一致する。[第1段階の受入記録](b-4b-r01b-stage1-record.md) · [実行手順](b-4b-r01b-stage2.md)

## S2-R01　既存証跡の再利用と初回採取

| 証跡 | 確認した内容 | 第2段階に再利用できる範囲 |
| --- | --- | --- |
| B-2 G03/G06/G07 と既存受入設定 | 固定0.7.3、A の GPU 0・8192・int8、B の 4096・fp8、実行・返却・所有照合。B と Gemma の context/KV が一致する場合も pack が一致しない。ComfyUI同居、試験条件も異なる。 | 同一環境の構成、既存プロファイル、実行可否・回収の参考。公開記録からは、対象packと同一バイナリ・同一負荷での連続ピークや Wake の上限を再構成できない。 |
| B-3 G13/G14 | Qwen4 35B A3B NVFP4 系、8192・int8。所有GPUの稼働時観測14,476／14,528 MiB、Sleep 後に所有行が消失。RAM はホスト全体の前・中・後 snapshot。G14 は同じComfyUIで後続画像処理あり。 | GPU返却と既存シーケンスの照合用。各点のRAM差をBasalt専用ピークにできない。G14の14,528 MiBに試験床2,048 MiBを足すと16,576 MiBで、記録上の容量16,303 MiBを上回る。この構成を軽量候補扱いしない。 |
| Gemma 4 12B 第1段階 | 同じpack・バイナリの単体計画、CUDA/NVML空き、プローブ自身の所有使用222 MiB、3/3回収。 | 同一構成の第2段階の事前評価に再利用。プローブは実モデルの重みロードや初回推論を通らないため、その222 MiBから実行時contextやLoad/Wakeの上限は導けない。 |

公開の正式受入記録と、作業領域にある第1段階アーカイブを照合した。旧B-2/B-3の未公開の生アーカイブはこの作業領域では確認できなかった。Gentoo側に原本があれば再取得より先に照合する。再利用する単位は操作ごと。pack・実効設定・バイナリ・ドライバ・物理UUID、同居負荷、cgroupの制約、入力と生成の上限、操作前後・操作中の時間範囲、サンプル間の取り逃しに対する根拠、所有回収が揃う場合に、その操作だけをレビュー済みの実測根拠として扱う。Load の証跡だけで Chat／Sleep／Wake を承認しない。[B-2受入記録](b-2-acceptance-record.md) · [B-3受入記録](b-3-gentoo-record.md)

初回は、実測を要求する代わりに **対象構成・段階に限った上流コードと独立根拠による予算** をレビューする。Lazy登録から冷間Loadまでを最小とし、Chat、Sleep、Wake、Unload、再Loadは根拠が揃った順に範囲を延ばす。各範囲に所有Shutdownと回収を含める。既存の一致する実測がどこかの操作を覆っている場合は、その分を初回の根拠に再利用できる。現在の公開記録から、このGentoo機上でこれらの費用すべてを確認できる実ロード候補は確定していない。事前評価の採取は現環境で実施できる。実ロードは操作ごとの根拠が揃うまで保留する。

## S2-R02　上流のメモリ確保と予算

| 確認項目 | 固定版の実装と試験上の扱い |
| --- | --- |
| `used` / `reserve` | `CardMemory::used()` は weights・KV初期backing・workspace・runtime・vision・expert bytes の和。 `reserve` はこの和に含まれないnativeの空き目標で、予約された物理割当ではない。保持を確認できるコードパスでの予算に使い、NVMLのドライバ・ファームウェア予約と別扱い。 |
| `kv.bytes` / `kv.full` | `kv.bytes` は起動時backingで `used` に含まれる。 `kv.full` は全コンテキストでの見積り。差分の一部を既存の領域、VMM reservoir、expert cacheの貸出しで賄う構成があり、常に新規割当とは限らない。Gemmaの `conv` はslotの固定費も含み、単純な per-token の積ではない。 |
| CUDA context | 計画の CUDA free は、計画プロセスがGPU選択とcontext作成を済ませた時点。RuntimeのNVML空きは別プロセス・別時点。初回上限はNVMLで観測する側の差として実エンジンのcontext・runtime・ロードを含める。計画側で既に計量された費用や個別plannerの `runtime` に含まれる費用を足し直すには独立した内訳が必要。CUDAの計画時空きからステージ1の222 MiBを再減算しない。 |
| Load・初回推論 | Gemma はモデルを開いて重み・追加モジュールを扱った後に `gpu_mem_info` を取り、共有領域・全context相当・spareを検査する。続いてslot生成・prepare・pool制約を設定。promptのデバイスarena・pinned I/O、sessionのlogprob等のpinned buffer、graph関連、CUDAモジュール、allocator/VMM粒度、mmap由来のページ・tokenizer等のホスト費用は構成・同時生存区間を確認する。計画構造の `runtime` はモデルが記入した分で、0は実費ゼロの証拠にはならない。 |
| ガードの限界 | Managedは `--ram-reserve-mib 2048` を伝える。固定版のRAM reserveは対応する tier 等の算定に使われ、nativeサーバーのRAM guardは周期観測と判断を行う。Load全域を覆う上限やOSの事前予約ではない。 `min_free_vram_mib` は設定が有効で観測できるときのロード前チェック。KV backingの一部は `keep_free` とVMM map失敗を扱うが、全allocatorの確保を覆わない。Sleepは所有GPU量と `MemAvailable` を見る。Wakeはparked量をカード別に確認するが未知値を許す箇所があり、失敗時は同じ要求の中の冷間Loadに進む場合がある。BridgeはRAM・cgroup・実空き・所有を別に確認する。 |

[計画フィールド](https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/include/basalt/model/memory_plan.hpp#L51-L81) · [CUDA計画の計量点](https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/src/program/cli/gpu.cpp#L38-L81) · [Gemmaの実ロードとpool](https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/src/models/gemma4/model.cpp#L452-L581) · [Gemmaのplanner](https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/src/models/gemma4/model.cpp#L688-L722) · [promptの確保](https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/src/models/gemma4/prompt.cpp#L90-L184) · [elastic KVのガード](https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/src/core/elastic_array.cpp#L103-L164)

[RAM reserveの設定](https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/src/program/cli/arguments.cpp#L313-L322) · [native RAM guardの周期](https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/src/platform/memory_available.cpp#L565-L607) · [サーバー側のLoadチェック](https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/serve/service_load.py#L100-L121) · [SleepのRAMチェック](https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/serve/service_sleep.py#L28-L51) · [Wakeと冷間Loadへのフォールバック](https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/service_load.py#L366-L410)

**試験専用の事前ふるい。** RAMは `16 GiB + host.total`、VRAMは `2 GiB + used + reserve + max(0, kv.full − kv.bytes)`。VRAMは現在のNVML空きと当該計画のCUDA空きの両方を確認する。重複が確証できないときは試験を通すために引かない。この式は実行の許可や上限を与えない。Gemma 4 12B は未配置KVを除いても16,841,613,568バイト、当該試験の総量は17,395,261,696バイトでNVML総量17,094,934,528バイトを超える。これは現在のGentoo試験の保留。モデル対応と実推論の可否は別途判断する。

**初回採取の上限。** 対象のpack/バイナリと固定フラグについて、操作の開始状態から増える最大同時生存量をRAMとVRAMで別々に取り、先行ガードの前に起こる確保・失敗経路・Shutdownの追加分を含める。レビューで確認できた実測が部分的にあれば利用可。コード内に上限がない外部ライブラリ・ドライバ負荷、未判明のピークやcgroupの可視性に対して根拠を出せない場合は該当範囲を保留する。実行時は `空き ≥ 試験床 + 操作の追加上限 + Shutdown追加上限` を各操作の直前に再確認する。SleepのRAMは、さらに観測した所有GPUの退避分を下回らないこと。Wakeは同一要求内の復元と冷間フォールバックの最大同時生存量を覆う。OS OOMや観測ポーリングを上限の根拠として扱わない。

**反復と将来の通常Runtime。** 反復は、対象範囲を満たす実機証跡をレビューし、サンプル時刻・取り逃し・経路差を評価して独立上限を決める。計画値をそのまま実測上限へ転記しない。通常Runtimeの将来案は有効な履歴を優先し、資格を確認した計画で不足する冷間根拠を補う。計画漏れを個別に評価し `max(実測上限, 計画分＋未計上分)` で重複を避ける。自動経路を有効にする判断は別工程。試験用16 GiB RAM・2 GiB VRAM床やKV差分の一律加算を通常Runtimeへ持ち込まず、既存のRAM安全余裕と所有確認の契約を維持する。[R01Bの通常Runtime設計](b-4b-r01b.md)

## S2-R03・04　通常利用と実機の進め方

判定はモデル名のリストで分岐せず、上流の能力・実測・現在の保守的な観測に基づく。計画非対応は正式受入の独立ケースに残す。計画非対応と判定できた構成でも、通常の拡張混在とCheckpoint先行常駐で現行帰属条件が不要な拒否を起こすかを後続工程で測る。理由を記録し、安全を証明できる標準仲介と観測手段を検討する。Managedの所有、RAM・cgroup安全余裕、物理UUID、期限・取消、GPU返却、External非干渉を維持する。計画非対応と、モデル非対応・容量拒否・不正応答は既存分類のまま分ける。

Gentoo 64GB RAM・swapなし・RTX 5070 Ti 16GB・XFCEでは、まず既存設定・第1段階ログで事前評価し、保留理由を保存する。以前の同一構成の生ログを優先して調べる。候補を選び直す場合は手元で推論確認済みの軽量packを優先し、既存の対応する計画・証跡を利用する。計画が欠けるか実効構成が変わった場合に限り、その候補の第1段階を検討する。根拠の揃った範囲だけ測り、異常時はPOSTを増やさず所有資源を回収して記録する。各操作の実機上限、候補の採否、次の試験範囲はレビュー待ち。[実行と返却](b-4b-r01b-stage2.md)
