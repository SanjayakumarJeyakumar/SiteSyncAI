
import cv2
import numpy as np
from pathlib import Path
import argparse

# Each object receives a different BGR colour.
OBJECTS = [
    ("Excavator", "object_001_mask.png", (255, 180, 0)),
    ("Worker 1", "object_002_mask.png", (0, 255, 0)),
    ("Worker 2", "object_003_mask.png", (0, 255, 255)),
    ("Worker 3", "object_004_mask.png", (255, 0, 255)),
]

ALPHA = 0.45

def create_overlay(original_path, masks_dir, output_path):

    # Load original image
    original = cv2.imread(str(original_path))

    if original is None:
        raise FileNotFoundError(f"Original image not found: {original_path}")

    result = original.copy()
    height, width = original.shape[:2]

    for label, mask_name, color in OBJECTS:

        mask_path = masks_dir / mask_name

        # Load individual SAM 2.1 mask
        mask = cv2.imread(str(mask_path), cv2.IMREAD_GRAYSCALE)

        if mask is None:
            raise FileNotFoundError(f"Mask not found: {mask_path}")

        # Verify dimensions
        if mask.shape != (height, width):
            raise ValueError(
                f"Dimension mismatch for {label}: "
                f"{mask.shape} vs {(height, width)}"
            )

        # Convert white pixels into foreground
        binary_mask = mask > 127

        # Apply transparent colour only to segmented pixels
        result[binary_mask] = (
            result[binary_mask] * (1 - ALPHA)
            + np.array(color) * ALPHA
        ).astype(np.uint8)

        # Draw segmentation boundary
        contours, _ = cv2.findContours(
            binary_mask.astype(np.uint8),
            cv2.RETR_EXTERNAL,
            cv2.CHAIN_APPROX_SIMPLE
        )

        cv2.drawContours(result, contours, -1, color, 2)

        print(f"Processed: {label}")

    # Save combined overlay
    output_path.parent.mkdir(parents=True, exist_ok=True)

    cv2.imwrite(str(output_path), result)

    print(f"\nOverlay saved successfully: {output_path}")


if __name__ == "__main__":

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--image",
        required=True,
        help="Path to original construction image"
    )

    parser.add_argument(
        "--masks",
        default="storage/processed/pipeline",
        help="Directory containing SAM masks"
    )

    parser.add_argument(
        "--output",
        default="storage/processed/pipeline/colored_overlay.png",
        help="Output image path"
    )

    args = parser.parse_args()

    create_overlay(
        Path(args.image),
        Path(args.masks),
        Path(args.output)
    )
