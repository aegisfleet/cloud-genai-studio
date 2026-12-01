#!/usr/bin/env python3
"""Run Real-ESRGAN image upscaling on an ephemeral GCP L4 Spot GPU VM via GCS + startup-script.

No SSH/IAP port access is required; all control and file transfers go through HTTPS (`gcloud`).
Both the Compute Engine instance and temporary GCS job files (and bucket if created) are
deleted in the `finally` block to prevent ongoing charges.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

DEFAULT_PROJECT = "cloud-execution-environment"
IMAGE_FAMILY = "pytorch-2-9-cu129-ubuntu-2204-nvidia-580"
IMAGE_PROJECT = "deeplearning-platform-release"
DEFAULT_ZONES = ["us-central1-a", "us-central1-b", "us-central1-c", "asia-northeast1-a"]

MODEL_WEIGHTS: dict[str, list[tuple[str, str]]] = {
    "RealESRGAN_x4plus": [
        ("RealESRGAN_x4plus.pth", "https://github.com/xinntao/Real-ESRGAN/releases/download/v0.1.0/RealESRGAN_x4plus.pth"),
    ],
    "RealESRGAN_x4plus_anime_6B": [
        ("RealESRGAN_x4plus_anime_6B.pth", "https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.2.4/RealESRGAN_x4plus_anime_6B.pth"),
    ],
    "realesr-general-x4v3": [
        ("realesr-general-x4v3.pth", "https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesr-general-x4v3.pth"),
        ("realesr-general-wdn-x4v3.pth", "https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesr-general-wdn-x4v3.pth"),
    ],
}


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


def build_startup_script(
    job_prefix: str,
    safe_input_name: str,
    model_name: str,
    weights: list[tuple[str, str]],
    scale: float,
    tile: int,
    face_enhance: bool,
) -> str:
    face_flag = "--face_enhance" if face_enhance else ""
    extra_pip = "facexlib gfpgan" if face_enhance else ""
    wget_lines = "\n".join(
        f'wget -q "{url}" -O "/opt/work/Real-ESRGAN/weights/{fname}" || {{ ERR_MSG="wget {fname} failed"; exit 1; }}'
        for fname, url in weights
    )
    return f"""#!/usr/bin/env bash
set -uo pipefail
LOG_FILE="/var/log/realesrgan_job.log"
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

echo "=== Starting Real-ESRGAN job at $(date -u) ==="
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
git clone --depth 1 https://github.com/xinntao/Real-ESRGAN.git /opt/work/Real-ESRGAN || {{ ERR_MSG="git clone Real-ESRGAN failed"; exit 1; }}
git clone --depth 1 https://github.com/XPixelGroup/BasicSR.git /opt/work/BasicSR || {{ ERR_MSG="git clone BasicSR failed"; exit 1; }}

"$PY_BIN" -m pip install -q addict yapf lmdb opencv-python-headless scikit-image scipy pyyaml tqdm {extra_pip} || {{ ERR_MSG="pip install failed"; exit 1; }}

printf '__version__ = "1.4.2"\\n__gitsha__ = "unknown"\\nshort_version = "1.4.2"\\n' > /opt/work/BasicSR/basicsr/version.py
printf '__version__ = "0.3.0"\\n__gitsha__ = "unknown"\\nshort_version = "0.3.0"\\n' > /opt/work/Real-ESRGAN/realesrgan/version.py

DEG_FILE="/opt/work/BasicSR/basicsr/data/degradations.py"
if [ -f "$DEG_FILE" ]; then
  sed -i 's/from torchvision.transforms.functional_tensor import rgb_to_grayscale/from torchvision.transforms.functional import rgb_to_grayscale/' "$DEG_FILE"
fi

mkdir -p /opt/work/Real-ESRGAN/weights
{wget_lines}

download_file "${{JOB_PREFIX}}/input/${{INPUT_NAME}}" "/tmp/input/${{INPUT_NAME}}" || {{ ERR_MSG="download input failed"; exit 1; }}

cd /opt/work/Real-ESRGAN
PYTHONPATH="/opt/work/BasicSR:/opt/work/Real-ESRGAN" "$PY_BIN" inference_realesrgan.py \\
  -n "{model_name}" \\
  -i "/tmp/input/${{INPUT_NAME}}" \\
  -o /tmp/output \\
  --outscale {scale} \\
  -t {tile} \\
  --ext png {face_flag} || {{ ERR_MSG="inference_realesrgan.py failed"; exit 1; }}

