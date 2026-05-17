"""
seed_render.py — zip up the dataset/ subset the review server needs and POST
it to the Render service's /admin/seed endpoint.

Run locally (after the Render service is up) whenever the dataset has
changed enough that Bob/Hongfei should see the new version:

    python seed_render.py --url https://<your-service>.onrender.com

ADMIN_PASSWORD is read from the env or prompted. Existing files on the
Render disk are overwritten; the disk is NOT wiped first.
"""

from __future__ import annotations

import argparse
import getpass
import io
import os
import sys
import zipfile
from pathlib import Path

try:
    import requests
except ImportError:
    sys.stderr.write("This helper needs `requests`. Install with: pip install requests\n")
    sys.exit(1)


DEFAULT_DATASET = Path(r"C:\CFA_KG\CFA_CDM\dataset")

# Files the server actually opens. Order doesn't matter; missing files are skipped
# with a warning so partial dataset states still upload.
INCLUDE = [
    "kcs/kcs.json",
    "kcs/_prereq_cues_mapped.json",
    "los/los_schweser_2024_l1.json",
    "step_traces/fi.jsonl",
    "malgorithms/malgorithms.json",
    "items/fixed_income/items.jsonl",
    "items/fixed_income/items_cfai_2022_fi.jsonl",
    "panel_review/26b_full/flag_queue.json",
    "panel_review/26a_smoke_v2/flag_queue.json",
    "panel_review/knowledge_graph.html",
]


def build_zip(dataset_root: Path) -> bytes:
    buf = io.BytesIO()
    missing = []
    written = 0
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel in INCLUDE:
            src = dataset_root / rel
            if not src.exists():
                missing.append(rel)
                continue
            zf.write(src, arcname=rel)
            written += 1
    if missing:
        print(f"  ⚠ {len(missing)} file(s) skipped (not on disk):")
        for m in missing:
            print(f"      {m}")
    print(f"  → packaged {written} files, {len(buf.getvalue()) / 1024:.1f} KB")
    return buf.getvalue()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True,
                    help="Base URL of the Render service, e.g. https://cfa-panel-review.onrender.com")
    ap.add_argument("--dataset", default=str(DEFAULT_DATASET),
                    help=f"Local dataset/ directory (default: {DEFAULT_DATASET})")
    ap.add_argument("--user", default="cheryl",
                    help="HTTP Basic Auth username for /admin/seed (cosmetic; password is what matters)")
    args = ap.parse_args()

    dataset = Path(args.dataset)
    if not dataset.exists():
        sys.exit(f"dataset directory not found: {dataset}")

    admin_pw = os.environ.get("ADMIN_PASSWORD") or getpass.getpass("ADMIN_PASSWORD: ")
    if not admin_pw:
        sys.exit("ADMIN_PASSWORD required")

    print(f"Building dataset zip from {dataset} ...")
    blob = build_zip(dataset)

    url = args.url.rstrip("/") + "/admin/seed"
    print(f"Uploading to {url} ...")
    r = requests.post(
        url,
        files={"file": ("dataset.zip", blob, "application/zip")},
        auth=(args.user, admin_pw),
        timeout=120,
    )
    print(f"  → HTTP {r.status_code}")
    print(f"  → {r.text[:400]}")
    r.raise_for_status()


if __name__ == "__main__":
    main()
