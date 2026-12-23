
import logging
from pathlib import Path
import time

import numpy as np
import torch

from sam2.build_sam import build_sam2
from sam2.sam2_image_predictor import SAM2ImagePredictor

logger = logging.getLogger(__name__)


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

        start_time = time.perf_counter()
        logger.info("Loading SAM 2.1 model on device=%s", self.device)

        try:
            model = build_sam2(
                MODEL_CONFIG,
                str(CHECKPOINT_PATH),
                device=self.device,
            )

            model.eval()

            self.predictor = SAM2ImagePredictor(model)
        except Exception:
            logger.exception("Failed to load SAM 2.1 model on device=%s", self.device)
            raise

        logger.info(
            "SAM 2.1 model loaded on device=%s in %.2fs",
            self.device,
            time.perf_counter() - start_time,
        )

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
            logger.info("Skipping SAM 2.1 segmentation: no detections provided.")
            return []

        start_time = time.perf_counter()
        logger.info(
            "Starting SAM 2.1 segmentation for %d box(es) (device=%s)",
            len(boxes),
            self.device,
        )

        image_rgb = np.array(
            image.convert("RGB"),
            copy=True,
        )

        height, width = image_rgb.shape[:2]

        # Calculate image embedding only once.
        self.predictor.set_image(image_rgb)

        results = []

        for item in boxes:
            object_id = item.get("object_id")
            label = item.get("label")
            if not isinstance(label, str) or not label.strip():
                logger.warning(
                    "Skipping detection with missing or invalid label for object_id=%s",
                    object_id,
                )
                continue

            try:
                box = self._validate_box(
                    item["box"],
                    width,
                    height,
                )
            except (KeyError, TypeError, ValueError) as error:
                logger.warning(
                    "Skipping invalid bounding box for object_id=%s: %s",
                    object_id,
                    error,
                )
                continue

            try:
                # Generate multiple candidate masks.
                masks, scores, _ = self.predictor.predict(
                    box=box,
                    multimask_output=True,
                )
            except Exception:
                logger.exception(
                    "SAM 2.1 prediction failed for object_id=%s",
                    object_id,
                )
                continue

            scores = np.asarray(scores, dtype=np.float32)

            if len(scores) == 0:
                logger.warning(
                    "SAM 2.1 returned no masks for object_id=%s",
                    object_id,
                )
                continue

            # Select highest predicted-IoU candidate.
            best_index = int(np.argmax(scores))

            if masks is None or best_index >= len(masks):
                logger.warning(
                    "SAM 2.1 returned mismatched masks/scores for object_id=%s",
                    object_id,
                )
                continue

            mask = np.asarray(masks[best_index]).astype(bool)
            if mask.shape != (height, width):
                logger.warning(
                    "Skipping mask with unexpected shape %s (expected %s) for object_id=%s",
                    mask.shape,
                    (height, width),
                    object_id,
                )
                continue

            entry = {
                "label": label,
                "box": item["box"],
                "mask": mask,
                "score": float(scores[best_index]),
                "area_pixels": int(np.count_nonzero(mask)),
                "selected_candidate": best_index,
                "candidate_scores": scores.tolist(),
            }
            if object_id is not None:
                entry["object_id"] = object_id

            results.append(entry)

        logger.info(
            "Completed SAM 2.1 segmentation: input=%d segmented=%d duration=%.2fs",
            len(boxes),
            len(results),
            time.perf_counter() - start_time,
        )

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
