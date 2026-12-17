# 事前実機検証記録（PRE）

出典はユーザー提供のB-0引き継ぎ資料（2026-12-16 JST）の第2章。以下はBasalt単体を対象にした過去のユーザー報告と測定値である。個別の試験日と生ログは未記録。B-0Eの[調査基準コミット](upstream-compatibility.md#調査対象)とは独立した実機記録として扱う。

## 環境とモデル

| 項目 | 記録 |
| --- | --- |
| OS | Gentoo Linux（systemd） |
| CPU | Ryzen 9 5950X |
| GPU | RTX 5070 Ti、16 GB VRAM（`nvidia-smi` で16,303 MiB） |
| メモリ | 64 GB（`free` で62 GiB）、Swapなし |
| NVIDIAドライバー | 620.70.06。`nvidia-smi` のCUDA UMD表示は13.5。CUDA Toolkitの版は未記録。 |
| Basalt | 当時のmainからソースビルド・環境診断。コミット、Python、ビルド設定、Toolkitの版は未記録。 |
| ComfyUI | ComfyUI本体とフロントエンドの版・SHA、PythonとPyTorch、起動オプションは実際の統合受入時に記録する。 |
| 使用モデル | Qwen4-35B-A3B-Unbound v1.4のBasalt向けNVFP4、IQ4_NL PLE。配布JSONを基準に起動し、Visionを有効化。実効設定・モデルファイルの識別情報は次回取得する。 |

## 報告された結果

| 項目 | PREの結果 |
| --- | --- |
| Basaltビルド・環境確認 | 成功 |
| 初回ロード | 約30秒、1分未満（体感） |
| 日本語生成 | 良好（主観） |
| 生成速度 | 154.8 tokens/s（入力・出力長等の条件は未記録） |
| Sleep / Wake | 7.036秒 / 3.838秒（API往復の経過時間） |
| Wake後の会話 | 成功 |
| Vision | ユーザー報告により画像認識成功 |

| 状態 | VRAM全体 | BasaltのVRAM | MemAvailable |
| --- | ---: | ---: | ---: |
| Awake | 15,382 MiB | 14,734 MiB | 44 GiB |
| Sleep | 610 MiB | `nvidia-smi` の一覧から消失 | 30 GiB |
| Wake | 15,350 MiB | 14,712 MiB | 43 GiB |

PRE の確認範囲は Basalt 単体の基本動作。ComfyUI 統合での別モデルへの切替、中断・復旧など基本テキスト推論の受入は B-2 の記録を参照する。MOSS Image との切替、Vision 使用後の退避、長時間運転、画像バッチ等はロードマップの各工程で扱う。PRE の値は同条件で比較する際の参考値とする。[B-2 正式受入記録](b-2-acceptance-record.md) · [テスト・実機受入方針](testing.md)
