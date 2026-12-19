# B-4B-R01B — 初回入場のネイティブ計画と実機先行検証

ドラフト PR #5 の開始 HEAD は `01dae3b57c22b2338c330b6a1990696992dd4bec`。対象は Basalt 0.7.3 `7bfd9828d1e3884098b591988b09e1d44c4429a0` と 0.8.0 `bb70ebecd4fa0a0413aceaa42922f36b3fe810b7`。上流の計画と登録の契約は R01A の固定 SHA 調査を参照する。[R01A](b-4b-r01a-gpu-plan.md)

**通常の Runtime では計画経路は無効。** CPU 試験は内部の `Qualification` に証拠を注入する。Gentoo の計測ツールは明示的に実行する独立の診断。計測結果を資格へ自動変換したり、ユーザーが計画を有効にしたりする入口は設けていない。未計測時の既存の保守的な入場、Vision、External の権限、Memory Policy／Memory Control の意味は維持する。

## R01B-01　計量点と予算

1. Runtime が有効な冷間 Load 実測を持つ場合はそれを優先する。Wake では利用可能な Wake 実測と保存された VRAM の要件も適用する。冷間予算が欠ける場合だけ、単一物理 GPU、テキスト、実効 context／KV を固定した内部資格に対して独立プローブを検討する。Wake で冷間予算を省くと、上流が保存データを利用できず同じ Wake リクエスト内で冷間 Load する場合に不足する。
2. プローブの **前** は親の RAM／cgroup と NVML の実空きで一時費用を判定する。プローブ **中** の `cards[].free` は native CUDA context 作成後の `cudaMemGetInfo`。NVML と同じ計量点ではない。プローブ **後** の NVML 実空き・容量と Bridge の RAM を登録後・仲介後・POST 直前の基準にする。実行側の CUDA context は独立した実ロード観測に含める。回収を確認したプローブの一時費用はロード予算に持ち越さない。
3. すべてバイトで比較する。RAM の床 `F` は既定 8 GiB と既存のマシン単位の引上げ。プローブには `RAM_available >= F + probe_ram` と `NVML_free >= probe_vram` が必要。負荷が床を割る場合、cgroup の制約や圧力が変わる場合、プローブが資格内の RAM／VRAM 減少幅を超える場合は中止する。

| 判定 | 式 |
| --- | --- |
| 計画の冷間 RAM 費用 | `max(計測した実ロードRAM上限, host.total + 計画漏れのRAM余裕)` |
| 計画の冷間 VRAM 費用 | `max(計測した実ロードVRAM上限, cards[0].used + cards[0].reserve + 計画漏れのVRAM余裕)` |
| 最終 RAM 空き | `F + max(該当する実測冷間RAM・Wake RAM, 正のnative reserve, 計画の冷間RAM費用)`。計画を使う経路では従来の native guard を維持する。 |
| 最終 VRAM 空き | `max(該当する実測冷間VRAM・Wake VRAM, Wakeの保存VRAM, 実効min_free_vram, 計画の冷間VRAM費用)` |

`host.total` は expert、PLE、pinned の合計。計画上の GPU `used` は weights、実 backing の KV、workspace、runtime、vision、experts の合計。 `reserve` はその外側。計画漏れの余裕には、実行時 context、初回推論の一時領域や配置差のうち計画に重複しない費用を入れる。native の runtime 内訳から context 相当量を推定して差し引くことや、`kv.full` を丸ごと加えることは避ける。実測上限と計画側の費用は大きい方を使い、両者の共通分の二重計上を避ける。上流の `host.available` は Bridge の RAM 観測を置き換えない。モデルファイルのバイト数は識別記録にだけ使う。16 GiB 機で使える一般的な予算定数や未知ピークの保証は確定していない。

実測のキーには実効 `LaunchPlan`（バイナリ・pack・専用 Python・サーバー実装・shipped profiles・引数・環境）、GPU 観測 epoch と cgroup の適用階層・制約を含める。圧力イベントや観測異常をまたいだ採取は履歴に記録しない。計画は一回の入場だけに保持し、実測履歴に記録しない。次の条件を満たさない場合は期限内でも失効する。

