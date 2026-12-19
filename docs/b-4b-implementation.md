# B-4B Runtime・メモリ仲介

開始基準は main `464685e5e32bdc69645c8a42a82594a4858a3145`、ドラフト PR #5 の `290cf38ce966955cf45a552e4d02883d3e876e84`。B-4A の D01〜D05・R01〜R05 に基づく。内部 API を実装し、公開ノード・端子・Frontend は B-4C の対象とした。[承認済み設計](b-4a-memory-design.md)

## 観測と Load／Wake

- Integration の `memory_observation.py` が Linux の `MemAvailable` と、ComfyUI・所有子それぞれの cgroup v1/v2 メモリコントローラと可視の祖先を読む。利用可能量はホストと各 hard limit の残りの最小値。現在の圧力、入場中の制限階層や圧力イベントの変化、必要な観測の欠損では拒否する。祖先が見えない subtree mount も拒否する。サーバー設定の `ram_floor_mib` は整数で、既定と最小値は 8192 MiB。
- `memory.py` が NVML と Torch の UUID を対応付け、RAM・ドライバ空きが両方足りる場合は回収しない。RAM 単独の不足は `extra_ram_release(..., free_active=False)` を1回まで評価する。対象外 GPU の生きた ComfyUI モデルや自プロセスの割り当てを保護できない構成では、この範囲指定のない RAM 回収を使わない。GPU の退避は標準の `free_memory` に対象デバイスと候補1件以外の `keep_loaded` を渡す。1件の全ウェイト、対象 storage、host buffer／offload buffer を含む上限を RAM 予算に足す。任意のパッチ・フック、管理表の共有モジュール、DynamicVRAM の実行中 prompt 参照、上限の確認が難しい派生実装は保護する。候補の前後を計測し、必要時のみ標準 allocator の未使用予約解放を追加で1回許す。上流の allocator 解放には対象外 GPU の未使用予約領域への副作用があり得る。
- RAM の基礎予算は floor に、該当する冷間／Wake の観測最大値を加える。観測が欠ける場合は固定版のネイティブ guard の 2048 MiB 以上を見込む。冷間履歴・保存 VRAM 要件を初回 Wake から落とさない。保存状態が確認できない場合は拒否する。履歴は実効 LaunchPlan・GPU／ホスト観測範囲・cgroup の組で最大32件をメモリ内に保持する。成功した Load／Wake の前後と既存 HTTP 待機中のサンプル、Sleep の前後を利用する。圧力変化、他プロセスの使用変化、観測欠損、Wake の所有 PID 集合の変化を含むサンプルは予算に採用しない。短時間のピークは取りこぼし得る。8 GiB の余裕、ネイティブ guard、事前観測による予算は、後続ワークロードを含む成功を保証しない。[上流根拠と数式](b-4a-memory-design.md#review-r05)
- 初回の条件は過去の `V_idle` を必要としない。対象の live allocator と管理モデルを帰属できれば、正常な1候補に `T_card+B_gpu` の退避目標を使う。退避後の常駐消失、RAM、UUID・所有、最新の allocator 状態を確認する。連続する2スナップショットで対象をアイドルと確認し、バイトで報告されたドライバ空きの小さい方を既知 VRAM 要件と比較する。期限・取消・RAM 圧力・説明できない占有では Load／Wake を送らない。起動時や過去のカード空き数値を保持して入場条件には使わない。

## GPU 帰属の境界

NVML `nvmlDeviceGetMemoryInfo_v2` の driver／firmware 予約を分離し、compute と graphics 両リストの PID・開始時刻を前後で照合する。同一 PID は1回だけ加算する。行や UUID の欠落、分類の矛盾、MIG、API 非対応は観測不能として扱う。数値はバイトで比較し、出所不明の差を許容する定数は設けていない。

| 持ち主 | 照合する根拠 |
| --- | --- |
| ComfyUI | 自 PID・開始時刻、対象の標準管理モデルの storage、Torch allocator の使用／予約、検証可能な DynamicVRAM の割り当て。native allocator は active block のアドレスと要求サイズを確認する。cudaMallocAsync は標準プールの使用合計を照合し、ブロック単位の証拠は得られない。 |
| ComfyUI の CUDA コンテキスト | 既存拡張の初期化時、Managed で CUDA が初期化済みの現在デバイスに限り、自 PID の行を自動採取する。管理モデル・allocator 使用がなく、未知の拡張初期化がないと確認できる起動だけを使う。Manager、その他の有効な拡張、起動時未初期化、観測欠損では採取できない。ブート、ドライバ版、UUID・PCI bus、PID・開始時刻、可視性と allocator の一致が参照条件。取得できなかった場合も現行観測ですべてに帰属できれば入場できる。 |
| Basalt | 既存の監督ハンドル、認証・検証したリスナー、同じセッションで観測した PID と起動時刻、物理 UUID。未ロード／全体 Sleep の既知世代でも、GPU 行なしまたは使用0の証拠が必要。固定版 API でプロセス内の非ゼロのコンテキストを重量・作業領域から分けて証明できないため、その内訳を推定しない。 |
| 表示系 | コンピュート兼用行を除外して、OS 上の既知の compositor 実行ファイル、所有する表示リスナーと PID・開始時刻を照合する。既知の表示側のバイト変動は二つの最新観測でその帰属を確認する。任意の graphics クライアントは既知の表示系に含めない。 |

NVML はプロセスの合計を返す。ドライバによって配賦と allocator の値の差や、起動後に増えた CUDA コンテキスト内の使用を分類できないことがある。対応する帰属が無ければ初回入場は理由付きで拒否する。アイドル空きは毎回取り直す。同じ UUID の透過的リセットを独立に識別する NVML 世代値は利用しておらず、観測境界の変化・CUDA エラー・現在値との不一致で判断する。Gentoo での既定 allocator、AIMDO、表示環境で安全に帰属できる範囲と初回 Checkpoint 常駐後の動作は GD02 で実測する。既存の計測済み Load／Wake だけでは GD02 の初回条件を満たさない。[固定版と API の調査](b-4a-memory-design.md#review-r05)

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
