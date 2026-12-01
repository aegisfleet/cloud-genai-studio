# HAT (Hybrid Attention Transformer) — GCP L4 Spot 超解像ガイド

[XPixelGroup/HAT](https://github.com/XPixelGroup/HAT) の実写向け超解像モデル（`Real_HAT_GAN_SRx4_sharper`）を **Google Cloud Compute Engine (NVIDIA L4 Spot インスタンス)** 上でワンコマンド実行するための自動化スクリプトと実機検証ノウハウ。

## 特徴

1. **Transformer ベースの高精細超解像**:
   - Channel Attention と Window-based Self-Attention を組み合わせた HAT アーキテクチャにより、髪の毛・衣装の繊維・背景文字などのディテールをシャープに復元する。
2. **SSH / IAP 不要の完全 HTTPS 自動化**:
   - 一時 GCS バケットと `--metadata-from-file=startup-script` を用い、`gcloud` CLI だけで転送・実行・回収を完結する。
3. **終了時の自動クリーンアップ**:
   - `finally` ブロックで GCE インスタンスと一時 GCS バケットを自動削除し、余計な課金を防止する。

## クイックスタート

```bash
python3 models/hat/gcp/run_cloud.py \
    --input examples/images/sample_portrait.jpg \
    --output outputs/sample_portrait_hat_x4.png
```

### 主なオプション

| オプション | デフォルト | 説明 |
| :--- | :--- | :--- |
| `--input`, `-i` | (必須) | 入力画像ファイルパス |
| `--output`, `-o` | (必須) | 出力 PNG ファイルパス |
| `--tile`, `-t` | `384` | タイルサイズ（VRAM 節約・OOM 防止） |
| `--project` | `cloud-execution-environment` | 実行先 GCP プロジェクト ID |
| `--zones` | `us-central1-a ...` | 試行する GCE ゾーンのリスト |

## 実機検証ベンチマーク (`768×1367` → `3072×5468` / 4倍拡大)

| 項目 | 計測結果 |
| :--- | :--- |
| 使用モデル | `Real_HAT_GAN_SRx4_sharper` |
| 計算精度 / タイル設定 | `bfloat16` / `tile=384` |
| L4 GPU 推論時間 | **27.03 秒** |
| 最大 VRAM 使用量 | **6,654.8 MB**（約 6.5 GB） |
| 出力 PNG サイズ | **18.7 MB**（`18,745,136` bytes） |
| トータル所要時間（起動〜削除込） | **169.4 秒**（約 2 分 49 秒） |

## 実機検証で判明したノウハウ

1. **`float16` ではなく `bfloat16` を使用する**:
   - HAT を `torch.float16` で推論するとアテンション計算等でオーバーフローし、出力が真っ黒（約 58 KB）になる。L4 GPU ではダイナミックレンジが `float32` と同等の **`torch.bfloat16`** を使うことで破綻せず高速に推論できる。
2. **`hat_arch.py` の直接ロード**:
   - `hat/__init__.py` 経由で読み込むとデータセット用モジュールが古い `BasicSR`（`rgb2ycbcr`）を参照して `ImportError` になるため、`importlib.util` で `hat/archs/hat_arch.py` を直接ロードしている。
3. **Deep Learning VM の 100GB ディスク要件**:
   - `pytorch-2-9-cu129-ubuntu-2204-nvidia-580` イメージは最小 100GB のブートディスクが必要。
