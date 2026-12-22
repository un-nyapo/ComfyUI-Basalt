# 基本設計・機能仕様

B-0A〜Dの合意を整理した仕様。B-0Eの技術的な制約と実装候補は[上流API・互換性調査](upstream-compatibility.md)を参照する。表示名、型名、設定値の候補は各工程の設計レビューで確定する。

## 目的と利用形態

ComfyUIをワークフローの主体とし、Basaltは独立した外部推論エンジンとして使う。通常はModel Loader → Generateでテキストまたは画像入力から応答を得られ、自動起動とメモリの受け渡しで手動操作を減らす。プロンプト拡張、画像認識、キャプション、タグ付け、複数ターンを想定し、モデル固有機能は能力に応じて扱う。初期の実機対象と測定値は[事前実機検証](preflight.md)に記録する。

## B-0A ノード仕様

| 表示名（仮称） | 責務 |
| --- | --- |
| Basalt Model Loader | モデル選択、基本ロード設定、Memory Policy、任意のProfile |
| Basalt Generate | テキスト・Vision推論。複数画像を一つの会話リクエストで扱う |
| Basalt Batch Generate | 一つのIMAGEバッチをフレーム順に独立推論する（B-3B） |
| Basalt Advanced Sampling Settings | 基本Generate以外の専門的推論設定 |
| Basalt Advanced Model Settings | GPU配置やエンジン固有の専門的ロード設定 |
| Basalt Memory Control | Sleep、Wake、Unload、Shutdownの明示実行 |
| Basalt Messages | 明示的な会話履歴の組み立て |
| Basalt Statistics | 取得できた統計の抽出・表示 |

### Model Loader

入力は `model`、`profile`（任意、既定の選択肢は `default`）、`context_length`、`kv_cache`、`vision`、`memory_policy`、任意の `advanced_settings`。継承を表す `auto` / `profile_default` 相当と明示上書きを区別する。モデル選択だけで実行できる既定値を目指す。出力 `BASALT_MODEL` は不変のモデル指定で、起動やGPU確保はGenerateの実行時に行う。

Advanced Model Settingsの候補はGPU選択・予備VRAM・GPU mode・PLE配置・Expert Cache・投機的デコード・drafter・prefill。機種、モデル、エンジン版に応じて対応を判定する。出力品質を変え得る最適化は明示指定を必要とする。

### Generate

`BASALT_MODEL` を必須とする。任意の IMAGE 接続は V3 Autogrow の `image_1` から `image_16` を使用する。System Prompt と Prompt は標準の文字列ウィジェットと外部接続を両立する。B-2 の生成設定と Seed 制御を引き継ぐ。Thinking の明示指定は B-5 の検討項目。[B-3A の公開契約](b-3a-vision.md)

| Sampling mode | 挙動 |
| --- | --- |
| `model_default`（初期値） | 未指定の値をBasalt・モデルの既定に委ねる。 |
| `custom` | 一般設定を表示し、選択中の有効な設定を送る。 |
| `greedy` | 確率的サンプリングを無効にする。 |

標準Dynamic Comboを優先候補とする。API送信時は選択中のモードで許可された値を組み立てる。Customの初期値案はtemperature 0.7、top_k 20、top_p 0.95、min_p 0.0、repetition_penalty 1.0、presence/frequency penalty 0.0、max_tokens 1024。これはUnboundを参考にB-0Aで挙げた案で、共通の推奨値や調査版の既定値としては扱わない。

Advanced Sampling Settingsの候補はpenalty_last_n、typical、tail-free、top-a、XTC、dynamic temperature、smoothing、Thinking用温度・budget、relaxed drafting、logit bias、stop sequences。基本項目と重複を避け、非対応の明示設定は理由を返す。取り込む項目と値域は採用する上流版とモデルで確認する。

