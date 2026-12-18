
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from backend.services.grounding_dino_service import GroundingDINOService
from backend.services.sam2_service import SAM2Service


# =====================================================
# 1. PATHS
# =====================================================

ROOT = Path(__file__).resolve().parents[1]

IMAGE_PATH = (
    ROOT
    / "datasets"
    / "site_images"
    / "pexels-keat007-32858871.jpg"
)

OUTPUT_PATH = (
    ROOT
    / "storage"
    / "processed"
    / "sam2_interactive_result.jpg"
)

# Maximum display width; original image remains unchanged.
DISPLAY_WIDTH = 1200


# =====================================================
# 2. LOAD IMAGE
# =====================================================

image = Image.open(IMAGE_PATH).convert("RGB")
image_rgb = np.array(image)

height, width = image_rgb.shape[:2]

scale = min(1.0, DISPLAY_WIDTH / width)

display_width = int(width * scale)
display_height = int(height * scale)

print("Image size:", width, "x", height)


# =====================================================
# 3. GROUNDINGDINO DETECTION
# =====================================================

print("\nLoading GroundingDINO...")

dino = GroundingDINOService()
dino.load()

results = dino.detect(
    image_path=str(IMAGE_PATH),
    prompt="excavator .",
    box_threshold=0.30,
    text_threshold=0.25,
)

detections = [
    item for item in results["detections"]
    if "excavator" in item["label"].lower()
]

if not detections:
    raise RuntimeError("No excavator detected.")

best = max(detections, key=lambda item: item["confidence"])
box = best["box"]

box_array = np.array(
    [box["x1"], box["y1"], box["x2"], box["y2"]],
    dtype=np.float32,
)

print("Selected detection:", best)


# =====================================================
# 4. LOAD SAM 2.1
# =====================================================

print("\nLoading SAM 2.1...")

sam = SAM2Service()
sam.load()

# Calculate the image embedding once.
sam.predictor.set_image(
    np.array(image_rgb, copy=True)
)

print("SAM 2.1 image embedding ready.")


# =====================================================
# 5. INTERACTIVE STATE
# =====================================================

points = []
labels = []

current_mask = None


def predict_mask():

    global current_mask

    if points:
        coords = np.array(points, dtype=np.float32)
        point_labels = np.array(labels, dtype=np.int32)

        masks, scores, _ = sam.predictor.predict(
            point_coords=coords,
            point_labels=point_labels,
            box=box_array,
            multimask_output=False,
        )

    else:
        masks, scores, _ = sam.predictor.predict(
            box=box_array,
            multimask_output=True,
        )

        best_index = int(np.argmax(scores))
        current_mask = masks[best_index].astype(bool)
        return

    current_mask = masks[0].astype(bool)

    print(
        "Updated mask | Score:",
        round(float(scores[0]), 4),
        "| Area:",
        int(np.count_nonzero(current_mask)),
    )


# =====================================================
# 6. DRAW RESULT
# =====================================================

def render_image():

    result = image_rgb.copy()

    if current_mask is not None:

        green = np.array([0, 255, 0], dtype=np.float32)

        result[current_mask] = (
            0.5 * result[current_mask].astype(np.float32)
            + 0.5 * green
        ).astype(np.uint8)

    # Draw GroundingDINO box.
    x1, y1, x2, y2 = box_array.astype(int)

    cv2.rectangle(
        result,
        (x1, y1),
        (x2, y2),
        (255, 0, 0),
        4,
    )

    # Draw selected points.
    for (x, y), label in zip(points, labels):

        color = (0, 255, 0) if label == 1 else (255, 0, 0)

        cv2.circle(
            result,
            (int(x), int(y)),
            12,
            color,
            -1,
        )

    result = cv2.resize(
        result,
        (display_width, display_height),
    )

    return cv2.cvtColor(result, cv2.COLOR_RGB2BGR)


# =====================================================
# 7. MOUSE INTERACTION
# =====================================================

def mouse_callback(event, x, y, flags, userdata):

    if event not in (cv2.EVENT_LBUTTONDOWN, cv2.EVENT_RBUTTONDOWN):
        return

    # Convert display coordinates to original image coordinates.
    original_x = x / scale
    original_y = y / scale

    if not (
        box_array[0] <= original_x <= box_array[2]
        and box_array[1] <= original_y <= box_array[3]
    ):
        print("Select points inside the detection box.")
        return

    # Left click = foreground.
    # Right click = background.
    label = 1 if event == cv2.EVENT_LBUTTONDOWN else 0

    points.append([original_x, original_y])
    labels.append(label)

    print(
        "Added",
        "POSITIVE" if label == 1 else "NEGATIVE",
        "point:",
        (int(original_x), int(original_y)),
    )

    predict_mask()


# =====================================================
# 8. INITIAL PREDICTION
# =====================================================

predict_mask()

window_name = "SiteSync AI - Interactive SAM 2.1"

cv2.namedWindow(window_name, cv2.WINDOW_NORMAL)
cv2.resizeWindow(window_name, display_width, display_height)

cv2.setMouseCallback(window_name, mouse_callback)

print("\n========== CONTROLS ==========")
print("LEFT CLICK  : Add object point (green)")
print("RIGHT CLICK : Add background point (red)")
print("R           : Reset all points")
print("S           : Save segmentation")
print("Q / ESC     : Exit")


# =====================================================
# 9. INTERACTIVE LOOP
# =====================================================

while True:

    cv2.imshow(window_name, render_image())

    key = cv2.waitKey(30) & 0xFF

    if key == ord("r"):

        points.clear()
        labels.clear()

        predict_mask()

        print("Points reset.")

    elif key == ord("s"):

        OUTPUT_PATH.parent.mkdir(
            parents=True,
            exist_ok=True,
        )

        saved = cv2.imwrite(
            str(OUTPUT_PATH),
            render_image(),
        )

        if saved:
            print("Saved:", OUTPUT_PATH)

    elif key == ord("q") or key == 27:
        break


cv2.destroyAllWindows()

print("Interactive segmentation closed.")
