# B-4A メモリ仲介と明示制御の詳細設計案

ComfyUI-Basalt は ComfyUI から Basalt を利用する汎用連携。MOSS Image は GPU／RAM 使用量が大きい代表的な実機試験対象である。製品の判定は所有、状態、メモリ観測と汎用の予算で決まり、MOSS 固有のモデル名・ノード名・構成・消費量を用いる例外や固定閾値は設けない。受入では、一般の連携契約の不良と MOSS 固有のモデル／ワークフロー／資源上限の不良を区別する。

R01〜R04 はドラフト PR #5 の `65facb6b94bf8ae5bdef634eaa71efb76ebc6c50` を基準とし、main は `464685e5e32bdc69645c8a42a82594a4858a3145`。B-4A 初版のソースと CPU 証跡は履歴に保持し、追加証跡を別ファイルに保存する。[レビュー対象](https://github.com/un-nyapo/ComfyUI-Basalt/commit/65facb6b94bf8ae5bdef634eaa71efb76ebc6c50) · [追加 CPU 検証](b-4a-evidence/README.md#review-evidence)

R05 はドラフト PR #5 の `6bf4cdb00a7bcdf07fcd1cb615dbf88998cbba34` を基準とする。R02〜R04 は再レビュー PASS。R05 は R01 のアイドル基準なしの初回入場を補完する。[対象 HEAD](https://github.com/un-nyapo/ComfyUI-Basalt/commit/6bf4cdb00a7bcdf07fcd1cb615dbf88998cbba34) · [CPU 数値 fixture](b-4a-evidence/README.md#r05-evidence)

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

- Model Loader の Managed スキーマに省略可能な `memory_policy` を追加し、旧 GUI／API の省略値を Auto とする。ModelSpec に生成時方針を渡し、設定ファイル、Profile、Basalt 設定、LaunchPlan、実効ロード構成のキーとは独立に扱う。Loader の input 変更は ComfyUI 署名に入り、標準キャッシュで下流 Generate が再評価される。変更のある初回に再推論が起こり得ることを説明する。同じ実効ロード構成なら既存サーバーを再利用する。External UI では表示せず、API で省略または明示 Auto の場合は既存の External 動作とする。Keep／Sleep／Unload および Memory Control は理由付きで拒否する。External の Auto に共有 GPU の返却や RAM 仲介の保証は付かない。制御 POST、OS プロセス操作、設定変更は0件。既存推論による上流側の自動ロードは従来どおり。
- 正常終了時の方針は Auto、Keep、Sleep、Unload。Keep は所有確認済みの Awake を維持する。Sleep と Unload は指定された解放の確認後に出力する。Batch Generate はフレーム間に解放せず、論理バッチ全体で1回。外側 ComfyUI list mapping が複数の Generate／Batch Generate 呼び出しに展開されると、それぞれが独立したトランザクションになる。
- 例外、停止要求、割り込み、無効な応答、構成不一致では Keep を含む方針の成功経路より既存のアイドル確認・解放・必要時停止を優先する。ユーザーの再キューまで不確定な Chat を再送しない。Batch の中間結果も後処理完了まで公開しない。解放を要する操作で確認が得られなければ出力を抑止し、次の使用を制限する。

<a id="review-memory"></a>

### A02・A03　Load／Wake 前の仲介と Auto の判断（R01・R02）

#### 入場予算と観測

すべての比較と上流 API の引数はバイトとし、表示時のみ MiB（2²⁰バイト）、GiB（2³⁰バイト）に変換する。外部計測の空きは切り下げ、必要量は切り上げる。`F = max(8 GiB, マシンの設定値)`。設定の省略時は8 GiB。モデル別の必須入力、手動プロファイル、追加の動作モードは設けない。

