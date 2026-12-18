
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from backend.services.grounding_dino_service import GroundingDINOService
from backend.services.sam2_service import SAM2Service


# ============================================================
# 1. PROJECT PATHS
# ============================================================

PROJECT_ROOT = Path(__file__).resolve().parents[1]

IMAGE_PATH = (
    PROJECT_ROOT
    / "datasets"
    / "site_images"
    / "pexels-keat007-32858871.jpg"
)

OUTPUT_DIR = PROJECT_ROOT / "storage" / "processed"

BOX_OUTPUT_PATH = OUTPUT_DIR / "sam2_box_only.jpg"
POINT_OUTPUT_PATH = OUTPUT_DIR / "sam2_point_guided.jpg"


# ============================================================
# 2. LOAD INPUT IMAGE
# ============================================================

if not IMAGE_PATH.exists():
    raise FileNotFoundError(f"Image not found: {IMAGE_PATH}")

image = Image.open(IMAGE_PATH).convert("RGB")
image_array = np.array(image)

image_width, image_height = image.size

print("Image loaded:", image.size)


# ============================================================
# 3. RUN GROUNDINGDINO
# ============================================================

print("\nLoading GroundingDINO...")

dino = GroundingDINOService()
dino.load()

results = dino.detect(
    image_path=str(IMAGE_PATH),
    prompt="excavator .",
    box_threshold=0.30,
    text_threshold=0.25,
)

detections = results["detections"]

excavators = [
    detection
    for detection in detections
    if "excavator" in detection["label"].lower()
]

if not excavators:
    raise RuntimeError("GroundingDINO did not detect an excavator.")

best_detection = max(
    excavators,
    key=lambda item: item["confidence"],
)

box = best_detection["box"]

print("\nGroundingDINO detection:")
print(best_detection)


# ============================================================
# 4. DEFINE POINT PROMPTS
# ============================================================

# Coordinates are relative to the original image dimensions.
#
# Positive point (1): Inside the excavator body.
# Negative points (0): On background areas inside the box.

point_coords = [
    [image_width * 0.72, image_height * 0.55],  # Excavator body
    [image_width * 0.57, image_height * 0.55],  # Excavator arm
    [image_width * 0.72, image_height * 0.69],  # Excavator tracks

    [image_width * 0.64, image_height * 0.72],  # Rocks/background
    [image_width * 0.80, image_height * 0.75],  # Ground/background
]

point_labels = [
    1,
    1,
    1,
    0,
    0,
]


# ============================================================
# 5. LOAD SAM 2.1
# ============================================================

print("\nLoading SAM 2.1...")

sam = SAM2Service()
sam.load()


# ============================================================
# 6. BOX-ONLY SEGMENTATION
# ============================================================

print("\nRunning box-only segmentation...")

box_result = sam.segment(
    image=image,
    box=box,
)

print("Box-only score:", box_result["score"])
print("Box-only area:", box_result["area_pixels"])


# ============================================================
# 7. POINT-GUIDED SEGMENTATION
# ============================================================

print("\nRunning point-guided segmentation...")

point_result = sam.segment(
    image=image,
    box=box,
    point_coords=point_coords,
    point_labels=point_labels,
)

print("Point-guided score:", point_result["score"])
print("Point-guided area:", point_result["area_pixels"])


# ============================================================
# 8. VISUALIZATION FUNCTION
# ============================================================

def create_visualization(mask, output_path):

    visualization = image_array.copy()

    # Apply green overlay to segmented pixels.
    visualization[mask] = (
        0.5 * visualization[mask].astype(np.float32)
        + 0.5 * np.array([0, 255, 0], dtype=np.float32)
    ).astype(np.uint8)

    visualization = cv2.cvtColor(
        visualization,
        cv2.COLOR_RGB2BGR,
    )

    # Draw GroundingDINO bounding box.
    x1 = int(box["x1"])
    y1 = int(box["y1"])
    x2 = int(box["x2"])
    y2 = int(box["y2"])

    cv2.rectangle(
        visualization,
        (x1, y1),
        (x2, y2),
        (255, 0, 0),
        3,
    )

    # Draw positive and negative prompt points.
    for point, label in zip(point_coords, point_labels):

        x, y = map(int, point)

        color = (0, 255, 0) if label == 1 else (0, 0, 255)

        cv2.circle(
            visualization,
            (x, y),
            9,
            color,
            -1,
        )

    success = cv2.imwrite(
        str(output_path),
        visualization,
    )

    if not success:
        raise RuntimeError(f"Could not save: {output_path}")


# ============================================================
# 9. SAVE BOTH RESULTS
# ============================================================

OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

create_visualization(
    box_result["mask"],
    BOX_OUTPUT_PATH,
)

create_visualization(
    point_result["mask"],
    POINT_OUTPUT_PATH,
)


# ============================================================
# 10. FINAL SUMMARY
# ============================================================

print("\n========== SAM 2.1 COMPARISON COMPLETE ==========")

print("\nBOX-ONLY:")
print("Score:", box_result["score"])
print("Mask area:", box_result["area_pixels"])

print("\nPOINT-GUIDED:")
print("Score:", point_result["score"])
print("Mask area:", point_result["area_pixels"])

print("\nOUTPUT FILES:")
print("Box-only:", BOX_OUTPUT_PATH)
print("Point-guided:", POINT_OUTPUT_PATH)
