# B-4A CPU 技術検証

Cloud Linux、CPython 3.12.14、Torch 2.12.0+cpu、Playwright 1.66.1、Chromium 156.0.8078.79。ComfyUI は上流の `main.py --cpu` と Prompt HTTP API、Frontend は上流の配布 wheel を使用した。Bridge 側を通る検証は既存の Managed テストダブルを使用した。Basalt の試験は上流の Python HTTP・Router・Service とテスト用エンジン。表の結果は CPU 技術検証の記録で、Gentoo 実機の B-4 合否は [受入条件](../b-4a-memory-design.md#6-受入条件) に記載する。

| 確認項目 | 固定点と結果 |
| --- | --- |
| ComfyUI Cache／MatchType／API／GUI | 0.47.0＋1.61.13、0.49.0＋1.61.21 の両組で19ケース成功。fan-out、部分実行・未到達、複数 Control、Output Node と `NOT_IDEMPOTENT` の同一 ID 再利用、`--force-output-rerun`、変更した policy の署名、Keep のキャッシュ、実行された no-op をカウンタで照合した。 |
| 型と値 | STRING 3要素、IMAGE 2/list（それぞれ B=2,1）、BASALT_MESSAGES 2履歴、空 list の順序・内容と、非空要素の同じ Python オブジェクトを確認した。Messages は型タグ付きの合成履歴を使用。3種の GUI 接続で許容型 union の入力、具体型の出力、不一致の拒否、保存・再読込、エクスポートした API の実行を確認。固定版の Backend が手書き API の MatchType 出力と後続型の不一致を受理することも、後続の試験用 sink の失敗まで照合した。 |
| 現行 Bridge のキャッシュ | 既存 BasaltGenerate の下流に試験用 Control を追加、同じグラフを繰り返して、3 prompt で模擬 Chat 計1回、Control 2回、保存 text が同じことを照合した。Keep 方針そのものは試験用 Loader／Generate で表現している。 |
| ComfyUI RAM | 固定2版で実 `free_memory()` に対象モデルと計測のダブルを注入した。 `device=None, ram_required=500` で退避なし、対象デバイス指定と pin 引数で期待した呼び出しを確認。`extra_ram_release()` で古い cache エントリのみが消え、別参照の CPU tensor は生存した。CUDA を初期化する経路は使用していない。 |
| Basalt 制御 | 固定 0.7.3 は上流74件、0.8.0 は75件。Sleep、Wake、Unload、busy、no ram、unsupported、Vision 子の失敗、通信切断後も完了する操作を上流試験で照合。追加の HTTP 試験で `200 unloaded`、`200 not loaded`、両方で hold が残ること、モデル別 Sleep と全体 Sleep の差、Wake が未ロード状態から新規エンジンを起こせることを確認した。[0.7.3 の結果](results/basalt-0.7.3.txt) · [0.8.0 の結果](results/basalt-0.8.0.txt) |

- ComfyUI 0.47.0／Frontend 1.61.13 [実行結果](results/comfy-047.txt) · [GUI 保存](results/comfy-047-workflow.json) · [API 書き出し](results/comfy-047-prompt.json)
- ComfyUI 0.49.0／Frontend 1.61.21 [実行結果](results/comfy-049.txt) · [GUI 保存](results/comfy-049-workflow.json) · [API 書き出し](results/comfy-049-prompt.json)

## 再現手順

Git、Python 3.12、Chromium、loopback の利用できる Linux 環境を使う。Bridge のこの PR の checkout のルートから実行する。作業ディレクトリにはモデル本体を配置せず、普段の ComfyUI のモデルパスや設定と分離する。既存の `work/b4a` を再利用する場合はログ出力先に新しい名前を指定する。

```bash
mkdir -p work/b4a
pin() {
    git init -q "work/b4a/$1" &&
    git -C "work/b4a/$1" fetch --depth 1 "$2" "$3" &&
    git -C "work/b4a/$1" switch --detach FETCH_HEAD &&
    test "$(git -C "work/b4a/$1" rev-parse HEAD)" = "$3"
}
pin comfy047 https://github.com/Comfy-Org/ComfyUI.git 7f20a415bf002e077efb04698fe8e49bf610a01c
pin comfy049 https://github.com/Comfy-Org/ComfyUI.git 48fda4d98b8af6057f294cc2e41f2d1750149455
pin basalt073 https://github.com/jesdga95/basalt.git 7bfd9828d1e3884098b591988b09e1d44c4429a0
pin basalt080 https://github.com/jesdga95/basalt.git bb70ebecd4fa0a0413aceaa42922f36b3fe810b7
```

ComfyUI 用の CPU wheel と共通の依存を入れ、0.47.0 の場合だけ Frontend 1.61.13 を `PYTHONPATH` で選ぶ。今回の試験は両版で 0.49.0 側の付随依存を共用した。試験対象の Frontend wheel は上記どおり各版を確認する。Chromium のコマンド名が異なる環境では実行ファイルを指定する。

```bash
python3.12 -m venv work/b4a/comfy-venv
b4a_cpu="$PWD/work/b4a/comfy-venv/bin/python"
b4a_probe="$PWD/docs/b-4a-evidence"
b4a_chromium="$(command -v chromium)"
"$b4a_cpu" -m pip install --index-url https://download.pytorch.org/whl/cpu torch==2.12.0 torchvision==0.27.0
sed -E '/^(torch|torchvision)$/d' work/b4a/comfy049/requirements.txt > work/b4a/comfy-requirements.txt
"$b4a_cpu" -m pip install -r work/b4a/comfy-requirements.txt playwright==1.66.1
"$b4a_cpu" -m pip install --no-deps --target work/b4a/frontend-1.61.13 comfyui-frontend-package==1.61.13

set -o pipefail
PYTHONPATH="$PWD/work/b4a/frontend-1.61.13" "$b4a_cpu" -B "$b4a_probe/run_comfy.py" \
    work/b4a/comfy047 work/b4a/results-047 --chromium "$b4a_chromium" | tee work/b4a/comfy-047.txt
"$b4a_cpu" -B "$b4a_probe/run_comfy.py" \
    work/b4a/comfy049 work/b4a/results-049 --chromium "$b4a_chromium" | tee work/b4a/comfy-049.txt

for b4a_version in 047 049; do
    "$b4a_cpu" -B "$b4a_probe/run_memory.py" "work/b4a/comfy$b4a_version" \
        | tee "work/b4a/memory-$b4a_version.txt"
    "$b4a_cpu" -B "$b4a_probe/run_bridge_cache.py" \
        "work/b4a/comfy$b4a_version" "work/b4a/bridge-cache-$b4a_version" \
        | tee "work/b4a/bridge-cache-$b4a_version.txt"
done
```

ComfyUI のログは生成先の `comfy.log`、または `default/comfy.log` と `forced/comfy.log` に保存される。fixture のグラフが型不一致を試す1回だけ、後続 sink の意図した実行エラーが記録される。拡張内の `No-op` は実行回数を観測するための試験操作。本設計の公開操作は Sleep／Unload／Shutdown を予定する。

Basalt は ComfyUI と分離した Python を使用する。サーバー依存のみで下記 fixture が動作する。

```bash
python3.12 -m venv work/b4a/basalt-venv
b4a_basalt="$PWD/work/b4a/basalt-venv/bin/python"
b4a_run_root="$PWD/work/b4a"
"$b4a_basalt" -m pip install -e "$b4a_run_root/basalt073"
for b4a_version in 073 080; do
    (
        cd "$b4a_run_root/basalt$b4a_version" &&
        "$b4a_basalt" -B -m unittest -v serve.tests.test_sleep serve.tests.test_sleep_control serve.tests.test_router
    ) > "$b4a_run_root/basalt-$b4a_version-upstream.txt" 2>&1
    "$b4a_basalt" -B "$b4a_probe/run_basalt.py" "$b4a_run_root/basalt$b4a_version" \
        | tee "$b4a_run_root/basalt-$b4a_version-http.txt"
done
python3.12 -B -m unittest discover -q
```

Bridge の単体・結合回帰は143件成功。B-4 の実装後は固定版ごとの追加 CI と Gentoo の単独測定・切替を区別して記録する。

<a id="review-evidence"></a>

## R01〜R04 追加検証

旧試行の保存結果はそのまま履歴として参照できる。B-4A-R01〜R04 は固定2版で下記を追加した。

- R01 の数値 fixture は四象限、退避前後の予算、Wake の冷間側、未計測初回の許可と拒否、Auto の診断区別を5件で照合した。数値と手順の検証用であり、製品 Runtime の入場判定は B-4B で結合する。
- R02 は上流の `free_memory()` と CPU のモデルダブルを用い、対象1件に限定した `keep_loaded`、対象外・保護モデルの退避0、allocator 解放呼出を検証した。他デバイスの未使用 cache 解放は Torch ソースに沿ったダブルを使った。
- R03 は現行 Runtime の既存6ケースを抜粋再実行した。外部停止の取消、停止競合、監督喪失と後着通知、回収期限超過、signal の重複抑止、所有 GPU 返却未確認のフラグを確認した。新しい明示 Shutdown と Auto 側停止の競合は B-4B の受入項目。
- R04 は実 ComfyUI の CPU executor で、模擬状態を使って Auto → 別グラフ Keep → 元の Auto → 画像側だけ変更 → 明示解放を確認した。Cloud の既定 RAM pressure では別グラフへの切替時に古い Auto 出力が回収され得るため、既定でも発生した分岐を記録した。キャッシュヒット経路は上流の試験起動オプション `--cache-ram 0 0` を使い、Runtime 呼出0に相当する生成カウンタを照合した。この設定は CPU 実験だけに適用する。新しい製品操作と Gentoo／MOSS は後続工程で検証する。

上の環境準備を済ませ、同じ checkout から実行する。ComfyUI 用の Python は上で用意した CPU wheel を使用する。固定2版の出力を別々の作業先に保存する。

```bash
python3.12 -B "$b4a_probe/run_review_memory.py"

for b4a_version in 047 049; do
    "$b4a_cpu" -B "$b4a_probe/run_memory.py" "work/b4a/comfy$b4a_version"
    "$b4a_cpu" -B "$b4a_probe/run_review_comfy.py" \
        "work/b4a/comfy$b4a_version" "work/b4a/review-comfy-$b4a_version"
    "$b4a_cpu" -B "$b4a_probe/run_review_comfy.py" \
        "work/b4a/comfy$b4a_version" "work/b4a/review-default-$b4a_version" --observe-default
done

python3.12 -B -m unittest -v \
    tests.test_generate.ManagedGenerateTests.test_b11_unverified_release_suppresses_output_and_latches \
    tests.test_generate.ManagedGenerateTests.test_b12_public_stop_cancels_in_flight_without_resend \
    tests.test_runtime.ManagedTests.test_c12_stop_timeout_preserves_handle_if_kill_cannot_reap \
    tests.test_runtime.ManagedTests.test_c13_start_cancelled_and_duplicate_stop_share_result \
    tests.test_supervisor.SupervisorTests.test_lost_supervisor_recovers_only_after_exit_and_late_callback_cannot_change_next_attempt \
    tests.test_supervisor.SupervisorTests.test_single_child_does_not_resend_same_stop_signal
```

[R01 数値 fixture](results/review-r01.txt) · [R02／R04 ComfyUI 0.47.0](results/review-comfy-047.txt) · [R02／R04 ComfyUI 0.49.0](results/review-comfy-049.txt) · [R03 Runtime 回帰](results/review-r03.txt)

<a id="r05-evidence"></a>

## R05 初回メモリ仲介

修正開始点はドラフト PR #5 の `6bf4cdb00a7bcdf07fcd1cb615dbf88998cbba34`。数値 fixture の8ケースで、基準なしのアイドル、事前常駐からの候補限定退避と初回採取、全退避 RAM 予算不足、観測不能・管理外、既知コンテキストと説明可能な変動、未使用 allocator だけの回収、初回 Wake の冷間予算を照合した。GPU UUID・PID／開始時刻の証拠、ケース終端の RAM／圧力／期限／取消も入力として与えている。

固定2版の `free_memory()` と `LoadedModel.model_unload()` を CPU で呼び出し、アイドル基準を使わず、総容量＋候補の常駐上限によって、対象候補だけが全 detach に進むことを確認した。パッチャー、観測値、allocator 解放はダブルを使用した。実 GPU のコンテキスト帰属、採取時期、退避と POST の統合は B-4B の B01-R05、実機の初回経路は B-4D の GD02-R05 で確認する。

```bash
python3.12 -B "$b4a_probe/run_review_idle.py"
python3.12 -B "$b4a_probe/run_review_memory.py"
for b4a_version in 047 049; do
    "$b4a_cpu" -B "$b4a_probe/run_memory.py" "work/b4a/comfy$b4a_version"
done
python3.12 -B -m unittest discover -q
```

[数値 fixture と固定2版の結果](results/review-r05.txt) · [設計と GD02-R05](../b-4a-memory-design.md#review-r05)
