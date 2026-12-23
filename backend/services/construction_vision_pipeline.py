
from contextlib import ExitStack
import json
import logging
from pathlib import Path
import tempfile
import time

import numpy as np
from PIL import Image, ImageDraw, ImageOps

from backend.services.grounding_dino_service import GroundingDINOService
from backend.services.sam2_service import SAM2Service
from backend.services.segmentation_overlay_service import (
    OVERLAY_FILENAME,
    generate_segmentation_overlay,
)

logger = logging.getLogger(__name__)

DEFAULT_PROMPT_PROFILE = "general"

PROMPT_PROFILES: dict[str, str] = {
    "general": (
        "construction worker . excavator . "
        "crane . truck . building ."
    ),
    "structural": (
        "column . beam . slab . concrete structure . "
        "reinforcement . rebar . formwork ."
    ),
    "earthwork": (
        "excavation . soil pile . trench . "
        "excavator . foundation pit ."
    ),
    "equipment": (
        "crane . excavator . dump truck . "
        "concrete mixer . construction worker ."
    ),
    "masonry": (
        "brick wall . block wall . masonry structure . "
        "plastered wall ."
    ),
}

_EXIF_ORIENTATION_TAG = 274


def resolve_prompt_profile(profile_name: str | None) -> tuple[str, str]:
    """Return a validated (profile_name, prompt) pair, falling back to general."""
    if profile_name is None or not profile_name.strip():
        return DEFAULT_PROMPT_PROFILE, PROMPT_PROFILES[DEFAULT_PROMPT_PROFILE]

    normalized = profile_name.strip().lower()
    if normalized in PROMPT_PROFILES:
        return normalized, PROMPT_PROFILES[normalized]

    logger.warning(
        "Unknown prompt profile %r requested; falling back to %r.",
        normalized,
        DEFAULT_PROMPT_PROFILE,
    )
    return DEFAULT_PROMPT_PROFILE, PROMPT_PROFILES[DEFAULT_PROMPT_PROFILE]


def _load_exif_oriented_image(image_path: Path) -> tuple[Image.Image, bool]:
    """Load an image as RGB with EXIF orientation applied at most once."""
    with Image.open(image_path) as raw_image:
        orientation = raw_image.getexif().get(_EXIF_ORIENTATION_TAG)
        needs_transpose = orientation in {2, 3, 4, 5, 6, 7, 8}
        oriented = ImageOps.exif_transpose(raw_image)
        return oriented.convert("RGB"), needs_transpose