- 同じ実効構成、物理 UUID、容量、cgroup の制約と圧力境界を観測できる。バイナリ・モデル・profile の変更を再確認する。
- RAM はプローブ後の観測から資格で測った上下幅内。GPU 空きはプローブ後の NVML と native CUDA の観測を下回らず、増加も資格で測った上限内。幅の既定はゼロ。許容する幅は同じハードウェア・ドライバ・構成で配置を含めて裏づける。
- adaptive expert cache、KV backing、host tier が空きの変化で別の配置を取る場合も適用範囲に含める。配置が変化する帯域を測定していない場合は範囲を拡張しない。構成や観測境界が変わったときはその入場を拒否する。再キュー時は、同じ資格が依然有効な場合だけ新しい観測で再計画する。

他プロセスの割り当てを足し戻さない。回収できるのは既存条件を満たす ComfyUI の標準管理候補のみ。既知の計画予算と実空きの差で仲介を検討し、全退避 RAM 費用と生きた参照を検査してから候補を一つずつ扱う。仲介で計画の有効幅を外れた場合は Load／Wake を送らない。上流が実空きで `no` を返した場合は仮想回収量で計画を通さず容量拒否にする。実測経路や従来の保守的経路で成立する標準仲介は残る。

## R01B-02・03　プローブと拒否

- R02 の起動前 `preflight`、実際の Managed 子の起動・登録後、認証済みソケットへの POST 直前が共通の入場期限に属する。hold 付き Unload からの所有再起動も同じ手順。共有 `Admission` が RAM 回収、GPU 候補、allocator 解放とプローブ回数を保持する。プローブは入場につき最大一度。
- 既存の Managed 排他・取消の下で、専用セッションの gated 子から固定 native CLI を起動する。同じ実効の `--serve`、pack、context、KV、native RAM reserve と、独立に照合した物理 UUID を指定する。UUID で絞ったプローブに限り `--gpu 0` を使う。Runtime の GPU 番号の意味は変えない。 `--plan-reclaim-mib` は渡さない。通常のサーバー登録計画は公開 API に必要な予算を返さず、上流の引数も異なるため、予算に流用しない。
- 親 PID、子 PID・開始時刻・セッション・pidfd を確認し、子の RAM 観測を行ってから実行を許可する。親喪失時は子がカーネル通知を受ける。標準出力は 64 KiB まで読み、stderr や未検証の native 出力は通常ログへ出さない。共有期限・取消時には起動済みの所有子を pidfd で停止し、最大2秒の別枠で終了を待つ。残存セッションと NVML の PID／開始時刻を確認する。回収が確認できない場合は Managed の次の処理と結果キャッシュの利用を止める。ComfyUI の再起動は、該当 PID／開始時刻と GPU の回収が別途確認できてから行う。外部のプロセスは停止しない。
- 対応を示す `fits`／`ram`、正常非対応（固定版の既知の `memory:null` 理由）、上流 `no` の容量拒否、観測異常、構成・UUID 不一致、不正応答、CLI 失敗、期限超過・取消、回収未確認を区別する。正常に非対応と確認されたときだけ従来の初回アイドル判定を使う。観測欠落、異常終了、期限超過などには緩い代替経路を設けない。

## R01B-04　適用範囲と判定

初回資格の対象は一台の物理 GPU、テキスト、明示した context と KV。通常のノード、公開設定、External、Vision には新しい適用条件を課さない。今回、通常の拡張混在時の帰属制約は製品経路に残る。解除は以下の実機証跡とレビュー後に判断する。

| 確認 | 工程 |
| --- | --- |
| テキストでプローブと実行の差を特定する | 下記の先行検証で2固定版を別々に採取。実測上限、適用する空き帯域・変動幅と再計画条件をレビューしてから有効化を判断。 |
| 既存 Dynamic Vision の回帰 | 現行経路で first encode、画像推論、所有子孫を含む Sleep／Unload／Shutdown と返却を検証。テキスト検証とは別の成否を記録。 |
| Vision への計画適用 | projector・画像 encode・expert 配置・短命な子のピークまで計画と実測の差を説明できることが条件。画像・複数 GPU の資格は今回追加しない。 |
| 固定版・カスタムノード混在での拒否 | XFCE の表示行と未知の割り当ては消費済みとして比較。CPU fixture の成功は実機での NVML 可視性、区間ピーク、プローブ費用やユーザー構成の保証に用いない。 |

