# B-4B Runtime・メモリ仲介

開始基準は main `464685e5e32bdc69645c8a42a82594a4858a3145`、ドラフト PR #5 の `290cf38ce966955cf45a552e4d02883d3e876e84`。B-4A の D01〜D05・R01〜R05 に基づく。内部 API を実装し、公開ノード・端子・Frontend は B-4C の対象とした。[承認済み設計](b-4a-memory-design.md)

## 観測と Load／Wake

- Integration の `memory_observation.py` が Linux の `MemAvailable` と、ComfyUI・所有子それぞれの cgroup v1/v2 メモリコントローラと可視の祖先を読む。利用可能量はホスト、各 hard limit、有限の memory.high の残りの最小値。現在の圧力、入場中の制限階層や圧力イベントの変化、必要な観測の欠損では拒否する。祖先が見えない subtree mount も拒否する。サーバー設定の `ram_floor_mib` は整数で、既定と最小値は 8192 MiB。
- `memory.py` が NVML と Torch の UUID を対応付け、RAM・ドライバ空きが両方足りる場合は回収しない。RAM 単独の不足は `extra_ram_release(..., free_active=False)` を1回まで評価する。対象外 GPU の生きた ComfyUI モデルや自プロセスの割り当てを保護できない構成では、この範囲指定のない RAM 回収を使わない。GPU の退避は標準の `free_memory` に対象デバイスと候補1件以外の `keep_loaded` を渡す。1件の全ウェイト、対象 storage、host buffer／offload buffer を含む上限を RAM 予算に足す。任意のパッチ・フック、管理表の共有モジュール・storage、DynamicVRAM の実行中 prompt が保持する pin、上限の確認が難しい派生実装は保護する。候補の前後を計測し、必要時のみ標準 allocator の未使用予約解放を追加で1回許す。上流の allocator 解放には対象外 GPU の未使用予約領域への副作用があり得る。
- RAM の基礎予算は floor に、該当する冷間／Wake の観測最大値を加える。観測が欠ける場合は固定版のネイティブ guard の 2048 MiB 以上を見込む。冷間履歴・保存 VRAM 要件を初回 Wake から落とさない。保存状態が確認できない場合は拒否する。履歴は実効 LaunchPlan・GPU／ホスト観測範囲・cgroup の組で最大32件をメモリ内に保持する。成功した Load／Wake の前後と既存 HTTP 待機中のサンプル、Sleep の前後を利用する。圧力変化、他プロセスの使用変化、観測欠損、Wake の所有 PID 集合の変化を含むサンプルは予算に採用しない。短時間のピークは取りこぼし得る。8 GiB の余裕、ネイティブ guard、事前観測による予算は、後続ワークロードを含む成功を保証しない。[上流根拠と数式](b-4a-memory-design.md#review-r05)
- 初回の条件は過去の `V_idle` を必要としない。対象の live allocator と管理モデルを帰属できれば、正常な1候補に `T_card+B_gpu` の退避目標を使う。退避後の常駐消失、RAM、UUID・所有、最新の allocator 状態を確認する。連続する2スナップショットで対象をアイドルと確認し、バイトで報告されたドライバ空きの小さい方を既知 VRAM 要件と比較する。期限・取消・RAM 圧力・説明できない占有では Load／Wake を送らない。起動時や過去のカード空き数値を保持して入場条件には使わない。

## GPU 帰属の境界

NVML `nvmlDeviceGetMemoryInfo_v2` では `occupied = total - free` を求める。NVIDIA の公開ヘッダーにある `occupied == used` と、Gentoo／RTX 5070 Ti／driver 620.70.06 の第1段階で観測した `occupied == used + reserved` のどちらかが厳密に成り立つ場合を受理する。 `total > 0`、`0 <= free <= total`、`0 <= reserved <= occupied` が必要。内部の `GPUUsage.used` は両方とも `occupied - reserved`、入場に使う空きは NVML の `free`。予約を空きや回収候補に加えない。実機値は `total=17094934528`、`free=16111960064`、`used=552599552`、`reserved=430374912` バイト。両方式と不整合をCPU fixtureで検証した。修正後の実機採取は第1段階で再確認する。[NVIDIA 公開ヘッダー](https://github.com/NVIDIA/go-nvml/blob/6950f761d65243387893bc1e809f3a82c47eac90/pkg/nvml/nvml.h#L6328-L6335) · [Gentoo 第1段階](b-4b-r01b-gentoo.md)

NVML は compute と graphics 両リストの PID・開始時刻を前後で照合する。同一 PID は1回だけ加算する。行や UUID の欠落、分類の矛盾、MIG、API 非対応は観測不能として扱う。数値はバイトで比較し、出所不明の差を許容する定数は設けていない。

| 持ち主 | 照合する根拠 |
| --- | --- |
| ComfyUI | 自 PID・開始時刻、対象の標準管理モデルの storage、Torch allocator の使用／予約、検証可能な DynamicVRAM の割り当て。native allocator は active block のアドレスと要求サイズを確認する。cudaMallocAsync は標準プールの使用合計を照合し、ブロック単位の証拠は得られない。 |
| ComfyUI の CUDA コンテキスト | 既存拡張の初期化時、Managed で CUDA が初期化済みの現在デバイスに限り、自 PID の行を自動採取する。管理モデル・allocator 使用がなく、未知の拡張初期化がないと確認できる起動だけを使う。Manager、その他の有効な拡張、起動時未初期化、観測欠損では採取できない。ブート、ドライバ版、UUID・PCI bus、PID・開始時刻、可視性と allocator の一致が参照条件。取得できなかった場合も現行観測ですべてに帰属できれば入場できる。 |
| Basalt | 既存の監督ハンドル、認証・検証したリスナー、同じセッションで観測した PID と起動時刻、物理 UUID。未ロード／全体 Sleep の既知世代でも、GPU 行なしまたは使用0の証拠が必要。固定版 API でプロセス内の非ゼロのコンテキストを重量・作業領域から分けて証明できないため、その内訳を推定しない。 |
| 表示系 | コンピュート兼用行を除外して、OS 上の既知の compositor 実行ファイル、所有する表示リスナーと PID・開始時刻を照合する。既知の表示側のバイト変動は二つの最新観測でその帰属を確認する。任意の graphics クライアントは既知の表示系に含めない。 |

NVML はプロセスの合計を返す。ドライバによって配賦と allocator の値の差や、起動後に増えた CUDA コンテキスト内の使用を分類できないことがある。完全帰属R05では、対応する帰属が無ければ理由付きで拒否する。B-4D-R01 A案では退避不要なManagedテキストAutoのColdに限り、有効な観測を前提に静的な未帰属を回収不能な既使用として扱う。アイドル空きは毎回取り直す。同じ UUID の透過的リセットを独立に識別する NVML 世代値は利用しておらず、観測境界の変化・CUDA エラー・現在値との不一致で判断する。Gentoo での既定 allocator、AIMDO、表示環境で安全に帰属できる範囲と初回 Checkpoint 常駐後の動作は GD02 で実測する。既存の計測済み Load／Wake だけでは GD02 の初回条件を満たさない。[固定版と API の調査](b-4a-memory-design.md#review-r05)

## B-4D-R01の追加経路

GPU退避不要の共有Cold Loadを、固定版Basalt・監督付きManaged・標準直列ComfyUI・Vision off・単一テキストAutoに限定して実装した。起動前・登録後・Load送信前・初回Chat送信前で容量を照合する。128 MiBは固定版上流のネイティブLinux用の運用余白で、モデル必要量として扱わない。Coldと初回Chatの測定は別に取り、共有経路ではAuto返却・結果整形・所有照合・取消の最終確認後にのみ、同じ試行の有効な観測を保存する。既存の全予算取得済み経路と完全帰属R05は維持する。[具体設計、診断と残存範囲](b-4d-r01-conditional-cold-load.md)

## Runtime の内部 API

- `generate(..., memory_policy=...)` と `generate_batch(..., memory_policy=...)` の既定は Auto。Keep は成功後に Awake を確認する。Sleep／Unload は要求した終端を認証付きで再照会する。論理 Batch の GPU 返却は全 Chat の終了時に一度。Policy は LaunchPlan に含めない。失敗・取消は所有回復を行い、不確定 Chat を再送しない。External は省略または Auto で従来の read／Chat のみを利用する。ほかの方針・操作は接続前に拒否する。
- Auto は Sleep の RAM guard を確認し、解放・RAM floor を再確認する。必要に応じて Unload と所有 Shutdown を同じ操作内で一度ずつ評価する。RAM 不足／観測不能なら当該出力を抑止するが所有障害としてラッチしない。GPU 返却未確認は既存の出力・キャッシュ制限に接続する。明示 Unload／Shutdown は所有資源の解放により成否を判定する。
- `Runtime.memory_control()` は Sleep／Unload／Shutdown と状態変更の有無を返す。未起動・既回収を no-op とし、操作のためだけにサーバーを起動しない。HTTP 応答喪失後は同じ所有世代を照合して要求終端を確認し、安全回復のみが成功した場合は元の操作をエラーとする。明示操作は generate と同じゲートを使う。
- 外部 `stop()` は停止 Future を共有し、stop epoch を進めて登録操作を取り消し、ロック外で終了を待つ。明示 Shutdown と内部の安全回復は自身のゲートの中で所有回収を呼び、epoch を進めない。停止した同一ハンドルを取り外し、結果公開時に外部停止との競合を最終確認する。既存の監督／所有子孫回収と GPU 返却確認を共用する。正常停止で過去のキャッシュを消去しない。

## GPU 不要の再現

```sh
python -B -m unittest -v tests.test_memory tests.test_generate tests.test_batch tests.test_runtime
python -B -m unittest discover -v
python -B -m tests.upstream_cpu /path/to/ComfyUI
python -B -m tests.upstream_basalt /path/to/Basalt
```

| 条件 | 検証する契約 |
| --- | --- |
| B01 | 四象限、v1/v2 の子・祖先と圧力、観測不能、RAM 回収と退避後の実測不足、Load／Wake POST 抑止。 |
| B01-R05 | 初回アイドル／事前常駐の `T_card+B_gpu`、実際の常駐消失、予算不足、所有不明・未観測・取消、既知コンテキスト・二重列挙・自然変動・PID 変化・初回 Wake。 |
| B02 | Auto の Sleep／Unload／Shutdown の順序と RAM 最終不足、GPU 返却未確認との違い、明示操作と回復の結果分離、再送無し、RAM floor から独立した明示 Unload／Shutdown。 |
| B03 | 明示 Shutdown と外部停止の同時実行で回収1件、取消による結果抑止、正常停止後のキャッシュ、未確認後の再回収、監督・所有退役の既存回帰。 |
| B04 | UUID、候補1件以外の `keep_loaded`、対象外 GPU の保護、allocator 解放と退避の区別、4方針と1回の Batch 終了処理、実効構成の再利用。 |
| B05 | ComfyUI 0.47.0／0.49.0、Basalt 0.7.3／0.8.0 の固定 SHA、自動テストにおける既存 Vision・Batch・Messages・External の契約。 |

数値・プロセスの fixture は GPU 不要。GPU の帰属、CUDA での実際の退避、定常・ピーク RAM、二方向切替の実機判定は B-4D／B-4E に引き継ぐ。B-4C では承認後に公開ノードと Policy 入力、MatchType／list／キャッシュの実際のグラフ結合を行う。[工程別受入条件](b-4a-memory-design.md#6-受入条件)

## コードレビュー対応 R01〜R05

修正開始はドラフト PR #5 の `cd4e8d051e60c7221234e4b6af02c1cc70527449`。固定上流は B-4A と同じ。以下の観測・試験は GPU 不要の範囲で実施し、既存の受入工程を維持する。[固定 SHA](b-4a-memory-design.md)

### R01 — カスタムノードと表示系

起動時採取では、無効な拡張や固定版のローダーが実行できる入口を持たないディレクトリを除外する。未知の実行可能な拡張があれば、その時点の自 PID の非ゼロ使用をコンテキスト由来と認定しない。現在の UUID・PID・開始時刻について、allocator の生存ブロック、予約、検証済み VBAR と NVML のバイト数が一致する場合は採取履歴なしで仲介できる。自 PID の行がなく使用もない状態も成立する。CPU fixture ではいずれも許可し、同じ PID で説明できない1バイトがある場合を拒否した。NVML の採取窓は前後の行が一致するサンプルだけを使い、同期していない短い変動では最大3回採り直す。[0.47.0 の prestartup](https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/main.py#L185-L237) · [0.49.0 のノード初期化](https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/nodes.py)

XFCE の X11 セッションでは、X サーバーと GLX を利用する `xfwm4` が別 PID になり得る。現在の表示系判定には graphics-only、確認済み実行ファイル、所有する表示リスナー、同じ開始時刻が必要。表示に接続したクライアントや compute 兼用 PID はリスナーの本人性を引き継がない。通常ユーザーで同一所有の `/proc/self/exe` を読めること、別プロセスでは `/proc/PID/exe` が Permission denied になり得ることを検証環境で確認した。読み取り可否は実効 UID のほか、dumpability、ptrace 制約、procfs に依存する。GPU 付き Gentoo／XFCE での Xorg または Xwayland の起動形態と GPU 行は GD02 の確認対象に残る。[xfwm4 4.20 GLX](https://github.com/xfce-mirror/xfwm4/blob/xfwm4-4.20.0/src/compositor.c#L1430-L1465) · [proc_pid_exe](https://man7.org/linux/man-pages/man5/proc_pid_exe.5.html) · [proc_pid_fd](https://man7.org/linux/man-pages/man5/proc_pid_fd.5.html)

**再レビュー事項。** 固定版には、他のカスタムコードを実行する前に現在の CUDA コンテキストの来歴を通知する拡張 API がない。NVML はプロセス合計を返し、Torch は自 allocator の範囲しか返さない。従って、採取履歴がなく正の残差がある一般の拡張混在構成は、拡張が GPU を使っていない場合も拒否し得る。この安全条件の維持を提案する。対応範囲を広げるには、ComfyUI 上流からコンテキスト初期化の順序と所有を保証する観測点を得るか、CUDA／allocator 側から既存コンテキストの非モデル領域を正に分類できる観測能力が必要。別プロセスで採ったコンテキストのバイト数や、現在値が安定していることは、自プロセスの割り当ての由来を証明しない。[NVML のプロセス計測](https://docs.nvidia.com/deploy/nvml-api/structnvmlProcessInfo__t.html)

### R02・R03 — 起動前、登録後、送信直前

Generate が起動する場合と hold 付き Unload から再起動する場合は、Lazy の `serve` を起動する直前に、親の RAM・cgroup と対象 GPU を確認し、必要に応じて標準経路で仲介する。起動後は実際の子の cgroup と認証済み状態を確認して同じ入場に戻る。送信直前にも再確認する。既存子が readiness 確認中に終了した場合は、旧世代の GPU 回収を確認してから新世代の起動前判定を行う。共通の入場期限内で、旧キャッシュ回収と追加 allocator 解放はそれぞれ1回まで、対象候補も各1回まで。起動前失敗では `serve` 起動・登録・Load が0件。独立した既存の lifecycle 診断 `ensure_ready()` は未ロード登録を確認する経路で、Generate はその子を使う場合にもロード前判定を適用する。[Runtime の回帰](../tests/test_generate.py)

Bridge が生成する非公開設定のモデルエントリに `ram-reserve-mib=2048` を渡す。両固定版の設定パーサーで、共有フラグのスキップ対象外のモデル固有フラグとしてエンジン引数に残ることを確認した。未計測時には native の `--list-flags` による能力も確認する。固定版の native 引数処理はその値をバイトに変換して native guard に設定する。Managed は `min-free-vram-mib` を指定せず、固定版サーバーの `a.min_free_vram_mib or 0` により実効値は0。非公開エントリに正の値があれば VRAM 下限に加味する。これは別のネイティブ `vram-reserve-mib` 設定と区別する。[0.7.3 設定パーサー](https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/serve/config.py#L330-L389) · [0.8.0 サーバー](https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/server.py) · [native 引数](https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/src/program/cli/arguments.cpp#L310-L319)

GPU は固定版の NVML compute 列挙と可視リストから選び、同版がエンジンに適用する `CUDA_DEVICE_ORDER=PCI_BUS_ID` と選択トークンを、独立した CUDA Driver 列挙プロセスに与える。`cuInit`／`cuDeviceGetUuid_v2` による単一 UUID が NVML の選択と一致した場合だけ進む。プローブは CUDA コンテキストを作らない。ComfyUI の Torch device は実際の UUID で対応させる。途中の NVML 順序・PCI トポロジー変更や UUID の食い違いを拒否する。入力の `FASTEST_FIRST` をそのまま native engine の順序とみなさず、上流が再束縛する契約を確認する。GPU 番号・可視リスト・起動環境は書き換えない。[0.7.3 GPU 選択](https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/src/program/gpu_select.cpp#L350-L391) · [0.8.0 engine／Vision 環境](https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/engine/vision.py#L888-L951)

### R04 — 可視な祖先と予算履歴

`mountinfo` の root だけではホスト祖先まで見えると確認できない。Linux が予約する初期 cgroup namespace の識別情報とルートまで読めるマウントの両方を確認する。namespace 内に見える `/` や subtree mount だけの構成では、隠れた有限祖先より現在の見かけ上の空きが大きい可能性があるため、Managed の入場を拒否する。初期 namespace 内で未委譲の子は、親の `cgroup.subtree_control` と子の `cgroup.controllers` により未適用を確認し、読み取れる全祖先の制約を適用する。委譲済みでファイルが欠ける場合は拒否する。

観測境界と履歴キーには cgroup の階層、マウントのデバイス、パス、inode、hard limit、`memory.high` を含める。有限の `memory.high` に達するまでの残りも安全側の上限に使う。登録後に子の別階層が追加された場合は、共有階層の設定とイベントが変わっていないことを照合し、新しい階層を含む予算を計算する。制約やパス上の実体が変われば、以前の履歴は新しい入場の根拠から外れる。[Linux v5.15 初期 namespace 定義](https://github.com/torvalds/linux/blob/v5.15/include/linux/proc_ns.h) · [cgroup namespace と相対マウント](https://man7.org/linux/man-pages/man7/cgroup_namespaces.7.html)

### R05 — 標準モデルの予算と退避

固定版 ComfyUI の `LoadedModel`、`ModelPatcher`、`ModelPatcherDynamic`、UNet residual block、CLIP attention、VAE encoder、標準 LoRA ローダーで実装の `_bound()`、常駐選択、標準 `free_memory()` と detach を CPU で通す。GPU 常駐量と AIMDO のハードウェア計量だけを fixture で与える。ワークフロー参照を保持したまま常駐を解消できることと、対象外モデルへの退避要求が0件であることを確認した。

標準 LoRA／素の diff・set は、検証できるストレージと backup を見積もって全 detach を選ぶ。任意の変換、hook、書き戻し、別の管理対象とのモジュール・storage 共有は保護する。RAM は別々に複製し得る tensor view を個別に足し、GPU allocator の物理アドレス照合では重複を除く。DynamicVRAM では patch 用を含む6種類の host buffer を計上する。論理 prompt 参照だけでは一律に候補から外さず、保持すべき host pin がある場合や dirty writeback を伴う場合は保護する。native allocator は使用アドレス・requested size・状態を検査し、cudaMallocAsync は標準 pool の使用合計とプロセスの総計で照合する。プール粒度の差や CUDA 上の実行中コピー・AIMDO の実退避量は GD02 で確認する。[固定版の退避](https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/comfy/model_management.py#L892-L935) · [0.49.0 ModelPatcher](https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/comfy/model_patcher.py)

```sh
python -B -m unittest -v tests.test_memory tests.test_generate
python -B -m tests.upstream_memory_models /path/to/ComfyUI
python -B -m tests.upstream_cpu /path/to/ComfyUI
python -B -m tests.upstream_basalt /path/to/Basalt
```

### CI の既存 C17 同期競合

先行 HEAD `30c6c5ca` の push CI の Python 3.12 で、既存 C17 がソケットの権限を `0755` と観測した。ローカルでも先行 HEAD で `0700` を一度観測した。どちらもホストの umask に従った `bind()` 直後の値で、テストの待ち条件は `chmod(0600)` と `listen()` の完了を待っていなかった。テストは既存の import 完了通知を期限付きで読み、その後に従来の権限・接続・拒否のアサーションを実行する。製品の IPC 実装と既存の待機期限は維持した。[失敗ジョブ](https://github.com/un-nyapo/ComfyUI-Basalt/actions/runs/50489075395/job/155787504571) · [IPC 初期化](../basalt_bridge/testing.py)