class ConstructionVisionPipeline:

    def __init__(self):
        self.grounding_dino = GroundingDINOService()
        self.sam2 = SAM2Service()
        self.models_loaded = False

    def load_models(self):

        if self.models_loaded:
            return

        start_time = time.perf_counter()
        logger.info("Loading construction vision models...")

        self.grounding_dino.load()
        self.sam2.load()

        self.models_loaded = True

        logger.info(
            "All construction vision models loaded in %.2fs",
            time.perf_counter() - start_time,
        )

    def process_image(
        self,
        image_path,
        prompt: str | None = None,
        output_dir="storage/processed/pipeline",
        prompt_profile: str | None = None,
    ):

        self.load_models()

        total_start = time.perf_counter()
        image_path = Path(image_path)
        output_dir = Path(output_dir)

        if not image_path.is_file():
            raise FileNotFoundError(image_path)

        output_dir.mkdir(parents=True, exist_ok=True)

        if prompt is not None and prompt.strip():
            normalized_profile = (
                prompt_profile.strip().lower()
                if prompt_profile is not None
                else ""
            )
            resolved_profile = (
                normalized_profile
                if normalized_profile in PROMPT_PROFILES
                else "custom"
            )
            effective_prompt = prompt.strip()
        else:
            resolved_profile, effective_prompt = resolve_prompt_profile(prompt_profile)

        # Apply EXIF orientation exactly once so GroundingDINO, SAM 2.1, and
        # annotated output share one coordinate system while preserving the
        # original uploaded file bytes on disk.
        image, was_transposed = _load_exif_oriented_image(image_path)

        logger.info(
            "Processing image=%s size=%dx%d profile=%s exif_transposed=%s",
            image_path.name,
            image.width,
            image.height,
            resolved_profile,
            was_transposed,
        )

        with ExitStack() as stack:
            detection_input_path = image_path
            if was_transposed:
                temp_dir = Path(stack.enter_context(tempfile.TemporaryDirectory()))
                detection_input_path = temp_dir / "oriented.png"
                image.save(detection_input_path, format="PNG")

            # STEP 1: GroundingDINO detection
            detection_result = self.grounding_dino.detect(
                image_path=str(detection_input_path),
                prompt=effective_prompt,
            )

        detections = detection_result["detections"]
        detections_by_id = {
            detection["object_id"]: detection
            for detection in detections
        }

        logger.info(
            "Detection stage finished for image=%s count=%d",
            image_path.name,
            len(detections),
        )

        # STEP 2: SAM 2.1 segmentation via SAM2Service.segment_many()
        segmentation_results = (
            self.sam2.segment_many(image, detections)
            if detections
            else []
        )

        results = []

        for index, seg in enumerate(segmentation_results, start=1):
            raw_object_id = seg.get("object_id", index)
            object_id = f"object_{raw_object_id:03d}"
            detection = detections_by_id.get(raw_object_id, {})

            mask = seg["mask"].astype(bool)
            mask_area = int(seg.get("area_pixels", np.count_nonzero(mask)))
            mask_path = output_dir / f"{object_id}_mask.png"

            Image.fromarray(
                (mask * 255).astype(np.uint8)
            ).save(mask_path)

            results.append({
                "object_id": object_id,
                "label": seg["label"],
                "detection_confidence": detection.get("confidence"),
                "bounding_box": seg["box"],
                "segmentation_score": float(seg["score"]),
                "mask_area_pixels": mask_area,
                "mask_path": str(mask_path),
            })

        # STEP 3: Create bounding-box annotation on the oriented image
        annotated_image = image.copy()
        draw = ImageDraw.Draw(annotated_image)

        for result in results:
            box = result["bounding_box"]

            draw.rectangle(
                [
                    box["x1"],
                    box["y1"],
                    box["x2"],
                    box["y2"],
                ],
                outline="red",
                width=4,
            )

            draw.text(
                (box["x1"], box["y1"]),
                result["label"],
                fill="yellow",
            )

        annotated_path = output_dir / "annotated_image.jpg"
        annotated_image.save(annotated_path)

        # STEP 4: Generate deterministic SAM 2.1 segmentation overlay without
        # rerunning detection or segmentation.
        has_segmented_overlay = False
        if results:
            overlay_path = output_dir / OVERLAY_FILENAME
            try:
                overlay_summary = generate_segmentation_overlay(
                    output_path=overlay_path,
                    objects=results,
                    original_image=image,
                    masks_dir=output_dir,
                )
                has_segmented_overlay = (
                    overlay_summary["rendered_count"] > 0 and overlay_path.is_file()
                )
            except Exception:
                logger.exception(
                    "Failed to generate segmentation overlay for image=%s",
                    image_path.name,
                )

        if not detections:
            segmentation_status = "no_detections"
        elif len(results) == 0:
            segmentation_status = "failed"
            logger.error(
                "All SAM 2.1 segmentations failed for image=%s (detections=%d)",
                image_path.name,
                len(detections),
            )
        elif len(results) < len(detections):
            segmentation_status = "partial_failure"
            logger.warning(
                "Partial SAM 2.1 segmentation for image=%s (detections=%d segmented=%d)",
                image_path.name,
                len(detections),
                len(results),
            )
        else:
            segmentation_status = "succeeded"

        # STEP 4: Save structured results
        final_result = {
            "image_name": image_path.name,
            "image_width": image.width,
            "image_height": image.height,
            "prompt_profile": resolved_profile,
            "prompt": effective_prompt,
            "detection_count": len(detections),
            "segmentation_count": len(results),
            "segmentation_status": segmentation_status,
            "objects": results,
            "annotated_image": str(annotated_path),
            "has_segmented_overlay": has_segmented_overlay,
        }

        json_path = output_dir / "results.json"

        with open(json_path, "w", encoding="utf-8") as file:
            json.dump(final_result, file, indent=4)

        logger.info(
            "Pipeline completed for image=%s profile=%s detections=%d segmentations=%d status=%s duration=%.2fs",
            image_path.name,
            resolved_profile,
            len(detections),
            len(results),
            segmentation_status,
            time.perf_counter() - total_start,
        )

        return final_result
