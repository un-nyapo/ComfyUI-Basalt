# B-4D-R01 初回Load拒否の原因分析と修正案

対象はドラフトPR #5。実機試験および以下の現行コードの基準は `684a42e4b1923fc4fe44d2c7d05990456409fbeb`。**D1のG01は機能受入FAIL。** 本書は設計承認用。対象はManagedの初回入場。実装、Gentooでの再試験、B-4Dの合否判定は承認後の工程とする。

> 追加レビューで、正の冷間履歴を要求するだけでは新規ホストの共有初回が成立しないと確認した。初回経路、操作別予算、退避前判定の最新案は [R01〜R03 再レビュー回答](b-4d-r01-cold-admission-review.md) を参照。以下は初回の分析・提案記録。

## 1. 実機で確認したこと

| 項目 | 証跡 |
| --- | --- |
| 条件 | Gentoo Linux 7.3.1、RTX 5070 Ti 16 GB、NVIDIA 620.70.06、RAM約64 GiB・swapなし。通常に近い31個の既存カスタムノードとデスクトップアプリを起動。ComfyUI `7f20a415bf002e077efb04698fe8e49bf610a01c`、Basalt `7bfd9828d1e3884098b591988b09e1d44c4429a0`、B-3受入済みQwen4-35B-A3B-Unbound-NVFP4。旧Loader＋Generate、Policy省略でAuto。 |
| G01 | `execution_error / vram / unknown_gpu_process`。Effective RAM 46.42 GiB、NVML Free 14975 MiB。世代0、Basalt子の起動なし、操作ログ空。ログ連続性正常、OOM・cgroupメモリイベント異常なし。 |
| 追加診断 | Xorgはgraphics-onlyで現行の表示プロセス判定を通過。Firefox、Steam、Steam WebHelper 2件はgraphics-onlyで同判定に不合格。ComfyUIはcompute-onlyで、NVMLの自プロセス行は222 MiB。 |
| 独立した計量 | Total 16303 MiB、Free 14865 MiB、正規化済みUsed 1027.562500 MiB、重複排除後のプロセス合計909.441406 MiB。G01前から追加診断まで、報告された変化はFirefoxの110 MiB増加。 |

