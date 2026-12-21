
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

    @staticmethod
    def _validate_box(box, width, height):

        coordinates = np.array(
            [
                box["x1"],
                box["y1"],
                box["x2"],
                box["y2"],
            ],
            dtype=np.float32,
        )

        x1, y1, x2, y2 = coordinates

        if not (
            np.all(np.isfinite(coordinates))
            and 0 <= x1 < x2 <= width
            and 0 <= y1 < y2 <= height
        ):
            raise ValueError(f"Invalid bounding box: {box}")

        return coordinates

    def segment_many(self, image, boxes):

        if self.predictor is None:
            raise RuntimeError("Call load() before segmentation.")

        if image is None:
            raise ValueError("Input image is empty.")

        if not boxes:
            raise ValueError("At least one bounding box is required.")

        image_rgb = np.array(
            image.convert("RGB"),
            copy=True,
        )

        height, width = image_rgb.shape[:2]

        # Calculate image embedding only once.
        self.predictor.set_image(image_rgb)

        results = []

        for item in boxes:

            box = self._validate_box(
                item["box"],
                width,
                height,
            )

            # Generate multiple candidate masks.
            masks, scores, _ = self.predictor.predict(
                box=box,
                multimask_output=True,
            )

            scores = np.asarray(scores, dtype=np.float32)

            if len(scores) == 0:
                continue

            # Select highest predicted-IoU candidate.
            best_index = int(np.argmax(scores))

            mask = masks[best_index].astype(bool)

            results.append({
                "label": item["label"],
                "box": item["box"],
                "mask": mask,
                "score": float(scores[best_index]),
                "area_pixels": int(np.count_nonzero(mask)),
                "selected_candidate": best_index,
                "candidate_scores": scores.tolist(),
            })

        return results

    def segment(
        self,
        image,
        box,
        point_coords=None,
        point_labels=None,
    ):

        if self.predictor is None:
            raise RuntimeError("Call load() before segmentation.")

        if image is None:
            raise ValueError("Input image is empty.")

        image_rgb = np.array(
            image.convert("RGB"),
            copy=True,
        )

        height, width = image_rgb.shape[:2]

        box_array = self._validate_box(
            box,
            width,
            height,
        )

        if (point_coords is None) != (point_labels is None):
            raise ValueError(
                "Point coordinates and labels must be provided together."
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

            if (
                point_coords.ndim != 2
                or point_coords.shape[1] != 2
                or len(point_coords) != len(point_labels)
            ):
                raise ValueError("Invalid point prompt arrays.")

            if not np.all(np.isin(point_labels, [0, 1])):
                raise ValueError("Point labels must be 0 or 1.")

            if not np.all(
                (point_coords[:, 0] >= 0)
                & (point_coords[:, 0] < width)
                & (point_coords[:, 1] >= 0)
                & (point_coords[:, 1] < height)
            ):
                raise ValueError("Point outside image.")

        self.predictor.set_image(image_rgb)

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
            "candidate_scores": np.asarray(scores).tolist(),
            "selected_candidate": best_index,
        }