- `H = min(MemAvailable, 各有限 cgroup 祖先の max(0, limit−current))`。ComfyUI と操作対象の Basalt に適用される祖先の和集合を確認する。共有上限は一度だけ扱う。これから起動する子は既存の起動経路で cgroup を継承することを確認し、起動・登録後も POST 直前に子を再照合する。v1 は有効な階層上限と無制限値、v2 は `max` と memory controller の不在を区別する。namespace／mount root のため上限の有無が判定できない場合や、有限上限の使用量が読めない場合は RAM 観測不能。 `memory.high` は hard limit と別に記録し、有限の `high` で使用量が閾値以上または判定区間で high／max／OOM イベントが増加した場合は追加割り当てを見合わせる。
- `V` は物理 GPU UUID で特定した対象のドライバ空き。Torch がプロセス内で再利用できる領域と区別する。ホスト RAM、適用 cgroup、対象 UUID／VRAM のいずれかが観測不能なら新規 Load／Wake を拒否し、未実行と理由を返す。既に開始した操作の回復と所有停止では、引き続き確認可能な結果を別々に記録する。
- `L_R,L_V` は冷間 Load の追加 RAM ピークと必要な GPU 空き、`W_R,W_V` は Wake の追加 RAM ピークと必要な GPU 空き。内部観測のキーはモデル実体、実効 Context／KV／Vision、エンジン・ドライバ・backend、GPU UUID、メモリ制約と実行経路。各同条件の成功試行の最大値を使い、サンプルの前後と負荷のピークを含める。RAM はホスト空き低下と対象 cgroup charge 増分の大きい方、VRAM はドライバ空き低下と所有プロセス使用の増分の大きい方を採る。計測分解能は保守側に丸める。計測欠落、他負荷の混入、構成変更、上流の再ロードを伴う Wake の結果は純粋な Wake の履歴に使わない。観測値は予算の下限であり、未観測のピークを予約する仕組みはない。
- 既知の冷間 Load は `H ≥ F+L_R` と `V ≥ max(L_V, 上流がこのロードに課す min_free_vram_mib)`。Wake は `H ≥ F+max(W_R,L_R)` と `V ≥ max(W_V,L_V, 保存された状態を戻すための既知の要求, 上流の min_free_vram_mib)`。Wake 失敗後に同じ上流呼び出しからエンジンを起動できるので、冷間 Load と Wake の要件を同時に満たす。既知の観測値は、未計測の側があっても下限に使う。Basalt の `min_free_vram_mib` だけで必要量全体を確定しない。[Load][b73-load] · [Wake と VRAM][b73-wake] · [native RAM budget][b73-native]
- 未計測分岐は通常の自動判断に含める。固定版で確認済みの Managed ネイティブ経路と正の `--ram-reserve-mib` の実効値 `N` が確認でき、ホスト／cgroup の観測が全て有効で圧力イベントの増加がなく、GPU が余分な負荷を外したアイドル水準にある場合に限り、1実行内で1回の初回試行を許す。RAM の条件は `H ≥ F+max(N, 既知の操作分の追加ピーク)`。既存経路の上流既定 `N=2 GiB` なら、他の既知予算がこれを超えない場合の初回条件は10 GiB以上。8 GiBの残余に加えてネイティブガードと同じ大きさの余裕を初回入場に求める保守方針で、モデル必要量の推定ではない。上流のネイティブガードはエンジンの一部割り当て判断・watchdog であり、Bridge の floor とは独立して動く。未知の backend やガードの無効／不明、圧力増加時は未計測分岐を拒否する。[native reserve][b73-native-guard] · [0.7.3 の既定値][b73-native-default] · [0.8.0 の既定値][b80-native-default] · [起動時の watchdog][b73-native-start] · [上流の説明][b73-floors]
- 未計測の VRAM と GPU アイドル観測は [R05](#review-r05) を使う。初回に上流が拒否、期限超過、計測欠落、あるいは終了時の floor 未達となった試行を成功観測に登録せず、同じ操作の自動再送を行わない。初回試行は上流の負荷拒否・所有回復と合わせた入場判定。アイドル空きは未知のピークを保証しない。

#### VRAM と RAM を独立に判定する

`R = F + 上記で求めた追加 RAM 予算`。GPU 退避候補1件の CPU 全退避予算を `E` とする。 `V*` は上記 GPU 目標。入場期限は仲介の開始から既存 `Timing.load`（現行300秒）、呼出元が短い期限を持つ場合は早い方とする。lazy 起動／登録の既存の期限もこの上限内に置く。未計測でアイドル確認が必要な場合は、数値目標の有無とは別に [R05 の状態に基づく仲介](#review-r05) を使う。

| 対象 VRAM | RAM | 判断と操作 |
| --- | --- | --- |
| `V ≥ V*` | `H ≥ R` | 仲介0件。GPU モデル、allocator、古いキャッシュに触れず最終観測へ。 |
| `V ≥ V*` | `H < R` | RAM の標準経路を1回まで評価する。GPU 退避と allocator 解放は要求しない。 |
| `V < V*` | `H ≥ R` | 候補の `E` を計上。`H ≥ R+E` なら対象モデルを退避。`R ≤ H < R+E` なら RAM 回収を先行し、両予算を再判定する。 |
| `V < V*` | `H < R` | 退避が可能な候補を先に算定し、`R+E` を目標に RAM 回収を検討する。回収後に VRAM が既に十分になれば GPU 退避を省く。 |

Checkpoint／CLIP／encoder／VAE／LoRA 等が RAM のみの場合、VRAM が十分なら上の RAM 側だけを判定する。現在の prompt が使うオブジェクトは保持し、参照を外しても RAM が不足する場合は拒否する。

**RAM 回収の1回分。** 標準直列実行で同じ executor の RAM-pressure callback が現在有効で、対象が古いエントリに限定されるときにのみ呼ぶ。 `A = comfy.system_memory.virtual_memory_available()`、`H_req = R` または `R+E` として、`extra_ram_release(A + max(0,H_req−H), free_active=False)` を同期で1回まで。現行 callback は上流の `A` を比較するため、raw headroom 不足を上流の座標に加える。返り値は見積りとして記録し、ホスト／cgroup／GPU を再計測する。現在の prompt が使用中の cache 世代は保護され、別の強い参照を持つストレージは残る。上流が古い ModelPatcher も候補にするので、非対象 GPU に生きた割り当てや閉じ込めを確認できない割り当てがある場合は、このフィルタのない callback を使わない。空きの再判定に可視台数は使わない。callback がない、圧力が解消しない、古いエントリ限定の条件を満たさない場合は不足を返す。呼出前に単調時計の入場期限・取消を確認し、同期処理に強制取消を掛けず、復帰後の期限超過／取消は POST 前に拒否する。 `free_active=True`、直接の pin 回収、executor reset は対象外。[RAM callback][c-ram-hook] · [候補と回収][c-cache-ram]

**GPU 退避の1候補分。** 対象 UUID を Torch device に一意に対応付け、標準管理の候補を同じデバイスから選ぶ。通常 patcher の `model_memory()`（全ウェイト）を下限として、`E = max(model_memory(), 全 detach／部分退避で移送する CPU 向け storage の総バイト) + P + T`。storage は最終 dtype・buffer を含み、CPU 費用を比較のために過少計上しないよう共有の判定が不明なら重複計上する。 `P` は同時に作成・復元し得る patch／backup／pin のコピーと mmap 書戻しで resident になり得る範囲。 `T` は当該パスの一時バッファで、同時に生存する分を合算する。部分退避に不成功なら全 detach に移るので、両経路の `E` の大きい方を使う。上流で既存ストレージを再参照するだけの箇所は追加コピー0とし、計測でより大きい同条件ピークを得たら `E` を引き上げる。未知の callback、任意の patch／backend、他デバイスへの offload 等で必要なコピーや副作用の上限を確認できない候補は使わない。カスタムモデル名による例外は設けない。[退避 API][c47-free] · [通常 patcher][c-patcher] · [DynamicVRAM][c-dynamic]

- 観測可能な候補1件以外を `keep_loaded` に入れ、対象デバイスだけに `free_memory(V*, target_device, keep_loaded=..., for_dynamic=False, pins_required=0)` を要求する。上流順序を保ち、安全予算が取れる候補だけを検討する。候補ごとに RAM・VRAM・期限・取消を再確認し、同じ候補には1回、候補数を上限とする。部分退避ログの要求量が実割当量と等しいとみなさない。スマートメモリ無効時も一度に許可する候補1件の全退避予算を要する。判定区間中に必要な参照や対象が変わった場合は新しい退避を停止する。
- ドライバ空き不足を Torch の予約差分が埋めている場合は、対象の再利用可能 allocator 空きが不足に寄与していることを確認した上で、対象コンテキストから標準の `soft_empty_cache()` を追加で1回まで許す。allocator 解放だけで目標に達し得ると観測した場合はモデル退避より先に試し、再計測する。標準退避自身が呼ぶ回数は各候補処理に従う。Torch native allocator の `empty_cache()` は他の可視 GPU の**未使用予約領域**も解放し得る。次回の再割り当てや GC／同期による時間の増加を許容する条件は、実際に対象のドライバ空きが不足し、標準直列実行、既知の allocator・backend、対象外のモデルに退避要求を出さない条件が成立すること。対象外の生きたテンソルや実行参照の破棄を要求しない。RAM 回収はホスト資源の操作であり、GPU のデバイス境界とは別。対象デバイスを同定できない場合、対象が不可視で実際に退避が必要な場合、安全な標準退避を確認できない構成は理由付きで拒否する。[0.47.0][c47-unload] · [0.49.0][c49-unload] · [Torch allocator](https://github.com/pytorch/pytorch/blob/v2.12.0/c10/cuda/CUDACachingAllocator.cpp#L4424-L4427)
- 例。 `F=8 GiB, L_R=4 GiB, V*=12 GiB` なら `R=12 GiB`。RAM 10 GiB・VRAM 14 GiB では RAM 回収のみ。上流の `A=13 GiB` なら callback の目標は15 GiB（16,106,127,360 バイト）。RAM 15 GiB・VRAM 10 GiB で2 GiB不足でも、候補の全ウェイト3 GiB・patch／pin 1 GiB・一時領域1 GiBなら `E=5 GiB`、退避前に17 GiBを要する。回収後に18 GiB、退避後に RAM 13 GiB・VRAM 12 GiBを実測できれば入場可。退避後に RAM 11 GiB または VRAM 11 GiB のままなら POST を送らない。Wake の観測が RAM 2 GiB・VRAM 10 GiB でも、冷間が4 GiB・12 GiBなら同じ `R=12 GiB, V*=12 GiB` を使う。
- 期限・取消・対象・RAM・VRAM を POST 直前（新規時は lazy 起動／登録の後にも）に再確認する。旧試行の観測、回収見積り、要求量の合計だけで POST を許可しない。上流拒否やタイムアウト時は状態再照会し、必要な所有回復へ進む。

<a id="review-r05"></a>

#### R05　アイドル基準のない初回 Load／Wake

`V_idle` は、確認済みのアイドル状態で対象カードに残る**ドライバ空き**の観測値。未計測の初回入場では、退避を始めるための事前条件として使わない。RAM 側の `R = F+max(N, 既知の RAM 要求)` と上流ガードは従来どおり。 `V_known` は対象の `L_V`／`W_V`、取得できた保存状態の要求、上流の `min_free_vram_mib` のうち、この呼出に該当する既知値の最大とする。全て既知の Load／Wake は従来の四象限の経路を使う。

**アイドル状態の証拠。** 物理 GPU UUID に対応するドライバ空き、compute／graphics 両方の実行プロセス、PID と開始時刻、対象の ComfyUI モデル表と allocator を、同じ入場トランザクションで照合する。各サンプルは取得開始・終了で UUID とプロセス識別を照合し、途中変化や一覧の欠落、値の取得不能を「使用なし」に読み替えない。compute と graphics の両方に載る PID は重複加算せず、graphics 専用として扱わない。NVML の `usedGpuMemory` はプロセス合計で、allocator の外側の使用を含む。固定版 Basalt の compute-only helper には失敗時に空配列を返す経路があるため、それ単独をアイドルの証拠にしない。[NVML process と memory の型][r05-nvml-types] · [NVML compute／graphics 列挙][r05-nvml-procs] · [Basalt の NVML helper][r05-basalt-vram]

| 観測対象 | 既知の常駐として許す条件 |
| --- | --- |
| ComfyUI 自身 | 現在のプロセスの PID・開始時刻と UUID を照合し、対象に管理モデルの GPU 常駐がなく、対象 allocator の live／active と予約が0になったことを確認する。非ゼロのプロセス行は、確認済みのコンテキスト常駐分で説明できる場合に限る。例えば標準起動中のグラフ受付前かつ自プロセスにモデル・GPU バッファ・不明な初期化がない時点で、拡張の通常初期化で一度、自プロセス行だけを自動採取する。既に初期化された対象の読み取りに限り、新規 CUDA コンテキストは作らない。他プロセスの負荷とは独立した観測であり、カードの空きや `V_idle` はそこで採取しない。起動途中の第三者コード等により自プロセスの初期化の来歴が確認できないサンプルは根拠にしない。起動時の採取を逃した場合も、現在の行が無い／使用0、または backend が現在の残留をコンテキストに帰属できる場合は成立する。allocator が0という事実だけで、プロセス行の残差をコンテキスト扱いしない。[ComfyUI の起動順][r05-comfy-start] · [Torch 側の計測][r05-comfy-free] |
| Basalt の所有コンテキスト | Managed の認証済みリスナー、監督下の起動世代、engine／Vision の PID・開始時刻と UUID を照合する。Load の未ロード、または Wake の `ASLEEP + external_sleep` と確認済み保存状態を再照会し、アクティブなモデル／作業領域／Vision 子の未解放がないことを確認する。所有 GPU 行が無い／使用0なら採取を続ける。非ゼロ残留は、同じ所有世代で別途確認されたコンテキストのみの観測範囲、または backend の正の帰属情報で説明できる場合に限る。所有者という理由で GPU ウェイトや不明な残差を除外しない。既存の Sleep 成功と GPU 回収の判定を緩めない。[Wake と保存状態][b73-wake] · [Bridge の所有確認][bridge-process] |
| 表示系とドライバ | OS の表示セッション・PID／開始時刻に対応する graphics-only の既知の表示プロセスと、ドライバが明示する予約領域。GPU を使う任意の graphics アプリを表示系とみなさない。対象外 GPU の行、外部 CUDA 計算、未分類の割り当ては対象のコンテキストの根拠に使わない。ドライバ全体とプロセス／予約の値は、それぞれの API の計上範囲と計測単位で突き合わせ、帰属できない残差や貸出し不能な領域を回収可能量として扱わない。[NVML のメモリ内訳][r05-nvml-types] |

**基準未取得時の仲介。**

1. 期限・取消・GPU UUID・RAM/cgroup と所有／割当ての観測を確認する。すでに上の条件を満たす場合は GPU 退避0件で基準採取へ進む。生きたモデル・割り当てが無く、確認できた自プロセスの未使用 allocator 予約だけが残る場合は、R02 の条件を満たす標準解放を先に1回まで行い再計測する。対象に安全に退避できる ComfyUI モデルがある場合は、カードの過去の空きが無くても手順2へ進む。標準モデルと allocator の生存分を追跡して、自プロセス行と既知のコンテキスト分に照合する。管理外の生きた割当て、不明な所有者、確認不能な同居分を検出した場合は退避を開始しない。候補が必要な参照で保護されていて空にできない場合も拒否する。
2. R01／R02 の CPU 退避予算 `E`、古いキャッシュだけを対象とする RAM 回収、対象以外の保護を使う。候補1件を選び、`H≥R+E` を満たす場合にだけ標準退避する。カード総容量を `T_card`、直前に確認した候補 GPU 常駐サイズの上限を `B_gpu>0` とし、この経路の API 向け退避目標を **`T_card+B_gpu`** とする。 `get_free_memory(target_device)≤T_card` と候補サイズが変わっていないことを同じ判定区間で確認する。 `keep_loaded` でこの候補以外を除外するため、固定版の `free_memory()` から同候補に渡る不足量は少なくとも `B_gpu` となり、部分退避から全 detach を狙う根拠が得られる。総容量超の値は退避 API の比較用で、入場に必要な空き容量や予約要求ではない。候補の保護条件・RAM 費用・標準経路を確認できない場合は呼ばない。[候補選択][c47-free] · [0.49.0][c49-free] · [全 detach への分岐][r05-comfy-detach]
3. 退避後に RAM・allocator・所有者・ドライバ空きを再計測する。候補の実際の常駐消失を検証し、対象内に次の安全な候補があれば同様に評価する。各候補1回、当初の適格候補数を上限とする。R02 の条件を満たす未使用 allocator 解放はこの経路でも標準の呼出を使い、追加要求は1回まで。残った管理外／保護中の割当てに働き掛けず、アイドルの証拠が揃わない場合は理由付きで拒否する。Cache のオブジェクト保持と VRAM 常駐の消失は別に照合する。
4. 二つの連続した整合スナップショットでアイドルを確認し、**同じ観測窓のドライバ空き下限の小さい方**を `V_idle` として自動取得する。free の入口で既にアイドルの場合、退避直後、lazy 登録後の POST 直前、所有回収後の安全な節目で自動採取・更新できる。常時監視は不要。POST 直前にも、同じ証拠と `H≥R`、現在窓の `V_idle≥V_known` を検査する。期限超過・取消・圧力増加・構成境界の変化・観測不能・GPU／RAM 不足では Load／Wake の POST は0。安全な退避後に拒否した場合は、その退避を記録し、元の GPU 配置への自動復元は要求しない。
5. 例。 `T_card=16 GiB`、候補の `B_gpu=4 GiB`、その全退避 RAM 費用 `E=5 GiB`、初回 `R=10 GiB`。RAM 16 GiBなら候補だけに20 GiBの退避目標を出せる。処理後に RAM 11 GiB、所有状態が説明できるドライバ空きの下限14 GiBと13.99 GiBなら、現在基準は13.99 GiB（例では丸め表示）。 `V_known≤13.99 GiB` なら入場可。処理前の RAM が14 GiBなら15 GiBに届かず、古いキャッシュの安全な回収でも満たせなければ退避・POST は0。

**自然変動と失効。** バイト値を優先し、MiB しか得られない場合は取得元が保証する丸め方向・最小刻みに基づき、空きは区間の下限、必要量は上限で比較する。例えば取得元が最も近い MiB に丸めると保証する場合は報告値から半刻みを引いた値を下限とし、切り捨てを保証する場合は報告値を下限とする。丸め契約を確認できない差引きは使わない。採取窓内で分類・所有を再確認し、値が変動しても既知の表示系・コンテキスト／ドライバの変動に帰属できれば最新の下限で再判定する。過去のアイドル空きの数値そのものを固定の入場閾値にせず、最新の確認済み下限で `V_known` を評価する。説明できない占有を任意の許容 MiB で黙認したり、同じ数値が続いただけで説明済みにしたりしない。基準の有効範囲は boot ID、物理 UUID、GPU のドライバ／reset・partition 世代、可視デバイスと allocator の構成、ComfyUI の PID・開始時刻、該当する所有 Basalt 世代と表示プロセス。再起動・再 binding、process role／観測能力の変化、欠損や矛盾には基準を失効し、再照合する。コンテキストの観測も PID・開始時刻が変われば引き継がない。

**初回 Wake。** Wake の履歴がなくても、同一所有世代の Sleep と保存状態、上のアイドル証拠、ネイティブガードを確認できれば、この入場経路を使う。復元失敗後に同じ POST 内で冷間 Load になるため、既知の冷間 `L_R,L_V` と保存状態／上流要求を減額しない。例えば `N=2 GiB`、冷間 `L_R=4 GiB,L_V=12 GiB`、既知の保存要求13 GiBなら、RAM は12 GiB、VRAM は13 GiB以上を要する。冷間履歴も無ければ `R≥F+N` と現在のアイドル証拠を要し、取得できた保存要求・上流要求は適用する。保存状態そのものを照合できない場合は Wake を拒否し、不明な推論を再送しない。[両固定版の Wake 復元と冷間移行][b73-wake] · [0.8.0 の実装][b80-service]

#### Auto の公開条件（D02）

- Sleep の入場判定は `H ≥ F+S`。 `S` は Sleep 前の所有 GPU 使用（Vision 子を含む）と、信頼できる同条件での観測 RAM 増分の大きい側を計測単位で切り上げた値。上流の Sleep RAM guard も使用する。測定不能や不足なら Sleep を試さず、現在の状態を認証付きで照会する。成功応答の後も `asleep + hold`、所有 GPU 0、`H ≥ F` を個別に再確認する。
- `Sleep → 状態再照会 → Unload → 状態と資源の確認 → 必要時 Shutdown → 最終確認`。Sleep／Unload／Shutdown の各試行は同一操作につき1回まで。HTTP は既存の `Timing.park`、状態と返却の確認は `Timing.settle`、停止は監督の terminate／kill／release と GPU 確認の期限内で扱う。期限超過や通信断を受けた POST は再送せず再照会する。すでに未ロードなら Unload POST を省き、解放と `H` を確認する。Unload 後も `H<F`／RAM 不明、または所有 GPU 返却未確認で所有サーバーが残り、既存回収が安全に成立する場合に Shutdown。子が既に無ければ最終再計測へ進む。
- 認証済みの解放終端（または検証済み終了）、所有 GPU 0 と `H≥F` が揃ったときだけ Auto の生成結果を公開する。最終値が不足／不明ならその実行をエラーにし、GPU 返却確認済みの場合は RAM 不足／RAM 観測不能として扱う。GPU 返却未確認の場合は回収未確認を主エラーとし、RAM 診断は付随情報。RAM だけの不足は所有故障フラグや過去の有効な生成キャッシュに波及させない。GPU に関する既存の安全制限は確認されるまで保持する。
- 明示 Sleep で別操作に回復した場合、Sleep の失敗と回復の結果を分ける。明示 Unload／Shutdown は要求された所有資源と GPU の解放で成功を判定し、ホスト RAM の余裕は独立した観測。Auto の公開条件を明示 Unload／Shutdown の成功条件に持ち込まない。

### A04・A07　Memory Control の状態遷移

操作は現在の ComfyUI が保持する Managed の1世代。ノードは Runtime に1要求を渡し、Runtime のキューと取消しに登録する。未起動の no-op で子も外部接続も作らず、既存の停止／起動競合を先に解消する。HTTP は認証付きで owned listener に固定し、送信前と応答後に世代を再確認する。所有を確認できない状態に OS シグナルを送らず、所有が確認済みの子の回復に既存経路を用いる。

| 状態 | Sleep | Unload | Shutdown |
| --- | --- | --- | --- |
| 未起動・回収完了 | 成功 no-op、HTTP 0 | 成功 no-op、HTTP 0 | 成功 no-op、HTTP 0 |
| Awake、所有かつ idle | RAM を確認し全体 Sleep、`asleep + hold + GPU0` を確認 | 登録 ID 指定で Unload、`unloaded + GPU0` を確認 | 既存の所有停止・回収 |
| Asleep | hold、GPU 0、RAM を確認済みなら no-op。モデル別 Sleep で hold が無い場合は全体 hold を確立する | 復帰させず所有モデルを Unload、GPU0。hold は残り得る | 復帰させず所有プロセスを回収 |
| Unloaded | 未ロード状態と GPU0 を証明して no-op | 未ロード状態と GPU0 を証明して no-op。競合で上流が `200 not loaded` を返した場合も再照会して同じ終端を確認 | サーバーが残る場合は所有停止 |
| Busy／停止中 | 期限付き待機と中断確認。変更未着手で安全なら理由付き busy として終了 | 同左 | 自身の受付時に競合を確認し、登録後は R03 の所有停止経路を利用 |
| 期限・通信断・状態矛盾 | 同じ世代を再観測し、要求した終端を証明できれば再照会で確認した成功として記録。失敗応答済みの操作は後の回復結果と区別。状態不明時は再送を省き安全回復へ | 同左。別操作で回復しても Unload 成功には計上しない | リスナーの消滅に加え、監督・所有子孫・対象 GPU を回収できた場合に成功 |

- `used()` の session PID 追跡は Vision 起動前後と停止前にも行う。既知の PID は開始時刻・世代も併用して再利用を区別し、所有が確かめられない GPU 行や他 UUID への割当てを解放済みに読み替えない。GPU 解放を確認できなければ故障状態を記録し、既存の `cache_available()` を経由した Loader／Generate 祖先のキャッシュ制限を維持する。必要なら未確認発生を世代に結びつけ、回復後に古い署名が誤って復活するか B-4B で検証する。正常な Sleep／Unload／Shutdown は正常な過去の推論値自体を無効化しない。
- ログとエラーは requested operation、確認経路、回復結果、世代、対象 GPU、RAM／VRAM の観測理由を記録する。本文・画像・鍵は含めない。状態可観測な範囲で busy／RAM／unsupported／transport／unverified を区別する。明示操作が失敗したとき、安全回復の結果が成功でも passthrough を公開しない。
- External には管理操作も起動も行わない。ノード実行時のモード確認で理由付き拒否。制御リクエストは0件、既存サーバー設定も維持する。既存の検証済み read／Chat の経路はそのまま使う。

#### R03　停止の3経路と公開の境界

現行 `stop()` は `_stopping` の Future を共有し、`_stop_epoch` と `_generation` を進め、登録済みの `_generate` と `_read` を取り消したあと終了を待つ。生成スレッド自身には待機ガードがある。現在の所有回収は `_stop_gpu_owner()` → `_end_child()` → 所有ハンドル／監督の停止と検証に分かれている。[Runtime の登録と終了](https://github.com/un-nyapo/ComfyUI-Basalt/blob/464685e5e32bdc69645c8a42a82594a4858a3145/basalt_bridge/runtime.py#L395-L454) · [現行 stop()](https://github.com/un-nyapo/ComfyUI-Basalt/blob/464685e5e32bdc69645c8a42a82594a4858a3145/basalt_bridge/runtime.py#L795-L869) · [所有回収][bridge-process]

| 経路 | 排他と取消 | 所有回収・終端 |
| --- | --- | --- |
| Runtime の外部入口 `stop()`／終了処理 | `_lock` で停止 Future を立て、新規受付を閉じて stop epoch を1回進める。登録済みの Generate／Control／Read と旧 epoch のキュー待ちを取り消す。重複する停止要求は同じ Future を待つ。同スレッドからの呼出は Future 設定・epoch 更新前に拒否する。 | `_lock` も `_queue` も保持せず既存の登録の完了を期限まで待つ。その後、停止 Future の代表だけが `_queue` を取得して回収担当となり、残存する所有ハンドルだけを共通回収経路に渡す。待機期限超過時は回収を横取りせず、その停止 Future を未完了エラーで閉じる。既存の登録・回収ハンドルを維持し、新規受付は回収完了まで抑止する。後続の停止要求が代表になって再確認する。 |
| Memory Control の明示 Shutdown | Control が既存の `_queue` を取得。 `_lock` で operation、thread、stop epoch、所有世代を登録する。動作中の独立した Read がある場合は既存と同様に競合として返し、操作の受付後は独立 Read の開始を抑止する。自分を取り消さず、他のキュー待ちを無効化しない。 | 自分のトランザクション内で共通回収を直接実行する。未起動・既回収のときは証拠がある場合だけ no-op。公開判定はこの表の後に記載。 |
| Auto／異常時の所有停止 | 親 Generate／Control が保持する `_queue` と operation を再利用する。読み取り開始中の回復は、既に登録された Read が回収担当である間に限る。独立 Read では登録を維持したまま回収時に `_queue` を取得し、親 operation 下の Read では親が取得したゲートを使用する。新たな公開停止要求として登録せず、epoch を進めない。 | 処理中に外部停止が来ても、いったん自分が始めた所有回収は期限まで終端を確認し、別スレッドに再送させない。生成や明示操作の出力は取消を優先して抑止。回復と元操作の結果を独立して記録する。 |

- `_stop_epoch` は受付取消の世代、子の識別は発行時に不変の `(handle, 起動時刻, child_generation)`。公開停止で状態の世代表示が先に変わっても、以前取得した所有ハンドルの回収権限は別に追跡する。内部停止ではこの識別子で回収を開始し、完了した同一ハンドルを `_lock` 下で取り外す。状態の世代を進めた場合は operation の停止結果に `old → retired` を記録する。別ハンドルの出現、所有識別の不一致、開始後の stop epoch の変更を意図した退役と区別する。正常な退役情報を次回の推論キャッシュ署名に加えない。
- 共通回収は要求したハンドルをロック下で再照合し、一世代につき同時に1担当だけを認める。ロック外で既存の監督 IPC／保全済み pidfd または既存の所有付き直接子の停止を使用する。ポートや数値 PID から別の所有者を探して停止しない。監督喪失時の保全済みハンドルによる回復は既存の本人性条件が成立する場合に限る。リスナーの inode、同一セッションの子孫、対象 UUID の所有使用行、監督と子の回収を確認し、期限超過ならハンドルまたは観測記録を次の回復に残す。停止猶予を過ぎても、前回発行済みの signal と回収状態を共有し、同じ処理を並行に重複発行しない。
- 明示 Shutdown の成功は、回収結果が当初の子と一致するか、所有子が無く回収済みの no-op であり、かつ `_lock` 下で operation・epoch・取消・停止 Future を照合して先行の外部停止がないこと。これを結果公開の線形化点とする。最終 check で失敗なら値を返さない。operation と Read はそれぞれ `finally` または現行 Read Future の終端で一度だけ完了通知を出す。通知・登録解除は `_lock` 内、待ちと OS／HTTP 処理はロック外。外部停止は古い operation の完了とゲートの解放後に残存資源を確認する。
- GPU 返却の未確認が残れば既存の `cache_available()` に伝わる所有故障を維持する。安全な再確認後に解除できる。正常 Shutdown・既に停止済みの no-op はキャッシュを掃除せず、RAM 不足のみでもキャッシュを無効化しない。External では共通回収の選択前に拒否する。

<a id="review-control"></a>

### A05・A06・A08　公開ノード、配線と Keep（D03・D04・R04）

1. 一種類の `Basalt Memory Control` を非 Output Node とし、Sleep／Unload／Shutdown を必須の型付き入出力に接続する。Wake は Generate 内部のみ。V3 MatchType の初期対応型は STRING、IMAGE、BASALT_MESSAGES。 `is_input_list=True` と `is_output_list=True` を使い、接続済みの入力、空でない標準 list、全要素が同じ対応型、操作が単一で有効な選択値であることを実行前に検証する。IMAGE は対応画像 tensor の B 軸を保持し、Messages は既存の履歴検証を利用して履歴構造を維持する。異種要素・非対応・未接続・空 list・不正操作では理由付きで拒否し、制御は0回。有効な list 全体で制御を1回だけ実行し、成功時に要素の型、順序、件数、値を変えずに返す。
2. `fingerprint_inputs` は `NaN` で Control 自身を再評価し、上流 Generate の有効な署名には触れない。同一 Control を複数の下流が参照しても1回、別々の Control は各1回。到達しない部分実行では0回。順序は直列の配線で示す。Frontend の標準型解決を使う。手書き API の下流型不一致は ComfyUI Backend で事前拒否されない場合があり、入力検証と後続エラーは区別する。全グラフの独自走査・型別公開ノード・単独操作モードは対象外。既存の CPU fixture の空 list 透過は上流仕様の証跡。製品では D03 の拒否を適用する。
3. 単独操作相当の実行では、文字列定数 → Memory Control → Save Text 等の出力ノードを配置して、その出力に到達する prompt をキューする。画像ワークフロー中なら、例えば Generate の text → Control (Unload) → CLIP Text Encode をつなぐ。これで独立した Checkpoint Loader、VAE、別出力の開始時刻までは順序付けられない。枝が独立して最初に GPU を使う場合は、解放 prompt の正常終了を確認した後に別 prompt をキューする。
4. Keep の常駐状態は複数のワークフロー間で共有され、現在のグラフの方針だけでは決まらない。別ワークフローの Keep で GPU が残った場合、以前の Auto の Generate がキャッシュヒットすると Runtime 呼出・Auto の返却処理は0件で、残留は継続する。標準 RAM 圧力で古い結果が退避された場合は Auto が再実行され、通常の返却条件を適用する。同じ GPU の後続処理より前に Memory Control を到達する経路で実行し、解放を確認する。別 GPU で競合しない場合の扱いと区別する。通常 Auto のキャッシュを一律に外したり、推論を強制したりしない。部分実行で Control に到達しなかった場合も GPU 返却は発生しない。

## 3. 追加検証が必要な事項

- OS／CUDA の実測。単独 Load、Wake、Sleep、Unload、Shutdown のピークと安定後の値、両プロセスの cgroup、物理 GPU ごとの観測、Vision の子、復帰失敗と再ロードの実経路を B-4D で採る。CPU の mocked pin／cache と HTTP の確認範囲に native の退避量・プロセス回収性能は含まれない。
- 部分・全退避の RAM 増分と、CPU に生存するモデル、LoRA clone、ファイル再読込の要否を実際の複数モデルで確認する。複数 GPU で対応候補の退避と allocator の影響を追加観測する。対象退避の許否は §2 の安全条件で判断し、複数 GPU のネイティブ全構成は今回の受入範囲外。
- 監督喪失／PID 再利用／GPU テレメトリ欠落／途中失敗の競合を Bridge fixture で検証し、外側 list と Vision を含めて操作回数・出力抑止・キャッシュ制限を照合する。生の API 入力検証、旧保存ワークフロー、部分実行と実際の Memory Control は B-4C で再検証する。
- MOSS Image の対応する配布物・モデル群・ワークフローと入力サイズを実機で固定し、冷間・温間のピークと、Load より前にモデルを配置した両方向の切替を採取する。Cloud 側には Gentoo 実機の B-4 証跡がない。

- R05 の製品検証は B-4B に残る。固定2版で対象 UUID の観測・候補退避・POST 抑止を結合し、ComfyUI の起動時コンテキストの来歴と Basalt の Sleep 証拠、compute／graphics 一覧の完全性、実効計測の分解能と失効を確認する。Gentoo の初回 GPU 事前常駐は GD02-R05 の実機項目。

## 4. 承認済み仕様と実装開始前に固定する事項

| ID | 反映した契約 |
| --- | --- |
| D01 | [A02・A03](#review-memory) の RAM floor は8 GiBを出発点とし、マシン単位で引上げ可能。観測値を使う場合と未計測初回の分岐を定義し、手動プロファイル無しで評価する。 |
| D02 | 同節の Auto 公開条件は、所有 GPU 返却と RAM floor の両方を必須とする。RAM と所有回収のエラー・キャッシュの影響を分ける。 |
| D03 | [型と Keep](#review-control) の MatchType、初期3型、空／異種 list 等の事前拒否、全要素に対して1回の操作。手書き API の下流型検証の限界を明示する。 |
| D04 | 同節でデータ依存の非 Output Node とする。文字列定数を接続し、その出力を消費する Output Node を置くことで、LLM 生成なしに明示制御を発火できる。 |
| D05 | [Memory Policy](#memory-policy-と実行単位) の External 規則を採用し、旧グラフの省略と明示 Auto を受け入れる。 |

B-4B の着手前にレビュー対象として固定するのは、予算の単位・比較式と観測の無効条件、1回の初回分岐と標準回収の上限、複数 GPU で許容する作用、終端の公開条件、停止の責務と世代、D03〜D05 の契約。マシン単位の RAM floor は8 GiBを下限とする。B-4D／E では単独／切替を測定し、上限確認済みの経路で使う実測ピーク、アイドル基準、観測分解能、実機ケースの中止水準を決める。これらは実測値の調整であり、アルゴリズムの意味や公開仕様の決定を実機まで先送りする項目ではない。マシン設定の名前や状態を持つ構造体の名前は B-4B レビューで決める。

## 5. B-4B 以降の実装計画

| 工程 | 変更と工程終了条件 |
| --- | --- |
| B-4A | 固定版調査と CPU 試験、D01〜D05 と R01〜R05、実機受入の設計を本 PR に格納。ChatGPT レビューとユーザー承認で設計を確定。 |
| B-4B | Integration の観測と限定的な RAM／VRAM 仲介、Runtime 排他内の制御、明示操作と安全回復の結果分離、Auto の再確認を追加。GPU 不要 fixture に下記 B01〜B05 を組み込み、レビュー承認を得る。 |
| B-4C | Loader の生成時方針、単一の Memory Control、型・list・キャッシュの結合。C01〜C04 と既存互換性を固定2版で再確認し、工程承認を得る。 |
| B-4D | Gentoo の基礎。SD1.5 と既存 Basalt／Vision で観測と中止条件、部分退避、明示操作、回復・終了を確認。測定手順と B-4E の閾値を承認。 |
| B-4E | 固定した MOSS で単独測定から双方向の正式受入まで実施。各 M 項目の記録をレビューし、ユーザーが判定。 |

**工程変更（開始HEAD `dc5169c7213bc4b93751dcf1efea39fab4072fef`）。** B-4Cは独立したネイティブ計画の有効化・第2段階実測を開始条件に含めず進める。通常Runtimeの初回入場、計画非対応モデル、混在・事前ロード、公平な資源仲介の正式受入はB-4D/Eに残る。計画の自動経路は無効。第1段階の確認と証跡は受入済み。[工程と残課題](b-4c-implementation.md)

## 6. 受入条件

### GPU 不要と互換性のゲート

| ID | 合格条件 |
| --- | --- |
| B01 | cgroup v1/v2、祖先／子の限界、四象限と測定不能を数値 fixture で確認する。両方十分で回収0件、VRAM十分・RAM不足でキャッシュ回収のみ、部分要求にも全退避分の RAM 加算、退避後の悪化で Load／Wake 0件。未計測の許可と拒否（アイドル／ガード／圧力／予算）および Wake の冷間移行を再現する。R05 は下の B01-R05 を追加条件とする。 |
| B02 | Auto の Sleep／Unload／Shutdown 後の状態・所有 GPU・RAM を再確認し、RAM 不足／観測不能と GPU 返却未確認を別判定する。どちらも当該結果0件。RAM のみの場合は恒久故障・過去キャッシュ無効化0。明示 Unload／Shutdown は RAM floor 未達でも所有資源解放を確認すれば成功。busy／no ram／unsupported／lost reply、既未ロード、hold 残存、期限を確認する。 |
| B03 | 明示 Shutdown の自己取消0・自己待機0、Auto 回復がゲートを維持、外部停止との競合で1担当・二重回収0。未起動／既回収、所有変更、監督喪失、取消、期限超過、正常終了後の過去キャッシュ維持を fixture で照合。GPU 未確認時の出力0とキャッシュ制限、Chat 再送0を確認する。 |
| B04 | 複数 GPU fixture で UUID が一致する対象 `device` の候補のみ退避し、対象外モデルの退避要求0。allocator flush の呼出と未使用キャッシュの可能な副作用をモデル退避と別に数える。UUID 不明、他 GPU の生きた参照を保護できない RAM 回収、仲介不能を別々に判定する。Managed の4方針、論理 Batch 1回、失敗時回復、実効設定同値で再起動0、Sleep→Unload→Generate を維持する。 |
| B05 | GPU 不要回帰、固定 Basalt fixture、固定 ComfyUI CPU／CI で B-1〜B-3 の既存契約を確認。 |
| C01 | 旧ノード ID、入出力、旧 GUI／API、既定 Auto、Vision、Batch、Messages を維持。External は省略と明示 Auto の通常推論、Keep／Sleep／Unload と Control の理由付き拒否を確認。拒否時 Chat 0、制御 POST・OS 操作・設定変更は全ケース0。 |
| C02 | STRING、IMAGE、BASALT_MESSAGES の標準 list の保存・再読込、API、B軸／履歴と要素の維持。異種／非対応・未接続・空 list・不正操作は制御0件。非 Output Node で指定の出力が Control に到達した場合にだけ実行。 |
| C03 | 部分実行・同じ Control の重複参照・変更前後の署名を固定2版で照合。画像生成側だけの Seed を変更し、画像生成は1回、同じ Basalt Generate の追加 Chat は0。 |
| C04 | ①Auto の生成とキャッシュ ②別グラフの Keep で GPU 常駐 ③同じ Auto を再実行 ④Cache hit、Runtime 呼出0、所有 GPU の常駐継続を観察 ⑤Control を経由して所有 GPU を解放、追加 Chat 0で後続を継続。明示操作失敗時の passthrough は0。 |

**B01-R05 の追加条件。** ①アイドル基準未取得・事前常駐なしでその場で採取し、退避0。②基準未取得・対象 GPU に安全な管理モデルが常駐している場合、対象候補だけを1件ずつ退避。③退避後に初めて基準取得、POST 直前の RAM・VRAM／所有の確認後に入場。④全退避分の RAM 不足は退避・POST 0。⑤管理外の生きた割当て、所有不明、観測不能、復帰後の期限切れや取消は POST 0。⑥同一 PID／起動時刻の証拠、compute と graphics の照合、丸めと帰属した自然変動、基準失効と再採取をテスト。⑦Wake 履歴なしでも冷間予算と保存要求を保持し、冷間履歴も無いケースと別に入場可否を確認する。

### A09　Gentoo での基礎と MOSS 双方向切替（R04）

**B-4 正式受入の追加条件（計画非対応 pack）。**正式受入で、固定 Basalt で推論可能かつ native メモリ計画に正常非対応の pack を確認する。通常Runtimeの既存の安全な仲介で、十分な実空き、再確認後の初回 Load・短い推論・Auto 後の所有GPU返却を実機で検証する。モデル非対応、計画非対応、容量拒否、不正応答を個別に記録する。容量・観測範囲を確証できない場合は保留。

実機固定条件は Ryzen 9 5950X、RTX 5070 Ti 16 GB、RAM 約64 GiB、swap なし、ComfyUI 0.47.0／Frontend 1.61.13、Basalt 0.7.3、Qwen4-35B-A3B-Unbound NVFP4、Context 8192、KV int8。本体 SHA と CUDA ドライバー・PyTorch、モデル／Projector／設定・ワークフローのリビジョンを採取する。同じ ComfyUI PID と起動時刻、同じ物理 GPU UUID、標準の同時実行数1を確認し、各ケースでは明示した依存または別 prompt の完了確認で順序を固定する。同じ入力で実処理がキャッシュ省略されるケースはキャッシュ試験に分け、実ロードを要するケースは一致した fixture と記録でキャッシュ有無を確認する。

| 順序／ID | 実施条件と合格 |
| --- | --- |
| GD01 基礎・単独測定 | Basalt と SD1.5 を個別に確認し、Basalt の cold Load、warm Wake、Vision、Sleep、Unload、Shutdown の前／中ピーク／終端を取得。所有 GPU、cgroup、PSS／RSS、コマンド回数を照合する。GPU を使うプロセスと CPU 残留を識別する。 |
| GD02 基礎切替 | SD1.5 からも Basalt からも開始し、Load 前の RAM-only と GPU 常駐、既存モデルの再利用、Sleep→Unload、Keep→明示操作、中断後の回復を安全な空き条件で確認。再起動・再 Load の有無を記録。 |
| GD03 回収 | Vision／Batch の途中失敗・停止および通常停止の回収を再確認。所有の子孫・listen・対象 GPU を確認。中断で最初の失敗と回復を区別し、出力抑止を照合する。SD1.5 の結果は基礎判定に用いる。 |
| M01 MOSS 単独 | 承認対象の MOSS 構成について、最小の既知正常入力から冷間／温間を分けて測定。Checkpoint／encoder／VAE・各段のロード、patcher・参照・GPU 配置とピークを識別。以下の反復で安全 floor と VRAM 条件を固定してから結合試験へ進む。 |
| M02 Unload | `Basalt → MOSS → Basalt` と `MOSS → Basalt → MOSS` の両方。前半が GPU を明示的に解放または安全に退避してから後半が入場。3段すべて所定の処理・保存が成功し、GPU UUID、状態、ピーク、実際の POST、再ロード、後続画像を照合。 |
| M03 事前ロード | 最初の Basalt 推論より先に MOSS の CHECKPOINT 相当／UNet・CLIP／複数 encoder・VAE を RAM に置くケースと、実際に GPU 完全／部分常駐させるケース。手元で対応する LoRA の場合は適用済み clone を追加し、別モデル／前回キャッシュも含める。後続が同じオブジェクトを引くケースと、標準回収で Loader 再実行が起こるケースを区別して記録。固定ワークフローに存在しない部品は実物の構成と理由を記録し、基礎試験で対応経路を確認する。 |
| M04 Sleep | M02〜M03 の両方向を全体 Sleep と Generate の自動 Wake で確認。RAM floor の事前・事後を満たす場合のみ。hold と所有 GPU 0、Wake 後の世代／子エンジン、再ロードの有無を照合。RAM 余裕が基準未達なら Sleep は未実施として扱い、Unload 成功を Sleep 合格に算入しない。 |
| M05 Auto | 両方向・事前ロードで再実施。事前観測が Sleep を許すケースでは Sleep と事後確認、保守閾値が許さない安全なケースでは Unload への選択を確認する。RAM 不足の強制注入は CPU fixture に限る。安全な既存負荷で成立しない実機条件には保留理由と再現条件を記録。 |

**GD02-R05　初回だけの独立試験。** 各試行を新規 ComfyUI プロセスで開始し、対象カードの `V_idle` は未取得、Basalt の起動／推論・計測履歴は空と確認する。先に標準の Checkpoint 等を対象 GPU に実際に常駐させた証拠を保存し、それから未計測の Basalt モデルで初回 Load を行う。Bridge の自動のコンテキスト帰属情報は別に記録する。候補限定の退避、全退避 RAM 予算、退避後の初の `V_idle` 採取、最終観測、Load、Generate の結果を順番に照合する。完了した冷間3試行のそれぞれで新規 ComfyUI PID／開始時刻を使う。既存 GD02 のウォームアップと反復には別途合格を付け、GD01 の単独計測による基準・先行 Basalt 実行を使った試行は初回の合格数に算入しない。

**反復と合否。** GD01／M01 の各構成について冷間3回（明示 Shutdown／通常の回収後に開始）、温間はウォームアップ1回と計測5回。GD02 と M02〜M05 は各方向・開始状態・方針につきウォームアップ1往復と計測5往復。同一試験列の途中では ComfyUI を再起動せず、未完了／中止は回数に足さない。基礎試験の GD03 は終了経路ごと3回。最低回数が揃わなければ未実施／保留として報告する。C03・C04 の交差と External の C01 は実機でも各シナリオを3回反復し、明示 Auto の External 推論成功と、拒否時の制御 POST／OS 操作／設定差分0を対照にする。

**安定判定。** 同一条件、同一の終端状態（例えば Unloaded と Asleep を分ける）、同じ待機時間で比較する。操作のない安定状態で5サンプルを採り、各指標の自然変動帯を `max(観測の最小刻み, 無操作サンプルの最大−最小)` とする。使用量は増加方向、空き量は減少方向を観察。5回の安定後サンプルで帯を継続的に超え、末尾3点が同方向に進むなら異常増加として保留し、同じケースで所有残留・匿名 charge・file cache／再読込・他プロセスを切り分ける。安定判定の待機時間とサンプル間隔は単独測定から決め、全反復で固定・記録する。各回の安全 floor 割れ、未回収所有 PID／VRAM、cgroup OOM イベント増加、処理失敗は反復を停止し、その場で FAIL または事前条件による未実施と判定する。保持を期待する Keep は常駐値を別系列にし、明示解放後に GPU0を確認する。

**再読込と原因分類。** Loader の実行記録、モデルオブジェクト同一性と標準 cache hit、対象プロセスのモデルファイル open／read または許可済みのファイル I/O 記録を別々に採る。mmap 経由の page fault と Loader 再実行、Basalt の Load／Wake POST と実エンジンの再起動を区別する。RAM-only では先行 Loader 後にモデル別 GPU residency が無い証拠を、GPU 事前常駐では対象 UUID 上の完全／部分常駐を先に確認する。MOSS 側だけで再現するモデル／ワークフローや単独予算の問題は MOSS ケースに記録する。標準の所有、キャッシュ、操作、公開条件に違反すれば一般契約の FAIL とし、MOSS 単独の不足と混同しない。切り分け不能は保留。

各操作前に CPU と GPU の予算を照合し、確認できない値、所有照合の不一致、観測限界、想定外の別プロセス、直近のメモリ圧力イベント、前工程で決めた floor 不足があれば次のロードをキューしない。進行中に予算割れが観測された場合は新規操作を中止し、既存の中断と所有回収の経路を使う。意図的な OOM、ページキャッシュの全破棄、swap の追加、他ユーザーのプロセスへの介入は試験条件に含めない。

各試行の前／直前／最中（取得可能なピーク）／直後／安定後を単調時計の操作 ID とともに保存する。GPU UUID と所有 PID／起動時刻、NVIDIA の driver free と process usage、`MemAvailable`、`memory.current/max/high/stat/events` または v1 代替、PSS／RSS の anon・file・shmem・locked、モデル配置、ComfyUI の cache hit と Loader count、Baseline・Load／Wake／Sleep／Unload／Shutdown 数、出力と診断、中止理由を記録。PSS／RSS やページキャッシュの揺れ、短時間サンプリングで取り逃がした peaks は明示する。鍵・ユーザー入力・個人パスを除いた証跡と PASS／FAIL／保留／未実施の個別判定を返す。[既存の記録方針](testing.md#記録する証跡)

**永続証跡。** B-4 専用 test clone と、その作業用永続領域の `b4-acceptance/<bridge-sha>/<case>/<attempt>/` を用いる。ソースを毎回 clean な指定 SHA に固定し、実験設定、OS／cgroup／CUDA／上流の版、GUI 保存と API JSON、サンプル入力の識別、実行／復元スクリプト、主ログとスナップショットを収める。秘密を含むローカル設定はディレクトリ0700・ファイル0600で保持し、返却用には鍵・認証ヘッダ・秘密パス・非公開入力を除いた別コピーを作る。失敗と再試行は attempt を別ディレクトリにし、上書きせず開始・停止・判定を保存する。既存環境を変更する試験はその差分と元設定、使用したモデル配置・環境変数、明示停止から元に戻す手順を復元用スクリプトに残す。シェルの終了コードは元プロセスの `wait` または実行直後に採取し、`tee` 等の終了コードと混同しない。ログと観測には boot ID／PID／開始時刻と物理 GPU UUID の対応を記録し、別プロセスの行を回収と読み替えない。保存・復元と証跡の照合も受入項目とする。

## 7. 実装開始可否

B-4A は設計レビューに進める。D01〜D05 は反映済み。R05 の差分レビューとユーザーの工程承認が揃った時点で B-4B 着手可。B-4A では製品の実装と Gentoo の正式受入には着手していない。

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
[b73-native-guard]: https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/src/platform/memory_available.cpp#L302-L365
[b73-native-start]: https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/src/program/cli/startup.cpp#L181-L190
[b73-native-default]: https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/include/basalt/platform/memory.hpp#L220-L225
[b80-native-default]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/include/basalt/platform/memory.hpp#L220-L225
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

[r05-nvml-types]: https://github.com/NVIDIA/go-nvml/blob/v0.13.0-1/pkg/nvml/nvml.h#L275-L332
[r05-nvml-procs]: https://github.com/NVIDIA/go-nvml/blob/v0.13.0-1/pkg/nvml/nvml.h#L6947-L7030
[r05-basalt-vram]: https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/serve/util/vram.py#L27-L43
[r05-comfy-start]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/main.py#L648-L671
[r05-comfy-free]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/comfy/model_management.py#L1959-L1965
[r05-comfy-detach]: https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/comfy/model_management.py#L834-L845
