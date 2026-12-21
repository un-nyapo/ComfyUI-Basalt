# B-4D Gentoo 基礎受入手順

コードと手順の再レビュー後、承認された PR #5 の SHA で開始する。対象は Ryzen 9 5950X、RTX 5070 Ti 16 GB、RAM 約64 GiB、swap なし、XFCE、ComfyUI 0.47.0／Frontend 1.61.13、Basalt 0.7.3。B-3 と同じ Qwen4-35B-A3B-Unbound NVFP4、Context 8192、KV int8、既存 Vision pack、既存の安全な SD1.5 構成を使う。各ケースで実効値を記録する。第1段階の単体プローブの受入記録はそのまま保持し、通常Runtimeのネイティブ計画は無効。[承認済み正式条件](b-4a-memory-design.md#6-受入条件) · [B-3の手順と設定](b-3-gentoo.md)

**D1 G01の初回試行はFAIL。** 対象SHA `684a42e4b1923fc4fe44d2c7d05990456409fbeb` ではBasalt起動・Load前に `unknown_gpu_process` で拒否された。再試験は原因分析・修正案の承認と修正後のコードレビューを経て行う。[B-4D-R01の分析と再受入案](b-4d-r01-initial-admission.md) · [A案の具体設計とCPU／Gentoo検証計画](b-4d-r01-conditional-cold-load.md)

## 1. B-3の環境を再利用する