ls -lh /tmp/output/
upload_file /tmp/output/* "${{JOB_PREFIX}}/output/" || {{ ERR_MSG="upload output failed"; exit 1; }}

STATUS="success"
echo "=== Completed successfully at $(date -u) ==="
"""


def main() -> None:
    parser = argparse.ArgumentParser(description="Upscale an image using Real-ESRGAN on a temporary GCP L4 Spot VM.")
    parser.add_argument("--input", "-i", required=True, help="Local input image path")
    parser.add_argument("--output", "-o", required=True, help="Local output PNG path")
    parser.add_argument("--project", default=DEFAULT_PROJECT, help=f"GCP project ID (default: {DEFAULT_PROJECT})")
    parser.add_argument("--service-account", default=None, help="GCE service account email (default: <projectNumber>-compute@developer.gserviceaccount.com)")
    parser.add_argument("--model", "-n", default="RealESRGAN_x4plus", choices=list(MODEL_WEIGHTS.keys()), help="Real-ESRGAN model name")
    parser.add_argument("--scale", "-s", type=float, default=4.0, help="Upscale factor (default: 4.0)")
    parser.add_argument("--tile", "-t", type=int, default=512, help="Tile size to prevent VRAM OOM (default: 512)")
    parser.add_argument("--face-enhance", action="store_true", help="Enable GFPGAN face enhancement")
    parser.add_argument("--machine-type", default="g2-standard-4", help="GCE machine type (default: g2-standard-4)")
    parser.add_argument("--zones", nargs="+", default=DEFAULT_ZONES, help="Candidate GCE zones in priority order")
    parser.add_argument("--timeout", type=int, default=420, help="Remote execution timeout in seconds (default: 420)")
    args = parser.parse_args()

    input_local = Path(args.input).resolve()
    if not input_local.exists():
        raise FileNotFoundError(f"Input file not found: {input_local}")
    output_local = Path(args.output).resolve()

    t0 = time.time()
    job_id = uuid.uuid4().hex[:8]
    bucket = f"gs://realesrgan-work-{args.project}-{job_id}"
    job_prefix = f"{bucket}/jobs/{job_id}"
    instance_name = f"realesrgan-gpu-{job_id}"
    startup_local = Path(f"/tmp/realesrgan_startup_{job_id}.sh")
    safe_input_name = f"input_image{sanitize_suffix(input_local)}"

    service_account = args.service_account or resolve_default_service_account(args.project)

    bucket_created = False
    attempted_zones: list[str] = []
    created_zone = None
    try:
        print(f"[1/4] Creating temporary GCS bucket {bucket} and uploading {input_local.name}...", flush=True)
        run(["gcloud", "storage", "buckets", "create", bucket, "--project", args.project, "--location", "us-central1", "--uniform-bucket-level-access", "--quiet"])
        bucket_created = True

        # Grant objectUser scoped strictly to the ephemeral bucket so the VM SA can read/write even on newer GCP orgs
        run([
            "gcloud", "storage", "buckets", "add-iam-policy-binding", bucket,
            "--project", args.project,
            "--member", f"serviceAccount:{service_account}",
            "--role", "roles/storage.objectUser",
            "--quiet",
        ])

        run(["gcloud", "storage", "cp", str(input_local), f"{job_prefix}/input/{safe_input_name}", "--project", args.project, "--quiet"])

        startup_local.write_text(
            build_startup_script(
                job_prefix=job_prefix,
                safe_input_name=safe_input_name,
                model_name=args.model,
                weights=MODEL_WEIGHTS[args.model],
                scale=args.scale,
                tile=args.tile,
                face_enhance=args.face_enhance,
            ),
            encoding="utf-8",
        )

        print(f"[2/4] Creating GCE Spot instance ({instance_name}, {args.machine_type})...", flush=True)
        last_err = ""
        for zone in args.zones:
            attempted_zones.append(zone)
            res = run(
                [
                    "gcloud", "compute", "instances", "create", instance_name,
                    "--project", args.project,
                    "--zone", zone,
                    "--machine-type", args.machine_type,
                    "--provisioning-model", "SPOT",
                    "--instance-termination-action", "DELETE",
                    "--maintenance-policy", "TERMINATE",
                    "--image-family", IMAGE_FAMILY,
                    "--image-project", IMAGE_PROJECT,
                    "--boot-disk-size", "100GB",
                    "--boot-disk-type", "pd-balanced",
                    "--service-account", service_account,
                    "--scopes", "https://www.googleapis.com/auth/devstorage.read_write",
                    "--metadata-from-file", f"startup-script={startup_local}",
                    "--quiet",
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
            raise RuntimeError(f"Failed to create instance in all candidate zones. Last error:\n{last_err}")

        print("[3/4] Waiting for Real-ESRGAN execution on GPU VM...", flush=True)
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

        print("[4/4] Downloading upscaled image...", flush=True)
        output_local.parent.mkdir(parents=True, exist_ok=True)
        run(["gcloud", "storage", "cp", f"{job_prefix}/output/input_image_out.png", str(output_local), "--project", args.project, "--quiet"])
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
