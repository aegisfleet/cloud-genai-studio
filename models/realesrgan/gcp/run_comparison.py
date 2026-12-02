#!/usr/bin/env python3
"""Run a multi-model Real-ESRGAN comparison on a single ephemeral GCP L4 Spot VM.

Executes multiple presets (model + options) sequentially on one temporary L4 Spot instance,
collects all upscaled PNGs and per-preset timing/size metrics (`metrics.json`), and deletes
both the GCE VM and temporary GCS bucket in `finally`.
"""

from __future__ import annotations

import argparse
import json
import sys
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run_cloud import (  # noqa: E402
    DEFAULT_PROJECT,
    DEFAULT_ZONES,
    IMAGE_FAMILY,
    IMAGE_PROJECT,
    MODEL_WEIGHTS,
    resolve_default_service_account,
    run,
    sanitize_suffix,
)

DEFAULT_PRESETS = [
    {
        "id": "x4plus",
        "label": "RealESRGAN_x4plus (標準・実写向け)",
        "model": "RealESRGAN_x4plus",
        "scale": 4.0,
        "tile": 512,
        "face_enhance": False,
    },
    {
        "id": "x4plus_face",
        "label": "RealESRGAN_x4plus + GFPGAN (顔補正あり)",
        "model": "RealESRGAN_x4plus",
        "scale": 4.0,
        "tile": 512,
        "face_enhance": True,
    },
    {
        "id": "anime_6B",
        "label": "RealESRGAN_x4plus_anime_6B (アニメ・イラスト向け)",
        "model": "RealESRGAN_x4plus_anime_6B",
        "scale": 4.0,
        "tile": 512,
        "face_enhance": False,
    },
    {
        "id": "general_x4v3",
        "label": "realesr-general-x4v3 (軽量汎用モデル)",
        "model": "realesr-general-x4v3",
        "scale": 4.0,
        "tile": 512,
        "face_enhance": False,
    },
]


