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
