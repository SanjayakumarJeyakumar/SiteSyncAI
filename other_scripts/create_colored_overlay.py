
import argparse
import json
from pathlib import Path

from backend.services.segmentation_overlay_service import (
    DEFAULT_OVERLAY_ALPHA,
    generate_segmentation_overlay,
)


def create_overlay(
    original_path: Path,
    masks_dir: Path,
    output_path: Path,
    alpha: float = DEFAULT_OVERLAY_ALPHA,
) -> dict:
    results_json = masks_dir / "results.json"
    if results_json.is_file():
        data = json.loads(results_json.read_text(encoding="utf-8"))
        objects = data.get("objects") or []
    else:
        objects = [
            {"object_id": path.stem.removesuffix("_mask")}
            for path in sorted(masks_dir.glob("*_mask.png"))
        ]

    summary = generate_segmentation_overlay(
        output_path=output_path,
        objects=objects,
        original_image_path=original_path,
        masks_dir=masks_dir,
        alpha=alpha,
    )
    print(
        f"\nOverlay saved successfully: {output_path} "
        f"(rendered={summary['rendered_count']}, skipped={summary['skipped_count']})"
    )
    return summary


if __name__ == "__main__":

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--image",
        required=True,
        help="Path to original construction image",
    )

    parser.add_argument(
        "--masks",
        default="storage/processed/pipeline",
        help="Directory containing SAM masks",
    )

    parser.add_argument(
        "--output",
        default="storage/processed/pipeline/segmented_overlay.jpg",
        help="Output image path",
    )

    parser.add_argument(
        "--alpha",
        type=float,
        default=DEFAULT_OVERLAY_ALPHA,
        help="Overlay blending alpha (0.0 to 1.0)",
    )

    args = parser.parse_args()

    create_overlay(
        Path(args.image),
        Path(args.masks),
        Path(args.output),
        alpha=args.alpha,
    )
