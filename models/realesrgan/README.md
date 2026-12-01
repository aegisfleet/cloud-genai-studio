# Real-ESRGAN (GCP L4 Spot 超解像ガイド)

[xinntao/Real-ESRGAN](https://github.com/xinntao/Real-ESRGAN) を **Google Cloud Compute Engine (NVIDIA L4 Spot インスタンス)** 上でワンコマンド実行し、画像を4倍などの高解像度にアップスケールするための自動化スクリプトと実践ノウハウ。

---

## 🌟 特徴とアーキテクチャ

1. **SSH / IAP トンネル不要の完全 HTTPS 自動化**:
   - 一時 GCS バケットと `--metadata-from-file=startup-script` を組み合わせることで、プロキシ環境やファイアウォール制限下でも `gcloud` CLI だけで完結。
2. **コスト最小化と完全自動クリーンアップ**:
   - Spot VM (`g2-standard-4` / NVIDIA L4 24GB) を利用し、処理完了後（およびエラー時）に `finally` ブロックで **インスタンスと一時 GCS バケットを自動削除**。VM 側の `shutdown -h now` + `--instance-termination-action=DELETE` による二重の課金防止を備えている。
3. **実機検証済みの所要時間**:
   - 入力 `768×1367` (JPEG) ➔ 出力 `3072×5468` (PNG, 約19.3MB) の4倍アップスケールを、VM起動〜推論〜ダウンロード〜削除まで **約115秒（約2分）** で完了。

---

## 🚀 クイックスタート

```bash
python3 models/realesrgan/gcp/run_cloud.py \
    --input examples/images/sample_portrait.jpg \
    --output outputs/sample_portrait_x4.png \
    --model RealESRGAN_x4plus \
    --scale 4
```

### 主なオプション

| オプション | デフォルト | 説明 |
| :--- | :--- | :--- |
| `--input`, `-i` | (必須) | 入力画像ファイルパス |
| `--output`, `-o` | (必須) | 出力PNGファイルパス |
| `--model`, `-n` | `RealESRGAN_x4plus` | `RealESRGAN_x4plus` (実写・汎用) / `RealESRGAN_x4plus_anime_6B` (アニメ) / `realesr-general-x4v3` |
| `--scale`, `-s` | `4.0` | 最終出力倍率 (`--outscale`) |
| `--tile`, `-t` | `512` | タイルサイズ（VRAM節約・OOM防止） |
| `--face-enhance` | `False` | GFPGAN による顔補正を有効化 |
| `--project` | `cloud-execution-environment` | 実行先 GCP プロジェクト ID |

---

## 🛠️ 実機検証で判明したノウハウ・ハマりどころ

Deep Learning VM (`pytorch-2-9-cu129-ubuntu-2204-nvidia-580`) 上で Real-ESRGAN を安定稼働させるための重要ポイント：

1. **ブートディスクは最低 100GB が必要**:
   - Deep Learning VM イメージ自体が 100GB のため、80GB 等の小さいディスクを指定すると `Requested disk size cannot be smaller than the image size (100 GB)` で作成に失敗する。
2. **`basicsr` の `pip install` 回避 (`setup.py` ビルドエラー対策)**:
   - PyPI の `basicsr==1.4.2` は新しい Python / setuptools 環境で `metadata-generation-failed` を起こしやすい。`XPixelGroup/BasicSR` を `git clone` して `PYTHONPATH` に通し、`addict`, `yapf`, `lmdb`, `opencv-python-headless`, `scikit-image`, `scipy`, `pyyaml`, `tqdm` のみ `pip` で入れることで高速かつ確実に動作する。
3. **`version.py` の補完**:
   - `setup.py` を通さず直接 `BasicSR` / `Real-ESRGAN` を読み込む場合、`basicsr/__init__.py` が `__gitsha__` を参照して `ImportError` になるため、`version.py` に `__version__`, `__gitsha__`, `short_version` を書き出している。
4. **`torchvision` 0.17+ 互換パッチ**:
   - `basicsr/data/degradations.py` の `torchvision.transforms.functional_tensor` 参照を `torchvision.transforms.functional` に置換してエラーを回避している。

---

## 📊 モデル・オプション別比較 (`gcp/run_comparison.py`)

1回の L4 Spot VM 起動で複数モデル・オプションを連続実行して比較できるスクリプトを用意している。

```bash
python3 models/realesrgan/gcp/run_comparison.py \
    --input examples/images/sample_portrait.jpg \
    --output-dir outputs/realesrgan_comparison
```

### 実機計測結果 (`768×1367` ➔ `3072×5468` / 4倍拡大)

| プリセット ID | モデル / オプション | L4 GPU 推論時間 | 出力 PNG サイズ | 特徴 |
| :--- | :--- | :---: | :---: | :--- |
| `x4plus` | `RealESRGAN_x4plus` | 約 12.4 秒 | 19.3 MB | 実写・コスプレの質感や細部ディテールを最も自然に再現 |
| `x4plus_face` | `RealESRGAN_x4plus --face_enhance` | 約 29.5 秒 | 19.3 MB | GFPGAN による顔補正を併用（肌や目元をなめらかに補正） |
| `anime_6B` | `RealESRGAN_x4plus_anime_6B` | 約 7.3 秒 | 15.9 MB | 輪郭がくっきりし、イラスト・フラットな塗りに強い |
| `general_x4v3` | `realesr-general-x4v3` | 約 6.3 秒 | 21.6 MB | 軽量・高速な汎用モデル（標準ノイズ除去 `dn=0.5`） |

※ VM 起動〜環境構築〜4パターン全推論〜回収〜VM・バケット自動削除までのトータル所要時間は **約 192秒（約3分12秒）**。
