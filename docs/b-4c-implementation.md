# B-4C の実装と受入

ドラフト PR #5、開始HEAD `dc5169c7213bc4b93751dcf1efea39fab4072fef`。B-4Aで承認した D01〜D05 と C01〜C04 を製品ノードへ結合する。ComfyUIは固定 0.47.0／0.49.0、Basaltは固定 0.7.3／0.8.0。[承認済み設計](b-4a-memory-design.md#review-control) · [工程](roadmap.md#b-4-の工程)

## 日常の使い方

Basalt Model Loader から Basalt Generate に接続する。従来のワークフローで `memory_policy` を省略した場合は `Auto`。追加モデルの計測、資格登録、予算設定は不要。ManagedのLoaderで必要な場合にだけ次を選ぶ。

| 選択値 | 正常終了時の動作 |
| --- | --- |
| Auto | Runtimeが安全な方法でGPUを返し、RAM余裕と所有返却を確認してから結果を渡す。 |
| Keep | 生成したモデルをGPUに維持する。共有GPUを他の処理で使う前に明示解放する。 |
| Sleep | RuntimeがSleepを明示要求し、結果と所有GPUの返却を確認する。 |
| Unload | RuntimeがUnloadを明示要求し、結果と所有GPUの返却を確認する。 |

方針はモデル選択と一緒に Generate へ届く。ComfyUIの標準署名が方針の変更を検知するので、変更した最初のキューで再推論が起こり得る。同じ実効ロード構成なら既存サーバーを再利用する。Batch Generateの方針は論理バッチの最後に一度適用する。異常・中断は既存のRuntime回復経路で扱う。Externalではウィジェットを表示せず、APIは省略または `Auto` のみ。既設Basaltの状態読み取りと通常の推論を利用する。

## Memory Control

`Basalt Memory Control` の `value` に STRING、IMAGE、BASALT_MESSAGES の出力を接続し、`operation` に `Sleep`、`Unload`、`Shutdown` のいずれかを選ぶ。例えば `Generate の text → Memory Control（Unload）→ CLIP Text Encode` と配線すると、同じ経路のテキストエンコードより先に解放を行う。生成を伴わない操作では、文字列定数からControlを通してSave Text等へ接続する。

- 一種類のV3 MatchTypeノードで、全要素を検証した標準listに対して一度だけRuntimeを呼ぶ。成功時は順序・件数・要素の同一性を保持する。IMAGEのバッチ軸とMessagesの履歴はlistの各要素としてそのまま渡す。
- ComfyUIの標準来訪・キャッシュ規則を使う。到達したControlはキューごとに再評価し、複数の後続が同一Controlを共有しても一度。到達しない枝では動作しない。Controlの再評価で上流Generateの有効なキャッシュは変わらない。
- 別のワークフローでKeepが維持したGPUは、古いAuto結果がキャッシュヒットするとそのまま残る。同じ共有GPUを使う後続へControlを直列に接続するか、独立して実行される枝は明示解放を確認した後に別キューにする。
- GUIは標準の型解決を利用する。手書きAPIではComfyUIがMatchTypeの**出力側**の不適合を事前に拒否しない場合がある。Controlは入力リンク・値を検証してから操作する。独立した枝との順序は配線・実行ターゲットが決める。

## B-4B基本経路の再確認と実機に残る課題

| 項目 | CPUとソースで確認できる範囲／実機判定 |
| --- | --- |
| B-1〜B-3 | 既存の監督・認証・所有回収、旧GUI/API、Vision・Batch・Messagesの回帰。実GPUでの互換性はB-4D/Eの受入対象。 |
| 拡張混在と初回入場 | 現行の起動時context採取は未知の実行可能な拡張があるとcontextの来歴を採用しない。allocator・NVMLが現在の割当を説明できる構成はCPU fixtureで許可できるが、通常環境でも説明できない自身のCUDA contextだけで初回拒否になる余地が残る。起動順のみでcontextと拡張の資源を区別できない。GD02-R05で拡張有無と事前常駐を分け、不必要な拒否を確認する。 |
| Checkpoint・CLIP・VAE | 固定両版の標準patcherで対象UUIDの候補・退避見積り・offload経路をCPUで照合。RAM先行・GPU先行でCheckpointが常駐する実際のグラフと、CLIP/VAEを含む所有・再利用は実機で確認する。 |
| 不明GPU使用量と不足時 | 現行経路は不明量を回収予算に足さない。観測不能、不足、cgroup圧力、回収未確認を区別し、確証がなければLoad／Wake・結果公開を抑止する。回収後の再実行や別GPU非干渉は既存CPU回帰と後続実機確認を併用する。 |
| 計画なしの対応モデル | 通常Runtimeはネイティブ計画を入場条件にしない。既存の安全な仲介での初回ロード、推論・返却と拡張混在時の過剰拒否を正式受入に残す。 |

