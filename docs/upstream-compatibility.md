# 上流API・互換性調査（B-0E）

## 調査対象

調査日 **2026-12-16 JST（2026-12-15 UTC）**。上流の既定ブランチを確認して下記のコミットを取得し、公式資料と実装を突き合わせた。下表のリリース番号は調査時の参照情報。B-2 で実機に使用した版と対応下限は[正式受入記録](b-2-acceptance-record.md#対応下限と実機検証環境)を参照する。Basaltは調査中のmain更新を反映し、旧取得点 `325143ece2bd30998eb539c5e37cb3c8bd491f49` からの[差分][basalt-review-diff]を確認した。

| 対象 | 調査リビジョン | 参照した版情報 |
| --- | --- | --- |
| `jesdga95/basalt` | `main`、[`bb70ebecd4fa0a0413aceaa42922f36b3fe810b7`][basalt-revision] | CMake上の版は0.8.0。[CMakeLists.txt][basalt-version] |
| `Comfy-Org/ComfyUI` | `master`、[`48fda4d98b8af6057f294cc2e41f2d1750149455`][comfy-revision] | ソース上の版は0.49.0。公式開発資料も同日に参照。[comfyui_version.py][comfy-version] · [公式資料][comfy-doc] |
| `Comfy-Org/ComfyUI_frontend` | `v1.61.21`、[`1082394b04f364e9298afc4a00741fff05ecc423`][frontend-revision] | 調査時のComfyUIが指定するパッケージは `comfyui-frontend-package==1.61.21`。[requirements.txt][comfy-requirements] |
| `nokeepai/Qwen4-35B-A3B-Unbound-Basalt` | [`v1.4`][unbound-tag]、`a45a4629b54a99211d29ca87ee956a6e6c74c4e7`。調査時mainは `379b092470d8424b25ec62049c96654acb3dac1f`。 | モデルカードと2種類のJSONは取得した両リビジョンで同内容。配布元の動作報告はBasalt v0.7.3のテキスト推論。[README.md][unbound-card] · [配布元main][unbound-main] |

## Basalt

### 起動と設定

- 正式なCLIは `bin/basalt serve --config FILE` または `bin/basalt serve MODEL.basalt`（`--model FILE` も可）。`--python PY` で指定でき、Linuxではインストール側の `.venv/bin/python` が使用可能なら優先し、なければ `python3` にフォールバックする。C++のランチャーがモデル・設定の引数を絶対パス化し、インストールルート（通常は `bin/` の親）をcwdにし、doctor相当の事前確認の後で `PY -m serve.server --engine-bin <自身>` に渡す。Linuxは `execvp` でプロセスを置換し、Windowsでは起動したPythonを待つ。ソースビルドの `python_env` はデフォルトで `uv sync --locked --inexact` を実行し、Python要件は3.12以上。ManagedではComfyUI側へフォールバックしないよう、存在・実行可否を検証した専用Pythonを明示する。[公式ビルド手順][basalt-build] · [serve.cpp][basalt-launch] · [system.cpp][basalt-python] · [process.cpp][basalt-exec] · [pyproject.toml][basalt-deps]
- JSON v2の構造は `models`（最低1件の `model`）、任意の `engine`、任意の `server`。モデル相対パスは設定ファイルの置かれたディレクトリ（symlinkの場合は指定名の側）基準。モデルエントリーが共通 `engine` を上書きし、CLIはファイル設定より優先される。`--config` とCLIの `--model`・`--alias` の併用は拒否される。未知のキーや適用スコープ、モデル別フラグを検証する。`basalt config check FILE --json` は構造、値とフラグの照合に利用できる。ファイル存在、GPU適合、ポートは別途確認する。[構成リファレンス][basalt-config-doc] · [config.py][basalt-config] · [config check][basalt-config-check]
- `--lazy` はモデルを指定した上でエンジンを未ロードで登録する。リスナーはモデル登録や初回ロードより先に応答する。通常の非模擬起動はモデルファイルとエンジンを要し、`--lazy` でもモデル登録時の検査とGPUプランは行う。単一モデルでは `--lazy` により番号指定またはCPUのVision sidecarが無効化され、`dynamic` は維持される。[server.py 起動検査][basalt-prechecks] · [リスナー開始][basalt-bind] · [登録と初回ロード][basalt-startup] · [sidecarの無効化][basalt-lazy] · [起動時Vision構成][basalt-vision-setup]
- `--host` は既定で `127.0.0.1`、`--port` は8080。調査版では `--port 0` を受け付けるが、起動ログは引数値 `0` を出す。割当後のポートを安定して通知するCLI契約は確認できなかった。Managedのautoは、ループバックで空き候補を取り、正のポートを明示して起動する案。事前確保とbind間に競合し得るため、有限回の候補選び直し、所有確認、明示エラーで処理する。固定ポートでは競合を報告する。[server.py ポート検査][basalt-port] · [リスナー開始][basalt-bind]
- APIキーはCLI `--api-key` または `--api-key-file`（1行目、両方指定はエラー）。JSONにキーは置けない。APIは `Authorization: Bearer KEY` または `x-api-key` を受け、欠落・不一致なら401。認証なしのネットワーク公開に対して調査版は警告を出すため、Managedはbind先と認証を明示する。キー未設定時のHostチェック、ブラウザのOriginチェックは接続先やプロセスの所有確認とは別の機能。制御POSTはJSONと、Originが付く場合は同一・信頼済みOriginを要する。[設定と既定値][basalt-server-options] · [server.py 認証・警告][basalt-bind] · [認証ハンドラー][basalt-auth] · [制御のOrigin検査][basalt-origin]
- `--web-port` 分離時、生成・`/v1/status`・`/v1/models`はAPI側、`/v1/load`・`/v1/unload`・`/sleep`・`/wake`・`/v1/vram`などの制御はWeb側。別の側では404になる。両側に `/health` とOpenAPI資料がある。Managedの初期は単一リスナーを指定し、ExternalではAPI側のURLを使う。[運用資料][basalt-split-doc] · [handler.py ルーティング][basalt-routes]

### 状態・モデル一覧・制御API

`GET /openapi.json` はOpenAPI 3.1。 `/docs`、`/redoc` も実装されている。型やルートの確認には実装も参照する。例えばモデル一覧はOpenAPIの概要に「loaded models」とあるが、実装では起動設定に含まれる全モデルが対象となる。 [公式API資料][basalt-api-doc] · [OpenAPI定義][basalt-openapi] · [モデル一覧の構築][basalt-list]

| メソッドとパス | 調査版の応答・用途 |
| --- | --- |
| `GET /health` | 別名 `/api/health`。認証不要。 `service`、`status`、`api_key`、モデル名、`loaded`、`loading`、`percent`、`swap` など。登録初期は503 `starting`、ロード中は既定200で状態に表れ、`--health-loading 503`なら進行情報とRetry-After付き503。 `status: "ok"` はHTTPリスナーに関する応答にも使われる。[handler.py][basalt-health] |
| `GET /v1/models`、`GET /v1/models/{model}` | 一覧は `object: "list"` と `data`、同じ行を `models` にも返す。1件取得は一覧の `id` に照合し、未登録なら404。行には `status.value`（starting / failed / unloaded / loading / loaded）、モデル登録後は `asleep`、`context_length`（取得時）、入力モダリティ、`reasoning.supported_efforts` と `reasoning.default_effort`、対応する場合の `kv`。選択可能性とロード済みは別に判断する。[一覧のハンドラー][basalt-reads] · [モデル行][basalt-model-entry] · [登録時の行][basalt-registry] · [1件取得][basalt-get-model] |
| `GET /v1/status` | 現在表示対象のモデルに関する `loaded`、`loading`、`asleep`、`load`、`auto_load`、`external_sleep`、`engine`、`activity.in_flight`、`concurrency`、`last_timings`、`vision` や `machine` に、一覧 `models`、`swap`、登録進行 `startup` を併せる。 `startup.state: "ready"` は登録終了を表すため `startup.failed` と対象モデルを照合する。表示対象は切替先、全体Sleepの対象、現在または先頭モデルの順。複数常駐時の `loaded_models` は条件付き。[状態のハンドラー][basalt-reads] · [状態フィールド][basalt-status] · [ルーターと登録][basalt-list] |
| `GET /props?model=NAME`、`GET /metrics?model=NAME` | `/props` でモデルの既定生成設定（一部はllama.cpp名）、`chat_template_caps`、`modalities`、`basalt.capabilities`、取得できる場合はエンジン版。能力配列は限定的で、`/props` はロード中に待つ・状態次第で503を返す。 `/metrics` はJSONとPrometheusの選択が可能。これらは診断・能力判定の補助で、プロセス所有の根拠や個別リクエストの値としては使えない。[props実装][basalt-props] · [メトリクスのハンドラー][basalt-metrics] |
| `POST /v1/load` | JSON `{"model":"NAME"}` で登録済み構成を先行ロード／切替。省略・nullは表示対象。成功200で `status: "loaded"` とモデル状態。同一の起きている構成は `ensure_loaded` で再利用される。条件により待機、409 busy、404不明、503ロード失敗・全体Sleep保持中。別名 `/models/load`、表示対象向けの `/load` がある。[handler.py][basalt-load] · [ensure_loaded][basalt-ensure] |
| `POST /v1/unload` | 指定形はLoadと同じ。成功形は `status: "unloaded"` と状態、既に未ロードなら `"not loaded"`。実装上 `"unsupported"` も200で返り得る。処理中は409、終了できないエンジンは503。ロード構成を保持するため、全体Sleepの保持中を除き、次の要求で再ロードし得る。別名 `/models/unload`、表示対象向けの `/unload` がある。[handler.py][basalt-load] · [unload実装][basalt-unload] · [エンジンの保持][basalt-engine-restart] |
| `POST /sleep`、`POST /wake` に `{}` | サーバー全体の操作。200 `{"status":"asleep"}` でモデルをRAMに保持し、Vision sidecarも停止する契約。明示Wakeまで生成・切替・Loadが503。Wakeは必要ならエンジンをロードし、成功は200 `awake`。失敗時に保持が残る。全体Sleep中のUnloadは復帰せずにプロセスを破棄し、保持は別に残る。成功状態での反復は上流が冪等と記載している。[公式Sleep資料][basalt-sleep-doc] · [ルーター実装][basalt-sleep-router] · [サービス実装][basalt-sleep-service] |
| 同じSleep/Wakeに `{"model":"NAME"}` | 指定モデルのみ。サーバー全体の保持が付かず、モデルは次の推論等で自動Wakeする。未ロードのモデルはこのWakeだけではロードされない。既に全体保持中、推論・キュー・遷移中は409になり得る。[handler.py][basalt-sleep-http] · [モデル別実装][basalt-sleep-router] |
| `POST /v1/vram` | `{"reserve_mib":N}`（0以上の整数、nullは起動時の値）で対応エンジンのElastic VRAMを調整。適用・保留は200または202と応答・状態項目で判別。GPU解放の初期機構には含めない。[公式VRAM資料][basalt-vram] |
| Shutdown | 調査したルートとOpenAPIではHTTP Shutdownは確認できなかった。独立したサーバープロセスはSIGTERM / SIGINTで停止し、ルーター・HTTP・エンジン・Visionを閉じて残る管理子を回収する実装。LinuxでBasalt自身が作る子には親消滅時の終了対策がある。ComfyUIとBasalt間の所有・終了はプロジェクトで扱う。[server.py 終了処理][basalt-sigterm] · [子のライフライン][basalt-lifeline] |

**状態とメモリの解釈。** `loaded` はエンジンの生存を含むため、Sleep状態でも真になり得る。状態、対象モデル、`external_sleep` を併せて観測する。Sleepの主な拒否は409 busy、501 unsupported、503 `no ram` / `not loaded` またはエラー。未知のモデル名は404。 `no ram` の応答は得られた場合に `ram_free_mib`、`state_mib`、`keep_mib` を含む。上流はLinuxの `MemAvailable` とGPU状態量を見て退避後に8 GiBの余裕を確認する経路を持つ。運用時RAM guardの `ram-reserve-mib`（既定2,048 MiB）とは別の判定で、計測が得られない経路や後からのメモリ消費もある。モデル単位のSleepの実装は全体Sleepのsidecar停止経路を通らない。GPUをComfyUIに渡すManaged Autoには全体Sleepを候補とし、Vision後の実測・期限切れ時の再照会・解放失敗の後処理を受入条件に含める。[Sleep応答][basalt-sleep-http] · [RAM判定][basalt-sleep-ram] · [RAM guard][basalt-ram] · [Sleep実装][basalt-sleep-service] · [エンジン生存判定][basalt-engine-restart]

複数モデルを設定でき、`max-loaded-models` の既定は1。登録済みエントリー間を推論リクエストまたは `/v1/load` で切り替えられる。任意パスの動的登録や、稼働中に `max-context`・KV・Visionなどの起動構成を更新する公開APIは今回の範囲で確認できなかった。単一構成で起動した場合は変更モデルを含む構成での再起動が必要となる。複数登録を採用するなら、切替先が登録され、実効設定が完全一致し、同時常駐やパーキングを校正できる場合に限って利用を検討する。[モデルルーターの公式資料][basalt-router-doc] · [起動時モデル設定][basalt-config] · [Loadの実装][basalt-load]

### 推論・応答・中断

- 推論は `POST /v1/chat/completions`。JSONは `model`（一覧のID）、`messages`（`role` と `content` の配列）、任意の `stream`・生成設定。単一モデル時は、存在しない非空の名前を送っても実際のモデルで応答する実装がある。クライアントは送信前に一覧のIDを確認し、応答の `model` を照合する。 `n` は省略、nullまたは整数1を受け入れ、2以上は400。[Chat API定義][basalt-chat-schema] · [モデル解決][basalt-route-model] · [選択数の検査][basalt-chat-n]
- 非ストリーム200は `id`、`object: "chat.completion"`、`model`、`choices[0].message.content`（文字列またはnull）、必要に応じて `reasoning_content`、`tool_calls`、`choices[0].finish_reason`、`usage`、任意の `timings`。 `finish_reason` は主に `stop`、`length`、`tool_calls` で、内部の中断や一部エラーも `stop` に写り得る。 `usage` はprompt/completion/total tokensと、取得可能なcached/reasoning tokens。 `timings` は `prompt_ms`、`predicted_ms`、`prompt_per_second`、`predicted_per_second` などのリクエスト単位の計測。ロード・Sleep・Wakeの経過時間はクライアント、プロセスのVRAMと利用可能RAMはOSの観測も利用する。[生成結果の組立][basalt-chat-result] · [usageと終了理由][basalt-chat-usage] · [timings計算][basalt-timings] · [公式タイミング資料][basalt-timings-doc]
- `stream: true` はSSE。 `choices[0].delta.content` と `delta.reasoning_content` を別々に連結する。keep-aliveコメント、終端 `data: [DONE]`、`stream_options.include_usage: true` の空choicesのusageチャンクを扱う。通常のエラーはJSONの `error.type`・`error.message` など。400（入力）、401（認証）、404（未知）、409（競合）、429（キュー制限）、503（登録・保持・エンジン異常等）があり、一部のエラーはSSE接続後にエラーイベントで届く。成功扱いには本文・終端・エラーを確認する。[Chat処理][basalt-chat-handler] · [usageチャンク][basalt-chat-usage] · [HTTPエラーの処理][basalt-http-errors] · [キュー制限の資料][basalt-router-doc]
- Chat以外に `POST /v1/completions`（生のprompt継続）、`/v1/messages`（Anthropic形式）、`/v1/responses`（入力を毎回渡すステートレスな生成）、tokenize等がある。結果・ストリーム形式はそれぞれのスキーマを使う。利用する初期経路はChat Completions。EmbeddingやOpenAIのバッチAPIは調査版では未実装ファミリー。[公式API資料][basalt-api-doc] · [ルーティング][basalt-routes] · [推論ルート][basalt-route-model]
- 上流はキュー中や生成中にソケット切断を検知し、内部の `STOP` / `BSTOP` で止める経路を持つ。一般の推論中断HTTPルートは確認できなかった。 `POST /v1/answer_now` は `request_id` やセッションでThinkingを早期終了し、同じ応答の回答を続ける機能。 `finish_reason: "stop"` や切断だけでエンジンの停止確認はできない。中断・期限超過後は状態を再照会し、Managedの所有境界内でのみ復旧する。異常終了後に次回ロードでエンジンを再起動する経路や上流側リトライがあるので、同じ生成の再送は避ける。[切断監視][basalt-client-watch] · [キュー待機][basalt-queue] · [エンジンの停止][basalt-stop] · [バッチの停止][basalt-bstop] · [answer_now資料][basalt-answer] · [再起動][basalt-engine-restart]

### Sampling・Thinking

リクエスト値、サーバー起動設定、モデルの `sampling` メタデータ、エンジン既定の順に適用される。未指定（またはnull）のSamplingは下位の既定に委ねる。表の末尾列は、上位の既定を供給しない場合の調査版serveエンジンの初期値または意味。Model Loaderの既定とは独立しており、上流が値を補う場合は `/props` と実効設定を参照する。数値にNaN・InfinityやJSON booleanは使えない。整数相当を受け入れるフィールドもクライアントは整数で送る。[設定資料][basalt-sampling-doc] · [バリデーター][basalt-sampling] · [既定値の適用][basalt-defaults] · [モデルメタデータ][basalt-cache] · [エンジン初期値][basalt-engine-sampling] · [Seedの初期化][basalt-seed-init]

| Chatの指定 | 型／範囲（抜粋） | 省略時・中立値 |
| --- | --- | --- |
| `temperature` | 有限数 ≥0 | エンジン初期値0（greedy）。 |
| `top_k`、`top_p`、`min_p` | 整数 ≥−1、0＜値≤1、0≤値≤1 | それぞれ0（−1も無効値）、1、0。 |
| `repetition_penalty`、`presence_penalty`、`frequency_penalty` | 有限数。repetitionは正値。 | それぞれ1、0、0。 |
| `penalty_last_n` | 整数 0〜4,096 | docs記載は64。エンジンの要求パーサーは省略時0で初期化するため、実効値はモデル／サーバーの補完も確認する。 |
| `seed` | 整数 −2⁶³〜2⁶⁴−1 | エンジンは省略時に時刻ベースの値。明示値の再現性は同一モデル・実行条件で受入する。 |
| `max_completion_tokens`、`max_tokens` | 整数 ≥−1。両方を送る場合、最初の非ゼロ値を前者優先で選択する。 | 省略、0、−1は残りのコンテキスト。超過時の挙動は `fit-max-tokens` 等の影響を受ける。[上限の検査][basalt-max-tokens] · [コンテキストの扱い][basalt-prompt] |
| `stop`、`logit_bias` | `stop` は文字列1つ、または最大4件の文字列配列。 `logit_bias` はtoken IDと有限な−100〜100のバイアスの辞書。 | `stop` の空文字は除外。 `logit_bias` は対応エンジンと語彙が必要で、明示値が未対応なら拒否される。[stop実装][basalt-stop-strings] · [logit_bias実装][basalt-logit-bias] |
| `tfs`、`typical`、`top_a`、`xtc_probability`、`xtc_threshold` | 0〜1、しきい値のみ0〜0.5。 `tfs` と `typical` は0 / 1で無効。 | 有効値は上流の `--more-samplers on` と実効 `top_k` 1〜64が必要。既定では無効。 |
| `dynatemp_min` / `max` / `exponent`、`smoothing_factor` / `curve` | 有限数。curve以外は非負。 | min=max・factor 0で無効。有効値の要件は前行と同じ。 |
| `thinking_temperature`、`relaxed_drafting` | 有限数 ≥0、または後者は0〜1 / `false`。 | Thinking用温度は未指定なら上流設定に従う。draftingの緩和は対応モデルのみ、既定off、0 / falseは厳密モード。 |

Greedyの基本指定は `temperature: 0`。調査版は通常の既定ペナルティを落とすが、明示ペナルティやバイアスは選択に影響する。 `thinking_temperature` が起動設定から補われる場合には、Thinking中に温度を変更する経路がある。GreedyとThinkingを併用して両フェーズをgreedyにする場合は、対応を確認してThinking用温度も0にする案を試験する。Customで画面に残った値やAdvancedの確率設定がGreedyに混入しないことを検証する。[既定値の適用][basalt-defaults] · [フェーズ別Sampling][basalt-phase] · [公式Sampler資料][basalt-sampling-doc] · [オプション有効化][basalt-optional-samplers] · [エンジン側検査][basalt-engine-ranges]

ThinkingのAutoは指定を省略して上流・モデルの既定を使う。OffはChatの `enable_thinking: false` または `reasoning_effort: "none"` が認識される。実装はOffを優先し、テンプレートによっては最小段階でも短い推論ブロックが出る。現行Chatのパーサーはトップレベルの `enable_thinking: true` を強制Onとして扱わず、OpenAPI記載のトップレベル `thinking` booleanも共通スイッチとしては読まない。 `chat_template_kwargs.thinking` 等のOff指定、`reasoning_effort` の有効段階をモデル別に確認して On を割り当てる。現調査版はテンプレートを実際にレンダリングして同じ結果の段階をまとめ、`reasoning.supported_efforts` と `reasoning.default_effort` をモデル一覧に出す。たとえば公式資料ではQwen4の `medium` は `high` に対応する。 `default_effort` は段階がない場合などにnullとなり、既定でOffなら `none`。これはモデルの能力を見分ける材料で、実際の応答の分離は別途検証する。`reasoning_budget_tokens`、`thinking_budget_tokens`、`reasoning_budget`、`thinking.budget_tokens` の順でbudgetを解釈する。 `reasoning_budget: 0` はThinking Off、`reasoning_budget_tokens: 0` はbudgetを外す指定。reasoningの出力は構造化フィールドを優先し、モデル別検証なしの本文切り落としは避ける。[OpenAPIの記載][basalt-chat-schema] · [Chatの設定処理][basalt-thinking] · [テンプレートの挙動][basalt-thinking-default] · [段階と既定の算出][basalt-efforts] · [モデル一覧の公式資料][basalt-router-doc] · [budget実装][basalt-defaults]

### Vision・Profile候補

- Visionは起動設定の `vision`（`off`、`dynamic`、`cpu`、GPU番号）と `.basalt` 内のプロジェクタ・モデル別対応を要する。 `dynamic` はエンジン内、CPU／番号指定は `basalt-vision` sidecarの経路。dynamicのみ対応するモデルがある。ManagedのLoaderで変更したVisionは起動構成の一部、Externalでは接続先の能力に従う。[公式Vision資料][basalt-vision-doc] · [モデルファイルのVision実装][basalt-vision-pack]
- Chatのユーザーメッセージの `content` は文字列、または `{"type":"text","text":"…"}` と `{"type":"image_url","image_url":{"url":"data:image/png;base64,…"}}` 等の配列。上流は複数パートを順序付きで処理し、Vision無効、システムプロンプト中の画像、パート欠落、モデル・テンプレート不適合やコンテキスト不足を判定する。複数画像の内容認識はモデル別の実機試験で確認する。[Chatスキーマ][basalt-chat-schema] · [パート正規化][basalt-media] · [Vision入力の検査][basalt-prompt]
- ComfyUIで画像をエンコードした `data:` URLを送る案。クライアントから任意ファイルパス、URL取得許可、共有一時ファイルを要求しない。上流の既定HTTP payloadは256 MiB、画像の個別上限は32 MiB・64メガピクセル（実装 `64 << 20`）、画像データ合計には別の制限がある。Base64拡大とモデルの画像トークンも考慮する。Managedは `--image-remote-only` を候補とし、許可ホスト・ディレクトリの継承を避ける。上流の既定ではローカルと判定されたリクエストにファイル・HTTP画像ソースも許す。[ソース許可規則][basalt-image-doc] · [バイト上限と選択][basalt-images] · [画像処理の上限][basalt-vision-limits] · [サーバー設定][basalt-server-options]
- Loaderの `context_length` はエンジンの `max-context`、`kv_cache` はモデル別の `kv`、`vision` はエントリー側の `vision` が対応候補。調査文書の `max-context` 既定は8192、`vision` はoff、KVはモデル別で、`/v1/models` が対応値を持ち得る。Advanced Model Settings候補は `gpu` / `gpu-mode`、`vram-reserve-mib`、`ple-io`、`expert-cache`、`spec`、`drafter`、`prefill`。型・対応はモデル別。 `relaxed-drafting`、`route-tail-skip` 等の出力に影響する機能はプロジェクトの既定では有効化しない。[GPU・モデル設定][basalt-engine-options] · [Vision設定][basalt-vision-options]
- 配布元 `v1.4` の2つのJSONはv2で1エントリー、alias `unbound`、GPU 0、KV `int8`、`max-context: 8192`、server.port 8090。差はモデルのファイル名。設定ファイルにはVisionやSampling値の明示がない。モデルカードのテキスト検証はv0.7.3で行われており、実際のPRE起動設定や調査版での重みの動作は未確認。Profileでは対応エントリーとファイルの紐付けを検証し、選択済みロード設定のみを新規構成へ反映する。portや `vision-exe` などは環境側で管理する。[IQ4_NL JSON][unbound-iq] · [Q8_0 JSON][unbound-q8] · [モデルカード][unbound-card]

## ComfyUI

| 項目 | 調査版の契約と実装候補 |
| --- | --- |
| ノード登録 | `custom_nodes` のパッケージは `__init__.py` からロード。V1は `NODE_CLASS_MAPPINGS` と任意の `NODE_DISPLAY_NAME_MAPPINGS`。V3は `comfy_entrypoint()` → `ComfyExtension` → `on_load()`、`get_node_list()`。 `io.ComfyNode` で `define_schema` と `execute` を定義し、独自型は `io.Custom` を使える。V1とV3の両入口がある場合はV1側で戻る。Dynamic Comboを標準利用するなら初期の候補はV3。対応最低版はリリース機能の試験で決める。[登録実装][comfy-loader] · [V3拡張][comfy-extension] · [例][comfy-example] · [型定義][comfy-io-types] · [公式V3資料][comfy-v3-doc] |
| モデル探索 | `folder_paths.add_model_folder_path` とカテゴリの拡張子登録で `basalt` を追加。新規カテゴリの拡張子は空集合（全拡張子）から始まるため `.basalt` を明示する。 `folder_paths.models_dir` で `--base-directory` 等を尊重。 `extra_model_paths.yaml` は先にパスを追加するので、拡張子を追加する時は既存の探索ルートと優先順を維持する。 `get_filename_list` は再帰探索・拡張子フィルタ・重複排除・ディレクトリmtimeでのキャッシュ、`get_full_path` は先頭で見つかった同名ファイルを返す。モデル実体の更新チェックは別途必要。[デフォルトのパス][comfy-paths-base] · [探索実装][comfy-paths] · [追加パス読込][comfy-extra] · [main.py][comfy-extra-start] |
| 標準UI | `io.DynamicCombo.Option/Input` でモードごとに子入力を定義する。このフロントエンド版は選択時に子ウィジェットを差し替え、以前の値を保持する。フロントエンドの自動更新は、指定されたINTの範囲に加え、安全な数値範囲を適用する。バックエンドは選択中の枝を展開し、入れ子に組み立てる。標準のSTRING入力（複数行と接続）、`INT` と `control_after_generate` を採用候補とし、保存・再読込とSeed精度・境界はブラウザで試験する。API経路から入力された見えない古い値も、送信ペイロードはモードに基づき選別する。[Dynamic Combo定義][comfy-dynamic] · [組み立て][comfy-list-exec] · [標準使用例][comfy-textgen] · [フロントエンド実装][frontend-dynamic] · [Seed設定][comfy-seed-doc] · [フロントエンドの数値制御][frontend-seed] |
| Settings | `WEB_DIRECTORY` 経由のJS拡張と `app.registerExtension` の `settings` が使える。標準設定はユーザー別 `comfy.settings.json` とGET/POST `/settings` に出る。UIには非機密の環境設定を寄せ、認証キーはバックエンドの保護された別の経路で扱う。[拡張ロード][comfy-loader] · [フロントエンド設定登録][frontend-settings] · [設定保存とHTTP実装][comfy-settings] · [公式Settings資料][comfy-settings-doc] |
| IMAGE、リスト | `IMAGE` は `torch.Tensor`、原則 `[B,H,W,C]`（RGB、通常0〜1）。B軸とComfyUIのリストはそれぞれ別の処理単位。ComfyUIは通常リストを要素ごとに実行し、短い入力は最後の値を補う。 `INPUT_IS_LIST`（V3は `is_input_list`）でリスト全体を受け、 `OUTPUT_IS_LIST`（V3では出力の `is_output_list`）で結果のリストを連結する。画像・回答・reasoning・履歴・統計を同じ順序にして、個別のバッチでGPUの取得を一度にする方法をB-3で検証する。[画像型の公式資料][comfy-image-doc] · [リスト公式資料][comfy-list-doc] · [リスト処理][comfy-list-exec] · [出力連結][comfy-list-output] · [V3リスト指定][comfy-lists-io] |
| キャッシュと副作用 | キーはノード入力と祖先のシグネチャを含む。V1 `IS_CHANGED`／V3 `fingerprint_inputs` は等値比較する値を返す。フックは基本的にリテラル入力を受け、リンク先の実行結果には依存できない。実体更新をLoader側などの適切な位置で反映する。 `OUTPUT_NODE` / `is_output_node` は到達の起点だがキャッシュヒット時に実行は省略され得る。 `NOT_IDEMPOTENT` はキーにノードIDを足す機能。同じノードに対し毎回の副作用を保証するには別の仕組みが必要。B-4の候補は接続による依存と変化するfingerprint。[キャッシュ実装][comfy-cache] · [フックの引数][comfy-fingerprint] · [実行の短絡][comfy-cache-hit] · [実行起点][comfy-outputs] · [公式キャッシュ資料][comfy-fingerprint-doc] |
| 中断と並行性 | `POST /interrupt` は `prompt_id` 指定または全体で中断を知らせる。エンジンは次の実行点などで中断を確認し、ネットワークI/Oの停止やBasaltのリクエスト終了はRuntimeで扱う。ノードのチェックには `comfy.model_management.throw_exception_if_processing_interrupted()` などの内部経路がある。 `--max-concurrent-workflows` は既定1で、2以上の場合はasyncノード待ちの間に別ワークフローが進み得る。B-2の共有GPU受入は標準の直列実行を対象とし、並行時の引き渡しは別途検証する。[interruptハンドラー][comfy-http-interrupt] · [実行側中断][comfy-exec-interrupt] · [実行ループ][comfy-worker] · [CLI既定][comfy-concurrency] · [中断チェック][comfy-interrupt-check] |
| VRAM / RAM | 内部関数 `comfy.model_management.free_memory(memory_required, device, …)` はComfyUI管理モデルを必要量に応じて退避し、`unload_all_models()` は全デバイスの管理モデルへ適用。 `soft_empty_cache()` はTorch等のアロケータ解放。CUDAの `get_free_memory` には自プロセスの再利用可能なキャッシュ領域が加算されるため、BasaltがOSから使える空きと同一視しない。CPU側はcgroup制約も扱う `comfy.system_memory.virtual_memory_available()` を使う。 `POST /free` はキューフラグの設定であり、その場でGPU返却を待たない。必要時は対応版を確認した内部経路をIntegration内で呼び、OS計測で確認。ComfyUI管理外のプロセスはこの仕組みの対象外。[退避の実装][comfy-free] · [メモリ取得][comfy-get-free] · [RAMの取得][comfy-system-ram] · [キャッシュ解放][comfy-unload] · [freeのハンドラーと実行点][comfy-http-interrupt] · [ワーカー][comfy-worker] |
| RAM圧迫時の処理 | 既定のRAM pressure cacheは空きRAMに応じて古い出力を退避し、必要に応じて実行中の大きな中間出力やピン留めの解放を試みる。ComfyUIの実行とデバイスに紐づく内部処理で、BasaltのRAMを解放する目的の契約は見つかっていない。ComfyUIの既定やキャッシュ設定を尊重し、外部エンジンの退避に必要なRAMは別に観測する。[キャッシュモード選択][comfy-cache-mode] · [実行中の解放][comfy-ram-pressure] · [解放実装][comfy-ram-cache] |
| 通常終了 | V3の `ComfyExtension` に `on_load()` はあるが、対になる専用終了フックは確認できなかった。CLIの `main.py` はKeyboardInterruptを捕捉し、アセット管理等をfinallyで閉じる。B-1では実際のComfyUIプロセス内で子を管理し、終了への連動を検証する。[終了経路ごとの判定](roadmap.md#終了経路ごとの判定) · [V3拡張][comfy-extension] · [ComfyUI終了処理][comfy-exit] |

## 設計との差異と判断事項

| 差異・制約 | 代替・確認する工程 |
| --- | --- |
| サーバー先行起動にモデル指定が必要。 `--port 0` の報告値は実割当ポートを示さない。 | B-1は明示要求に選択済みモデルと実行仕様を渡す。autoでは既知の正の候補ポートとプロセス・認証の両方で確認する。 |
| 単一モデルの `--lazy` はVision sidecarを落とす。 | B-3A の Managed は `--lazy` を維持し、off／dynamic を採用した。CPU・番号指定 sidecar の管理は後続の検討項目。 |
| `/v1/load` は登録済み構成に限る。任意ローカルモデルの切替や構成変更がAPIだけで適用できるとは確認できない。 | B-2では一致構成を再利用する。新規構成は所有サーバーを入れ替える案から検証。切替頻度とコストの実測後に必要なら事前登録した構成へのAPI切替を選ぶ。 |
| 全体Sleepとモデル別SleepはGPU保持が異なる。明示Sleep後のUnloadにも保持が残り得る。Externalに推論を要求すると、上流側の自動ロードやWakeが起こり得る。 | 初期のManaged AutoはGenerate完了時に全体Sleepを優先し、GPU返却まで確認する。Externalの権限は読み取りと要求された推論に限る。[メモリ方針](design.md#b-0c-メモリ方針) |
| 外部接続を所有権とみなせるAPIはない。Basaltは既定でモデルメタデータの識別子を使う `~/.cache/basalt/<id>` にログを置く。 | B-1は所有子のみを管理。実機で同一モデルを同一ユーザーの複数サーバーが扱う場合のログ・ディスクキャッシュ競合を調べる。必要に応じ別OSアカウント／運用単位または上流の既存設定で分離する。キャッシュの無断削除は行わない。[Basaltのモデルキャッシュ][basalt-model-cache] |
| Chatの `n>1`、共通のThinking強制On、正式な中止／Shutdown APIを前提にできない。 | B-3 の同一入力からの複数回答は延期。B-5はモデル別Thinkingと構造化出力。中断は切断と状態再照会、Shutdownは所有プロセスの終了とする。 |
| Dynamic Combo・キャッシュ・メモリ解放は検証したComfyUI/Frontendの組合せに依存する。共有GPUではasync待ち中の別ワークフローや、Keep後にGenerateがキャッシュで省略されるケースがある。 | B-2前にV3採用条件と対応版の見通しを確認する。共有GPUの並行実行は、B-2の直列受入とは別に安全性を検証する。キャッシュヒット時の振る舞いはB-2/B-4で試験し、低い版を支援する必要がある場合は標準Comboでの代替を比較する。 |

ユーザー判断が必要な時点は、B-0Eの設計レビュー・受入、B-1で検証する実機版・起動形態の確定、および後続での利用者向け契約の確定時。後続の主な判断は、V3を前提とする対応下限（B-2）、画像・回答・Seedの展開と履歴の合成（B-2/B-3）、共有GPUの運用とKeepの扱い（B-4）、Thinkingを分離できないモデルでの表示と対応範囲（B-5）。本文が構造化されない場合は、検証済みのモデル別抽出と、本文を保持して制約を説明する案を比較する。これらはB-1の読取・プロセス管理とは別の受入条件とする。

## B-0Eの実行確認

- Basalt調査コミットでCPUテストを10モジュール実行した。146件中145件が成功し、ビルド済み `bin/basalt` のフラグ検査1件がスキップされた。環境はCPython 3.13.5。初回の登録テストで `regex` 不足を認め、上流指定の `regex==2026.9.10` を一時領域に用意して再実行した。対象モジュールは以下のコマンドを参照。[上流テスト一覧][basalt-tests] · [スキップ条件][basalt-built-test]

```sh
python -B -m unittest -q \
  serve.tests.test_openapi serve.tests.test_openai_surface \
  serve.tests.test_sleep_control serve.tests.test_client_watch \
  serve.tests.test_router_startup serve.tests.test_lifecycle \
  serve.tests.test_reasoning_enabled serve.tests.test_greedy_penalties \
  serve.tests.test_reasoning_effort serve.tests.test_startup
```

- 上流Pythonサーバーをループバックの `--mock-engine` で起動し、`--api-key-file`、`/health`、キーなし・誤キーで401と正しいキーでの `/v1/status`、`/v1/models`、Chatの1回答と `n=2` の400、SIGTERM後の終了コード0を確認した。起動確認の対象はPython側の模擬エンジン。ネイティブランチャー・CUDA・実モデルは下記の実機項目で扱う。[模擬起動の入口][basalt-mock] · [終了処理][basalt-sigterm]
- 未実施の実機項目は、Gentoo上のネイティブ起動と専用環境・終了、実ロードと異なるモデルの切替、VisionモードとTogether、モデル別のSampling・Thinkingと再現性、実推論中のCancel・復旧、Vision後のSleep / Wake / UnloadとVRAM／RAM、MOSS Imageとの共有、長時間利用・SwapなしでのRAM圧迫。ComfyUI本体・フロントエンドの結合実行も未実施。手順と判定は[テスト・実機受入方針](testing.md)に記載する。

[basalt-revision]: https://github.com/jesdga95/basalt/commit/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7
[comfy-revision]: https://github.com/Comfy-Org/ComfyUI/commit/48fda4d98b8af6057f294cc2e41f2d1750149455
[frontend-revision]: https://github.com/Comfy-Org/ComfyUI_frontend/commit/1082394b04f364e9298afc4a00741fff05ecc423
[unbound-tag]: https://huggingface.co/nokeepai/Qwen4-35B-A3B-Unbound-Basalt/tree/a45a4629b54a99211d29ca87ee956a6e6c74c4e7
[unbound-main]: https://huggingface.co/nokeepai/Qwen4-35B-A3B-Unbound-Basalt/tree/379b092470d8424b25ec62049c96654acb3dac1f
[unbound-card]: https://huggingface.co/nokeepai/Qwen4-35B-A3B-Unbound-Basalt/blob/a45a4629b54a99211d29ca87ee956a6e6c74c4e7/README.md#L24-L70
[unbound-iq]: https://huggingface.co/nokeepai/Qwen4-35B-A3B-Unbound-Basalt/blob/a45a4629b54a99211d29ca87ee956a6e6c74c4e7/basalt_IQ4_NL.json#L1-L15
[unbound-q8]: https://huggingface.co/nokeepai/Qwen4-35B-A3B-Unbound-Basalt/blob/a45a4629b54a99211d29ca87ee956a6e6c74c4e7/basalt_Q8_0.json#L1-L15
[comfy-doc]: https://docs.comfy.org/custom-nodes/overview
[comfy-v3-doc]: https://docs.comfy.org/custom-nodes/v3_migration
[comfy-seed-doc]: https://docs.comfy.org/custom-nodes/v3_migration#control-after-generate
[comfy-fingerprint-doc]: https://docs.comfy.org/custom-nodes/v3_migration#cache-control-v1--v3
[comfy-image-doc]: https://docs.comfy.org/custom-nodes/backend/datatypes#image
[comfy-list-doc]: https://docs.comfy.org/custom-nodes/backend/lists
[comfy-settings-doc]: https://docs.comfy.org/custom-nodes/js/javascript_settings
[basalt-version]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/CMakeLists.txt#L12-L23
[basalt-build]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/docs/building.md#L23-L32
[basalt-launch]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/src/program/cli/serve.cpp#L15-L84
[basalt-python]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/src/platform/system.cpp#L231-L234
[basalt-exec]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/src/platform/process.cpp#L704-L719
[basalt-deps]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/pyproject.toml#L1-L17
[basalt-config-doc]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/docs/configuration/index.md#L11-L43
[basalt-config]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/config.py#L171-L356
[basalt-config-check]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/docs/configuration/config-check.md#L1-L39
[basalt-prechecks]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/server.py#L220-L256
[basalt-bind]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/server.py#L607-L716
[basalt-startup]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/server.py#L813-L855
[basalt-lazy]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/server.py#L347-L353
[basalt-port]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/server.py#L119-L138
[basalt-server-options]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/docs/configuration/index.md#L65-L117
[basalt-auth]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/handler.py#L369-L378
[basalt-origin]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/handler_pages.py#L93-L110
[basalt-split-doc]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/docs/running.md#L201-L213
[basalt-routes]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/handler.py#L45-L111
[basalt-api-doc]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/docs/api.md#L1-L23
[basalt-openapi]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/api/openapi.py#L256-L361
[basalt-list]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/router.py#L249-L305
[basalt-health]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/handler.py#L488-L508
[basalt-reads]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/handler.py#L537-L556
[basalt-model-entry]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/service_core.py#L194-L215
[basalt-registry]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/startup.py#L107-L122
[basalt-get-model]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/handler_pages.py#L151-L159
[basalt-status]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/service_status.py#L301-L357
[basalt-props]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/handler_pages.py#L23-L57
[basalt-metrics]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/handler.py#L448-L475
[basalt-load]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/handler.py#L582-L666
[basalt-ensure]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/service_load.py#L61-L149
[basalt-unload]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/service_load.py#L523-L552
[basalt-engine-restart]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/engine/process.py#L635-L711
[basalt-sleep-doc]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/docs/running.md#L257-L297
[basalt-sleep-router]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/router.py#L410-L514
[basalt-sleep-service]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/service_load.py#L412-L484
[basalt-sleep-http]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/handler.py#L609-L632
[basalt-vram]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/docs/running.md#L299-L308
[basalt-sigterm]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/server.py#L863-L917
[basalt-lifeline]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/engine/lifeline.py#L70-L81
[basalt-sleep-ram]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/service_sleep.py#L8-L51
[basalt-ram]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/docs/running.md#L345-L377
[basalt-router-doc]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/docs/configuration/models.md#L31-L159
[basalt-chat-schema]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/api/openapi.py#L25-L145
[basalt-route-model]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/handler.py#L747-L799
[basalt-chat-n]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/api/openai.py#L26-L55
[basalt-chat-result]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/api/openai.py#L233-L255
[basalt-chat-usage]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/api/openai.py#L146-L164
[basalt-timings]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/service_core.py#L156-L172
[basalt-timings-doc]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/docs/running.md#L119-L132
[basalt-chat-handler]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/handler_chat.py#L33-L80
[basalt-http-errors]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/handler.py#L800-L827
[basalt-client-watch]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/handler_body.py#L137-L236
[basalt-queue]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/handler.py#L232-L267
[basalt-stop]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/engine/process_solo.py#L170-L201
[basalt-bstop]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/engine/process_batch.py#L405-L451
[basalt-answer]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/docs/configuration/sampling.md#L87-L117
[basalt-sampling-doc]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/docs/configuration/sampling.md#L1-L46
[basalt-sampling]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/config.py#L469-L565
[basalt-defaults]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/service_core.py#L438-L471
[basalt-cache]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/engine/modelfile.py#L20-L59
[basalt-engine-sampling]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/src/program/serve/request_parse.cpp#L20-L56
[basalt-max-tokens]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/handler_body.py#L24-L37
[basalt-prompt]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/service_prompt.py#L190-L290
[basalt-stop-strings]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/util/text.py#L86-L105
[basalt-logit-bias]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/api/logit_bias.py#L11-L58
[basalt-phase]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/service_think.py#L8-L23
[basalt-engine-ranges]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/src/program/serve/request_parse.cpp#L140-L186
[basalt-thinking]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/frontend.py#L684-L750
[basalt-thinking-default]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/service_prompt.py#L101-L121
[basalt-vision-doc]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/docs/running.md#L379-L401
[basalt-media]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/frontend.py#L170-L259
[basalt-image-doc]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/docs/configuration/image-sources.md#L1-L27
[basalt-images]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/engine/image_source.py#L28-L34
[basalt-vision-limits]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/engine/vision.py#L22-L32
[basalt-engine-options]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/docs/configuration/index.md#L125-L200
[basalt-vision-options]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/docs/configuration/index.md#L252-L263
[basalt-tests]: https://github.com/jesdga95/basalt/tree/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/tests
[basalt-mock]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/server.py#L1-L10
[basalt-vision-pack]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/engine/modelfile.py#L72-L138
[basalt-model-cache]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/engine/modelfile.py#L99-L116
[basalt-optional-samplers]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/docs/configuration/sampling.md#L119-L128
[basalt-vision-setup]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/server.py#L419-L438
[basalt-seed-init]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/src/program/serve/request_prefill.cpp#L16-L33
[comfy-version]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/comfyui_version.py#L1-L3
[comfy-requirements]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/requirements.txt#L1-L1
[comfy-loader]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/nodes.py#L2247-L2339
[comfy-extension]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/comfy_api/latest/__init__.py#L116-L128
[comfy-example]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/custom_nodes/example_node.py.example#L121-L130
[comfy-io-types]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/comfy_api/latest/_io.py#L134-L139
[comfy-paths-base]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/folder_paths.py#L14-L24
[comfy-paths]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/folder_paths.py#L382-L527
[comfy-extra]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/utils/extra_config.py#L6-L34
[comfy-extra-start]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/main.py#L137-L145
[comfy-dynamic]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/comfy_api/latest/_io.py#L1237-L1288
[comfy-list-exec]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/execution.py#L253-L329
[comfy-textgen]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/comfy_extras/nodes_textgen.py#L49-L104
[comfy-settings]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/app/app_settings.py#L11-L65
[comfy-list-output]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/execution.py#L332-L359
[comfy-cache]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/comfy_execution/caching.py#L103-L129
[comfy-fingerprint]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/execution.py#L73-L106
[comfy-cache-hit]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/execution.py#L440-L473
[comfy-outputs]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/execution.py#L1293-L1304
[comfy-http-interrupt]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/server.py#L1264-L1305
[comfy-exec-interrupt]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/execution.py#L729-L769
[comfy-worker]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/main.py#L422-L468
[comfy-concurrency]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/comfy/cli_args.py#L137-L146
[comfy-free]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/comfy/model_management.py#L892-L940
[comfy-get-free]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/comfy/model_management.py#L1930-L1970
[comfy-system-ram]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/comfy/system_memory.py#L102-L128
[comfy-unload]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/comfy/model_management.py#L2247-L2267
[comfy-exit]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/main.py#L729-L741
[comfy-interrupt-check]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/comfy/model_management.py#L2300-L2324
[comfy-lists-io]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/comfy_api/latest/_io.py#L1863-L1884
[frontend-dynamic]: https://github.com/Comfy-Org/ComfyUI_frontend/blob/1082394b04f364e9298afc4a00741fff05ecc423/src/core/graph/widgets/dynamicWidgets.ts#L217-L248
[frontend-settings]: https://github.com/Comfy-Org/ComfyUI_frontend/blob/1082394b04f364e9298afc4a00741fff05ecc423/src/platform/extensions/services/extensionService.ts#L186-L202
[frontend-seed]: https://github.com/Comfy-Org/ComfyUI_frontend/blob/1082394b04f364e9298afc4a00741fff05ecc423/src/core/graph/widgets/valueControl.ts#L130-L156
[comfy-cache-mode]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/main.py#L341-L360
[comfy-ram-pressure]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/execution.py#L904-L921
[comfy-ram-cache]: https://github.com/Comfy-Org/ComfyUI/blob/48fda4d98b8af6057f294cc2e41f2d1750149455/comfy_execution/caching.py#L591-L661
[basalt-efforts]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/service_prompt.py#L25-L67
[basalt-review-diff]: https://github.com/jesdga95/basalt/compare/325143ece2bd30998eb539c5e37cb3c8bd491f49...bb70ebecd4fa0a0413aceaa42922f36b3fe810b7
[basalt-built-test]: https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/tests/test_startup.py#L353-L360

## B-1での追加確認

調査日 **2026-12-16 JST（2026-12-15 UTC）**。上記の Basalt `bb70ebecd4fa0a0413aceaa42922f36b3fe810b7`、ComfyUI `48fda4d98b8af6057f294cc2e41f2d1750149455` を個別に取得した。ComfyUI の実機版・Frontend 版の確認は Gentoo 受入で行う。

- **ソース確認。** Linux の Basalt ランチャーは専用 Python を exec する。登録では `Registry.status()` が `done` を `ready` として返し、失敗一覧を別に持つ。登録中は `/health` の503に加え、保護された一覧・状態に途中の200があり得る。Basalt 本体の SIGTERM は通常停止に進み、HTTP 停止とエンジンの close、lifeline の回収を行う。Linux lifeline は専用アンカースレッドから子を作り、別プロセスグループと親スレッド消滅時の SIGKILL を設定する。B-1 側は直接の子だけをシグナル対象にし、同じセッションの残留を観測する。[ランチャー][basalt-launch] · [Registry][basalt-registry] · [終了][basalt-sigterm] · [lifeline](https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/engine/lifeline.py)
- **ソース確認。** エンジンログのパスはモデルメタデータのハッシュで決まり、同じユーザー・同じモデルで重なり得る。上流は engine.log を追記で開く。ComfyUI のローダーは `__init__.py` を読み、空の `NODE_CLASS_MAPPINGS` も扱う。CLI の Ctrl+C 経路は `KeyboardInterrupt` を処理し、V3 拡張の終了専用フックは確認できなかった。[キャッシュとログ][basalt-model-cache] · [engine/process.py](https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/engine/process.py#L264-L280) · [ComfyUI ローダー][comfy-loader] · [CLI 終了][comfy-exit]
- **今回の GPU 不要確認。** 調査版の専用依存を一時環境に用意し、CPython 3.13.5 で、B-1 が生成する設定例を `python -B -m serve.config_check FILE --json` に与えて成功。エンジンバイナリを使うフラグ検査は未実行。実際の上流 `serve.server --mock-engine` に B-1 の External Runtime から鍵付き接続し、Ready、Awake、OpenAPI・props の観測と、External の停止拒否を確認した。試験ハーネスによる SIGTERM で上流 Python サーバーの終了コードは0だった。ネイティブの起動・モデル本体・GPUは使っていない。
- **今回の上流テスト。** `python -B -m unittest -v serve.tests.test_lifeline` の9件が成功。テスト用の実子についてプロセスグループ分離、サーバー強制終了時の子の終了を確認した。上流テストに未クローズのファイルに関する ResourceWarning が出た。実際の Gentoo・ネイティブ Basalt のプロセスツリーは未観測。

### 第1回 Gentoo 実機受入後の R03 調査

2026-12-16 UTC に実機と同じ ComfyUI 0.47.0（`7f20a415bf002e077efb04698fe8e49bf610a01c`）の CLI 終了経路と、Basalt 0.7.3（`7bfd9828d1e3884098b591988b09e1d44c4429a0`）の SIGTERM ハンドラーとエンジン lifeline を確認した。Gentoo では第1回受入の G06・G07 のログを照合した。Cloud では GPU 不要の実子で親スレッド終了通知とプロセス pidfd の通知範囲の差を確認した。該当行と推奨方式は [R03 技術調査](b-1-r03-r04.md#r03sigterm-での終了連動) を参照。

## B-2 の固定版確認

B-2 の正式対応下限は ComfyUI 0.47.0、Frontend 1.61.13、Basalt 0.7.3。受入した Gentoo の固定点と GPU 不要 CI の固定点を記録した。ComfyUI 0.49.0 と Basalt 0.8.0 は CPU・模擬経路で確認し、Frontend 1.61.21 は配布アセットでブラウザの事前検証も行った。互換性の確認範囲は試験に使用した固定点と運用条件に限る。[正式受入記録](b-2-acceptance-record.md#対応下限と実機検証環境) · [B-2 実装・検証記録](b-2-implementation.md)

## B-3A の固定版確認

2026-12-18 に Basalt 0.7.3 `7bfd9828d1e3884098b591988b09e1d44c4429a0` と 0.8.0 `bb70ebecd4fa0a0413aceaa42922f36b3fe810b7`、ComfyUI 0.47.0 `7f20a415bf002e077efb04698fe8e49bf610a01c` と 0.49.0 `48fda4d98b8af6057f294cc2e41f2d1750149455` を照合した。下限は B-2 の受入値を維持する。

- ComfyUI の `Autogrow.TemplateNames(min=0)` は未接続時に空の辞書、接続時に `images.image_N` の型付きリンクをグループ化する。標準 LIST mapping はその外で論理実行を展開する。同梱の Mage ノードも同じ Autogrow テンプレートを使用する。[0.47.0 の Autogrow](https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/comfy_api/latest/_io.py#L1100-L1235) · [標準ノード](https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/comfy_extras/nodes_mage.py#L23-L33) · [LIST mapping][comfy-list-exec]
- Basalt の単一モデル lazy 登録は `dynamic` を維持する。モデル登録は projector やエンジン設定を検証し、公開モデル行の `architecture.input_modalities` と `/health` の `images` は有効な Vision を報告する。External では対象モデル自身の行で判定する。[0.7.3 のモデル情報](https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/serve/service_core.py#L194-L215) · [lazy][basalt-lazy] · [モデル登録時の Vision][basalt-vision-pack] · [health][basalt-health]
- 両版の OpenAI アダプターと mock を CPU で動かし、画像パートの順序と未対応モデルの送信前拒否を確認する。画像・JSON の上流制限は1画像32 MiB、`--max-payload-mib` の既定256 MiB。運用側でより小さい本文制限を設定でき、文脈不足も上流が判定する。実モデルの画像認識と GPU を使った動作は Gentoo 実機で判定する。[パートの変換][basalt-media] · [画像上限][basalt-images] · [サーバー本文上限][basalt-server-options] · [文脈の判定][basalt-prompt]

## B-3B の固定版確認

2026-12-18 に B-3A と同じ SHA の ComfyUI 0.47.0／0.49.0 を照合した。V3 の各出力の `is_output_list=True` が `OUTPUT_IS_LIST` となり、標準実行が論理実行順に list を連結する。短い入力 list は最後の要素を再利用する。CPU の API 試験で異なるフレーム数の外側 list を流し、3出力の連結順とチャット回数を照合する。Basalt 0.7.3／0.8.0 には従来どおり単一応答の Chat をフレーム単位で直列に送り、各応答を検証する。[0.47.0 の V3 schema](https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/comfy_api/latest/_io.py#L1977-L2009) · [0.47.0 の mapping と連結](https://github.com/Comfy-Org/ComfyUI/blob/7f20a415bf002e077efb04698fe8e49bf610a01c/execution.py#L253-L351) · [0.49.0 の list 連結][comfy-list-output] · [Basalt の選択数][basalt-chat-n]

### B-3B-R01 の送信前確認

2026-12-18 に Basalt 0.7.3／0.8.0 の固定 SHA を再照合した。両版とも、単一モデル構成では未知の非空 ID を現在のモデルにフォールバックする経路がある。応答のモデル ID の照合に加え、External は各 Chat の直前に登録・画像対応と、Greedy 使用時の API 対応を確認する。フレーム間に変わる登録・能力は HTTP fixture で再現し、上流 mock では従来の応答・能力確認・送信後診断を再検証する。[0.7.3 のモデルルーティング](https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/serve/handler.py#L747-L762) · [0.8.0 のモデルルーティング][basalt-route-model] · [モデル行][basalt-model-entry] · [Chat スキーマ][basalt-chat-schema]

## B-3C の会話履歴

2026-12-18 に同じ固定 SHA の 0.7.3／0.8.0 で、OpenAI 変換が `content` と `reasoning_content` を別に扱うことを確認した。Bridge は応答の `content` をそのまま履歴に入れ、構造化された reasoning は別出力に残す。両版は assistant 本文の冒頭にある完全な `<think>…</think>` ブロックをテンプレート向けに保持する。このため本文に含まれるタグを上流が思考として扱う場合がある。固定版試験でも OpenAI 変換とタグ処理を確認する。[0.7.3 のタグ処理](https://github.com/jesdga95/basalt/blob/7bfd9828d1e3884098b591988b09e1d44c4429a0/serve/frontend.py#L498-L539) · [0.8.0 のタグ処理](https://github.com/jesdga95/basalt/blob/bb70ebecd4fa0a0413aceaa42922f36b3fe810b7/serve/frontend.py#L499-L540)

## B-4R-1 の再確認（2026-12-22 JST）

- ComfyUI 0.47.0 (`7f20a415bf002e077efb04698fe8e49bf610a01c`) と 0.49.0 (`48fda4d98b8af6057f294cc2e41f2d1750149455`) の `main.py:342–360`、`execution.py:841–844`、`comfy/memory_management.py:239–251`、`comfy_execution/caching.py:ram_release` を確認。回収目標は ComfyUI の virtual_memory_available 基準。無効時も余裕量に 0 が入る。`comfy/model_management.py:LoadedModel, free_memory` は keep_loaded を等値で照合し、要求量から現在の空きを引いて部分退避を判断する。
- Basalt 0.7.3 (`7bfd9828d1e3884098b591988b09e1d44c4429a0`) と 0.8.0 (`bb70ebecd4fa0a0413aceaa42922f36b3fe810b7`) の `serve/engine/process_control.py:EngineControl.sleep` と `serve/service_load.py:_wake, _wake_vram_check` を確認。Sleep 直前の総使用量には縮小前の Expert Cache が含まれる。Wake は復元に失敗すると内部で再ロードし得る。GPU 実行の受入は R-3。
- 両版の ComfyUI で `tests.upstream_cpu` を実行。さらに `tests.upstream_memory` で CUDA と計測値を模擬し、実際の LoadedModel と free_memory が部分ロード済みの 1 件だけを全退避し、別 GPU と退避先不明のモデルを保護することを確認した。両版の Basalt で `tests.upstream_basalt` と上流の test_sleep、test_sleep_control、test_wake_sentinel_guard を実行。ネイティブエンジンと実 VRAM は未検証。

## B-4R-2 の再確認（2026-12-22 JST）

- ComfyUI 0.47.0 (`7f20a415bf002e077efb04698fe8e49bf610a01c`、Frontend 1.61.13) と 0.49.0 (`48fda4d98b8af6057f294cc2e41f2d1750149455`、Frontend 1.61.21) の `comfy_api/latest/_io.py:MatchType, Schema`、`execution.py:IsChangedCache, _async_map_node_over_list`、`comfy_execution/caching.py:CacheKeySetInputSignature` を確認。Control は入力全体を一度だけ受け取り、上流の推論結果がキャッシュに残っていても再評価する。
- 両版で `tests.upstream_cpu` と Chromium によるブラウザー試験を実行した。旧ワークフローの Auto、3 型のリンクの保存・再読込と API 出力、標準 list、部分実行、Batch 末尾の制御、Keep の結果整形時の中断と例外、明示操作失敗時の後段抑止、External の拒否を確認した。ComfyUI の実行器とフロントエンドは実物を使い、Managed の Basalt と GPU 計測は模擬した。
- Basalt 0.7.3 (`7bfd9828d1e3884098b591988b09e1d44c4429a0`) と 0.8.0 (`bb70ebecd4fa0a0413aceaa42922f36b3fe810b7`) の `serve/handler.py` の `/sleep`、`/wake`、`/v1/unload` と `serve/router.py:sleep_control, unload` を確認した。空オブジェクトでの全体 Sleep、対象 ID 付き Unload、busy や RAM 不足の応答を区別する。
- 両版で `tests.upstream_basalt` の模擬サーバー結合試験と上流の `serve.tests` から `test_config`、`test_thinking_temperature`、`test_startup`、`test_sleep`、`test_sleep_control`、`test_wake_sentinel_guard` を実行した。順に 131 件中 129 件、132 件中 130 件が成功。未ビルドの `bin/basalt` を必要とする 2 件は各版でスキップした。Gentoo での実 GPU 返却と共有環境の確認は R-3。
