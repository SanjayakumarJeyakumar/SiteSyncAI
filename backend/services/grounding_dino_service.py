
import logging
from pathlib import Path
import time

import torch
from torchvision.ops import nms

from groundingdino.util.inference import load_model, load_image, predict

logger = logging.getLogger(__name__)


class GroundingDINOService:

    def __init__(self):
        self.project_root = Path(__file__).resolve().parents[2]

        self.config_path = (
            self.project_root
            / "ai_models/repositories/GroundingDINO/GroundingDINO-main"
            / "groundingdino/config/GroundingDINO_SwinT_OGC.py"
        )

        self.checkpoint_path = (
            self.project_root
            / "ai_models/checkpoints/GroundingDINO"
            / "groundingdino_swint_ogc.pth"
        )

        self.device = "cuda" if torch.cuda.is_available() else "cpu"
        self.model = None

    def load(self):
        if self.model is not None:
            return

        if not self.config_path.is_file():
            raise FileNotFoundError(self.config_path)

        if not self.checkpoint_path.is_file():
            raise FileNotFoundError(self.checkpoint_path)

        start_time = time.perf_counter()
        logger.info("Loading GroundingDINO model on device=%s", self.device)

        try:
            self.model = load_model(
                str(self.config_path),
                str(self.checkpoint_path),
                device=self.device,
            )

            self.model = self.model.to(self.device)
            self.model.eval()
        except Exception:
            logger.exception("Failed to load GroundingDINO model on device=%s", self.device)
            raise

        logger.info(
            "GroundingDINO model loaded on device=%s in %.2fs",
            self.device,
            time.perf_counter() - start_time,
        )

    def detect(
        self,
        image_path: str,
        prompt: str,
        box_threshold: float = 0.30,
        text_threshold: float = 0.25,
        nms_threshold: float = 0.50,
    ):

        if self.model is None:
            raise RuntimeError("GroundingDINO has not been loaded.")

        if not prompt.strip():
            raise ValueError("Detection prompt cannot be empty.")

        image_path = Path(image_path)

        if not image_path.is_file():
            raise FileNotFoundError(image_path)

        start_time = time.perf_counter()
        logger.info(
            "Starting GroundingDINO detection (device=%s, box_threshold=%.2f, text_threshold=%.2f)",
            self.device,
            box_threshold,
            text_threshold,
        )

        image_source, image = load_image(str(image_path))

        height, width = image_source.shape[:2]

        with torch.inference_mode():
            boxes, logits, phrases = predict(
                model=self.model,
                image=image,
                caption=prompt,
                box_threshold=box_threshold,
                text_threshold=text_threshold,
                device=self.device,
            )

        raw_detections = []

        # Convert normalized center-based boxes to pixel coordinates.
        for box, score, phrase in zip(boxes, logits, phrases):

            cx, cy, box_width, box_height = box.cpu().numpy()

            x1 = (cx - box_width / 2) * width
            y1 = (cy - box_height / 2) * height
            x2 = (cx + box_width / 2) * width
            y2 = (cy + box_height / 2) * height

            # Clip coordinates to image boundaries.
            x1 = float(max(0, min(x1, width)))
            y1 = float(max(0, min(y1, height)))
            x2 = float(max(0, min(x2, width)))
            y2 = float(max(0, min(y2, height)))

            # Reject invalid boxes.
            if x2 <= x1 or y2 <= y1:
                continue

            raw_detections.append({
                "label": phrase.strip(),
                "confidence": float(score),
                "box": [x1, y1, x2, y2],
            })

        # Apply NMS separately to each detected class.
        class_groups = {}

        for index, detection in enumerate(raw_detections):
            label = detection["label"].lower()
            class_groups.setdefault(label, []).append(index)

        kept_indices = []

        for indices in class_groups.values():

            group_boxes = torch.tensor(
                [raw_detections[i]["box"] for i in indices],
                dtype=torch.float32,
            )

            group_scores = torch.tensor(
                [raw_detections[i]["confidence"] for i in indices],
                dtype=torch.float32,
            )

            keep = nms(
                group_boxes,
                group_scores,
                iou_threshold=nms_threshold,
            )

            kept_indices.extend(
                indices[i] for i in keep.tolist()
            )

        kept_indices.sort()

        detections = []

        for object_id, index in enumerate(kept_indices, start=1):

            detection = raw_detections[index]

            x1, y1, x2, y2 = detection["box"]

            detections.append({
                "object_id": object_id,
                "label": detection["label"],
                "confidence": detection["confidence"],
                "box": {
                    "x1": round(x1, 2),
                    "y1": round(y1, 2),
                    "x2": round(x2, 2),
                    "y2": round(y2, 2),
                },
            })

        logger.info(
            "Completed GroundingDINO detection: raw=%d kept=%d duration=%.2fs",
            len(raw_detections),
            len(detections),
            time.perf_counter() - start_time,
        )

        return {
            "image_width": width,
            "image_height": height,
            "device": self.device,
            "raw_detection_count": len(raw_detections),
            "detection_count": len(detections),
            "detections": detections,
        }