上記は開始HEADの基本経路のレビュー。観測・帰属・仲介の条件を変更する場合は、原因と実機の証拠を基に別途設計レビューを行う。初回入場の残課題とネイティブ計画の有効化は独立した判断。[既存のRuntime検証](b-4b-implementation.md) · [B-4D/Eの正式条件](b-4a-memory-design.md#6-受入条件)

### 独立課題として保留したネイティブ計画

通常Runtimeでは無効。調査・診断実装・CPU試験、第1段階の3/3 PASSおよびNVML計量互換性の実機確認を保持する。第2段階は未実施・保留。これらはB-4Cの開始条件から外した。必要性と効果が確認できる段階で別の課題として再開する。再開時の計測ツールの残課題は、初回・反復の操作別予算の共通化、Chat直前の追加費用確認、反復時のShutdown用余裕、レビュー済み上限超過時の測定無効化。現工程では第2段階だけを目的とするモデル取得や再計測を求めない。[第1段階の受入記録](b-4b-r01b-stage1-record.md) · [第2段階の根拠レビュー](b-4b-r01b-stage2-review.md)

## B-4C-R01／R02

レビュー開始HEADは `267ed891dfae9ff0676c6fa891e8f0265fae6cb0`。GenerateとBatch GenerateはRuntimeに結果組み立てを渡す。Runtimeは同じ操作の排他を保持し、履歴と `NodeOutput` が揃った後に最終中断とstop epochを確認する。その間に失敗したKeepは、同じ子・世代を対象に既存の所有回復を実行する。通常Keepと、公開済み結果を利用する後続ノードの中断は従来どおり。終了時方針は論理Batchで一度。明示的な外部stopとの競合ではstop側が所有を一度回収し、次の操作は新しい世代を利用できる。

GPU不要の再現は固定ComfyUIの実executorに注入する。最終履歴構築中の中断と整形例外をGenerate／Batchで発生させ、出力0、既存Sleepによる所有GPU返却、Chat再送0、Wake後の再実行、独立した後続の中断でKeepが維持されることを照合する。Memory ControlはKeep→Sleep拒否→Unload回復と、Sleep終端／所有GPU返却未確認の経路を分け、失敗時のpassthroughと後続出力0を確認する。後者では既存の有効な生成キャッシュが故障中は利用不可、追加Chat 0。所有回復後は過去の正常キャッシュを利用でき、新規の入力も再実行できる。Batch AutoのGPU返却未確認は既存の `run_batch` で確認する。[実executorのR01／R02試験](../tests/upstream_memory_control.py) · [Batchの既存証跡](../tests/upstream_cpu.py)

## 再現と次工程

```bash
python -B -m unittest discover -q
python -B -m tests.upstream_cpu /path/to/ComfyUI-0.47.0
python -B -m tests.upstream_cpu /path/to/ComfyUI-0.49.0
```

交差グラフのキャッシュヒットは標準のRAMキャッシュでしきい値を0にしたCPU fixtureで再現する。既定キャッシュでRAM圧力による追い出しがあればAutoは再実行される。固定Frontendを使ったGUI確認は `--chromium /path/to/chromium --frontend-root /path/to/pinned/static` を付ける。旧ワークフロー、MatchTypeの3型、保存・再読込とAPI出力を確認する。CPU試験は監督付き模擬Basaltであり、GentooでのCheckpoint先行、RAM/VRAM受け渡し、Dynamic Vision、異常・中断後の回復、External、MOSS Imageを含む双方向切替はB-4D/Eで実機証跡を永続保存して判定する。

[B-4Dの段階別Gentoo手順と永続採取](b-4d-gentoo.md)。実機合否は承認SHAでの実行後に判定する。
