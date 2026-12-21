
import sys
from pathlib import Path
import json

# ============================================================
# PROJECT ROOT CONFIGURATION
# ============================================================

ROOT = Path(__file__).resolve().parents[1]

# Add SiteSyncAI root to Python module search path.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# ============================================================
# IMPORTS
# ============================================================

import cv2
import numpy as np
from PIL import Image

from backend.services.grounding_dino_service import GroundingDINOService
from backend.services.sam2_service import SAM2Service



# ============================================================
# 1. PATHS AND CONFIGURATION
# ============================================================


IMAGE_PATH = (
    ROOT
    / "datasets"
    / "site_images"
    / "pexels-keat007-32858871.jpg"
)

OUTPUT_DIR = ROOT / "storage" / "processed" / "adaptive_test"

OVERLAY_PATH = OUTPUT_DIR / "excavator_overlay.png"
MASK_PATH = OUTPUT_DIR / "excavator_combined_mask.png"
DEBUG_PATH = OUTPUT_DIR / "detection_boxes.jpg"
REPORT_PATH = OUTPUT_DIR / "segmentation_report.json"

# Ask GroundingDINO to detect the whole machine and visible parts.
DETECTION_PROMPT = (
    "excavator . "
    "excavator boom . "
    "excavator arm . "
    "excavator bucket . "
    "excavator cabin . "
    "excavator tracks . "
    "excavator hydraulic cylinder ."
)

BOX_THRESHOLD = 0.30
TEXT_THRESHOLD = 0.25
ALPHA = 0.40

# BGR colour for the final overlay.
OVERLAY_COLOR = (255, 180, 0)


# ============================================================
# 2. LOAD IMAGE
# ============================================================

if not IMAGE_PATH.exists():
    raise FileNotFoundError(IMAGE_PATH)

image = Image.open(IMAGE_PATH).convert("RGB")
image_rgb = np.array(image)

height, width = image_rgb.shape[:2]

OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

print("Image dimensions:", width, "x", height)


# ============================================================
# 3. GROUNDINGDINO DETECTION
# ============================================================

print("\nLoading GroundingDINO...")

dino = GroundingDINOService()
dino.load()

detection_result = dino.detect(
    image_path=str(IMAGE_PATH),
    prompt=DETECTION_PROMPT,
    box_threshold=BOX_THRESHOLD,
    text_threshold=TEXT_THRESHOLD,
)

detections = detection_result["detections"]

if not detections:
    raise RuntimeError("GroundingDINO found no objects.")


# ============================================================
# 4. IDENTIFY MAIN EXCAVATOR
# ============================================================

def box_area(box):
    return max(0, box["x2"] - box["x1"]) * max(
        0, box["y2"] - box["y1"]
    )


excavator_detections = [
    item for item in detections
    if "excavator" in item["label"].lower()
]

if not excavator_detections:
    raise RuntimeError(
        "No excavator detection. Check the GroundingDINO prompt."
    )

# Choose the largest detected excavator.
main_detection = max(
    excavator_detections,
    key=lambda item: box_area(item["box"]),
)

main_box = main_detection["box"]

print("\nMain excavator:")
print(main_detection)


# ============================================================
# 5. SELECT DETECTED COMPONENT BOXES
# ============================================================

component_terms = (
    "boom",
    "arm",
    "bucket",
    "cabin",
    "cab",
    "track",
    "hydraulic",
)

selected_detections = [main_detection]

for detection in detections:

    if detection is main_detection:
        continue

    label = detection["label"].lower()

    if not any(term in label for term in component_terms):
        continue

    box = detection["box"]

    center_x = (box["x1"] + box["x2"]) / 2
    center_y = (box["y1"] + box["y2"]) / 2

    # Keep only component detections inside the main excavator box.
    inside_main = (
        main_box["x1"] <= center_x <= main_box["x2"]
        and main_box["y1"] <= center_y <= main_box["y2"]
    )

    if inside_main:
        selected_detections.append(detection)

# Remove duplicate component boxes.
unique_detections = []
seen_boxes = set()

for detection in selected_detections:

    box = detection["box"]

    key = tuple(
        round(float(box[k]), 1)
        for k in ("x1", "y1", "x2", "y2")
    )

    if key not in seen_boxes:
        seen_boxes.add(key)
        unique_detections.append(detection)

selected_detections = unique_detections

print("\nSelected detection boxes:")

for detection in selected_detections:
    print(
        detection["label"],
        "confidence:",
        detection["confidence"],
        "box:",
        detection["box"],
    )


# ============================================================
# 6. PREPARE SAM PROMPTS
# ============================================================

