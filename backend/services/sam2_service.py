
from pathlib import Path

import numpy as np
import torch

from sam2.build_sam import build_sam2
from sam2.sam2_image_predictor import SAM2ImagePredictor


PROJECT_ROOT = Path(__file__).resolve().parents[2]

CHECKPOINT_PATH = (
    PROJECT_ROOT
    / "ai_models"
    / "checkpoints"
    / "SAM2"
    / "sam2.1_hiera_small.pt"
)

MODEL_CONFIG = "configs/sam2.1/sam2.1_hiera_s.yaml"


class SAM2Service:

    def __init__(self):
        self.device = "cuda" if torch.cuda.is_available() else "cpu"
        self.predictor = None

    def load(self):

        if self.predictor is not None:
            return

        if not CHECKPOINT_PATH.exists():
            raise FileNotFoundError(
                f"SAM 2.1 checkpoint not found: {CHECKPOINT_PATH}"
            )

        print(f"Loading SAM 2.1 on {self.device}...")

        model = build_sam2(
            MODEL_CONFIG,
            str(CHECKPOINT_PATH),
            device=self.device,
        )

        model.eval()

        self.predictor = SAM2ImagePredictor(model)

        print("SAM 2.1 loaded successfully.")

    def segment(
        self,
        image,
        box,
        point_coords=None,
        point_labels=None,
    ):

        if self.predictor is None:
            raise RuntimeError(
                "SAM 2.1 is not loaded. Call load() first."
            )

        if image is None:
            raise ValueError("Input image is empty.")

        # Convert image to writable RGB NumPy array.
        image_rgb = np.array(
            image.convert("RGB"),
            copy=True,
        )

        height, width = image_rgb.shape[:2]

        box_array = np.array(
            [
                box["x1"],
                box["y1"],
                box["x2"],
                box["y2"],
            ],
            dtype=np.float32,
        )

        # Validate bounding box.
        x1, y1, x2, y2 = box_array

        if not (
            0 <= x1 < x2 <= width
            and 0 <= y1 < y2 <= height
        ):
            raise ValueError(
                f"Invalid bounding box: {box_array}"
            )

        # Prepare optional point prompts.
        if (point_coords is None) != (point_labels is None):
            raise ValueError(
                "point_coords and point_labels must be provided together."
            )

        if point_coords is not None:

            point_coords = np.asarray(
                point_coords,
                dtype=np.float32,
            )

            point_labels = np.asarray(
                point_labels,
                dtype=np.int32,
            )

            if point_coords.ndim != 2 or point_coords.shape[1] != 2:
                raise ValueError(
                    "point_coords must have shape (N, 2)."
                )

            if len(point_coords) != len(point_labels):
                raise ValueError(
                    "Each point must have a corresponding label."
                )

            if not np.all(
                (point_coords[:, 0] >= 0)
                & (point_coords[:, 0] < width)
                & (point_coords[:, 1] >= 0)
                & (point_coords[:, 1] < height)
            ):
                raise ValueError(
                    "Point coordinates must lie inside the image."
                )

            if not np.all(np.isin(point_labels, [0, 1])):
                raise ValueError(
                    "Point labels must be 1 (foreground) or 0 (background)."
                )

        # Set image embedding.
        self.predictor.set_image(image_rgb)

        # Run segmentation.
        masks, scores, _ = self.predictor.predict(
            point_coords=point_coords,
            point_labels=point_labels,
            box=box_array,
            multimask_output=True,
        )

        best_index = int(np.argmax(scores))

        best_mask = masks[best_index].astype(bool)

        return {
            "mask": best_mask,
            "score": float(scores[best_index]),
            "area_pixels": int(np.count_nonzero(best_mask)),
        }