ThinkingはAuto / Off / On。結果の本文とreasoningを別の `STRING` とし、画像生成用の本文への混入を防ぐ。構造化されないモデルではモデル別の根拠とテストに基づいて分離する。正文に含まれるタグやコード例なども保持する。分離を確証できない応答の扱いとOnのモデル別対応は[上流調査](upstream-compatibility.md#設計との差異と判断事項)を参照する。

### バッチと会話

- B-3 の承認済み再設計で Generate 内の Individual／Together 切替を専用ノード方式に変更した。Generate は画像端子の番号順、各 IMAGE の B 軸順に一括送信し、Seed をそのまま使う。B-3A の出力は既存の `text`、`reasoning` の順で通常の非 list。
- B-3B の Batch Generate は必須の IMAGE 1 端子を持つ。フレームごとに Seed を 32 ビットで加算し、一つの Runtime トランザクションで直列に生成する。全件成功し、Managed では GPU 返却を確認した時点で `text`、`reasoning`、`messages` を標準 list で返す。外側の ComfyUI list は各論理実行として標準 mapping に従う。[B-3B の公開契約](b-3b-batch.md)
- 同一入力からの複数回答と `num_generations`／`num_responses` は延期した。反復には ComfyUI 標準の Batch Count を使う。専用の複数回答機能は用途が具体化した段階で検討する。
- B-3C の `BASALT_MESSAGES` は両 Generate の任意入力で、通常 Generate の出力 index 2 にも追加した。Messages ノードで履歴を構築する。履歴は不変で分岐ごとに明示接続し、画像は user メッセージ内で順序を持つ。空または空白だけの System Prompt は継承し、それ以外は先頭を置換する。既存末尾 user と新規 user の衝突を拒否し、応答本文を履歴に加える。[会話の詳細](b-3c-messages.md)
- 統計はprompt/completion tokens、prefill/decode速度、finish reason、推論・ロード・Sleep・Wakeの所要時間、VRAM/RAMなど。API値、クライアントの経過時間、OS計測を区別し、取得できない値は欠損として伝える。

## B-0B サーバー・モデル管理

| モード | 接続と権限 |
| --- | --- |
| Managed（初期値） | 専用Python環境のBasaltをループバックで遅延起動する。所有と接続先の本人性が確認できるプロセスを管理する。 |
| External | 利用者が指定する既設Basaltの公開APIに接続する。標準は状態とモデル一覧の参照、要求された推論。ライフサイクル制御・設定変更は別途の明示許可を要し、初期範囲から外す。 |

通常のGenerateの操作手順は両モードで共通にする。ループバック上のExternalもオペレーター管理のサービスとして扱う。環境共通設定はBasaltインストール先、管理モード、Managedのポート（既定はauto）、ExternalのURL、通常終了時の管理対象停止。認証情報はローカルの保護された設定等から取得する。UIにはComfyUI標準の設定機構を優先する。

Managedのモデル一覧はComfyUIの `models/basalt`、`extra_model_paths.yaml`、サブフォルダから取得する。`.basalt` の既存ファイルを参照できるようにする。ExternalはサーバーのモデルIDを使用する。

Model Profileは任意。初期は選択モデルに対応する配布元JSONを活用する。ロード設定の優先順位は **Advanced Model Settingsの明示値 → Loaderの明示値 → Model Profile → Basaltの既定値**。配布設定は許可項目のみ取り込み、インストールと接続の設定は環境側で管理する。Profileなしでも既定値で利用できる設計とする。参照切れ、変更、別モデル用の設定は、対象と理由が分かる形で扱う。複数Loaderの上書きはそれぞれに閉じる。

Managedの初期範囲は管理サーバー1つ、同時に常駐するロード構成1つ、直列推論。複数のLoaderから都度構成を選べる。再利用の判定と起動・切替条件は[内部アーキテクチャ](architecture.md#モデル仕様と再利用)を参照する。

## B-0C メモリ方針

| LoaderのMemory Policy | Generate終了時の方針 |
| --- | --- |
| Auto（初期値） | 初期のManagedでは、後続ノードのGPU使用状況にかかわらず、Generate完了時に原則としてBasaltが使用したGPUメモリを解放する。全体Sleepを優先し、安全にSleepできない場合はUnload等を選ぶ。サーバー停止が必要な場合は所有するプロセスに限る。 |
| Keep | BasaltのGPU常駐を維持する。後続GPU処理と競合し得ることを示す。 |
| Sleep | Sleepを明示指定する。失敗を伝え、別操作には自動で置き換えない。 |
| Unload | Unloadを明示指定する。失敗を伝え、別操作には自動で置き換えない。 |

[B-4R](b-4r.md) では Managed の Load / Wake 前に、排他下で RAM に収まる ComfyUI 管理モデルを順に退避する。同じ実効構成で Awake ならそのまま再利用する。AutoなどGPUを返却する方針では、解放を確認してから結果を後続へ渡す。確認できない場合は結果を渡さず、理由付きエラーで実行を終了する。明示操作の候補 `model`、`passthrough`、`action` はグラフ依存で実行順を表し、ShutdownはMemory Controlなどから実行する。キャッシュとの整合はB-4の実装条件とする。

Externalの場合は非干渉を優先する。共有GPUを解放できるとの表示は管理権限と確認結果を要する。RAMへの退避が後続処理に与える影響と異常時の扱いは[内部アーキテクチャ](architecture.md#実行とメモリの受け渡し)を参照する。

## 将来候補と初期対象外

後続ノードのGPU使用状況に基づく解放省略、連続Basaltノードの最適化、Elastic VRAMは将来候補とする。必要性が確認できた段階で、Profile管理UI、Externalの権限付与UI、Compatible / Dedicated相当の選択や互換構成の再利用、複数モデル常駐、ComfyUIとの深い統合、Windows実機対応も検討する。

Basaltの自動導入・更新、量子化・形式変換、推論エンジンやチャットアプリの自作、モデルダウンロード管理、複数サーバーの負荷分散、グラフ全体の最適スケジューリングは初期対象外とする。

## B-2 の公開ノード

基本テキスト推論は Gentoo 実機で正式受入済み。対応下限は ComfyUI 0.47.0、ComfyUI Frontend 1.61.13、Basalt 0.7.3。共有 GPU は ComfyUI の同時ワークフロー数1で確認した。[B-2 正式受入記録](b-2-acceptance-record.md)

V3 の `BasaltModelLoader` は Managed で `model`、`profile`（default は継承元なし）、`context_length`（0 は継承）、`kv_cache`（auto は継承）を取り、不変の `BASALT_MODEL` を返す。External は接続先に登録された ID を選ぶ。配布 Profile は JSON v2 の明示選択。GPU、Context、KV の許可項目を取り込む。

`BasaltGenerate` はテキスト入力と System Prompt、既定の Max Tokens 1024（0 は省略）、三つの Sampling モード、32ビットの Seed（既定0、固定）を受け取る。出力順は `text`、`reasoning`。Managed は Auto、Vision は内部で off。画像・会話・Advanced 設定・メモリの手動制御は後続工程に属する。[実装・検証記録](b-2-implementation.md)
