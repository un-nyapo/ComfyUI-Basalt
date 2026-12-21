# B-4B-R01B — 初回入場のネイティブ計画と実機先行検証

**工程状況。** ネイティブ計画はB-4基本機能から分離した独立課題。通常Runtimeで無効、第2段階は未実施・保留。手順と証跡を再開時の参照資料として保持する。[独立課題の再開条件](b-4c-implementation.md#独立課題として保留したネイティブ計画)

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
- 親 PID、子 PID・開始時刻・セッション・pidfd を確認し、子の RAM 観測を行ってから実行を許可する。親喪失時は子がカーネル通知を受ける。標準出力・標準エラーを各64 KiBまで読み、標準エラーは上流の既知のモデル非対応を判別するためだけに使う。生出力は証跡や通常ログには含めない。共有期限・取消時には起動済みの所有子を pidfd で停止し、最大2秒の別枠で終了を待つ。残存セッションと NVML の PID／開始時刻を確認する。回収が確認できない場合は Managed の次の処理と結果キャッシュの利用を止める。ComfyUI の再起動は、該当 PID／開始時刻と GPU の回収が別途確認できてから行う。外部のプロセスは停止しない。
- 対応を示す `fits`／`ram`、モデル非対応（固定版が報告するadapter未登録／build対象外）、計画の正常非対応（固定版の既知の `memory:null` 理由）、上流 `no` の容量拒否、観測異常、構成・UUID 不一致、不正応答、CLI 失敗、期限超過・取消、回収未確認を区別する。正常に非対応と確認されたときだけ従来の初回アイドル判定を使う。観測欠落、異常終了、期限超過などには緩い代替経路を設けない。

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

第1段階は環境確認と軽量テキスト pack の単体プローブ。通常の Runtime を通さず、ここで採った結果は資格に転用しない。詳細な計画の採取方法、終了分類、B-2／B-3 環境の再利用、証跡の返却手順を別紙にまとめた。[Gentoo 第1段階手順](b-4b-r01b-gentoo.md)

| 段階 | 次に確認すること |
| --- | --- |
| 1. 環境・単体プローブ | Basalt 0.7.3／Gemma 4 12B は3/3 PASS。NVML修正確認済み。[受入記録](b-4b-r01b-stage1-record.md) |
| 2. Basalt 単独 | 監督付き単体試験で冷間LoadからShutdownまでを採取。Gemma 4 12Bは試験余裕の事前評価で保留。[実行・返却手順](b-4b-r01b-stage2.md) |
| 3. Checkpoint と拡張混在 | 新規 ComfyUI プロセスで RAM 先行ロードと GPU 事前常駐を各3回。通常の拡張・XFCE で、保持、必要時の標準候補の退避、再実行・再読込の有無を区別。 |
| 4. Dynamic Vision | 現行経路の first encode、画像推論、Sleep／Unload／Shutdown、所有子孫の GPU 返却を確認。テキスト計画の適用外。 |
| 5. 証跡レビュー | 実測上限、プローブ費用、計量点の差、adaptive cache の配置と適用できる空き帯域・変動幅をレビュー。適用容量範囲の確定と通常経路の有効化はその後。 |

段階2以降で補助 sampler を使う場合は、既存の B-3 ツールによる操作前・中・後の snapshot、Runtime 状態、所有 PID と GPU 回収を併記する。期限内に独立した操作証跡を揃えられない場合は未完了として扱う。[既存の Gentoo 受入](b-3-gentoo.md#3-所有-pid-と-gpu-の照合)
