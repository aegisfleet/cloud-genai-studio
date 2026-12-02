#!/usr/bin/env python3
"""Run HAT (Hybrid Attention Transformer) 4x super-resolution on an ephemeral GCP L4 Spot VM."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

DEFAULT_PROJECT = "cloud-execution-environment"
IMAGE_FAMILY = "pytorch-2-9-cu129-ubuntu-2204-nvidia-580"
IMAGE_PROJECT = "deeplearning-platform-release"
DEFAULT_ZONES = ["us-central1-a", "us-central1-b", "us-central1-c", "asia-northeast1-c", "asia-northeast1-a", "us-east1-b", "us-east1-c", "us-west1-a", "us-west1-b"]

HAT_WEIGHT_URL = "https://huggingface.co/AaronCIH/IR_modelzoo/resolve/main/HAT/Real_HAT_GAN_SRx4_sharper.pth"


def run(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess:
    res = subprocess.run(cmd, text=True, capture_output=True)
    if check and res.returncode != 0:
        raise RuntimeError(f"Command failed: {' '.join(cmd)}\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}")
    return res


def resolve_default_service_account(project: str) -> str:
    res = run(["gcloud", "projects", "describe", project, "--format", "value(projectNumber)"], check=False)
    proj_num = res.stdout.strip()
    if res.returncode != 0 or not proj_num:
        raise RuntimeError(f"Failed to resolve projectNumber for {project}: {res.stderr}")
    return f"{proj_num}-compute@developer.gserviceaccount.com"


def sanitize_suffix(path: Path) -> str:
    ext = path.suffix.lower()
    if re.fullmatch(r"\.[a-z0-9]{1,8}", ext):
        return ext
    return ".png"


def build_startup_script(job_prefix: str, safe_input_name: str, tile: int, tile_pad: int) -> str:
    return f"""#!/usr/bin/env bash
set -uo pipefail
LOG_FILE="/var/log/hat_job.log"
exec > >(tee -a "$LOG_FILE") 2>&1

JOB_PREFIX="{job_prefix}"
INPUT_NAME="{safe_input_name}"
STATUS="error"
ERR_MSG=""

upload_file() {{
  gcloud storage cp "$1" "$2" --quiet || gsutil -q cp "$1" "$2"
}}

download_file() {{
  gcloud storage cp "$1" "$2" --quiet || gsutil -q cp "$1" "$2"
}}

cleanup_and_report() {{
  rc=$?
  if [ "$STATUS" != "success" ] && [ -z "$ERR_MSG" ]; then
    ERR_MSG="Exited with code $rc"
  fi
  printf '{{"status":"%s","error":"%s"}}\\n' "$STATUS" "$(echo "$ERR_MSG" | tr '"' "'")" > /tmp/status.json
  upload_file "$LOG_FILE" "${{JOB_PREFIX}}/job.log" || true
  upload_file /tmp/status.json "${{JOB_PREFIX}}/status.json" || true
  shutdown -h now || true
}}
trap cleanup_and_report EXIT

echo "=== Starting HAT job at $(date -u) ==="
nvidia-smi || {{ ERR_MSG="nvidia-smi failed"; exit 1; }}

PY_BIN=""
for p in /opt/conda/bin/python /opt/conda/envs/pytorch/bin/python $(which python3); do
  if [ -x "$p" ] && "$p" -c "import torch; assert torch.cuda.is_available()" 2>/dev/null; then
    PY_BIN="$p"
    break
  fi
done
if [ -z "$PY_BIN" ]; then
  ERR_MSG="No Python with CUDA torch found"
  exit 1
fi
echo "Using Python: $PY_BIN"

mkdir -p /opt/work /tmp/input /tmp/output
git clone --depth 1 https://github.com/XPixelGroup/HAT.git /opt/work/HAT || {{ ERR_MSG="git clone HAT failed"; exit 1; }}
git clone --depth 1 https://github.com/XPixelGroup/BasicSR.git /opt/work/BasicSR || {{ ERR_MSG="git clone BasicSR failed"; exit 1; }}

"$PY_BIN" -m pip install -q addict yapf lmdb opencv-python-headless scikit-image scipy pyyaml tqdm einops timm || {{ ERR_MSG="pip install failed"; exit 1; }}

printf '__version__ = "1.4.2"\\n__gitsha__ = "unknown"\\nshort_version = "1.4.2"\\n' > /opt/work/BasicSR/basicsr/version.py
DEG_FILE="/opt/work/BasicSR/basicsr/data/degradations.py"
if [ -f "$DEG_FILE" ]; then
  sed -i 's/from torchvision.transforms.functional_tensor import rgb_to_grayscale/from torchvision.transforms.functional import rgb_to_grayscale/' "$DEG_FILE"
