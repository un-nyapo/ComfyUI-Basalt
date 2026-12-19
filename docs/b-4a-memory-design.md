# B-4A メモリ仲介と明示制御の詳細設計案

## 1. 確認済みの事実

### 開始点と調査環境

調査日 2026-12-19 UTC。AGENTS.md と基本設計、アーキテクチャ、上流互換性、テスト方針、ロードマップ、Runtime・Memory・Process・Nodes・Types を照合した。指定の開始基準 `464685e5e32bdc69645c8a42a82594a4858a3145` は作業開始時の GitHub の `refs/heads/main` およびクリーンな初期 checkout と一致し、開始基準からの差分は0件。PR #4 は 2026-12-18 18:29:38 UTC に同じコミットで統合され、main の push CI は7/7成功。B-3 Gentoo の正式受入対象は `56f3d0433384285da8c44d6de4d5d8a27847c104`、18/18 PASS、FAIL・保留0。マージコミットと実機受入対象は別の固定点として参照する。[main コミット](https://github.com/un-nyapo/ComfyUI-Basalt/commit/464685e5e32bdc69645c8a42a82594a4858a3145) · [PR #4](https://github.com/un-nyapo/ComfyUI-Basalt/pull/4) · [main CI](https://github.com/un-nyapo/ComfyUI-Basalt/actions/runs/50361016689) · [Gentoo 正式受入](b-3-gentoo-record.md)