## CPU 再現

```bash
python -B -m unittest -v tests.test_planning tests.test_memory tests.test_generate
python -B -m unittest discover -v
python -B -m tools.b4_probe --help
```

計画応答を差し替えた fixture で、計量点の違い、古い計画・上下の変動、独立した RAM／VRAM 不足、`reclaimed != 0`、実効 context・UUID の不一致、正常非対応と応答異常を確認する。実際の子を使う CPU fixture で取消・期限と回収未確認を観測する。Managed の模擬サーバーで起動・Load 抑止と Wake の送信抑止、External 試験で Auto と Chat のみ・他方針と内部制御の拒否・プローブ未実行を確認する。Admission fixture で保存 VRAM と冷間費用を同時に満たすことと、計画値を実測へ登録しないことを確認する。固定 Basalt 2版のソースルートで次の上流 CPU テストも各1件実行した。両版とも、上流が Wake 失敗時に同じ要求の中でモデルを再ロードするケースが合格した。

```bash
python -B -m unittest -v \
  serve.tests.test_sleep.IdleSleep.test_a_failed_wake_loads_the_model_again_at_once_and_says_so_in_one_line
```

[0.7.3 の Wake fixture](https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/serve/tests/test_sleep.py) · [0.8.0 の Wake fixture](https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/tests/test_sleep.py)

## Gentoo 実機先行検証

### 準備

- Ryzen 9 5950X、RTX 5070 Ti 16 GiB、約64 GiB RAM、swap なし。一台の物理 UUID を使用する。固定 ComfyUI・Basalt・Bridge を B-4 専用 test clone に用意し、通常ユーザーで実行する。まず軽量な対応テキスト pack、次に実運用のテキスト pack。ユーザー設定やモデルに安全判定目的の書換えを行わない。
- 永続的な `b4-acceptance/r01b/<bridge-sha>/<UTC日時>/` を権限 0700 で作成し、`umask 077` で保存する。各試行は別のファイル。両固定版の試験と再試行は別ディレクトリ。manifest に三者の SHA と dirty 状態、Basalt バイナリの SHA-256、CUDA ドライバ・カーネル・モード、GPU UUID とデバイス選択、ComfyUI PID と開始時刻、実効 context・KV、Vision モード、cgroup 階層と制約、XFCE セッションと有効な拡張の版を記録する。起動・復元手順、マスク済み設定、GUI／API ワークフロー、Bridge／Basalt のログ、各コマンドの終了コードを保管する。キー、認証ヘッダー、個人の prompt・画像・パスを共有前に除外する。
- 実機の閾値は診断用の中止条件。プローブ開始時は RAM 実空き 40 GiB 以上、VRAM 実空き 8 GiB 以上。一時費用の観測上限はそれぞれ 4 GiB、2 GiB。独立の負荷観測では RAM 16 GiB、VRAM 2 GiB を割る前に止める。各操作前に、先に測ったその操作の費用を差し引いても床を維持できることを確認する。余裕を証明できない構成は保留し、床を下げて試さない。観測欠落、UUID・PID 変更、cgroup 圧力、期限内に回収を確認できない場合があれば中止する。意図的な OOM は行わない。
- sampler の中止と実ワークロードの中止は別。観測中は ComfyUI の Interrupt と所有 Managed の停止をすぐ使える状態にしておく。sampler が終了コード2または観測不能を報告したら、保留中のワークロードを中断し、新規操作を送らず所有 GPU の返却を確認する。終了コード0は採取成功。高速な一時割り当ては NVML／`MemAvailable` の周期サンプリングの間に消えることがあり、native のロード配置ログ・cgroup のイベントや利用可能な peak counter も併記する。