fi

mkdir -p /opt/work/HAT/experiments/pretrained_models
wget -q "{HAT_WEIGHT_URL}" -O /opt/work/HAT/experiments/pretrained_models/Real_HAT_GAN_SRx4_sharper.pth || {{ ERR_MSG="wget HAT model failed"; exit 1; }}

download_file "${{JOB_PREFIX}}/input/${{INPUT_NAME}}" "/tmp/input/${{INPUT_NAME}}" || {{ ERR_MSG="download input failed"; exit 1; }}

cat << 'PYEOF' > /tmp/infer_hat.py
import json
import math
import sys
import time
from pathlib import Path

sys.path.insert(0, "/opt/work/BasicSR")
sys.path.insert(0, "/opt/work/HAT")

import cv2
import numpy as np
import torch
import torch.nn.functional as F
import importlib.util
_spec = importlib.util.spec_from_file_location("hat_arch", "/opt/work/HAT/hat/archs/hat_arch.py")
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
HAT = _mod.HAT

t0 = time.time()
device = torch.device("cuda")
model = HAT(
    upscale=4,
    in_chans=3,
    img_size=64,
    window_size=16,
    compress_ratio=3,
    squeeze_factor=30,
    conv_scale=0.01,
    overlap_ratio=0.5,
    img_range=1.0,
    depths=[6, 6, 6, 6, 6, 6],
    embed_dim=180,
    num_heads=[6, 6, 6, 6, 6, 6],
    mlp_ratio=2,
    upsampler="pixelshuffle",
    resi_connection="1conv",
)
ckpt = torch.load("/opt/work/HAT/experiments/pretrained_models/Real_HAT_GAN_SRx4_sharper.pth", map_location="cpu", weights_only=True)
state = ckpt.get("params_ema") or ckpt.get("params") or ckpt
model.load_state_dict(state, strict=True)
model.eval().to(device)

img_raw = cv2.imread("/tmp/input/{safe_input_name}", cv2.IMREAD_UNCHANGED)
assert img_raw is not None, "Failed to read input image"
alpha = None
if img_raw.ndim == 2:
    img_bgr = cv2.cvtColor(img_raw, cv2.COLOR_GRAY2BGR)
elif img_raw.shape[2] == 4:
    alpha = img_raw[:, :, 3]
    img_bgr = img_raw[:, :, :3]
else:
    img_bgr = img_raw[:, :, :3]
img_rgb = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
tensor = torch.from_numpy(np.transpose(img_rgb, (2, 0, 1))).unsqueeze(0).to(device)

scale = 4
window_size = 16
tile = {tile}
tile_pad = {tile_pad}

b, c, h, w = tensor.shape
pad_h = (window_size - h % window_size) % window_size
pad_w = (window_size - w % window_size) % window_size
if pad_h > 0 or pad_w > 0:
    tensor = F.pad(tensor, (0, pad_w, 0, pad_h), mode="reflect")

_, _, hp, wp = tensor.shape
output = tensor.new_zeros((b, c, hp * scale, wp * scale))
tiles_x = math.ceil(wp / tile)
tiles_y = math.ceil(hp / tile)

with torch.no_grad(), torch.amp.autocast("cuda", dtype=torch.bfloat16):
    for y in range(tiles_y):
        for x in range(tiles_x):
            ofs_x = x * tile
            ofs_y = y * tile
            in_x0 = max(ofs_x - tile_pad, 0)
            in_x1 = min(ofs_x + tile + tile_pad, wp)
            in_y0 = max(ofs_y - tile_pad, 0)
            in_y1 = min(ofs_y + tile + tile_pad, hp)

            patch = tensor[:, :, in_y0:in_y1, in_x0:in_x1]
            _, _, ph, pw = patch.shape
            pp_h = (window_size - ph % window_size) % window_size
            pp_w = (window_size - pw % window_size) % window_size
            if pp_h > 0 or pp_w > 0:
                patch_in = F.pad(patch, (0, pp_w, 0, pp_h), mode="reflect")
            else:
                patch_in = patch

            out_patch = model(patch_in)[:, :, :ph * scale, :pw * scale]

            out_x0 = ofs_x * scale
            out_x1 = min(ofs_x + tile, wp) * scale
            out_y0 = ofs_y * scale
            out_y1 = min(ofs_y + tile, hp) * scale

            crop_x0 = (ofs_x - in_x0) * scale
            crop_x1 = crop_x0 + (out_x1 - out_x0)
            crop_y0 = (ofs_y - in_y0) * scale
            crop_y1 = crop_y0 + (out_y1 - out_y0)

            output[:, :, out_y0:out_y1, out_x0:out_x1] = out_patch[:, :, crop_y0:crop_y1, crop_x0:crop_x1]