| 対象 | 固定点 | B-4A での確認 |
| --- | --- | --- |
| ComfyUI 0.47.0 | [`7f20a415bf002e077efb04698fe8e49bf610a01c`][c47-tree] | ソース、CPU HTTP、Frontend 1.61.13 |
| ComfyUI 0.49.0 | [`48fda4d98b8af6057f294cc2e41f2d1750149455`][c49-tree] | ソース、CPU HTTP、Frontend 1.61.21 |
| Frontend 1.61.13 | [`bbd4f88a9dd8e0f91d7b027d3f44b578b170e560`](https://github.com/Comfy-Org/ComfyUI_frontend/tree/bbd4f88a9dd8e0f91d7b027d3f44b578b170e560) | 配布 wheel、Chromium |
| Frontend 1.61.21 | [`1082394b04f364e9298afc4a00741fff05ecc423`](https://github.com/Comfy-Org/ComfyUI_frontend/tree/1082394b04f364e9298afc4a00741fff05ecc423) | 配布 wheel、Chromium |
| Basalt 0.7.3 | [`7bfd9828d1e3884098b591988b09e1d44c4429a0`][b73-tree] | ソース、上流の模擬エンジン HTTP／Router 試験74件 |
| Basalt 0.8.0 | [`bb70ebecd4fa0a0413aceaa42922f36b3fe810b7`][b80-tree] | ソース、上流の模擬エンジン HTTP／Router 試験75件 |

提示 SHA に checkout し、同名のタグと SHA が異なる場合も提示 SHA を使った。対応下限は ComfyUI 0.47.0、Frontend 1.61.13、Basalt 0.7.3。基準 Bridge の GPU 不要テスト143件が成功した。B-4 の GPU 実機判定は §6 に従う。[CPU 試験と再現手順](b-4a-evidence/README.md)

### A01・A02　ComfyUI のモデルと RAM の受け渡し

| 対象 | 上流で観察した寿命と配置 |
| --- | --- |
| Checkpoint Loader | `CheckpointLoaderSimple` は `comfy.sd.load_checkpoint_guess_config()` でファイルを読み、MODEL（ModelPatcher）、CLIP（tokenizer と encoder／patcher）、VAE（実体と patcher）を返す。それぞれが生存する参照を持つ。MODEL は初期配置の判断で GPU に置かれ、`load_models_gpu(..., force_full_load=True)` に進む場合もある。Loader 実行だけで GPU 使用が始まり得る。[Loader 0.47][c-loaders] · [Checkpoint 0.47][c-checkpoint] |
| UNet／CLIP／Dual CLIP | UNet は `load_diffusion_model()` から patcher を作り、初期配置の判断と `offload_device` に従ってウェイトを構築する。CLIP 系は `load_clip()` でファイルを読み、初期デバイス・offload・実行デバイスを持つ。CPU 指定がある。テキストエンコード時の `load_models_gpu()` と Loader が返す CLIP の寿命は別。複数 encoder の RAM は個別に観測する。[Loader 0.47][c-split] · [UNet 0.47][c-unet] · [CLIP 0.47][c-clip] |
| VAE | `VAELoader` は state dict から VAE を構築する。VAE の `encode/decode` は見積りとともに patcher を `load_models_gpu()` に渡す。CPU 常駐、GPU に載ったウェイト、一時 activation を区別する。[Loader 0.47][c-lora-vae] · [VAE 0.47][c-vae] |
| LoRA | `LoraLoader` は直近の LoRA ファイルをインスタンスに保持し、`load_lora_for_models()` は既存 MODEL と CLIP を clone して patch を登録する。ベースや patch の共有、破棄まで残るバックアップや適用済みウェイトがあり得る。複数 clone の単純なバイト合算は上限としても精度が低い。[Loader 0.47][c-lora-vae] · [patch 0.47][c-lora] |
| CPU offload と pin | 通常の patcher は部分退避または `detach()` で元のウェイトを戻し、CPU などの offload 先へ移す。CPU 側のコピーで RAM が増えることがある。DynamicVRAM は vbar の GPU データ・バックアップと host buffer／pin を別に管理する。pin 登録解除と pinned buffer の破棄は別操作である。[patcher 0.47][c-patcher] · [DynamicVRAM 0.47][c-dynamic] |
| mmap と実行キャッシュ | safetensors は通常 `safe_open` で取得し、AIMDO 経路は storage に mmap の参照とファイル範囲を持つ。`--disable-mmap` のコピーや `--mmap-torch-files` の torch.load 経路もある。マップやストレージ参照が生存したまま clean file page が回収されれば、アクセス時に backing file から page fault／read が起きる。Loader の再実行と、このファイル I/O は別に扱う。ComfyUI 標準キャッシュはノードの出力オブジェクトを保持し、実行中の別参照も独立して生きる。[ファイル読込 0.47][c-mmap] · [キャッシュ 0.47][c-cache-ram] |

上表は固定2版の該当関数を比較した。0.49.0 側の参照箇所は、[Loader][c49-loaders]・[分割 Loader][c49-split]・[モデル構築][c49-sd]・[patcher][c49-patcher]・[ファイル読込][c49-mmap]。両版の `comfy/model_management.py` の差は AMD attention 対象の追加1行で、以下の仲介経路は一致する。[0.47.0][c47-free] · [0.49.0][c49-free]

- `free_memory(memory_required, device, keep_loaded=[], for_dynamic=False, pins_required=0, ram_required=0)` の `memory_required` は**バイト単位の目標空き量**。固定 GPU に登録済みの生きた `LoadedModel` を `keep_loaded` で除外し、offload 済み量、参照数、モデルの大きさで候補を並べる。現在空き（CUDA driver の空き＋Torch の未使用予約領域）との差を部分退避か detach で埋める。部分退避で満たしたモデルは管理表に残る。スマートメモリ無効時は対象デバイスの全退避側に倒れる。`device=None` は全デバイスのモデルを候補として見るが、GPU 退避量が0なので RAM モデル削除の入口にはならない。`for_dynamic=True` は DynamicVRAM 同士のオンデマンド退避用で active の dynamic を実際には降ろさない。別プロセスの Basalt の割当てには使えない。[0.47.0][c47-free] · [0.49.0][c49-free] · [Torch の空き計算][c-get-free]
- `pins_required` は非 dynamic のロードに備える量。0より大きく `for_dynamic=False` のとき `ensure_pin_budget()` と `ensure_pin_registerable()` を呼ぶ。`load_models_gpu()` が非 dynamic のモデルサイズをデバイス別に合算して渡す。前者は上流の RAM 余裕と pinned buffer の回収を、後者は集計した登録容量と上限に応じた登録解除を扱う。候補は現在の ComfyUI 全体から選ばれ、登録側には active 範囲もある。両結果は `free_memory()` から返らない。`ram_required` はシグネチャと診断ログにのみ現れ、指定値による RAM 解放も固定版の呼び出し元も確認できなかった。[0.47.0][c47-pins] · [0.49.0][c49-pins] · [引数と呼び出し 0.47][c47-free] · [0.49][c49-free]
- `soft_empty_cache()` は未使用の Torch allocator 領域等に作用する。生きたテンソル、Loader の参照、CPU ウェイト、ワークフロー出力キャッシュは保持される。CUDA 分岐は synchronize・`torch.cuda.empty_cache()`・IPC collect。Torch 2.12 native allocator の `emptyCache()` は全 device allocator を走査するため、`torch.cuda.device(target)` だけで対象 GPU に閉じる保証は得られない。`free_memory()` 内部もこの経路を呼ぶ。`unload_all_models()` は全 Torch デバイスに大きな目標空きを指定する。ComfyUI の `/free` と worker のフラグには全デバイスの退避や executor reset を行う経路がある。[0.47.0][c47-unload] · [0.49.0][c49-unload] · [Torch 2.12 native allocator](https://github.com/pytorch/pytorch/blob/v2.12.0/c10/cuda/CUDACachingAllocator.cpp#L4424-L4427) · [ComfyUI worker][c-worker]
- 標準の RAM pressure キャッシュでは実行中の `extra_ram_release(target, free_active=False)` が、同じ executor の古いキャッシュを目標の空き RAM まで選択的に回収する。古い ModelPatcher 出力は優先候補になり、削除しても別の強い参照は残る。callback の無い cache mode／実行コンテキストでは0を返す。通常 executor 自身はノード境界で古いエントリ、大きい active 出力、上流の pin、さらなる active 出力の順で圧力に対応し得る。Bridge が利用する候補は既定の `free_active=False` の範囲。目標値と上流の回収見積りは観測結果と区別する。[RAM callback][c-ram-hook] · [executor][c-exec-ram] · [候補と回収][c-cache-ram] · [ComfyUI RAM と cgroup][c-system-ram]

| Basalt の Load／Wake 前の状態 | 安全な扱いと後続再利用 |
| --- | --- |
| Checkpoint／CLIP／VAE が RAM にあり GPU に未常駐 | GPU 退避でこの RAM は減らない。実行中に参照する出力は保持。不要になった過去の outputs は標準 RAM pressure の範囲で回収できる。 |
| 対象 GPU に完全／部分常駐 | 上流の対象デバイス管理で必要分を退避できる構成では CPU への移動を含めて再計測する。GPU 退避前に RAM を確保し、退避後に VRAM と RAM の両方を検査する。生きた patcher と有効なウェイト／backing があれば標準ロードで再配置し、Loader 再実行は不要。 |
| LoRA 適用済み／後続ノードが参照 | 上流の退避が patcher のウェイト実体を切り替えても、clone・patch の定義とワークフロー参照は生存する。後続が同じ仕様・キーでオブジェクトを再利用できる場合は標準再配置・再適用で復帰する。 |
| 前回のキャッシュが残る／メモリ不足 | 古いキャッシュを標準経路が回収し、別参照も消えた場合は次回の cache miss で Loader が実行される。モデルパスやファイル・設定の変更、キャッシュ無効化、ホスト終了も再ロードの条件。mmap の再 page-in は同一オブジェクトでも発生する。非 dynamic delegate や別 GPU 向けの deep clone を新規作成する上流経路は、既存オブジェクトがあっても `cached_patcher_init` からファイルを読み直す。[上流の clone 処理][c-clone] |
| 退避で CPU RAM が圧迫される／必要量が不明 | 一括退避を賭けに使わない。対象と推定上限を限定して先に余裕を検査し、再計測で満たさない場合は Load／Wake を保留して診断する。ワークフロー参照の強制破棄、キャッシュ全消去、システムの `drop_caches` は設計対象外。 |

### A03　現行 ManagedMemory と Auto

B-3 の `ManagedMemory.prepare()` は Linux の `MemAvailable` と cgroup v1/v2 の各祖先の hard limit と使用量の差の最小を使う。目標として冷間ロードは対象の全モデル退避後に最低512 MiB（カード全体がそれ未満なら全容量）、Wake は Sleep 前の所有 GPU 使用量を要求し、前後の利用可能 RAM に8 GiBを要求する。RAM 計測不能は prepare／can_sleep のエラーになる。`Runtime._return_gpu()` は全体 Sleep、状態と所有 GPU を再照合、Unload、停止の順に安全回収を試みる。Sleep／Unload 後の RAM は再検査せず、成功条件は上流状態と所有 GPU 0 MiB。8 GiB と512 MiBは冷間ロードのピークを立証する値ではない。[現行 memory][bridge-memory] · [現行 Runtime][bridge-runtime]

G14 では追跡対象の Basalt の GPU 使用が14,528 MiBから0へ移り、後続の SD1.5 が生成できた。ホスト全体の `MemAvailable` は約52.9／40.4／27.1 GiB（前／中／後）だった。この推移には ComfyUI、Basalt、ファイルキャッシュ、その他プロセスが寄与し得る。差分を Basalt の RAM／Sleep 移送量として利用できず、後続 MOSS Image の必要量も示さない。[G14 証跡](b-3-gentoo-record.md#動作と-gpu-の判定)

| 操作 | 固定版で観察したリソース契約 |
| --- | --- |
| Load | Python 側はモデル設定の `min_free_vram_mib` を使う場合があり、Vision 側を先に起動してからエンジンを起動する。native 側にも `--ram-reserve-mib` とホスト／cgroup の RAM budget がある。既存のマップやキャッシュ状態、モデル、Context、KV、projector、backend でピークは変わる。HTTP から共通の Load 必要 RAM 数値は得られない。[Load][b73-load] · [native RAM budget][b73-native] · [Memory floors][b73-floors] |
| Wake | driver で保存した GPU 状態の復元と expert cache の補充。保存量ベースの GPU ごとの空きチェックがある。既に RAM にある保存状態に加え、復帰中に必要な一時領域と Vision 再起動・失敗時の再ロードも起こり得る。安定した必要 RAM 値は得られない。[Wake と VRAM][b73-wake] · [engine control][b73-engine] |
| Sleep | エンジンに SLEEP を送り expert cache を縮めた後で RAM guard、CUDA driver で残りの GPU 状態をホストへ退避。上流 Python guard はその時点のエンジン VRAM 観測（代替は対象カード使用量）とホスト `MemAvailable` を比較し、8,192 MiBを残す。VRAM が観測できないとき guard が通る場合がある。Sleep 前の所有 VRAM は Bridge の保守的な入力候補だが、RAM のピーク値の保証には使えない。[guard][b73-ram] · [engine control][b73-engine] |
| Unload | エンジンを終了し、Sleep hold 中は復帰せず discard する。Vision 子の停止経路もある。サーバー、登録・tokenizer、設定、ディスク由来 cache 等が残り得る。新規の大きな GPU→RAM 移送を要求しない経路だが、解放量・RAM 回復の下限を API は保証しない。[Unload][b73-unload] · [discard][b73-discard] · [Vision][b73-vision] |
| Shutdown | 既存の所有プロセス停止経路でエンジン・Vision・サーバーを回収する。プロセス固有の資源と file cache の OS 側残留を区別する。システム全体の空き RAM の増加量とは独立に、対象世代・リスナー・子孫・GPU の回収を検証する。[server SIGTERM][b73-stop] · [Bridge プロセス所有][bridge-process] |

### A04　Basalt の制御契約

次表の分岐は 0.7.3 と 0.8.0 の該当箇所を照合した。HTTP・Router・Service・engine の上流 fixture で確認した振る舞いと、ネイティブ GPU 観測は区別する。[handler 0.7.3][b73-http] · [0.8.0][b80-http] · [Router 0.7.3][b73-router] · [0.8.0][b80-router] · [Service 0.8.0][b80-service] · [engine 0.8.0][b80-engine] · [CPU 試験](b-4a-evidence/README.md)

| 要求／観測 | 固定2版の契約 |
| --- | --- |
| `POST /sleep {}` | 稼働中の対象全体を Sleep し、`external_sleep=true` の間は Chat／Load の自動復帰を抑止する。成功 `200 {"status":"asleep"}`。保持中の再 Sleep はエンジンの再 Sleep なし。未ロード `503 not loaded`、busy `409 busy`、RAM不足 `503 no ram`（利用量、退避量、余裕が取れる場合は付随）、非対応 `501 unsupported`。その他の失敗は 503 等になり、Vision 側が失敗しても hold が残るケースがある。 |
| `POST /sleep {"model":...}` | モデル別。アイドル Sleep 同様に次回要求で自動復帰できる。全体 hold と競合すると busy。複数モデル・pool の部分成功は全体成功の証明にならない。Managed の B-4 は単一登録、全体 Sleep を選ぶ。 |
| `POST /wake {}` と `POST /v1/load {"model":...}` | Wake は hold を意識して解除し `200 awake` に進む。失敗時は hold を戻す。通常 Load は選択モデルを利用可能にし `200 loaded` と状態を返す。hold 中は通常 Load／Chat が拒否される。hold なしのモデル別 Sleep からは Load が復帰を起こせる。Wake はケースにより新規エンジンを起動し得るため、未ロード時の no-op として呼ばない。 |
| `POST /v1/unload {"model":...}` | 通常は `200 unloaded`、すでにエンジンがなければ `200 not loaded`。既知の ID 指定を使用する。未知 ID は上流の登録待ち／ルーティングも介し得るため、Bridge が事前に登録を確認する。busy は 409、非対応結果は 200 でも `unsupported` があり得る。旧 `/unload` の応答は status のみ。結果の文字列と再照会を両方判定する。 |
| 全体 Sleep 後の Unload | 上流は sleeping child を discard し Wake 0件。`external_sleep` が残る。`unloaded + hold` を正常な Unload 終端にできるが、次回 Generate では現行の所有世代を確認して停止・再起動する経路を使う。 |
| 期限超過／通信断 | HTTP client が離脱しても上流の Sleep／Wake が完了する fixture がある。同じ操作を暗黙に再送する前提を置けない。認証付き `/health`、`/v1/status`、`/v1/models`、所有プロセス／GPU を期限付きで再確認する。 |
| Shutdown | Bridge の監督された所有世代への既存停止。SIGTERM で通常終了、必要時は既存の pidfd ベースの回収に進む。空の Runtime でサーバーを新規に起動する理由はない。 |

### A05・A06　実 ComfyUI の CPU 検証とキャッシュ

- V3 `fingerprint_inputs` はキャッシュ署名の評価で呼ばれる。リンク値を読まず、同じノードの評価が prompt 内で再利用される。`NaN` を返すと次の prompt でそのノードと子孫の署名が変わる。上流の署名は変わらない。未到達ノードが署名評価に含まれても、制御は `execute()` にのみ置くため、到達しない操作は発生しない。[固定版の fingerprint][c-fingerprint] · [キャッシュ署名][c-cache-key] · [実行キャッシュ][c-execute]
- `NOT_IDEMPOTENT` は既定の入力署名でノード ID を含める宣言で、同一 inputs の別 ID のキャッシュ共有を避ける。同じ ID の再実行は fingerprint で決まる。`OUTPUT_NODE` は実行の根になる目印。既定では同じ根がキャッシュに載る。`--force-output-rerun` は該当する非 API Output Node に限って cache hit でも再実行し、依存元は通常どおりキャッシュを使う。部分実行は `partial_execution_targets` に含まれる Output Node を根にする。passthrough を含む経路の根を選ぶと制御も到達する。[固定版の V3 schema][c-schema] · [Output と部分実行][c-partial] · [キャッシュヒットと例外][c-execute]
- MatchType は両固定版に存在し、Frontend は入力ソケットに許容型の union を維持し、接続したリンクと対応する出力型を具体化する。[Frontend 1.61.13][f13-match] · [Frontend 1.61.21][f21-match]Backend の型検証は入出力どちらかが MatchType なら即時成功として扱う。手書き API は GUI と同じ厳密な型一致を保証できない。CPU fixture は画像を STRING sink へつなぐ API を prompt 検証が受理し、値を確認する sink 実行で失敗するところまで観測した。成功時は V3 の input list と output list で要素を個別に変換せず透過できる。[MatchType スキーマ][c-match] · [Backend 型検証][c-validate] · [list mapping と連結][c-lists]

固定2版において、既存 BasaltGenerate に試験用 Control を追加して3回 prompt を投入し、模擬 Chat は計1回、Control は2回、後続の保存テキストは一致した。Memory Control と Keep の新しい操作自体は試験用カウンタを使用し、製品 Runtime の新しい経路は B-4B／C で検証する。[固定2版の CPU・GUI 試験](b-4a-evidence/README.md)

### A07　現行 Runtime の責務と再利用キー

`_generate_transaction()` の排他・割り込み・世代確認、`_managed_client()` の接続ごとの所有 listener 照合と認証、`_idle()` のモデル識別と busy 確認、`stop()` と `_stop_gpu_owner()` の停止／回収、`cache_available()` の不明状態の抑止を共通経路として使える。判断の単位はリスナーだけでなく、監督下の OwnedProcess、PID／起動時刻とその世代、物理 GPU UUID の組。既存 Generate は設定・モデルの再読込比較と、構築後の `LaunchPlan` の比較を行う。製品実装では Memory Policy が更新されたときにワークフローとして評価されることと、同じサーバー／実効構成の再利用とを両立させる。既存の出力順と型、Vision／B-3 Batch／Messages、External の再送禁止と非干渉は受入で継続確認する。[Runtime][bridge-runtime] · [process][bridge-process] · [V3 nodes][bridge-nodes] · [ModelSpec][bridge-types]

## 2. 技術的に成立すると判断した設計

### Memory Policy と実行単位

- Model Loader の Managed スキーマに省略可能な `memory_policy` を追加し、旧 GUI／API の省略値を Auto とする。ModelSpec に生成時方針を渡し、設定ファイル、Profile、Basalt 設定、LaunchPlan、実効ロード構成のキーとは独立に扱う。Loader の input 変更は ComfyUI 署名に入り、標準キャッシュで下流 Generate が再評価される。変更のある初回に再推論が起こり得ることを説明する。同じ実効ロード構成なら既存サーバーを再利用する。External UI では表示せず、API で明示した Managed 専用値は検証時に拒否する案。既存の External 推論による上流の自動ロードは従来どおり。
- 正常終了時の方針は Auto、Keep、Sleep、Unload。Keep は所有確認済みの Awake を維持する。Sleep と Unload は指定された解放の確認後に出力する。Batch Generate はフレーム間に解放せず、論理バッチ全体で1回。外側 ComfyUI list mapping が複数の Generate／Batch Generate 呼び出しに展開されると、それぞれが独立したトランザクションになる。
- 例外、停止要求、割り込み、無効な応答、構成不一致では Keep を含む方針の成功経路より既存のアイドル確認・解放・必要時停止を優先する。ユーザーの再キューまで不確定な Chat を再送しない。Batch の中間結果も後処理完了まで公開しない。解放を要する操作で確認が得られなければ出力を抑止し、次の使用を制限する。

### A02・A03　Load／Wake 前の仲介と Auto の判断

1. Runtime の直列ゲート内で、操作、対象の物理 GPU UUID、Auto の入力として使うメモリ観測、制約のある cgroup を決定する。RAM の有効空きを `min(ホスト MemAvailable, 有限な各祖先の max−current)` として保守的に測る。v1 の階層／無制限値、v2 の `memory.high`、cgroup namespace・mount root と権限を区別する。`high` は throttling の別指標として記録し、運用の保守閾値に利用できる。既存の子が異なる cgroup にいるときは子側の祖先も検査し、共通の制約を重複加算しない。共有していない圧力上限や不明な所属を無制限として扱わない。回収可能な file cache を差し引く上流の `virtual_memory_available()` と Bridge の raw headroom を区別する。
2. 冷間 Load と Wake を別予算にする。冷間 Load は RAM と VRAM の追加ピーク、Wake は保存状態の復元＋expert cache／Vision＋一時領域を考慮する。明示 Wake が再ロードに進む上流経路を踏まえ、Wake の事前判定には冷間ロードへのフォールバックも含めた余裕を求めるか、未確認なら Wake を保留する。入力は構成・物理 GPU と対応した単独測定のピーク、およびマシンの保守設定。測定キーにはモデルの実体、エンジン、Vision、Context／KV、バックエンド等を含める。古い B-3 の Wake 値は参考推定に限る。未知の冷間ロードは既存の一般利用を考慮し、低負荷での保守的な既定条件下の計測を許す案と、事前プロファイルを必須とする厳格運用を §4 で選ぶ。高負荷・空き不足・読み取り不能・実機受入では未計測の大規模モデルを試しにロードしない。
3. ドライバが示す対象 GPU 空きで足りる場合は ComfyUI の GPU モデルに触れない。不足時は保護中のグラフ参照や pin を直接変えず、上流の `extra_ram_release(目標バイト, free_active=False)` の適用可否を先に判定する。標準 callback が利用でき、古いキャッシュを対象とする条件で、必要時に1回要求して再計測する。callback は同期呼び出しのため、開始前と復帰後に期限と中断を確認する。別 GPU のモデルへの参照が落ち得るため、複数 GPU が可視の場合は Bridge からこの callback を呼ばず、ComfyUI の通常管理に委ねる。実際の有効空きを用いる。cache mode が非対応、標準 callback が0、cgroup の raw headroom が回復しない場合は、強制的な回収へ広げない。直接の `free_pins` は初版の仲介から外す。通常の executor の pin 管理と、上流の detach に付随した pin 回収を利用する。
4. 通常 patcher の退避中に増える RAM を見込んでから対象を退避する。`free_memory()` は内部でも全 CUDA allocator に作用し得るため、同じ ComfyUI プロセスから対象の CUDA GPU だけが可視で、マップと構成を確認できた場合を仲介の対応範囲とする。複数可視、未知 backend、同 UUID を一意に確定できない場合は VRAM が既に十分なときだけ先へ進み、退避が必要なら診断して中止する。対象 GPU が ComfyUI から不可視なら外部 GPU へ働きかけず、対象の可観測な空きのみ使う。AMD／MPS／MIG の新規対応は別の判断とする。退避が安全と判定できる場合は `free_memory(goal_bytes, target_device)` を使い、全モデルの退避を既定にしない。Torch が自プロセス内で再利用できる空きと Basalt が使えるドライバ空きとの差を測定し、必要時に同じ可視範囲で allocator flush と再観測を行う。スマートメモリが無効な構成は全退避分の予算を立証できるときだけ呼び出す。現行の全退避目標と512 MiB下限は見直し対象。
5. 退避直前・直後にホストと cgroup の RAM、ドライバの VRAM、可能な場合は圧力指標を再取得する。部分退避で不足した場合は、残りの安全な CPU 予算を立証できる範囲の追加退避に限る。下限を満たさない場合は POST 前に拒否し、RAM／VRAM の不足と再実行条件を表示する。状態の変化による TOCTOU は残るため、事前判定は同一プロセス・標準直列運用での保守的な入場判定として明示する。上流の負荷拒否や失敗後は現行どおり状態再照会・安全回収へ進む。

Auto は次の順で判定する。Sleep 前の有効空きが `Sleep 追加 RAM の保守推定 + 戻した後に残す RAM floor` 以上なら、上流の guard とあわせて全体 Sleep を試す。暫定の保守推定は Sleep 前の所有 GPU 使用量に計測・一時領域の余裕を加え、実機ピークで妥当性を確認する。Vision とエンジンの所有使用量を同一 UUID で観測する。floor は最小安全余裕と運用者が選ぶ後続作業用余裕の大きい方。上流 guard の8 GiBは Keep／Sleep 後の画像処理を保証する数値として使わない。

- Sleep の確認後に、状態、対象世代の所有 GPU 0 MiB、RAM floor の順に確認する。Sleep 不可、予算上不足、確認時に floor 未達、または RAM が観測不能なら、整合した所有状態を確認して Unload を試す。状態不明の間は再照会を挟む。`Unload` 完了後も RAM を再検査する。予約した floor が必要で不足なら、所有 Shutdown を実行して再検査する。まだ不足・不明なら、必要な保証を得られたかに応じ §4 の扱いに従う。
- 明示 Sleep は同じ安全事前判定を使用する。指定された Sleep を実行できなければ操作失敗を返し、解放の安全回復が必要な場合は Unload／Shutdown の結果を別に記録する。明示 Unload は指定モデルの終了と所有 GPU の確認を主条件とする。RAM floor はプロセス回収と別の観測。明示 Shutdown は子孫、リスナー、GPU の回収を確認する。観測不能を0 MiBに置き換えない。
- マシン設定候補は最小 RAM 余裕、Sleep 後に残す RAM、未計測構成への保守方針、必要に応じた冷間／Wake 観測値。ワークフローに機種固有の値を埋め込まず、Basalt の構成キーにも入れない。後続の画像グラフの RAM ピーク、アロケータ、ページの再常駐、他プロセスの同時割り当てには一般的な予約手段がない。観測した時点の有効空きと所有 GPU の返却を保証範囲とし、後続処理成功は各実機ケースで確認する。

### A04・A07　Memory Control の状態遷移

操作は現在の ComfyUI が保持する Managed の1世代。ノードは Runtime に1要求を渡し、Runtime のキューと取消しに登録する。未起動の no-op で子も外部接続も作らず、既存の停止／起動競合を先に解消する。HTTP は認証付きで owned listener に固定し、送信前と応答後に世代を再確認する。所有を確認できない状態に OS シグナルを送らず、所有が確認済みの子の回復に既存経路を用いる。

| 状態 | Sleep | Unload | Shutdown |
| --- | --- | --- | --- |
| 未起動・回収完了 | 成功 no-op、HTTP 0 | 成功 no-op、HTTP 0 | 成功 no-op、HTTP 0 |
| Awake、所有かつ idle | RAM を確認し全体 Sleep、`asleep + hold + GPU0` を確認 | 登録 ID 指定で Unload、`unloaded + GPU0` を確認 | 既存の所有停止・回収 |
| Asleep | hold、GPU 0、RAM を確認済みなら no-op。モデル別 Sleep で hold が無い場合は全体 hold を確立する | 復帰させず所有モデルを Unload、GPU0。hold は残り得る | 復帰させず所有プロセスを回収 |
| Unloaded | 未ロード状態と GPU0 を証明して no-op | 未ロード状態と GPU0 を証明して no-op。競合で上流が `200 not loaded` を返した場合も再照会して同じ終端を確認 | サーバーが残る場合は所有停止 |
| Busy／停止中 | 期限付き待機と中断確認。変更未着手で安全なら理由付き busy として終了 | 同左 | 既存の stop と同じ取消し・待機・回収規則 |
| 期限・通信断・状態矛盾 | 同じ世代を再観測し、要求した終端を証明できれば再照会で確認した成功として記録。失敗応答済みの操作は後の回復結果と区別。状態不明時は再送を省き安全回復へ | 同左。別操作で回復しても Unload 成功には計上しない | リスナーの消滅に加え、監督・所有子孫・対象 GPU を回収できた場合に成功 |

- `used()` の session PID 追跡は Vision 起動前後と停止前にも行う。既知の PID は開始時刻・世代も併用して再利用を区別し、所有が確かめられない GPU 行や他 UUID への割当てを解放済みに読み替えない。GPU 解放を確認できなければ故障状態を記録し、既存の `cache_available()` を経由した Loader／Generate 祖先のキャッシュ制限を維持する。必要なら未確認発生を世代に結びつけ、回復後に古い署名が誤って復活するか B-4B で検証する。正常な Sleep／Unload／Shutdown は正常な過去の推論値自体を無効化しない。
- ログとエラーは requested operation、確認経路、回復結果、世代、対象 GPU、RAM／VRAM の観測理由を記録する。本文・画像・鍵は含めない。状態可観測な範囲で busy／RAM／unsupported／transport／unverified を区別する。明示操作が失敗したとき、安全回復の結果が成功でも passthrough を公開しない。
- External には管理操作も起動も行わない。ノード実行時のモード確認で理由付き拒否。制御リクエストは0件、既存サーバー設定も維持する。既存の検証済み read／Chat の経路はそのまま使う。

### A05・A06・A08　公開ノード、配線と Keep

1. 一種類の `Basalt Memory Control` を、初版は必須の型付き入力と出力を持つ依存ノードにする。操作は Sleep／Unload／Shutdown、Wake は Generate 内部で実施する。候補の初期型は STRING、IMAGE、BASALT_MESSAGES。V3 `is_input_list=True` と `is_output_list=True` で受け渡しをする。ノード1回につき操作1回、全要素を同じ順序で返す。テンソルの B 軸は分割せず、標準 list の複数要素と区別する。入力 list の中に含まれる Messages のターン列も展開しない。空 list が到達する場合は配線の型を確認できる条件で1回処理し、空 list を返す案。操作選択は単一値として検証する。
2. `fingerprint_inputs` は `NaN` を返すだけにする。上流 Generate の有効なキャッシュを保持し、同一 Control を複数の下流が使うときは、その prompt で1回だけ実行。別の Control では各1回。順序が必要なら直列リンクにする。結果が no-op でも到達した prompt では再評価し、後続キャッシュは署名変更を受ける。たとえば Control の後ろの画像 sampler は再実行され得るため、必要な依存経路だけに挿入する。通常の Auto ワークフローの Generate、Loader、後続のキャッシュ契約に一律の nonce を追加しない。
3. MatchType は GUI に型照合を委ねる。製品では操作前に値の型と list 全要素を検証し、少なくとも入力の未接続・異種型・raw API の許容外入力を拒否する。手書き API の下流まで厳密な静的型一致を要求する場合は、型選択の固定ソケット方式や型別ノードが候補。固定ソケットは単一ノードに収められるがポート選択が必要で、型別ノードは公開ノード1種類の方針変更を要する。任意グラフの走査で強制的に制御を挿入する方式は採用しない。Backend 型保証の選択は §4。
4. Keep を使ったとき、次に実行される Basalt 無関係グラフ、あるいは Control を迂回する部分実行には暗黙の返却機会がない。過去の Keep 推論をキャッシュで使う Generate も `execute()` を通らず、方針を再適用しない。使う条件は、同じ GPU を他処理が要求する前に明示解放を実行するか、対象プロセスが別 GPU を使う運用。後続の画像ノードが有効な依存として Control の出力を消費することを確認する。例として Generate の text → Control (Unload) → CLIP Text Encode を接続できるが、独立した Checkpoint Loader、VAE、別の出力根の実行開始までは順序付けない。最初の GPU 利用が別の枝で始まる場合は、前の prompt で制御と確認まで終えて、後続を別 prompt として直列にキューする。GUI の部分実行では目的の出力根が Control に到達することを確かめる。標準の分岐、キャッシュ、直列実行の範囲で保証し、ComfyUI パッチ、独自監視スレッド、全グラフ書き換えを前提としない。

## 3. 追加検証が必要な事項

- OS／CUDA の実測。単独 Load、Wake、Sleep、Unload、Shutdown のピークと安定後の値、両プロセスの cgroup、物理 GPU ごとの観測、Vision の子、復帰失敗と再ロードの実経路を B-4D で採る。CPU の mocked pin／cache と HTTP の確認範囲に native の退避量・プロセス回収性能は含まれない。
- 部分・全退避の RAM 増分と、CPU に生存するモデル、LoRA clone、ファイル再読込の要否を実際の複数モデルで確認する。複数 GPU 可視状態で非対象モデルと allocator への影響を追加確認するまでは、既に空きがある場合の無操作経路に限る。
- 監督喪失／PID 再利用／GPU テレメトリ欠落／途中失敗の競合を Bridge fixture で検証し、外側 list と Vision を含めて操作回数・出力抑止・キャッシュ制限を照合する。生の API 入力検証、旧保存ワークフロー、部分実行と実際の Memory Control は B-4C で再検証する。
- MOSS Image の対応する配布物・モデル群・ワークフローと入力サイズを実機で固定し、冷間・温間のピークと、Load より前にモデルを配置した両方向の切替を採取する。Cloud 側には Gentoo 実機の B-4 証跡がない。

## 4. ユーザーの仕様判断が必要な事項

| 選択 | 推奨案と影響 |
| --- | --- |
| 機械別 RAM floor と未計測ロード | 既定は上流8 GiB guard以上の保守的な floor とし、機械側で引き上げられる設定を設ける。未計測ロードは十分な余裕のある既存構成に限定して初回計測を許可する案と、プロファイル必須の厳格モードを比較する。具体的な既定マージン、見積りの保管単位、設定キーは B-4D 観測を反映して確定する。MOSS 専用の既定値は置かない。 |
| Auto の最終 RAM 不足／観測不能 | 所有 GPU 返却と有効空きを確認し、利用者が設定した厳格 floor は所有 Shutdown 後にも未達ならエラーにする案。未設定の既定動作については、GPU 返却を証明できたときに警告と出力を許す案と、RAM 安全のため出力を止める案がある。厳格試験では出力を抑止する。未解放の可能性が残る場合はいずれの案でも出力抑止。 |
| MatchType と API 型保証 | GUI での型付き passthrough と API での実値検査を採用する案。API 側で下流まで静的保証が必要なら、固定型を選ぶソケット方式を優先。型別公開ノードは最後の代替。空 list で操作する方針も CPU 結果を踏まえ承認対象とする。 |
| 一種類のノードで制御だけ実行する必要性 | まずデータ依存付きの非 Output Node を採用し、到達性を配線で明示する案。単独操作が必要なら同じノードの専用モードを検討する。Output Node 化だけでは再実行は保証されず、未接続の実行根や部分実行の体験も変わる。GUI に見える操作は Sleep／Unload／Shutdown の3種類を維持する。 |
| External の明示 Auto 値 | External の旧入力の省略を受け入れ、明示した `memory_policy` は値を問わず拒否する案。Managed のまま保存した Auto グラフを External に持ち込む互換性を重視するなら、明示 Auto だけを無制御の既定として受理できる。いずれも制御 POST／OS 操作／設定変更は0。 |

## 5. B-4B 以降の実装計画

| 工程 | 変更と工程終了条件 |
| --- | --- |
| B-4A | 固定版調査と CPU 試験、仕様選択肢、実機受入の設計を本 PR に格納。ChatGPT レビューとユーザー承認で設計を確定。 |
| B-4B | Integration の観測と限定的な RAM／VRAM 仲介、Runtime 排他内の制御、明示操作と安全回復の結果分離、Auto の再確認を追加。GPU 不要 fixture に下記 B01〜B05 を組み込み、レビュー承認を得る。 |
| B-4C | Loader の生成時方針、単一の Memory Control、型・list・キャッシュの結合。C01〜C04 と既存互換性を固定2版で再確認し、工程承認を得る。 |
| B-4D | Gentoo の基礎。SD1.5 と既存 Basalt／Vision で観測と中止条件、部分退避、明示操作、回復・終了を確認。測定手順と B-4E の閾値を承認。 |
| B-4E | 固定した MOSS で単独測定から双方向の正式受入まで実施。各 M 項目の記録をレビューし、ユーザーが判定。 |

## 6. 受入条件

### GPU 不要と互換性のゲート

| ID | 合格条件 |
| --- | --- |
| B01 | cgroup v1/v2、祖先／親子、十分／不足／測定不能／退避前後の悪化を数値 fixture で再現。Load と Wake の個別予算、RAM pressure callback 不在、別 GPU を触らない拒否、UUID が一致するデバイスの選択、実測後の判断を確認。 |
| B02 | Sleep 前後の RAM、VRAM の再確認と Unload／Shutdown の代替。意図した操作、確認した上流状態、回復結果の区別。busy／no ram／unsupported／lost reply、既未ロード、hold 残存、no-op、期限のケースを検証。 |
| B03 | 認証・リスナー本人性、子の世代変更、停止競合、中断、Vision 追跡を確認。不明時の出力0、キャッシュの安全な利用制限、Chat の暗黙の再送0、External の制御 POST・プロセス操作・設定変更0。 |
| B04 | Managed の Auto／Keep／Sleep／Unload、論理 Batch 1回、失敗時に既存回復を選択。実効設定同値で再起動0、明示操作の未起動時に起動0、Sleep→Unload→Generate の再開確認。 |
| B05 | `python -B -m unittest discover -v` と固定 Basalt の fixture、固定版 ComfyUI の CPU・CI を通し、B-1〜B-3 の受入基準を追跡。 |
| C01 | 旧ノード ID、入出力型・順序、旧 GUI／API、既定 Auto、Vision、Batch、Messages を維持。External の表示と受理範囲を承認仕様に一致させる。 |
| C02 | STRING、IMAGE、BASALT_MESSAGES と標準 list の保存・再読込、API、空 list、異種 list や非対応値の処理。IMAGE バッチの B 軸、値・順序・件数、同一入力参照を維持する。 |
| C03 | 再評価、no-op、重複参照、複数 Control、到達不能／部分実行、変更前後の署名と Chat 呼び出し数を固定2版で照合。入力固定・後続変更の通常 Auto で不要な Chat は0件。 |
| C04 | Keep をキャッシュしたときの残留を再現し、Control を経由して所有インスタンスを解放できることを確認する。操作失敗時に downstream へ渡す値は0。 |

### A09　Gentoo での基礎と MOSS 双方向切替

実機固定条件は Ryzen 9 5950X、RTX 5070 Ti 16 GB、RAM 約64 GiB、swap なし、ComfyUI 0.47.0／Frontend 1.61.13、Basalt 0.7.3、Qwen4-35B-A3B-Unbound NVFP4、Context 8192、KV int8。本体 SHA と CUDA ドライバー・PyTorch、モデル／Projector／設定・ワークフローのリビジョンを採取する。同じ ComfyUI PID と起動時刻、同じ物理 GPU UUID、標準の同時実行数1を確認し、各ケースでは明示した依存または別 prompt の完了確認で順序を固定する。同じ入力で実処理がキャッシュ省略されるケースはキャッシュ試験に分け、実ロードを要するケースは一致した fixture と記録でキャッシュ有無を確認する。

| 順序／ID | 実施条件と合格 |
| --- | --- |
| D01 基礎・単独測定 | Basalt と SD1.5 を個別に確認し、Basalt の cold Load、warm Wake、Vision、Sleep、Unload、Shutdown の前／中ピーク／終端を取得。所有 GPU、cgroup、PSS／RSS、コマンド回数を照合する。GPU を使うプロセスと CPU 残留を識別する。 |
| D02 基礎切替 | SD1.5 からも Basalt からも開始し、Load 前の RAM-only と GPU 常駐、既存モデルの再利用、Sleep→Unload、Keep→明示操作、中断後の回復を安全な空き条件で確認。再起動・再 Load の有無を記録。 |
| D03 回収 | Vision／Batch の途中失敗・停止および通常停止の回収を再確認。所有の子孫・listen・対象 GPU を確認。中断で最初の失敗と回復を区別し、出力抑止を照合する。SD1.5 の結果は基礎判定に用いる。 |
| M01 MOSS 単独 | 承認対象の MOSS 構成について、最小の既知正常入力から冷間／温間を分けて測定。Checkpoint／encoder／VAE・各段のロード、patcher・参照・GPU 配置とピークを識別。少なくとも安定した反復を収録し、安全 floor と VRAM 条件を固定してから結合試験へ進む。 |
| M02 Unload | `Basalt → MOSS → Basalt` と `MOSS → Basalt → MOSS` の両方。前半が GPU を明示的に解放または安全に退避してから後半が入場。3段すべて所定の処理・保存が成功し、GPU UUID、状態、ピーク、実際の POST、再ロード、後続画像を照合。 |
| M03 事前ロード | 最初の Basalt 推論より先に MOSS の CHECKPOINT 相当／UNet・CLIP／複数 encoder・VAE を RAM に置くケースと、実際に GPU 完全／部分常駐させるケース。手元で対応する LoRA の場合は適用済み clone を追加し、別モデル／前回キャッシュも含める。後続が同じオブジェクトを引くケースと、標準回収で Loader 再実行が起こるケースを区別して記録。固定ワークフローに存在しない部品は実物の構成と理由を記録し、基礎試験で対応経路を確認する。 |
| M04 Sleep | M02〜M03 の両方向を全体 Sleep と Generate の自動 Wake で確認。RAM floor の事前・事後を満たす場合のみ。hold と所有 GPU 0、Wake 後の世代／子エンジン、再ロードの有無を照合。RAM 余裕が基準未達なら Sleep は未実施として扱い、Unload 成功を Sleep 合格に算入しない。 |
| M05 Auto | 両方向・事前ロードで再実施。事前観測が Sleep を許すケースでは Sleep と事後確認、保守閾値が許さない安全なケースでは Unload への選択を確認する。RAM 不足の強制注入は CPU fixture に限る。安全な既存負荷で成立しない実機条件には保留理由と再現条件を記録。 |

各操作前に CPU と GPU の予算を照合し、確認できない値、所有照合の不一致、観測限界、想定外の別プロセス、直近のメモリ圧力イベント、前工程で決めた floor 不足があれば次のロードをキューしない。進行中に予算割れが観測された場合は新規操作を中止し、既存の中断と所有回収の経路を使う。意図的な OOM、ページキャッシュの全破棄、swap の追加、他ユーザーのプロセスへの介入は試験条件に含めない。

各試行の前／直前／最中（取得可能なピーク）／直後／安定後を単調時計の操作 ID とともに保存する。GPU UUID と所有 PID／起動時刻、NVIDIA の driver free と process usage、`MemAvailable`、`memory.current/max/high/stat/events` または v1 代替、PSS／RSS の anon・file・shmem・locked、モデル配置、ComfyUI の cache hit と Loader count、Baseline・Load／Wake／Sleep／Unload／Shutdown 数、出力と診断、中止理由を記録。PSS／RSS やページキャッシュの揺れ、短時間サンプリングで取り逃がした peaks は明示する。鍵・ユーザー入力・個人パスを除いた証跡と PASS／FAIL／保留／未実施の個別判定を返す。[既存の記録方針](testing.md#記録する証跡)

## 7. 実装開始可否

B-4A は設計レビューに進める。固定点のメモリ管理と制御経路、CPU で確認した ComfyUI 結合を土台に、§4 の選択と ChatGPT のレビューを経てユーザーが承認した時点で B-4B 着手可。B-4A では製品の実装と Gentoo の正式受入には着手していない。

[c47-tree]: https://github.com/Comfy-Org/ComfyUI/tree/7f20a415bf002e077efb04698fe8e49bf610a01c
[c49-tree]: https://github.com/Comfy-Org/ComfyUI/tree/48fda4d98b8af6057f294cc2e41f2d1750149455
[b73-tree]: https://github.com/jesdga95/basalt/tree/7bfd9828d1e3884098b591988b09e1d44c4429a0
[b80-tree]: https://github.com/jesdga95/basalt/tree/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7
[c-loaders]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/nodes.py#L603-L643
[c-checkpoint]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/comfy/sd.py#L2318-L2334
[c-split]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/nodes.py#L992-L1075
[c-unet]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/comfy/sd.py#L2490-L2594
[c-clip]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/comfy/sd.py#L247-L315
[c-lora-vae]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/nodes.py#L714-L876
[c-vae]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/comfy/sd.py#L1372-L1390
[c-lora]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/comfy/sd.py#L116-L153
[c-patcher]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/comfy/model_patcher.py#L1157-L1333
[c-dynamic]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/comfy/model_patcher.py#L2129-L2240
[c-clone]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/comfy/model_patcher.py#L428-L530
[c-mmap]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/comfy/utils.py#L131-L226
[c49-mmap]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/comfy/utils.py#L131-L226
[c49-loaders]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/nodes.py#L603-L876
[c49-split]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/nodes.py#L992-L1075
[c49-sd]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/comfy/sd.py#L2318-L2594
[c49-patcher]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/comfy/model_patcher.py#L2129-L2240
[c-cache-ram]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/comfy_execution/caching.py#L564-L661
[c47-free]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/comfy/model_management.py#L892-L1015
[c49-free]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/comfy/model_management.py#L892-L1015
[c47-pins]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/comfy/model_management.py#L663-L769
[c49-pins]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/comfy/model_management.py#L663-L769
[c-get-free]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/comfy/model_management.py#L1930-L1970
[c47-unload]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/comfy/model_management.py#L2247-L2267
[c49-unload]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/comfy/model_management.py#L2247-L2267
[c-worker]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/main.py#L450-L467
[c-ram-hook]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/comfy/memory_management.py#L239-L251
[c-exec-ram]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/execution.py#L904-L921
[c-system-ram]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/comfy/system_memory.py#L102-L128
[c-fingerprint]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/execution.py#L73-L106
[c-cache-key]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/comfy_execution/caching.py#L103-L148
[c-execute]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/execution.py#L440-L473
[c-schema]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/comfy_api/latest/_io.py#L1863-L1898
[c-partial]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/execution.py#L1293-L1304
[c-match]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/comfy_api/latest/_io.py#L1025-L1069
[c-validate]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/comfy_execution/validation.py#L213-L229
[c-lists]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/execution.py#L253-L351
[f13-match]: https://github.com/Comfy-Org/ComfyUI_frontend/blob/bbd4f88a9dd8e0f91d7b027d3f44b578b170e560/src/core/graph/widgets/dynamicWidgets.ts#L406-L502
[f21-match]: https://github.com/Comfy-Org/ComfyUI_frontend/blob/1082394b04f364e9298afc4a00741fff05ecc423/src/core/graph/widgets/dynamicWidgets.ts#L406-L502
[b73-load]: https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/serve/service_load.py#L84-L150
[b73-native]: https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/src/platform/memory_available.cpp#L155-L291
[b73-floors]: https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/docs/running.md#L342-L359
[b73-wake]: https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/serve/service_load.py#L366-L412
[b73-engine]: https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/serve/engine/process_control.py#L91-L142
[b73-ram]: https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/serve/service_sleep.py#L20-L52
[b73-unload]: https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/serve/service_load.py#L523-L552
[b73-discard]: https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/serve/engine/process.py#L647-L662
[b73-vision]: https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/serve/engine/vision.py#L350-L364
[b73-stop]: https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/serve/server.py#L863-L904
[b73-http]: https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/serve/handler.py#L605-L667
[b80-http]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/handler.py#L605-L667
[b73-router]: https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/serve/router.py#L410-L506
[b80-router]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/router.py#L410-L506
[b80-service]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/service_load.py#L365-L552
[b80-engine]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/engine/process_control.py#L91-L142
[bridge-memory]: https://github.com/un-nyapo/ComfyUI-Basalt/blob/464685e5e32bdc69645c8a42a82594a4858a3145/basalt_bridge/integration/memory.py#L82-L231
[bridge-runtime]: https://github.com/un-nyapo/ComfyUI-Basalt/blob/464685e5e32bdc69645c8a42a82594a4858a3145/basalt_bridge/runtime.py#L395-L906
[bridge-process]: https://github.com/un-nyapo/ComfyUI-Basalt/blob/464685e5e32bdc69645c8a42a82594a4858a3145/basalt_bridge/integration/process.py#L191-L333
[bridge-nodes]: https://github.com/un-nyapo/ComfyUI-Basalt/blob/464685e5e32bdc69645c8a42a82594a4858a3145/basalt_bridge/nodes.py#L21-L72
[bridge-types]: https://github.com/un-nyapo/ComfyUI-Basalt/blob/464685e5e32bdc69645c8a42a82594a4858a3145/basalt_bridge/types.py#L60-L76
