"""Isolated Phase 8C.6 benchmark orchestrator (runs strictly inside `.venv`)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import time
import pymupdf

REPO_ROOT = Path(__file__).resolve().parents[4]
PDF_PATH = REPO_ROOT / "datasets" / "doc_classification" / "raw" / "drawings" / "ETH_8000044649_Drawings.pdf"
OUT_DIR = Path(__file__).resolve().parent
PADDLE_PY = REPO_ROOT / ".venv-paddleocr" / "Scripts" / "python.exe"
WORKER_SCRIPT = OUT_DIR / "bench_page_worker.py"
TIMEOUT_S = 180

# Phase B matrix: 4 configs x 2 pages (p01 dense/timed-out, p06 succeeded baseline).
CONFIGS = [
    ("c1_3600_ori_on", 3600, True),
    ("c2_2800_ori_on", 2800, True),
    ("c3_2400_ori_on", 2400, True),
    ("c4_2800_ori_off", 2800, False),
]
PAGES = [6, 1]  # Run p06 first (known baseline) then p01 (timed-out sheet).


def render_capped(doc, page_no: int, max_dim: int, out_png: Path) -> tuple[int, int, int]:
    page = doc[page_no - 1]
    longest = max(float(page.rect.width), float(page.rect.height), 1.0)
    scale = min(300.0 / 72.0, float(max_dim) / longest)
    pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
    pix.save(str(out_png))
    return pix.width, pix.height, out_png.stat().st_size


def main() -> int:
    results = []
    doc = pymupdf.open(str(PDF_PATH))
    try:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            for pno in PAGES:
                for cfg_name, max_dim, use_ori in CONFIGS:
                    png_path = td_path / f"p{pno:02d}_{max_dim}.png"
                    if not png_path.exists():
                        rw, rh, rbytes = render_capped(doc, pno, max_dim, png_path)
                    else:
                        pix = pymupdf.Pixmap(str(png_path))
                        rw, rh, rbytes = pix.width, pix.height, png_path.stat().st_size

                    out_json = OUT_DIR / f"p{pno:02d}_{cfg_name}.json"
                    cmd = [
                        str(PADDLE_PY),
                        str(WORKER_SCRIPT),
                        "--input-image",
                        str(png_path),
                        "--output-json",
                        str(out_json),
                        "--use-textline-orientation",
                        "true" if use_ori else "false",
                    ]
                    print(f"\n>>> RUNNING p{pno:02d} {cfg_name} ({rw}x{rh}, {rbytes:,} B, ori={use_ori})", flush=True)
                    t0 = time.perf_counter()
                    proc = subprocess.Popen(
                        cmd,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                    )
                    timed_out = False
                    stage_lines = []
                    try:
                        out, _ = proc.communicate(timeout=TIMEOUT_S)
                        rc = proc.returncode
                    except subprocess.TimeoutExpired:
                        timed_out = True
                        subprocess.run(
                            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                        out, _ = proc.communicate()
                        rc = -1

                    wall_s = round(time.perf_counter() - t0, 2)
                    for ln in (out or "").splitlines():
                        if ln.startswith("STAGE "):
                            stage_lines.append(ln[6:])
                            print("  " + ln, flush=True)

                    entry = {
                        "page": pno,
                        "config": cfg_name,
                        "max_dim_px": max_dim,
                        "use_textline_orientation": use_ori,
                        "render_width": rw,
                        "render_height": rh,
                        "png_bytes": rbytes,
                        "wall_clock_s": wall_s,
                        "timed_out": timed_out,
                        "returncode": rc,
                        "stages": stage_lines,
                    }
                    if not timed_out and out_json.is_file():
                        data = json.loads(out_json.read_text(encoding="utf-8"))
                        entry["timings"] = data.get("timings")
                        entry["metrics"] = data.get("metrics")
                        entry["deskew"] = data.get("deskew")
                    else:
                        entry["status"] = "timeout" if timed_out else "failed"
                        entry["tail_output"] = "\n".join((out or "").splitlines()[-15:])

                    results.append(entry)
                    (OUT_DIR / "benchmark_results.json").write_text(
                        json.dumps(results, indent=2), encoding="utf-8"
                    )
                    print(
                        f"<<< DONE p{pno:02d} {cfg_name}: wall={wall_s}s timeout={timed_out} rc={rc} "
                        f"metrics={entry.get('metrics')}",
                        flush=True,
                    )
    finally:
        doc.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