output = output[:, :, :h * scale, :w * scale]
out_np = output.squeeze(0).float().clamp(0, 1).cpu().numpy()
out_rgb = (np.transpose(out_np, (1, 2, 0)) * 255.0).round().astype(np.uint8)
out_bgr = cv2.cvtColor(out_rgb, cv2.COLOR_RGB2BGR)
if alpha is not None:
    alpha_up = cv2.resize(alpha, (out_bgr.shape[1], out_bgr.shape[0]), interpolation=cv2.INTER_CUBIC)
    out_img = np.dstack([out_bgr, alpha_up])
else:
    out_img = out_bgr
out_path = Path("/tmp/output/hat_out.png")
cv2.imwrite(str(out_path), out_img)

elapsed = round(time.time() - t0, 2)
metrics = {{
    "model": "Real_HAT_GAN_SRx4_sharper",
    "elapsed_sec": elapsed,
    "width": int(out_bgr.shape[1]),
    "height": int(out_bgr.shape[0]),
    "bytes": int(out_path.stat().st_size),
    "max_vram_mb": round(torch.cuda.max_memory_allocated() / (1024 * 1024), 1),
    "mean_pixel": round(float(out_bgr.mean()), 2),
}}
Path("/tmp/output/metrics.json").write_text(json.dumps(metrics, indent=2), encoding="utf-8")
print("HAT SUCCESS:", metrics)
PYEOF

"$PY_BIN" /tmp/infer_hat.py || {{ ERR_MSG="infer_hat.py failed"; exit 1; }}
upload_file /tmp/output/hat_out.png "${{JOB_PREFIX}}/output/hat_out.png" || {{ ERR_MSG="upload hat_out.png failed"; exit 1; }}
upload_file /tmp/output/metrics.json "${{JOB_PREFIX}}/output/metrics.json" || {{ ERR_MSG="upload metrics.json failed"; exit 1; }}