sam_boxes = [
    {
        "label": detection["label"],
        "box": detection["box"],
    }
    for detection in selected_detections
]


# ============================================================
# 7. RUN SAM 2.1
# ============================================================

print("\nLoading SAM 2.1...")

sam = SAM2Service()
sam.load()

print("\nRunning adaptive component segmentation...")

segmentation_results = sam.segment_many(
    image=image,
    boxes=sam_boxes,
)


if not segmentation_results:
    raise RuntimeError("SAM 2.1 returned no segmentation masks.")


# ============================================================
# 8. SELECT MAIN EXCAVATOR MASK
# ============================================================

# The first detection is the complete excavator.
# Use its mask instead of combining every component mask.

main_result = segmentation_results[0]

combined_mask = main_result["mask"].copy()

report = []

for result in segmentation_results:

    report.append({
        "label": result["label"],
        "score": result["score"],
        "area_pixels": result["area_pixels"],
        "selected_candidate": result["selected_candidate"],
        "candidate_scores": result["candidate_scores"],
        "box": result["box"],
    })

    print(
        f"{result['label']}: "
        f"score={result['score']:.4f}, "
        f"area={result['area_pixels']}"
    )

print("\nSelected main excavator mask:")
print("Score:", main_result["score"])
print("Area:", main_result["area_pixels"])

# ============================================================
# 9. GENERATE COLOURED OVERLAY
# ============================================================

overlay = image_rgb.copy()

color = np.array(
    OVERLAY_COLOR[::-1],
    dtype=np.float32,
)

overlay[combined_mask] = (
    overlay[combined_mask].astype(np.float32) * (1 - ALPHA)
    + color * ALPHA
).astype(np.uint8)

# Extract outer boundaries.
contours, _ = cv2.findContours(
    combined_mask.astype(np.uint8),
    cv2.RETR_EXTERNAL,
    cv2.CHAIN_APPROX_SIMPLE,
)

overlay_bgr = cv2.cvtColor(
    overlay,
    cv2.COLOR_RGB2BGR,
)

cv2.drawContours(
    overlay_bgr,
    contours,
    -1,
    OVERLAY_COLOR,
    2,
)

if not cv2.imwrite(str(OVERLAY_PATH), overlay_bgr):
    raise RuntimeError("Could not save overlay.")


# ============================================================
# 10. SAVE BINARY MASK
# ============================================================

mask_image = combined_mask.astype(np.uint8) * 255

if not cv2.imwrite(str(MASK_PATH), mask_image):
    raise RuntimeError("Could not save combined mask.")


# ============================================================
# 11. SAVE DETECTION DEBUG IMAGE
# ============================================================

debug_image = cv2.cvtColor(
    image_rgb.copy(),
    cv2.COLOR_RGB2BGR,
)

for index, detection in enumerate(selected_detections):

    box = detection["box"]

    x1, y1, x2, y2 = (
        int(box["x1"]),
        int(box["y1"]),
        int(box["x2"]),
        int(box["y2"]),
    )

    cv2.rectangle(
        debug_image,
        (x1, y1),
        (x2, y2),
        (0, 255, 255),
        2,
    )

    cv2.putText(
        debug_image,
        detection["label"],
        (x1, max(20, y1 - 8)),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.6,
        (0, 255, 255),
        2,
    )

cv2.imwrite(str(DEBUG_PATH), debug_image)


# ============================================================
# 12. SAVE REPORT
# ============================================================

report_data = {
    "image": str(IMAGE_PATH),
    "image_width": width,
    "image_height": height,
    "main_detection": {
        "label": main_detection["label"],
        "confidence": main_detection["confidence"],
        "box": main_box,
    },
    "selected_detection_count": len(selected_detections),
    "segmentation_count": len(segmentation_results),
    "combined_mask_area": int(np.count_nonzero(combined_mask)),
    "combined_mask_percentage": float(
        np.count_nonzero(combined_mask)
        / combined_mask.size * 100
    ),
    "segments": report,
}

REPORT_PATH.write_text(
    json.dumps(report_data, indent=4),
    encoding="utf-8",
)

print("\n========== ADAPTIVE SEGMENTATION COMPLETE ==========")

print("Detection boxes:", len(selected_detections))
print("Segmentation masks:", len(segmentation_results))

print(
    "Combined mask coverage:",
    f"{report_data['combined_mask_percentage']:.2f}%"
)

print("\nOUTPUTS:")
print("Overlay:", OVERLAY_PATH)
print("Binary mask:", MASK_PATH)
print("Detection debug:", DEBUG_PATH)
print("Report:", REPORT_PATH)