### 採取例と試験順

リポジトリのルートから実行する。次の変数は専用 clone と保存先の絶対パス、固定 SHA の Basalt ソース、専用インストール、既存の選択モデルを指す。 `STAGE` は `baseline`、`load`、`generate`、`checkpoint`、`wake`、`vision` のいずれか。

```bash
umask 077
python -B -m tools.b4_probe probe \
  --output "$B4_EVIDENCE/probe-01.jsonl" --basalt-source "$B4_SOURCE" \
  --uuid "$B4_GPU_UUID" --seconds 30 --tag xfce-mixed \
  --root "$B4_INSTALL" --python "$B4_PYTHON" --model "$B4_MODEL" \
  --context 8192 --kv int8
printf '%s\n' "$?" > "$B4_EVIDENCE/probe-01.exit"

python -B -m tools.b4_probe "$STAGE" \
  --output "$B4_EVIDENCE/${STAGE}-01.jsonl" --basalt-source "$B4_SOURCE" \
  --uuid "$B4_GPU_UUID" --seconds 90 --watch-pid "$COMFY_PID" --tag xfce-mixed
printf '%s\n' "$?" > "$B4_EVIDENCE/${STAGE}-01.exit"
```

1. 負荷のない XFCE と通常の拡張を有効にした XFCE で各 workload の開始前／中／終了後の状態を各3回採取。GPU rows の PID／開始時刻と表示／計算の種別を記録する。NVML または `/proc` の読み取り不可は別分類。構成を変えずに繰り返す。合計 VRAM と PID 別使用量の差は説明できる範囲を記録し、正体不明分を回収量に足さない。
2. 各固定版で単体プローブを3回。起動時の CUDA context と plan の CUDA free、同時点に近い NVML free、親子 RAM、各 PID の時刻、停止後の状態・所要時間を比較する。未回収 PID／セッション／VRAM があれば後続試験へ進まない。圧力、配置の変化、測定不能を独立に記録する。
3. プローブを停止した状態で既存契約のテキスト冷間 Load と短い初回推論を各3回。同じ pack、context、KV を用い、同じ GPU 空き帯域で別の観測としてプローブ値と照合する。 `load` と `generate` を時間とサーバーログで区別し、weight／KV／expert の配置、native guard、推論 workspace、初回ピーク、Auto 後の所有 GPU と RAM を記録する。計画より大きいピークや、VRAM 空きの変化で RAM に移った expert は別記する。通常 Runtime が計画を使わないため混在環境で入場を拒否した場合はその理由を保存し、既存の安全な条件で測れる段階へ戻る。
4. 新規 ComfyUI プロセスで Checkpoint を RAM だけに読み込んだ場合と画像処理で対象 GPU に配置した場合を各3回。保護したい論理参照と標準モデル候補を記録し、空きが十分な場合の保持と、回収が必要かつ予算内の場合の安全な退避を別試行にする。Checkpoint の再実行、再読込、同じモデルオブジェクトの継続使用をそれぞれ記録。プローブが `no` ならそこで容量拒否を記録する。安全な量の標準解放が可能と独立して確認できた場合だけ、新しい試行として解放後に再度測定する。
5. Sleep→Wake を3回と、所有 Unload 後の冷間 Load を3回比較。保存 VRAM、RAM guard、復帰前後の空きと状態を記録する。自然に cold fallback が発生した場合は同じ設定で native ログから確認し、区別する。再現しない場合は「実機では未観測」とし、冷間フォールバックが可能な Wake の予算は CPU fixture の結果を引用する。意図的なOOMや所有状態の破壊で誘発しない。
6. 現行 Dynamic Vision で、テキスト開始から first encode、画像の推論、Sleep／Unload／Shutdown を観測して、必要な子・GPU 行と回収を記録する。初回計画の適用からは除外し、既存の Vision の成否と計画の適用可否を別々に報告する。

実機資格の提出は、各試行の生ログで説明できるプローブの上限・負荷の上限、配置の変化が追える空き帯域、回収確認と中止判断を揃えてから行う。今回の記録は実機先行検証の準備まで。
