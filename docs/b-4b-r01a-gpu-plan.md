# B-4B-R01A — Basalt のメモリ計画と初回入場

2026-12-19 UTC。Bridge の調査基準はドラフト PR #5 の `9c275f86a7b1b34cb819ad2f95bcf04eecace123`。固定上流は Basalt 0.7.3 `7bfd9828d1e3884098b591988b09e1d44c4429a0` と 0.8.0 `bb70ebecd4fa0a0413aceaa42922f36b3fe810b7`。この文書は設計レビュー用の提案。採用後の内部実装と Gentoo 先行検証は R01B を参照。[R01B](b-4b-r01b.md)

**B の条件付き採用を推奨する。** 同じ実効構成の実測履歴を優先し、不足する冷間予算を、検証済みの限定 `--gpu-plan` で補う。ドライバが報告した実空きだけを比較に使えば、由来不明の割り当てを残したまま判定できる。所有確認は退避の対象、Basalt とプローブの回収、Auto の結果公開に引き続き必要。単一 GPU のテキスト構成から検証し、Vision 費用を確証できない計画や非対応モデルには現行の保守的な経路を使う。[現行の入場と所有確認](b-4b-implementation.md#コードレビュー対応-r01r05)

## 1. 固定2版の上流契約

### 計画が得られる条件

両 SHA の `gpus.md`、共通の計画型・計算・JSON、CLI、登録経路と下記のモデル別 planner を照合した。該当ファイルは版間で同一。ネイティブ CLI は adapter と GPU を選び、CUDA context を作って `cudaMemGetInfo` を読み、pack のヘッダー、メタデータ、索引や tokenizer 等の小セクションを参照して見積もる。上流には重み範囲の読み出しを監視する sparse-pack の GPU 試験がある。CLI が終了コード0を返しても `memory: null` や `verdict: "no"` があり得る。選択エラー、adapter がない場合、CUDA 台数を取得できない場合は `memory` 自体が省略され得る。CUDA 空きの取得、pack・プロファイルの読取、モデルの計画処理で失敗すると `memory_reason` 付きの null になり得る。終了コード、トップレベルの `error`、`memory`、`verdict` は別々に判定する。[0.7.3 CLI](https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/src/program/cli/gpu.cpp#L35-L82) · [0.8.0 計画入力](https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/src/program/generate/adapter.cpp#L451-L479) · [上流 sparse-pack 試験](https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/tests/program/gpu_plan_sparse_test.py)

| adapter | 固定版が実装する計画範囲 |
| --- | --- |
| `qwen4exp` | Qwen4／Flash-Next 系の routed-expert モデル。単一カードと対応する peer／split。dense-only や一部診断モードは null。 |
| `qwen35`／`qwen35moe` | Qwen3.5／3.6／3.8 系の単一カードと対応する split。Qwen3.8-27B の peer は計画対象外。KV・分割の組合せにも制約がある。 |
| `gemma4` | 単一カード。 |
| `inkling2` | 単一カードと対応する peer／split。VMM が必要な KV pool など、カード能力による非対応がある。 |
| `deepseek41`、`hy4flash`、`ernie55` | 単一カードと対応する peer。split を実行できるモデルでも planner の範囲は別。 |
| override のない adapter、非対応モード、mock | 既定 adapter は null。Python mock は native 計画を呼ばない。固定版の GPU 選択は CUDA と対応するビルド・カードを前提とする。この案の初期適用範囲は既存 Managed の単一物理 GPU。 |

[0.7.3 対応表](https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/docs/configuration/gpus.md#what-fits-the-plans-memory-section) · [0.8.0 対応表](https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/docs/configuration/gpus.md#what-fits-the-plans-memory-section)

### 計量範囲

| フィールド | 意味と扱い |
| --- | --- |
| `verdict`、`why` | `fits` は起動でき、全コンテキストでも routed experts が GPU 上に収まるという予測。ホスト使用はあり得る。`ram` は起動時またはコンテキスト成長時に GPU 外の experts を使う予測。`no` は上流の拒否見積り。理由文のみから退避可否やエラー種別を決めない。 |
| `cards[].free/total/reclaimed` | バイト。CUDA context 作成後の空き、容量、仮の回収加算。CUDA と NVML の計上点は異なる。JSON 内の device token、visible index、`smi` 番号を R03 の独立した物理 UUID 照合と突き合わせる。予算採用には実測と `reclaimed=0` を要求する。 |
| `cards[].used/reserve` | `used = weights + kv.bytes + workspace + runtime + vision + experts.bytes`。`reserve` は `used` に含まれない余白。初期配置の比較に `used + reserve` を使う。CUDA context と runtime の重複を含む厳しさは実測で評価する。 |
| `kv.bytes/full/per_token`、`largest_context` | 起動時の backing と全コンテキストの量は異なる。成長時に expert cache の場所を借りるモデルでは、`kv.full` を `used` に丸ごと足すと重複する。候補 context は診断用とし、ユーザーの KV／context を書き換えない。 |
| `host.total/available` | `total = expert_bytes + ple + pinned`。既知の expert tier、RAM の PLE、固定 pinned buffer の合計。たとえば `qwen4exp` は GPU に experts があっても全 expert 集合サイズをホスト計画に入れる。`available` はプローブ側の OS／cgroup 計測で、ページキャッシュの扱いや観測失敗時の OS フォールバックが Bridge と異なる。Bridge の親子 cgroup・hard limit・`memory.high`・pressure 評価を維持する。 |

共通 JSON に一時割り当ての最大値、Python／tokenizer の heap、ファイルページキャッシュ、pinned 登録制約やメモリ断片化の上限はない。個別モデルの `runtime`、workspace、copies は後段の一部を見込む。Qwen35 は weight copies を計上する一方、判定に別の margin も使う。計画は想定する配置の見積りであり、実ロード予約やピーク保証を提供しない。[共通型](https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/include/basalt/model/memory_plan.hpp#L28-L96) · [Qwen35 の初期量と判定](https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/src/models/qwen35/memory_plan.cpp#L130-L174) · [Qwen4 の runtime・expert cache・ホスト計画](https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/src/models/qwen4exp/load/memory_plan.cpp#L423-L547) · [Basalt のホスト観測](https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/src/platform/memory_available.cpp#L198-L294)

### 実効引数、登録計画、Vision

- 登録の `plan_of()` はモデル、file／CLI engine flags と GPU 選択を渡す。明示 context、KV、reserve は伝わる。一方、登録時プローブに native `--serve` や、後段の `model_config()` が追加する `--vision` は付かない。バッチや kernel loading、workspace、drafter 等は `--serve`、pack defaults、プロファイルに依存し得る。別プローブでは `memory.kv/context` を含め、実効引数・バイナリ・pack・プロファイル・対象 UUID を検証する。CLI が用いる defaults が確証できない構成は計画採用から外す。
- サーバー登録は `devices`、`spec`、KV 能力、GPU 番号等を利用し、`memory` は Managed が照会する API に公開しない。fixture では `no`／null の場合も登録用の設定は作成された。登録後のみの値では R02 の起動前判定に間に合わず、登録時の stdout を横取りしても実効引数の差は解消しない。
- 現行 Managed の Dynamic Vision は `EngineVision` がエンジン内部の encoder を使い、pack の `vision/mmproj` を参照する。画像処理と expert cache からの貸出しは最初の encode でも発生する。計画型に `vision` 欄はあるが、planner が projector と画像 encode の全ピークを網羅する根拠はない。Inkling／Hy4 の planner にはホスト側の Vision 費用を一部加える箇所がある。上流の別 `Vision` sidecar 構成や媒体処理の子の費用も保証されない。Dynamic Vision への新経路の適用には独立した根拠を要求し、既存の Vision と所有子孫の返却契約を維持する。

[0.7.3 登録と採用フィールド](https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/serve/server.py#L243-L321) · [0.8.0 登録プローブ引数](https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/engine/vision.py#L60-L81) · [Vision と projector](https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/engine/modelfile.py#L99-L138) · [実 engine 起動](https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/engine/process.py#L267-L289) · [EngineVision](https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/engine/vision.py#L732-L820)

## 2. 選択肢と推奨設計

| 案 | 成立範囲と制約 |
| --- | --- |
| A 現行の完全帰属 | 容量の根拠を取得できない場合の保守的な経路。標準候補を安全に退避し、残った使用を帰属できる構成で使える。通常の拡張混在でも残差だけで拒否し得る。 |
| B 実測履歴または上流計画 | 第一候補。有効な予算に対し実空きが十分なら、ほかの割り当ての完全帰属は容量判断の前提から外せる。固定版では管理された別プローブが必要。未知ピーク、Vision、非対応モデルの制約は残る。 |
| C 上流による、構成と UUID に紐付く予算照会 | context を作らずに必要量を算出する API や、照会費用の上限を先に確認できる機能が上流に加わった場合の候補。固定版の登録 API と `--list-flags` ではこの役割を満たせない。 |

1. **入口と根拠。** R02 の `serve` 起動前と hold 付き Unload からの再起動前に、現行の物理 UUID、親 RAM／cgroup、所有資源を確認する。有効な履歴を優先。冷間予算が未知の場合には、実効 native `--serve`、モデル引数・defaults、GPU binding、対応バックエンドを再現できる単一カード構成だけで別プローブを検討する。計画の有効範囲は実効 LaunchPlan、バイナリ・pack・プロファイルの識別、UUID・ドライバ・allocator、親子 cgroup 境界。計画時の空きは同一入場内の根拠に限る。
2. **プローブ自身の安全。** CUDA context／runtime 初期化、pack メタデータ・tokenizer 等の CPU メモリ、KV ごとの `largest_context` 再計算を伴う。出力を待ってからではこの消費を事前評価できず、固定版はプローブのピーク上限を報告しない。実機で前置き予算を検証し、その根拠と余裕がないときはプローブを実行せず A を評価する。既存の Managed 排他と入場期限に含め、出力量と回数を制限する。所有ハンドル、PID・開始時刻・UUID でプローブを追い、成功・取消・期限超過後に終了と所有 GPU 回収を確認する。古いカード全体の値への完全復帰は要求せず、RAM とドライバ実空きを採り直す。プローブ未回収、観測境界の不一致、圧力イベントでは起動を拒否する。
3. **容量の比較。** 照合済み単一カード、`reclaimed=0`、`fits` または `ram` を計画利用の条件とする。暫定式は `V_min = max(plan.used + plan.reserve, 実測 VRAM 要件, R02 の既知下限, Wake の保存 VRAM)`、`R_min = F + max(plan.host.total, native RAM reserve, 有効な cold／Wake 実測増分)`。F は現行 RAM floor。byte で検査し、実測以上を空きに加えない。採用時の CUDA 空きに対し最新のドライバ空きが減った場合は、適応型の expert cache／RAM 配置も変わり得るため再計画するか拒否する。親子 scope／圧力・RAM の悪化も再評価する。未知ピーク、 adaptive host tier とプローブ起動費用は実機で検証し、根拠の揃った範囲だけに適用する。
4. **仲介と再確認。** 両予算を満たす場合は退避不要。標準管理候補の全退避 RAM 予算、他カードと生存参照の保護を満たす場合だけ仲介し、実際に返った空きを測る。`--plan-reclaim-mib` は使用しない。初版の提案は1入場につきプローブ1回と、実回収で前提が変わった場合の再プローブ1回まで。承認済みの回収回数上限は共有する。上流の `no` は容量拒否として扱い、実回収後の有効な再計画を除いて覆さない。既知の計画非対応・`null` は A の候補。破損出力、照合不能、取消・未回収には安全上の失敗を返す。登録後は実際の子の scope で再確認し、Load／Wake の送信直前にも認証・所有・状態・容量を確認する。
5. **Wake、履歴、公開。** 固定版は Wake の復元失敗後、同じ操作内で cold load に移り得る。同じ所有世代の保存 VRAM と所有 GPU 返却を証明し、warm 履歴だけで cold 予算を置換しない。`--gpu-plan` の見積りを成功した Load の実測履歴として登録しない。Auto 終了後の GPU 返却と RAM floor、明示操作、External の非干渉を維持し、plan で操作成功や返却を証明しない。

[Wake と cold fallback](https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/service_load.py#L366-L409) · [既存の Bridge 入場・履歴](../basalt_bridge/integration/memory.py#L538-L733)

## 3. CPU 検証と実機確認

**実行結果。** 固定2版とも上流 `memory_plan_test: ok`。架空 adapter による verdict、JSON、KV floor、split／peer 計算を検査する。追加 Python fixture は両版で2テストずつ成功。実際の登録の引数と計画の破棄を確認し、12個の数値ケースで、他の割り当てを残した入場、VRAM／RAM 不足、古い計画、仮の回収、所有不明、Wake の保存量と冷間履歴を比較した。CUDA CLI の実行と実モデルの計量は未実施。

リポジトリ直下から、固定 SHA のクローンを隣の `../upstream` に置いて実行する。C++ は GPU ライブラリをリンクせず、上流 CPU テストの対象ソースを直リンクする。Python は上流の依存を import できる環境を使用する。

```bash
mkdir -p ../r01a
for version in 0.7.3 0.8.0; do
  up="../upstream/Basalt-$version"
  g++ -std=c++20 -O2 -ffunction-sections -fdata-sections \
    '-DBASALT_KNOWN_MODELS=""' '-DBASALT_BUILT_MODELS=""' -I"$up/include" \
    "$up/tests/model/memory_plan_test.cpp" \
    "$up/src/model/"{memory_plan,multi_gpu,peer_hooks,registry}.cpp \
    -Wl,--gc-sections -o "../r01a/memory-plan-$version" || exit
  "../r01a/memory-plan-$version" || exit
  python -B docs/b-4b-evidence/r01a_plan_fixture.py "$up" || exit
done
```

**実機の判定項目。**

- **まずプローブ単体。** 固定2版で PID／開始時刻・UUID、CUDA context の GPU 増分、cgroup／RAM のピーク、時間、正常・取消時の回収を採る。新規 ComfyUI と通常の拡張混在、XFCE 等の表示使用がある状態を含める。低余裕や観測不能は fixture で試し、意図的な OOM は起こさない。
- **次に plan と Load。** 複数の対応 adapter と非対応例で、KV、context、native `--serve`、サーバー defaults が一致することを確認する。初期割り当て、warmup、初回推論、GPU／ホストピークと余裕を測る。cache が実空きに適応する場合は `fits`／`ram` 双方を比較し、過少計上と stale 入場を調べる。確認できた構成に適用範囲を限定する。
- **最後に切替と Wake。** 標準候補の退避後の実空きと再計画、帰属できない第三者割り当ての保持、旧世代の回収、保存 Wake と cold fallback、Auto の返却と RAM floor を観測する。Vision は projector、最初の encode の一時領域、媒体処理や sidecar の費用を分けて観測し、適用拡大を別途レビューする。

公開設定、追加ノード、必須モデルプロファイルは設けない。製品変更のゲートはこの設計のレビューとユーザー承認。