def build_comparison_startup_script(
    job_prefix: str,
    safe_input_name: str,
    presets: list[dict],
) -> str:
    unique_weights: dict[str, str] = {}
    for p in presets:
        for fname, url in MODEL_WEIGHTS[p["model"]]:
            unique_weights[fname] = url

    wget_lines = "\n".join(
        f'wget -q "{url}" -O "/opt/work/Real-ESRGAN/weights/{fname}" || {{ ERR_MSG="wget {fname} failed"; exit 1; }}'
        for fname, url in unique_weights.items()
    )
    presets_json = json.dumps(presets, ensure_ascii=False)

    return f"""#!/usr/bin/env bash
set -uo pipefail
LOG_FILE="/var/log/realesrgan_compare.log"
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

echo "=== Starting Real-ESRGAN comparison job at $(date -u) ==="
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

"$PY_BIN" -m pip install -q addict yapf lmdb opencv-python-headless scikit-image scipy pyyaml tqdm filterpy numba || {{ ERR_MSG="pip install deps failed"; exit 1; }}
"$PY_BIN" -m pip install -q --no-deps facexlib gfpgan || {{ ERR_MSG="pip install face_enhance deps failed"; exit 1; }}

printf '__version__ = "1.4.2"\\n__gitsha__ = "unknown"\\nshort_version = "1.4.2"\\n' > /opt/work/BasicSR/basicsr/version.py
printf '__version__ = "0.3.0"\\n__gitsha__ = "unknown"\\nshort_version = "0.3.0"\\n' > /opt/work/Real-ESRGAN/realesrgan/version.py

DEG_FILE="/opt/work/BasicSR/basicsr/data/degradations.py"
if [ -f "$DEG_FILE" ]; then
  sed -i 's/from torchvision.transforms.functional_tensor import rgb_to_grayscale/from torchvision.transforms.functional import rgb_to_grayscale/' "$DEG_FILE"
fi

mkdir -p /opt/work/Real-ESRGAN/weights
{wget_lines}

download_file "${{JOB_PREFIX}}/input/${{INPUT_NAME}}" "/tmp/input/${{INPUT_NAME}}" || {{ ERR_MSG="download input failed"; exit 1; }}

cat << 'PRESETS_EOF' > /tmp/presets.json
{presets_json}
PRESETS_EOF

"$PY_BIN" - << 'RUNNER_EOF'
import json
import os
import pathlib
import subprocess
import sys
import time
from PIL import Image

presets = json.loads(pathlib.Path("/tmp/presets.json").read_text(encoding="utf-8"))
env = os.environ.copy()
env["PYTHONPATH"] = "/opt/work/BasicSR:/opt/work/Real-ESRGAN"
input_path = pathlib.Path("/tmp/input") / "{safe_input_name}"
out_root = pathlib.Path("/tmp/output")
results = []

for p in presets:
    pid = p["id"]
    sub_out = out_root / pid
    sub_out.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable,
        "inference_realesrgan.py",
        "-n", p["model"],
        "-i", str(input_path),
        "-o", str(sub_out),
        "--outscale", str(p.get("scale", 4.0)),
        "-t", str(p.get("tile", 512)),
        "--ext", "png",
    ]
    if p.get("face_enhance"):
        cmd.append("--face_enhance")

    t_start = time.time()
    proc = subprocess.run(cmd, cwd="/opt/work/Real-ESRGAN", env=env, text=True, capture_output=True)
    elapsed = round(time.time() - t_start, 2)
    out_png = sub_out / f"{{input_path.stem}}_out.png"
    entry = {{
        "id": pid,
        "label": p["label"],
        "model": p["model"],
        "scale": p.get("scale", 4.0),
        "face_enhance": bool(p.get("face_enhance", False)),
        "elapsed_sec": elapsed,
        "ok": proc.returncode == 0 and out_png.exists(),
        "filename": f"{{pid}}.png",
    }}
    if entry["ok"]:
        final_png = out_root / f"{{pid}}.png"
        out_png.rename(final_png)
        with Image.open(final_png) as im:
            entry["width"], entry["height"] = im.size
        entry["bytes"] = final_png.stat().st_size
    else:
        entry["error"] = (proc.stderr or proc.stdout or "")[-1000:]
    print(f"Preset {{pid}}: ok={{entry['ok']}} elapsed={{elapsed}}s", flush=True)
    results.append(entry)

(out_root / "metrics.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
if not any(r["ok"] for r in results):
    raise SystemExit(2)
RUNNER_EOF
rc_py=$?

upload_file /tmp/output/metrics.json "${{JOB_PREFIX}}/output/metrics.json" || {{ ERR_MSG="upload metrics failed"; exit 1; }}
if [ "$rc_py" -eq 2 ]; then
  ERR_MSG="All comparison presets failed (see metrics.json)"
  exit 1
elif [ "$rc_py" -ne 0 ]; then
  ERR_MSG="Comparison runner exited with code $rc_py"
  exit 1
fi

FAILED_UPLOADS=""
for f in /tmp/output/*.png; do
  if [ -f "$f" ]; then
    fname="$(basename "$f")"
    if ! upload_file "$f" "${{JOB_PREFIX}}/output/${{fname}}"; then
      FAILED_UPLOADS="${{FAILED_UPLOADS}} ${{fname}}"
    fi
  fi
done

if [ -n "$FAILED_UPLOADS" ]; then
  ERR_MSG="Failed to upload output files:${{FAILED_UPLOADS}}"
  exit 1
fi

STATUS="success"
echo "=== Comparison completed at $(date -u) ==="
"""


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare multiple Real-ESRGAN presets on a single temporary GCP L4 Spot VM.")
    parser.add_argument("--input", "-i", required=True, help="Local input image path")
    parser.add_argument("--output-dir", "-o", required=True, help="Local directory to store comparison PNGs and metrics.json")
    parser.add_argument("--project", default=DEFAULT_PROJECT, help=f"GCP project ID (default: {DEFAULT_PROJECT})")
    parser.add_argument("--service-account", default=None, help="GCE service account email")
    parser.add_argument("--machine-type", default="g2-standard-4", help="GCE machine type (default: g2-standard-4)")
    parser.add_argument("--zones", nargs="+", default=DEFAULT_ZONES, help="Candidate GCE zones in priority order")
    parser.add_argument("--timeout", type=int, default=480, help="Remote execution timeout in seconds (default: 480)")
    args = parser.parse_args()

    input_local = Path(args.input).resolve()
    if not input_local.exists():
        raise FileNotFoundError(f"Input file not found: {input_local}")
    out_dir = Path(args.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    t0 = time.time()
    job_id = uuid.uuid4().hex[:8]
    bucket = f"gs://realesrgan-work-{args.project}-{job_id}"
    job_prefix = f"{bucket}/jobs/{job_id}"
    instance_name = f"realesrgan-cmp-{job_id}"
    startup_local = Path(f"/tmp/realesrgan_cmp_startup_{job_id}.sh")
    safe_input_name = f"input_image{sanitize_suffix(input_local)}"
    service_account = args.service_account or resolve_default_service_account(args.project)

    bucket_created = False
    attempted_zones: list[str] = []
    created_zone = None
    try:
        print(f"[1/4] Creating temporary GCS bucket {bucket} and uploading {input_local.name}...", flush=True)
        run(["gcloud", "storage", "buckets", "create", bucket, "--project", args.project, "--location", "us-central1", "--uniform-bucket-level-access", "--quiet"])
        bucket_created = True
        run([
            "gcloud", "storage", "buckets", "add-iam-policy-binding", bucket,
            "--project", args.project,
            "--member", f"serviceAccount:{service_account}",
            "--role", "roles/storage.objectUser",
            "--quiet",
        ])
        run(["gcloud", "storage", "cp", str(input_local), f"{job_prefix}/input/{safe_input_name}", "--project", args.project, "--quiet"])

        startup_local.write_text(
            build_comparison_startup_script(
                job_prefix=job_prefix,
                safe_input_name=safe_input_name,
                presets=DEFAULT_PRESETS,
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

        print("[3/4] Running 4 Real-ESRGAN presets on GPU VM...", flush=True)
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

        out_dir.mkdir(parents=True, exist_ok=True)
        run(["gcloud", "storage", "cp", f"{job_prefix}/output/metrics.json", str(out_dir / "metrics.json"), "--project", args.project, "--quiet"], check=False)

        if status_data.get("status") != "success":
            log_res = run(["gcloud", "storage", "cat", f"{job_prefix}/job.log", "--project", args.project], check=False)
            print("=== Remote job.log ===", flush=True)
            print(log_res.stdout[-3000:], flush=True)
            raise RuntimeError(f"Remote job failed: {status_data}")

        print("[4/4] Downloading comparison PNGs and metrics.json...", flush=True)
        run(["gcloud", "storage", "cp", "-r", f"{job_prefix}/output/*", str(out_dir) + "/", "--project", args.project, "--quiet"])

        metrics_path = out_dir / "metrics.json"
        if not metrics_path.exists():
            raise RuntimeError("Missing metrics.json after download.")
        metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
        ok_items = [m for m in metrics if m.get("ok")]
        failed_items = [m for m in metrics if not m.get("ok")]
        if not ok_items:
            raise RuntimeError("No comparison images succeeded (all presets failed).")
        missing_files = [m["filename"] for m in ok_items if not (out_dir / m["filename"]).exists()]
        if missing_files:
            raise RuntimeError(f"Missing downloaded output PNGs: {missing_files}")
        if failed_items:
            print(f"PARTIAL SUCCESS ({len(ok_items)}/{len(metrics)} succeeded; failed={[m['id'] for m in failed_items]}): saved to {out_dir} in {time.time() - t0:.1f}s", flush=True)
        else:
            print(f"SUCCESS ({len(ok_items)}/{len(metrics)}): saved comparison results to {out_dir} in {time.time() - t0:.1f}s", flush=True)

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