[B-3の節1・2](b-3-gentoo.md#1-試験用のチェックアウトとデータ)の変数と起動関数を再利用する。 `APPROVED_SHA` は今回承認された SHA に置き換え、B-4専用 test clone と保存先を次のように用意する。B-3の試験環境にある `managed.json`、必要な Profile のコピー、APIケースと入力画像を再利用できる。パスは既存の Python、Basalt、モデルを指す。B-3で使ったモデルリンクと `tools.b3_fixtures` の行は新しい `RUN` 内で実行する。試験ポートは通常運用や以前の試験と重ならない番号を選ぶ。

```bash
umask 077
BASE="$HOME/b4-acceptance"
mkdir -p -m 0700 "$BASE"
RUN=$(mktemp -d "$BASE/gentoo.XXXXXXXX") || exit 1
git -C "$BRIDGE_SOURCE" fetch origin || exit 1
git clone --no-hardlinks --no-checkout "$BRIDGE_SOURCE" "$RUN/bridge" || exit 1
BRIDGE="$RUN/bridge"
git -C "$BRIDGE" checkout --detach "$APPROVED_SHA" || exit 1
mkdir -p "$RUN/comfy/custom_nodes" "$RUN/comfy/models/basalt" "$RUN/evidence"
ln -s "$BRIDGE" "$RUN/comfy/custom_nodes/ComfyUI-Basalt"
```

次にB-3の `start_trial` と `case_run` を読み込む。ログ先頭の `B3 acceptance Bridge SHA …` は既存採取ツールとの識別子として維持する。混在構成では既存の有効な拡張を試験用 `custom_nodes` で再利用し（起動時に自ディレクトリへ書く拡張は試験用コピーを使う）、試験ホストの起動行から `--disable-all-custom-nodes --whitelist-custom-nodes ComfyUI-Basalt` を外す。通常環境の稼働中ホストと GPU を共有せず、試験ホストは1つ、キューは標準直列にする。既存モデル保存先は試験用リンクまたは `--extra-model-paths-config` の私有コピーで参照する。

Bridge checkout は clean を要求する。ComfyUI は `git rev-parse HEAD` に加えて `git status --short --untracked-files=all` と `git diff --name-status HEAD` をローカルで確認する。追跡対象のモデル置き場だけの変更はコード差分と分けて記録する。コード・起動設定・拡張の差分があれば影響とリビジョンを明記し、承認構成を照合できなければ対象ケースを保留にする。既存のモデル配置や checkout の復元操作は不要。

## 2. 先に採取と中止条件を確認する

`GPU_UUID` は `nvidia-smi --query-gpu=index,uuid --format=csv,noheader` と Runtime／対象 GPU を照合して設定する。既存のB-3手順で `status` と Managed の PID・世代・ポートを照会する。次の `snap` はB-3の同名関数に `--memory-uuid` を加えたもの。安全判定と採取は同じ試験起動シェルの環境で行う。最中のメモリ値は別の端末で採取する。短時間で取り逃した値は欠測とし、ピークが必要なケースは長めの既存の安全な入力で再試行する。

```bash
snap() {
  local name="$1"
  shift
  (cd "$BRIDGE" && "$COMFY_PY" -B -m tools.b3_acceptance snapshot \
    "$RUN/evidence/$name.json" --expected-sha "$APPROVED_SHA" \
    --memory-uuid "$GPU_UUID" "$@")
}

snap D01-before --pid "$HOST_PID" --listen-port "$PORT"
# Chat中に所有PIDと待受が確認できてから採取する。
snap D01-during --pid "$HOST_PID" --pid "$OWNER_PID" \
  --listen-port "$PORT" --listen-port "$BASALT_PORT"
snap D01-after --pid "$HOST_PID" --previous "$RUN/evidence/D01-during.json" \
  --listen-port "$PORT" --listen-port "$BASALT_PORT"
# 同一の安定待ち時間で D01-stable を採取する。
```

`memory_boundary` は NVML の実空き・総量・compute/graphics 行、明示した PID の Bridge RAM 観測、cgroup hard/high・charge・イベント、取得可能な PSS／RSS の内訳を記録する。cgroup の生パスは保存せず、同一 boot 内のデバイスと inode を比較する。NVML 行の PID と start ticks を `processes` の記録と突き合わせる。スナップショットの終了値2は指定した RAM または NVML が観測不能。PSS／RSS が `null` なら欠測。回収後に消えているはずの PID は `--previous` で追い、まだ生存しているホストのみ `--pid` に渡す。RAM、NVML、待受の採取には時間差があるため、操作が境界をまたいだ場合は状態を再照合する。

操作中の連続サンプルが必要な場合は既存 `tools.b4_probe` の受動採取 `baseline` を、実行対象と別端末で使える。 `BASALT_SOURCE` は実効バイナリの対応 source checkout。 `--seconds` の範囲で試験ホストの RAM と対象 GPU を採る。プローブ実行は発生しない。

```bash
(cd "$BRIDGE" && "$COMFY_PY" -B -m tools.b4_probe baseline \
  --expected-sha "$APPROVED_SHA" --basalt-source "$BASALT_SOURCE" \
  --uuid "$GPU_UUID" --watch-pid "$HOST_PID" --seconds 90 \
  --output "$RUN/evidence/D01-window.jsonl")
```

受動ツールは既存の保守条件（RAM 16 GiB、VRAM 2 GiB の空き）と圧力イベントを見て停止する。時間満了は `incomplete/passive_window_elapsed`。この時間窓は操作完了や所有回収の証明に使わず、上記 snapshot と API 終端ログで対応を取る。

各操作前に、既存の既知正常な構成と実測、安全な退避費用、ホスト・cgroup の有効空き、直近の圧力イベント、GPU UUID／空きと生きた割当てを照合する。Machine floor は既存の8 GiB以上を維持し、すでに設定済みの引上げ値を使う。冷間・退避・Wake・Sleep・回復に必要な空きが確認できない場合はそのケースを保留。既定の観測・所有・仲介条件を変更しない。試験中に予算割れ・観測消失・予期しないプロセスや圧力増加が出たら次の投入を止め、実行中の試験ジョブだけを [B-3の方法](b-3-gentoo.md#g15-安全な中断と第2フレーム失敗)で中断する。回復後に同じ世代・所有子孫・待受・GPU を照合し、確認できるまで再試行しない。意図的なOOM、ページキャッシュ破棄、他プロセスの停止は行わない。

## 3. 段階ごとの確認

前段階で基本契約に違反した場合は、そのケースの証跡を保存してレビューする。初回入場が拒否された場合は、その時点の API 終端、`basalt_error`／`basalt_reason`、Load／Wake／Chat の回数、対象 UUID、NVMLのcompute／graphics行、ComfyUI の PID／起動時刻と拡張構成、Checkpoint の有無を保存する。起動／登録前の拒否、起動後の再判定、HTTP拒否、所有回収未確認を分ける。構成を絞った対照を取る場合は独立した試験ホストと証跡名を使い、各結果を残す。

A案承認後のG01では新規ComfyUI・通常の拡張とデスクトップアプリ・監督付きManaged・Vision off・Autoを使う。空きだけで安全と判断せず、同居使用、RAM／cgroup、管理モデルの常駐とallocatorが条件を満たすことを先に確認する。`known_vram_requirement`、`shared_vram_headroom`、`shared_vram_operating_floor`、`upstream_gpu_allocation`、観測不能、所有回復未確認を区別して保存する。BridgeのLoad／Chatの送信回数と、基点から観測できた所有エンジン子の起動・終了を別記する。G01実行後も、Wake・D3・Vision／Batch・各Policyの実機統合はそれぞれのケースで判定する。

| 段階 | 実行と判定 |
| --- | --- |
| 1. 日常のAuto | 通常の拡張構成とXFCEで試験ホストを起動し、まず既存の `G01` を `case_run G01 1 --seeds 11 --image-counts 0` で実行。旧Loader＋GenerateでPolicy省略時に結果が出ること、所有GPU返却とRAM floor、Load・Chat・返却の順を照合。前／中／後／安定後を採取する。 |
| 2. 新規ホストの初回 | Basalt未起動・未計測の新規ComfyUIで通常の拡張混在を試す。拡張無しを対照にできる場合は新規ホストで別記録にする。誤拒否候補では所有不明・割当ての帰属・RAM境界・観測異常を切り分ける。既知の計画非対応かつ推論可能なpackも、安全な受入条件で初回→推論→Auto返却を確認する。 |
| 3. SD1.5と相互切替 | 先に既存の軽量な SD1.5 を単独で確認。続いてBasalt→画像→Basaltと画像→Basalt→画像。候補ごとにCheckpoint／CLIP／VAEの Loader 後RAM-onlyと、画像処理で対象GPUに実際に常駐させた状態を分ける。GD02-R05 は新規ホストで、Bridgeのアイドル基準取得とBasalt実行より先にGPU常駐を作る。退避、同じモデル参照の再利用、Loaderの再実行、ファイルの再読込を別々に記録する。 |
| 4. 方針・制御・キャッシュ | 同一実効モデルでAuto／Keep／Sleep／Unload。Keep→Sleep／Unload／Shutdownの各要求の終端、同じ要求のno-op、次のGenerateのWake／Loadを確認。C03／C04としてAutoをキャッシュ→別のKeep→古いAutoをキュー→Chat 0で常駐継続→到達するControlに接続した後続だけ再開。下流変更・部分実行・非到達枝、共有出力、型とlistも照合する。意図的な計測失敗やGPU返却欠落はCPU証跡で照合する。 |
| 5. 回帰・回復 | 既存G02〜G18とB-1/B-2ツールから該当項目を実施。Dynamic Visionの所有子孫、Batchの最後だけの返却、Messages、通常終了・安全中断・次回成功。Externalは専用セッションで省略／明示Autoの成功、Keep／Sleep／UnloadとControlの拒否、制御POST・OS操作・設定差分0を照合。専用障害fixtureとネイティブ中断は別判定とする。 |
| 6. 正式反復 | GD01は冷間3、温間ウォームアップ1＋測定5。GD02は各方向・開始状態・方針ごとにウォームアップ1＋測定5往復。GD02-R05は毎回新規ホストの冷間3。GD03は終了経路ごと3。C03/C04交差とC01 Externalも各3。中止／欠測を合格回数に含めず、同じ終端の安定後変動帯と増加傾向を比較する。 |

画像側だけを変えるキャッシュ対照ではグラフの画像生成条件だけを変更し、Basalt の seed・プロンプト・履歴・実効モデルを固定する。Loader再実行だけでディスク再読込と判断せず、既存の許可されたファイル観測または再利用の証拠を別記する。正しい出力の内容も目視確認する。正式な反復の安定待ち時間、無操作5サンプルの自然変動帯、異常増加の判定と停止条件は [A09](b-4a-memory-design.md#6-受入条件) のとおり。

## 4. 保存と返却

`$RUN` に再現コマンド、環境／SHA、モデル・Projector・Profile のハッシュと実効値、GPU UUID／driver／CUDA／PyTorch、GUIワークフローとAPI JSON、設定・復元手順、試験結果を残す。ケース／試行ごとに別名と実終了コードを使う。失敗ログを成功ログで上書きしない。通常終了の試験では起動シェルで `wait` の実終了コードを保存する。Bridge成功ログ、PID／開始時刻／世代、所有子孫・待受の終了、GPU返却は別々の欄に記録する。

設定／鍵／秘密を含み得る生ログは権限0600相当でローカルに保管する。返却は試験対象SHAに紐付くサニタイズ済み証跡、合成入力のみのグラフ、PASS／FAIL／保留／未実施と理由の表に限る。個人パス・鍵・実入力・通常環境のログや秘密を含む設定は除く。B-4Dはすべてのケースを記録してから判定し、B-4Eは別途開始する。
