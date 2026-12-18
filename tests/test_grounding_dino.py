
from pathlib import Path

import cv2

from backend.services.grounding_dino_service import GroundingDINOService


# Project paths
PROJECT_ROOT = Path(__file__).resolve().parents[1]

IMAGE_PATH = PROJECT_ROOT / "datasets" / "site_images" / "images.jpg"

OUTPUT_DIR = PROJECT_ROOT / "storage" / "processed"
OUTPUT_PATH = OUTPUT_DIR / "tower_crane_det.jpg"


# Initialize GroundingDINO
service = GroundingDINOService()

print("Loading GroundingDINO...")
service.load()


prompt = "excavator . construction worker . tower crane . "
print("Running detection...")

results = service.detect(
    image_path=str(IMAGE_PATH),
    prompt=prompt,
    box_threshold=0.30,
    text_threshold=0.25,
)

print("\n========== DETECTION RESULTS ==========")

for detection in results["detections"]:
    print(
        f"Label: {detection['label']:<25} "
        f"Confidence: {detection['confidence']:.4f} "
        f"Box: {detection['box']}"
    )

print("\nRaw detections:", results.get("raw_detection_count"))
print("Final detections:", results["detection_count"])


# Load original image using OpenCV
image = cv2.imread(str(IMAGE_PATH))

if image is None:
    raise FileNotFoundError(f"Could not read image: {IMAGE_PATH}")


# Draw bounding boxes and labels
for detection in results["detections"]:

    box = detection["box"]

    x1 = int(box["x1"])
    y1 = int(box["y1"])
    x2 = int(box["x2"])
    y2 = int(box["y2"])

    label = detection["label"]
    confidence = detection["confidence"]

    # Draw rectangle
    cv2.rectangle(
        image,
        (x1, y1),
        (x2, y2),
        (0, 255, 0),
        4,
    )

    # Prepare label
    text = f"{label}: {confidence:.2f}"

    cv2.putText(
        image,
        text,
        (x1, max(y1 - 12, 30)),
        cv2.FONT_HERSHEY_SIMPLEX,
        1.0,
        (0, 255, 0),
        3,
    )


# Save annotated image
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

success = cv2.imwrite(str(OUTPUT_PATH), image)

if not success:
    raise RuntimeError("Failed to save annotated image.")


print("\n========== VISUALIZATION COMPLETE ==========")
print("Detections:", results["detection_count"])
print("Output:", OUTPUT_PATH)