追加診断の `Total − Free = 1438 MiB` のうち、`Total − Free − Used = 410.4375 MiB` はNVML v2のドライバ予約分。これはR03の計量方式の対応範囲。別の `D = Used − sum(process.used) ≈ 118.121094 MiB` は、すでに予約分を除いた後の正の残差。G01前にも同じ残差が観測された。原因の特定や将来の安定性の証明にはならない。ドライバ予約も残差もNVMLのFreeに含まれず、再加算しない。値はユーザーが提示した実機証跡。今回の調査環境では実GPU計測を行っていない。[NVML v2メモリ型](https://docs.nvidia.com/deploy/nvml-api/structnvmlMemory__v2__t.html) · [Bridgeの正規化](https://github.com/un-nyapo/ComfyUI-Basalt/blob/684a42e4b1923fc4fe44d2c7d05990456409fbeb/basalt_bridge/integration/memory_observation.py#L179-L198)

## 2. 現行コードの拒否順

1. `_managed_generate()` は、新規Lazy起動の前に `prepare(waking=False, leader=None)` を呼ぶ。`prepare()` は期限・取消、RAM/cgroup、GPU束縛、履歴予算を確認し、冷間履歴のない経路で正のBasalt native RAM guardの実効設定と対応フラグを検査する。実効ロード構成に結び付く履歴がなければ初回の保守経路へ進む。通常Runtimeのnative計画は無効。[Runtime起動前](https://github.com/un-nyapo/ComfyUI-Basalt/blob/684a42e4b1923fc4fe44d2c7d05990456409fbeb/basalt_bridge/runtime.py#L607-L645) · [prepareと予算](https://github.com/un-nyapo/ComfyUI-Basalt/blob/684a42e4b1923fc4fe44d2c7d05990456409fbeb/basalt_bridge/integration/memory.py#L598-L658)
2. NVMLは同一UUIDでcomputeとgraphicsを両方取得し、PIDと開始時刻を確認する。兼用PIDの値が同じなら1行、異なれば観測エラー。メモリ値の前後で行が一致する採取窓を最大3回試す。これは採取窓の整合チェックで、複数の整合済みスナップショット間でGraphicsの使用量が変化することとは別。[NVMLの行と採取窓](https://github.com/un-nyapo/ComfyUI-Basalt/blob/684a42e4b1923fc4fe44d2c7d05990456409fbeb/basalt_bridge/integration/memory_observation.py#L247-L308)
3. `_check_initial_owners()` が候補のGPU storageとallocatorのlive量の一致を検査し、PID順に照合する。ComfyUI自身のcompute-only行は `reserved + 検証済みDynamicVRAM`、またはそれに検証済み起動時コンテキスト量を加えた値と完全一致が必要。認証・監督下の既知の子は同じPID/開始時刻かつGPU使用0のみ。それ以外は `display_process()` が必要。この関数はgraphics-onlyに加えて、既知のシステム表示実行ファイル・権限・表示リスナー・開始時刻を要求する。該当しない行で `unknown_gpu_process` に対応するVRAMエラーを返し、最後の合計検査には到達しない。[所有照合](https://github.com/un-nyapo/ComfyUI-Basalt/blob/684a42e4b1923fc4fe44d2c7d05990456409fbeb/basalt_bridge/integration/memory.py#L462-L503) · [表示プロセス判定](https://github.com/un-nyapo/ComfyUI-Basalt/blob/684a42e4b1923fc4fe44d2c7d05990456409fbeb/basalt_bridge/integration/memory_observation.py#L346-L366) · [診断分類](https://github.com/un-nyapo/ComfyUI-Basalt/blob/684a42e4b1923fc4fe44d2c7d05990456409fbeb/tools/b3_acceptance.py#L97-L112)
4. 途中の行が全て通っても、最後に行の使用合計と正規化済みUsedの完全一致が必要。初回はさらに、管理モデルまたは予約領域が残れば候補退避／allocator回収を検討する。最終的に対象の管理モデルとallocatorが空であり、連続2サンプルの役割・PID世代が一致することを確認し、実空きの小さい方を使用する。起動・登録後も再判定し、認証と接続先所有の確認後、Load／WakeのHTTP本文を送る直前に同条件を再確認する。[仲介と最終観測](https://github.com/un-nyapo/ComfyUI-Basalt/blob/684a42e4b1923fc4fe44d2c7d05990456409fbeb/basalt_bridge/integration/memory.py#L646-L753) · [送信前コールバック](https://github.com/un-nyapo/ComfyUI-Basalt/blob/684a42e4b1923fc4fe44d2c7d05990456409fbeb/basalt_bridge/runtime.py#L684-L711)

**確定した原因**は起動前の外部行の分類拒否で、容量不足は証明されていない。追加診断には現行の表示条件に合わないgraphics-only行が複数ある。G01の最初の拒否PIDは現行証跡にない。**独立した追加拒否要因**は予約と別の正の残差、および自PIDの未帰属量。混在構成では、起動時の第三者コードの来歴を保証できなければ自PIDのコンテキスト採取を使わない。222 MiBがCUDAコンテキストだけであることや、G01時点のallocator値は確認できない。行のPID順、起動時採取の結果、GPU側の実測を欠くため、次にどちらが先に拒否されるかは未確定。[起動時採取](https://github.com/un-nyapo/ComfyUI-Basalt/blob/684a42e4b1923fc4fe44d2c7d05990456409fbeb/basalt_bridge/integration/memory.py#L137-L178)

## 3. 修正方式の比較

| 方式 | 利点と制約 |
| --- | --- |
| 現行の全量帰属と完全一致を維持 | 実装と厳密な初回退避の条件を維持できる。アプリが確保した表示メモリが安定していてもD1を拒否する。表示サーバー判定の名前追加ではプロセス合計との差分と自PIDの未帰属も残る。 |
| **推奨。容量判断と回収の権限を分離する** | 完全な観測が得られれば、外部graphics-onlyと正の残差を既使用量として扱える。容量根拠のある退避不要経路で使い、実空きだけを比較する。退避を伴う初回は現在のComfyUIの正の帰属・全退避予算を維持。容量根拠を得られない未計測構成は理由付き保留になる。 |
| 実空きが正なら上流に任せる | 表示アプリと併用しやすいが、現行の `min_free_vram_mib=0` と未計測条件では、ごく少量の空きでも許可してしまう。固定版にある局所のメモリ判断では、冷間起動全体・後続の初回推論のピークを証明できない。採用しない。 |
| 上流のメモリ確保契約を使う | 将来的に、対象構成の必要量や、毎回の安全な拒否まで含むロード契約が利用できれば、完全帰属と初回履歴の両方に依存せず判断できる。通常Runtimeの `--gpu-plan` は再導入しない。現時点で検証した局所チェックは前提条件を満たさない。 |

固定版0.7.3のサービスは `min_free_vram_mib` が正で取得値がある場合に空き不足を拒否する。取得不能時を一律に拒否するロード契約ではない。Qwen4系には実空きによるKVスロット判定やexpert cache調整があるが、後段の確保があり、取得失敗後に割り当てを試す箇所もある。Bridgeの正のnative RAM guardはRAM側の追加条件で、VRAM予算の代わりには使えない。[0.7.3のサービス](https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/serve/service_load.py#L90-L120) · [0.8.0のサービス](https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/service_load.py) · [0.7.3のKV確保](https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/src/models/qwen4exp/load/sessions.cpp#L489-L525) · [0.7.3のexpert cache](https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/src/models/qwen4exp/load/cache_fill.cpp#L165-L213)

## 4. 提案する入場・退避条件

**共通の観測と権限。** バイト単位の物理UUID・容量・予約正規化、取得API成功、行の完全性・計量・PID世代、ホスト／cgroupの有効RAMと圧力を先に検証する。各行を重複排除して `D = GPUUsage.used − sum(row.used)` を求める。 `D < 0`、dual行の不一致、読み取り不能、MIG・UUID・トポロジー不一致を観測異常として拒否する。採取競合は既存の短い再採取、取れなければ失敗。正の `D` は差分の全額を回収不能として保持する。上限MiBや丸め許容の設定は設けない。

- **外部graphics-only。** 完全なcompute／graphicsの列挙で対象UUIDの同じPID世代がgraphicsにのみ載った行。実行ファイル名・パス・表示リスナーの所有を許可条件から外す場合も、所有権は付与しない。使用量の全額を回収不能として保持する。権限で `/proc/PID/exe` を読めないことはこの分類と独立。PID開始時刻を検証できない場合は観測不能。外部compute-onlyとdualは共有入場の対象外。現行で外部Computeを拒否する未計測経路を維持する。現行の全予算取得済み経路はこの初回所有検査を呼ばない。本提案の共有例外に全予算取得済み経路の挙動を流用しない。
- **ComfyUI自身。** 同一PID／開始時刻と対象UUID、既存のallocator・モデル台帳を確認する。検証済みの標準管理候補と、その候補に対応することを証明できた量だけが退避検討の対象。起動時由来が確認できない自PIDの正の残りは、継続して計上する既使用量とする。allocator 0だけでCUDAコンテキストと認定しない。自PIDの役割または未帰属量の変動、モデル表の変化、live allocatorの未帰属があれば初回の共有経路は停めて再評価する。動作の起源を区別できない場合に `soft_empty_cache()` を呼ばない。既知の自PID使用の内訳がNVML自PID行を超える場合や、その内訳が非ゼロなのに自PID行が取得できない場合は観測異常。cudaMallocAsyncの合計値とnativeのブロック証拠を同等には扱わない。
- **Basalt所有子。** 同じ監督・認証済み接続先・PID世代・UUIDで判定し、初回Load前とWake前の所有GPU保持0を別途確認する。非ゼロや確認不能は既存の拒否／回復を適用し、正の残差やGraphicsへ分類し直さない。

**予算。** `R = F_RAM + max(既知のRAMピーク, 未計測時の有効native RAM reserve)`。既存のfloor設定、履歴の実効構成・GPU・世代・cgroup制約の一致、Wakeの保存量と冷間フォールバック予算を維持する。共有状態の `V_required` は、同一実効構成で有効な正の冷間VRAM予算と、既知のWake要求・有効なサーバー下限の最大。Wakeは有効な冷間予算も必要。初回推論を含む実機試験には、その追加費用の根拠を別途必要とする。単独の `min-free-vram-mib`、瞬間的な所有使用量、モデルファイルの容量、仮想回収量から未計測の必要量を作らない。将来上流が保証する場合は、実効構成・対象UUIDに対して必要量を提供するか、安全に拒否する確保契約を別途レビューした上で使用可能。

| ケース | 判定 |
| --- | --- |
| 退避不要の初回 | 初期適用は対象UUIDの管理モデル常駐なし、allocator active/reserved既存観測がともに0、UUIDと所有境界を確認できた構成。自PIDの静的な未帰属使用は全額保持する。完全なNVML観測が連続して揃い、外部compute/dualも所有Basalt保持もなく、`H_effective ≥ R` と `min(free1, free2) ≥ V_required > 0` を満たす場合に許可する。GPU回収0件。RAMのみ不足する場合は既存の上限つき標準RAM回収と再測定。容量根拠を欠く共有構成は `cold_vram_budget_unverified` 相当で拒否し、完全帰属ができる既存の初回ガード付き経路は別に維持する。標準管理モデルが常駐中でも、全予算取得済みの既存経路でVRAMとRAMが十分なら退避しない。 |
| GPU退避を伴う初回 | 別の判定。候補の正の帰属、全退避RAM費用 `E`、独立した標準モデル、対象UUID、保護する `keep_loaded` を既存どおり要求。初回の共有拡張は退避前からComfyUI行・allocatorの整合を証明できる場合に限り検討し、自PIDに未帰属の使用が残る場合は初期適用範囲では退避しない。外部graphics-only／正の差分は各回再観測し、退避対象にも回収見込みにも入れない。`H_effective ≥ R + E` で候補を1件ずつ処理し、実常駐の消失とRAM・Freeを再測定。完全退避を指示する `T_card + B_gpu` は上流呼出の目標であり、空きや容量予算への加算ではない。現行の全帰属経路を維持し、共有入場候補は退避後に上段の条件を満たす必要がある。 |

**直前再判定。** 新規起動前、登録後、認証・所有を照合した送信直前に、同じ入場期限・取消・回収上限で再確認する。サンプル内の安定性を維持し、同じ外部graphics-onlyのPID世代について、サンプル間のバイト変動は非回収使用として最新Freeに反映する。正の残差に増減があっても、整合する新しいサンプルの小さいFreeで予算を満たす場合に限る。PIDの出現・消失・再利用、computeへの役割変更、自PIDの未帰属量・allocator・モデル表の変化、cgroupイベント増加では、同じ期限内で全条件を取り直せなければ拒否する。Compute、負の残差、観測不整合、直前予算割れ、取消・期限切れではPOST 0。直前コールバックで退避や回収を追加しない。既存の生成直前の実効設定・所有・状態確認、Autoの所有GPU返却とRAM floorを維持する。

## 5. 保証範囲とレビューで決めること

- 実空きの下限は観測窓での利用可能量。NVMLは将来の予約もロードの最大消費も保証しない。外部Graphicsが採取後に増える、自プロセスの拡張がバックグラウンドで割り当てる、ロードの一時ピークや初回推論時のKVが増える可能性がある。Graphicsと報告された行も将来の役割は変わり得る。実メモリ保護は期限・監督、所有する子だけの回復、出力抑止、再送防止と組み合わせる。
- 履歴には有効な基準・ピーク・終端を照合した測定だけを利用する。ロード中に外部使用や帰属不明残差が変動し、実測消費を分離できない試行は予算学習に使わない。非所有使用の減少をロード費用から相殺しない。計量点・標本範囲・一時ピークの見落としを記録する。実機での安全性は別途判定する。
- **現在のD1証跡だけでは `V_required` を確定できない。** B-3 G14の14,528 MiBは推論中に見えた所有PIDの値で、冷間ロードと初回推論のピークを覆う予算ではない。14975 MiB、14865 MiBとの差の447 MiB、337 MiBを余裕として採用しない。B-3の同一構成の原証跡で操作別ピークと計量点まで確認できる場合のみ再評価する。確認できなければ、既存の全帰属・事前安全条件を満たす別試行で予算根拠を採るか、上流の確保契約を確認する。それも成立しなければG01再実行を保留する。実験用の根拠を観測済み履歴に書き込んだり、通常利用のモデル別設定を追加したりしない。[B-3の正式記録](b-3-gentoo-record.md)
- 一般の拡張混在で未帰属の使用があり、なおかつモデル予算も完全帰属も得られない場合は本案でも拒否し得る。**設計承認で決める点**は、容量根拠を伴う共有入場を追加する範囲と、残る真の未計測ケースの優先順位。上流契約が得られるまで、アプリの名前・固定MiB・外部Computeの許可による解決は見送る。

## 6. 設計文書の整合と診断

承認後に [B-4A A02/A03・R05](b-4a-memory-design.md#review-r05) の「完全帰属したアイドル」の規定と B01-R05／GD02-R05を改訂し、全帰属の従来経路と容量根拠つき共有経路の判定を明記する。[B-4B実装記録](b-4b-implementation.md) のGPU帰属境界とR01の変更点を版別に記録し、[アーキテクチャ](architecture.md#実行とメモリの受け渡し)、[試験方針](testing.md#記録する証跡)、[Gentoo手順](b-4d-gentoo.md) の診断と再受入条件を更新する。D01〜D05、既存の停止・認証・排他・返却、公開ノードの入出力、External、native計画の独立課題の扱いは維持する。

診断は制御された理由コードと構造化数値を使用する。通常ログには操作ID・段階（pre-spawn／登録後／before-send／ロード中／返却）と、UUID、単調時計、NVMLの `total/free/used_raw/reserved/used_normalized/sum/D`、列挙APIの成否・行数と由来、禁止された役割の件数、allocator backend・active/reserved・自PID量・検証済みcontext・未帰属量、候補件数と退避の予算・実測、`R/H/V_required` と予算の根拠、cgroupイベントの差、判定理由を採る。取得不能は明示値で保存する。分類例は `external_compute`、`process_observation`、`memory_accounting`、`comfy_cuda_attribution`、`cold_vram_budget_unverified`、`vram_below_budget`、`owner_release_unverified`。初回の理由と回復結果は別欄。試験の私有スナップショットでのみPID・開始時刻の詳細を対応づけ、アプリの個人パス、環境変数値、モデル・入力の生データ、鍵は通常ログへ出さない。

## 7. CPU回帰の追加計画

| fixture | 確認 |
| --- | --- |
| NVMLの2計量方式・外部Graphics | R03の加算関係を維持。現地の丸め前相当の総量・予約・正の残差と任意名のgraphics-onlyを模擬。Freeは生値、回収候補に算入0。 `free = V_required` は許可、1バイト不足は拒否。 |
| compute-only・dual | 外部computeのみ、graphicsと別computeの混在、同じPIDのdualをそれぞれ拒否。dualの値一致なら1行として計量し、値不一致なら観測異常。 |
| 残差・観測異常 | `D=0`、正の差分、負の差分、予約異常、UUID違い、不明な使用量、列挙欠落、PID世代不一致。正の差分は既使用として全額保持。負の差分を丸めたり空きへ加算したりしない。 |
| サンプル間の変動 | Graphicsの110 MiB増、残差の増減で、両サンプルの実空きが予算以上／直前のみ不足を対にする。PID再利用・役割変更・採取中の一覧変動、外部変動で履歴に書かない条件も確認。 |
| ComfyUI自身 | 来歴付きコンテキストと自PIDの静的未帰属、変動する未帰属、非標準live block、allocator native／cudaMallocAsyncと不明時。共有の退避不要経路は生きた割当てに触れず、未帰属下の退避は拒否。 |
| 退避・直前・Runtime | 退避不要時はComfyUI GPU回収0。既知候補だけの全退避と `R+E` 不足・退避後空き不足、対象外GPU保護。VRAM予算のない共有cold、Wake保存量とcold下限、起動前拒否時は起動0、登録後／送信直前の失敗はLoad/Wake/Chat 0。取消・期限・回復・Auto返却・ExternalとB-1〜B-4Cを回帰。 |

現行コード検証として `python -B -m unittest -q tests.test_memory` は34件成功。対象関数のGPU不要な手動再生では、自PIDの帰属を与えた上で外部Graphics拒否、表示の条件のみ通した上で自PID未帰属拒否、両方を満たした上でドライバ残差拒否、全条件成立で許可を順に確認した。関数と整数値を使った再生であり、Gentooの追加測定や提案実装の検証ではない。

## 8. Gentoo G01の再受入計画

1. 実装レビュー・固定両版CPU回帰・承認SHAの確定後に開始する。B-4D永続ディレクトリで元のFAILを保持し、別の試行IDで、同じ実効モデル、設定、固定版、拡張混在、通常のXFCE・ブラウザ等、旧Loader＋Generate＋Autoを再現する。新規ComfyUI PID・開始時刻、生成前のBasalt子0、起動時採取結果、対象UUIDと実行直前のGPU/RAM観測を保存する。Python・driver・CUDA・pack／Profile・GPU等の構成差も記録する。
2. まずロードしない観測で対象UUID、compute/graphicsの役割、自PIDのallocator、RAM/cgroup、容量根拠を分類する。G01当日の容量が比較可能な測定／契約で裏付けられない場合は「事前条件未確定」で中止する。別アプリの終了、意図的な資源枯渇、安全余裕の引下げによって試行条件を作らない。
3. 条件を満たしたら、既存の `case_run G01 1 --seeds 11 --image-counts 0` と前／中／後／安定後snapshotを使う。負荷増で予算が下回る、役割が変わる、圧力イベントが増える、観測や所有を失う場合は追加投入を止め、試験ジョブだけの既存中断と所有回復を適用する。保存結果を操作ログ・POST連番・CPU/GPU観測と照合する。
4. **再受入の条件**はLoad 1・Chat 1、出力成功、GPU退避／allocator回収0、Autoによる所有GPU返却確認とRAM floor到達、外部操作0、OOM／異常圧力なし。別の新規ComfyUI世代で再現性を取り、正式な冷間反復はGD01の3回を維持する。Checkpoint事前常駐ありのGD02は別試験。拒否理由が容量・観測・所有・回復等に変わった場合は前進量として記録し、G01合格には算入しない。[既存の実機手順](b-4d-gentoo.md) · [正式反復条件](b-4a-memory-design.md#6-受入条件)
