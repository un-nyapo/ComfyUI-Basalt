# B-4R メモリ管理の再設計

2026-12-22。B-3 の Loader → Generate を維持する。対象は Managed の標準直列実行と単一の対象 GPU。External は既存の参照と推論のみ。旧 B-4 の結果は今回の実機受入に含めない。[工程](roadmap.md)

## B-4R-1 の Auto

- 所有と実効構成を確認し、Awake の再利用時は退避を省く。Load／Wake 前に一度、対象 GPU の CPU 退避可能なモデルを ComfyUI の優先順で処理する。新規起動では起動前に整理し、登録後に余力を再確認する。
- 必要な空き RAM はバイト単位で `ceil(11 × L / 10) + H`。L はロード済み容量で、不明なら全体容量、両方不明ならその候補を見送る。10% は暫定値でピークを保証しない。H は ComfyUI の RAM 余裕設定。取得できないときは搭載量の 10% を 2〜10 GiB に収める。旧固定 8 GiB は加算しない。
- ホストと cgroup 各階層の残量の最小値で判定する。不足時は非アクティブなキャッシュだけに回収を求め、一覧と実測値を更新する。対象の消失や予算不足なら次へ進む。他のモデルを keep_loaded で保護し、1 件ずつ全体退避を要求する。毎回 RAM とドライバーの空き VRAM を再測定し、進展のない操作は繰り返さない。
- 管理状態の破損、退避処理の失敗、最低余裕の不足や必須の計測不能では止める。外部の描画、残存モデルや履歴の有無だけで拒否しない。空き VRAM の下限は B-3 の未計測時と同じ 512 MiB（総容量が小さければその容量）。Sleep 前の総使用量には縮小前のキャッシュが含まれるため、Wake 時の実際の復元可否は Basalt が判定する。内部再ロードがあり得るため Wake や推論は自動再送しない。
- 論理バッチ末尾に一度、RAM 余裕を確認して全体 Sleep を優先する。Expert Cache 縮小後の判定は Basalt に任せる。厳しい cgroup で退避の余裕が読めない場合や最低余裕の不足時は Unload。Sleep 拒否・通信断時は状態を再照合して必要なら Unload、最後に所有プロセスだけを停止する。状態と所有 GPU 返却を確認できない場合や中断時には結果を公開しない。

## B-4R-2 の使い方

Managed の Basalt Model Loader に `memory_policy` を追加した。標準の Loader → Generate の接続はそのまま使える。API も下表の表記を使う。既存のワークフローで設定がなければ Auto になる。

| 設定 | Generate／Batch Generate が成功したときの状態 |
| --- | --- |
| Auto | R-1 の方針で GPU を返却する。全体 Sleep を優先し、必要なら Unload、所有サーバーの停止へ進む。 |
| Keep | Awake を確認し、GPU 上に維持する。後続の画像生成と VRAM が競合し得る。 |
| Sleep | 全体 Sleep と GPU 返却を確認する。RAM の余裕が足りない場合はエラーになる。 |
| Unload | モデルの Unload と GPU 返却を確認する。通常はサーバーが残る。 |

方針は論理バッチの全フレームが成功した後に一度だけ適用する。方針だけを変えると Loader と生成のキャッシュを再評価する。サーバーの起動構成には含めない。同じ実効構成で Keep 後に続けて生成すると、再退避や再ロードを省ける。モデルや起動構成の変更時は、前の所有プロセスの停止と GPU 返却を確認してから切り替える。

External の Loader では設定を表示しない。API は省略または `Auto` だけを受け付ける。外部サーバーの Sleep、Unload、停止は行わず、Memory Control の実行も拒否する。

### Basalt Memory Control

`value` に STRING、IMAGE、BASALT_MESSAGES のいずれかを接続し、`operation` で Sleep、Unload、Shutdown を選ぶ。対象は実行時点でこの Runtime が所有する Managed サーバー。Shutdown はサーバーを停止する。サーバーがない場合は起動せずに値を通す。解放済みのモデルには不要な操作を送らない。

- 例として Keep の `Generate.text → Memory Control.value（Unload）→ CLIP Text Encode.text` と接続すると、テキストを後段に渡す前に解放を確認できる。
- 同じ型の標準 list は全件を検証し、操作を一度だけ行って要素と順序を保つ。IMAGE のバッチや会話履歴を分割しない。
- キャッシュ済みの Generate は推論も終了時の方針も再実行しない。別の生成が Keep で残っている場合もある。Control は実行対象の経路に入っていれば、入力がキャッシュ済みでも毎回評価する。独立した分岐との順序や、部分実行で通らないノードの実行は保証しない。

### 失敗・中断時

明示的な Sleep／Unload で応答が失われた場合は、再送せずに要求した状態と所有 GPU の返却を照合する。拒否や未達はエラーとして伝える。その後に別の手段で GPU を回収できても、生成結果や通過データは渡さない。単独の Control が送信前にアイドル状態を確認できず時間切れになった場合、実行中の処理には介入しない。

Generate、Batch Generate、Control は結果整形、最終中断確認、所有状態の照合まで同じ排他を使う。生成中の例外や中断、Keep の結果整形失敗時も所有資源を回収し、途中結果を渡さない。GPU 返却が未確認なら新たな生成やキャッシュ再利用を抑止する。GPU の使用状況を確認し、Shutdown で停止・返却確認を再試行する。

## GPU 不要の検証

- `python -B -m unittest discover -v` で方針切替、構成変更、拒否・応答消失、競合、中断、所有状態の変化、R-1 の退避と既存機能を検証する。
- ComfyUI 専用環境で `python -B -m tests.upstream_cpu /path/to/ComfyUI --chromium /path/to/chromium` を実行する。ブラウザー試験には Playwright を使う。固定版の実行器でキャッシュ、部分実行、型と list、Batch、External を確認し、ブラウザーで旧ワークフローと接続の保存・再読込を確認する。
- Basalt 専用環境で `python -B -m tests.upstream_basalt /path/to/basalt` を実行する。[固定版と検証範囲](upstream-compatibility.md#b-4r-2-の再確認2026-12-22-jst)

## 実機での確認状況

[3A の Managed Auto 初回・再生成と終了回収](b-4r-3a-gentoo-record.md) はユーザー承認済みの段階受入 PASS。[3B の明示 Policy と Auto](b-4r-3b-gentoo-record.md) もユーザー承認済みの段階受入 5/5 PASS。[3C の Managed Memory Control](b-4r-3c-gentoo-record.md) はユーザー承認済みの段階受入 8/8 PASS、終了回収も PASS。3D・3E・3F・R-4 は未実施。B-4R 全体の正式受入は未了。

最小空き RAM、空き VRAM、切替時間と概算誤差の記録は R-3。MOSS Image は任意とし、Swap なしで意図的な OOM を起こさない。履歴、全使用量の帰属、ネイティブ計画、後続グラフ解析を前提にしない。
