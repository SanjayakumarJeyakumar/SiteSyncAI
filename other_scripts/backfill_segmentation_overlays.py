"""Safely backfill missing segmented_overlay.jpg files for legacy images.

Reuses backend.services.segmentation_overlay_service.generate_segmentation_overlay()
against already-saved binary SAM 2.1 mask PNGs. Never reruns GroundingDINO or
SAM 2.1, and never overwrites original images, annotated images, results.json,
or existing segmented_overlay.jpg files.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from backend.services.segmentation_overlay_service import (
    DEFAULT_OVERLAY_ALPHA,
    OVERLAY_FILENAME,
    generate_segmentation_overlay,
)


def _find_original_image(uploads_dir: Path, image_name: str | None, stem: str) -> Path | None:
    if image_name:
        candidate = uploads_dir / image_name
        if candidate.is_file():
            return candidate
    for ext in (".jpg", ".jpeg", ".png", ".webp"):
        candidate = uploads_dir / f"{stem}{ext}"
        if candidate.is_file():
            return candidate
    return None


def backfill_overlays(
    processed_dir: Path,
    uploads_dir: Path,
    *,
    dry_run: bool = False,
    only: set[str] | None = None,
    alpha: float = DEFAULT_OVERLAY_ALPHA,
) -> dict[str, int]:
    summary = {
        "eligible": 0,
        "generated": 0,
        "skipped": 0,
        "failed": 0,
    }

    if not processed_dir.is_dir():
        raise FileNotFoundError(f"Processed directory not found: {processed_dir}")

    dirs = sorted(path for path in processed_dir.iterdir() if path.is_dir())

    for entry_dir in dirs:
        stem = entry_dir.name
        if only and stem not in only:
            continue

        overlay_path = entry_dir / OVERLAY_FILENAME
        results_path = entry_dir / "results.json"

        if overlay_path.is_file():
            print(f"[SKIP] {stem}: {OVERLAY_FILENAME} already exists")
            summary["skipped"] += 1
            continue

        if not results_path.is_file():
            print(f"[SKIP] {stem}: missing results.json")
            summary["skipped"] += 1
            continue

        try:
            results_data = json.loads(results_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            print(f"[FAIL] {stem}: unreadable results.json ({error})")
            summary["failed"] += 1
            continue

        objects = results_data.get("objects") or []
        if not isinstance(objects, list) or len(objects) == 0:
            print(f"[SKIP] {stem}: no segmentation objects in results.json")
            summary["skipped"] += 1
            continue

        original_path = _find_original_image(
            uploads_dir,
            results_data.get("image_name"),
            stem,
        )
        if original_path is None:
            print(f"[SKIP] {stem}: matching original image not found in {uploads_dir}")
            summary["skipped"] += 1
            continue

        summary["eligible"] += 1

        if dry_run:
            mask_files = [
                obj.get("object_id")
                for obj in objects
                if isinstance(obj, dict)
                and obj.get("object_id")
                and (entry_dir / f"{obj['object_id']}_mask.png").is_file()
            ]
            print(
                f"[DRY-RUN] {stem}: would generate {OVERLAY_FILENAME} "
                f"from {original_path.name} using {len(mask_files)}/{len(objects)} mask(s)"
            )
            continue

        try:
            result = generate_segmentation_overlay(
                output_path=overlay_path,
                objects=objects,
                original_image_path=original_path,
                masks_dir=entry_dir,
                alpha=alpha,
            )
            if result["rendered_count"] == 0:
                overlay_path.unlink(missing_ok=True)
                print(
                    f"[SKIP] {stem}: no valid masks rendered "
                    f"(skipped={result['skipped_count']})"
                )
                summary["skipped"] += 1
                continue

            print(
                f"[GENERATED] {stem}: rendered={result['rendered_count']} "
                f"skipped={result['skipped_count']} -> {overlay_path.name}"
            )
            summary["generated"] += 1
        except Exception as error:
            overlay_path.unlink(missing_ok=True)
            print(f"[FAIL] {stem}: {type(error).__name__}: {error}")
            summary["failed"] += 1

    print("\n--- BACKFILL SUMMARY ---")
    print(f"Eligible:  {summary['eligible']}")
    print(f"Generated: {summary['generated']}")
    print(f"Skipped:   {summary['skipped']}")
    print(f"Failed:    {summary['failed']}")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Backfill missing segmented_overlay.jpg files from existing SAM 2.1 masks."
    )
    parser.add_argument(
        "--processed-dir",
        type=Path,
        default=Path("storage/processed"),
        help="Root directory containing processed image subdirectories",
    )
    parser.add_argument(
        "--uploads-dir",
        type=Path,
        default=Path("storage/uploads"),
        help="Root directory containing original uploaded images",
    )
    parser.add_argument(
        "--only",
        nargs="+",
        help="Optional list of processed directory stems to process",
    )
    parser.add_argument(
        "--alpha",
        type=float,
        default=DEFAULT_OVERLAY_ALPHA,
        help="Overlay blending alpha (0.0 to 1.0)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview eligible directories without writing any files",
    )
    args = parser.parse_args()

    backfill_overlays(
        processed_dir=args.processed_dir,
        uploads_dir=args.uploads_dir,
        dry_run=args.dry_run,
        only=set(args.only) if args.only else None,
        alpha=args.alpha,
    )


if __name__ == "__main__":
    main()