STATUS="success"
echo "=== Completed HAT job at $(date -u) ==="
"""


def main() -> None:
    parser = argparse.ArgumentParser(description="Upscale an image with HAT on a temporary GCP L4 Spot VM.")
    parser.add_argument("--input", "-i", required=True)
    parser.add_argument("--output", "-o", required=True)
    parser.add_argument("--project", default=DEFAULT_PROJECT)
    parser.add_argument("--service-account", default=None)
    parser.add_argument("--tile", type=int, default=512)
    parser.add_argument("--tile-pad", type=int, default=32)
    parser.add_argument("--machine-type", default="g2-standard-4")
    parser.add_argument("--zones", nargs="+", default=DEFAULT_ZONES)
    parser.add_argument("--timeout", type=int, default=420)
    args = parser.parse_args()

    input_local = Path(args.input).resolve()
    if not input_local.exists():
        raise FileNotFoundError(f"Input file not found: {input_local}")
    output_local = Path(args.output).resolve()

    t0 = time.time()
    job_id = uuid.uuid4().hex[:8]
    bucket = f"gs://hat-work-{args.project}-{job_id}"
    job_prefix = f"{bucket}/jobs/{job_id}"
    instance_name = f"hat-gpu-{job_id}"
    safe_input_name = f"input_image{sanitize_suffix(input_local)}"
    service_account = args.service_account or resolve_default_service_account(args.project)

    bucket_created = False
    attempted_zones: list[str] = []
    created_zone = None
    with tempfile.TemporaryDirectory(prefix="hat_gcp_") as tmp_dir:
        startup_local = Path(tmp_dir) / f"hat_startup_{job_id}.sh"
        try:
            print(f"[1/4] Creating temporary GCS bucket {bucket} and uploading {input_local.name}...", flush=True)
            run(["gcloud", "storage", "buckets", "create", bucket, "--project", args.project, "--location", "us-central1", "--uniform-bucket-level-access", "--soft-delete-duration=0", "--quiet"])
            bucket_created = True
            run(["gcloud", "storage", "buckets", "add-iam-policy-binding", bucket, "--project", args.project, "--member", f"serviceAccount:{service_account}", "--role", "roles/storage.objectUser", "--quiet"])
            run(["gcloud", "storage", "cp", str(input_local), f"{job_prefix}/input/{safe_input_name}", "--project", args.project, "--quiet"])

            startup_local.write_text(build_startup_script(job_prefix, safe_input_name, args.tile, args.tile_pad), encoding="utf-8")

            print(f"[2/4] Creating GCE Spot instance ({instance_name}, {args.machine_type})...", flush=True)
            last_err = ""
            for zone in args.zones:
                attempted_zones.append(zone)
                res = run(
                    [
                        "gcloud", "compute", "instances", "create", instance_name,
                        "--project", args.project, "--zone", zone, "--machine-type", args.machine_type,
                        "--provisioning-model", "SPOT", "--instance-termination-action", "DELETE",
                        "--maintenance-policy", "TERMINATE", "--image-family", IMAGE_FAMILY,
                        "--image-project", IMAGE_PROJECT, "--boot-disk-size", "100GB", "--boot-disk-type", "pd-balanced",
                        "--service-account", service_account, "--scopes", "https://www.googleapis.com/auth/devstorage.read_write",
                        "--metadata-from-file", f"startup-script={startup_local}", "--quiet",
                    ],
                    check=False,
                )
                if res.returncode == 0:
                    created_zone = zone
                    print(f"Instance created in {zone}.", flush=True)
                    break
                last_err = res.stderr
                print(f"Zone {zone} failed: {last_err.strip()[:160]}", flush=True)

            if not created_zone:
                raise RuntimeError(f"Failed to create instance in all candidate zones:\n{last_err}")

            print("[3/4] Waiting for HAT execution on GPU VM...", flush=True)
            deadline = time.time() + args.timeout
            status_data = None
            while time.time() < deadline:
                chk = run(["gcloud", "storage", "cat", f"{job_prefix}/status.json", "--project", args.project], check=False)
                if chk.returncode == 0 and chk.stdout.strip():
                    status_data = json.loads(chk.stdout.strip())
                    break
                inst_chk = run(["gcloud", "compute", "instances", "describe", instance_name, "--project", args.project, "--zone", created_zone, "--format", "value(status)"], check=False)
                inst_status = inst_chk.stdout.strip() if inst_chk.returncode == 0 else "GONE"
                if inst_status in ("GONE", "TERMINATED"):
                    chk2 = run(["gcloud", "storage", "cat", f"{job_prefix}/status.json", "--project", args.project], check=False)
                    if chk2.returncode == 0 and chk2.stdout.strip():
                        status_data = json.loads(chk2.stdout.strip())
                        break
                    raise RuntimeError(f"Instance {instance_name} stopped unexpectedly (status={inst_status}).")
                time.sleep(10)

            if not status_data:
                raise TimeoutError("Timed out waiting for status.json from GCE instance.")
            if status_data.get("status") != "success":
                log_res = run(["gcloud", "storage", "cat", f"{job_prefix}/job.log", "--project", args.project], check=False)
                print("=== Remote job.log ===", flush=True)
                print(log_res.stdout[-3000:], flush=True)
                raise RuntimeError(f"Remote job failed: {status_data}")

            print("[4/4] Downloading HAT upscaled image and metrics...", flush=True)
            output_local.parent.mkdir(parents=True, exist_ok=True)
            run(["gcloud", "storage", "cp", f"{job_prefix}/output/hat_out.png", str(output_local), "--project", args.project, "--quiet"])
            metrics_local = output_local.with_suffix(".metrics.json")
            run(["gcloud", "storage", "cp", f"{job_prefix}/output/metrics.json", str(metrics_local), "--project", args.project, "--quiet"])
            print("METRICS:", metrics_local.read_text(encoding="utf-8").strip(), flush=True)
            print(f"SUCCESS: {output_local} ({output_local.stat().st_size} bytes) in {time.time() - t0:.1f}s", flush=True)
        finally:
            if startup_local.exists():
                startup_local.unlink(missing_ok=True)
            zones_to_clean = [created_zone] if created_zone else list(dict.fromkeys(attempted_zones))
            for zone in zones_to_clean:
                print(f"Ensuring GCE instance {instance_name} in {zone} is deleted...", flush=True)
                run(["gcloud", "compute", "instances", "delete", instance_name, "--project", args.project, "--zone", zone, "--quiet"], check=False)
            if bucket_created:
                print(f"Deleting temporary GCS bucket {bucket}...", flush=True)
                run(["gcloud", "storage", "rm", "-r", f"{bucket}/**", "--project", args.project, "--quiet"], check=False)
                run(["gcloud", "storage", "buckets", "delete", bucket, "--project", args.project, "--quiet"], check=False)


if __name__ == "__main__":
    main()
