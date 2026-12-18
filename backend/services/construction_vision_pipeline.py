
from pathlib import Path
import json

import numpy as np
from PIL import Image, ImageDraw

from backend.services.grounding_dino_service import GroundingDINOService
from backend.services.sam2_service import SAM2Service


class ConstructionVisionPipeline:

    def __init__(self):
        self.grounding_dino = GroundingDINOService()
        self.sam2 = SAM2Service()
        self.models_loaded = False

    def load_models(self):

        if self.models_loaded:
            return

        print("Loading construction vision models...")

        self.grounding_dino.load()
        self.sam2.load()

        self.models_loaded = True

        print("All models loaded successfully.")

    def process_image(
        self,
        image_path,
        prompt=(
            "construction worker . excavator . "
            "crane . truck . building ."
        ),
        output_dir="storage/processed/pipeline",
    ):

        self.load_models()

        image_path = Path(image_path)
        output_dir = Path(output_dir)

        if not image_path.is_file():
            raise FileNotFoundError(image_path)

        output_dir.mkdir(parents=True, exist_ok=True)

        image = Image.open(image_path).convert("RGB")

        print(f"\nProcessing image: {image_path.name}")

        # STEP 1: GroundingDINO detection
        detection_result = self.grounding_dino.detect(
            image_path=str(image_path),
            prompt=prompt,
        )

        detections = detection_result["detections"]

        print(f"Detected objects: {len(detections)}")

        results = []

        # STEP 2: Prepare SAM2 image embedding once
        image_rgb = np.array(image, copy=True)

        self.sam2.predictor.set_image(image_rgb)

        # STEP 3: Segment every detected object
        for detection in detections:

            object_id = f"object_{detection['object_id']:03d}"

            box = detection["box"]

            box_array = np.array(
                [
                    box["x1"],
                    box["y1"],
                    box["x2"],
                    box["y2"],
                ],
                dtype=np.float32,
            )

            try:

                masks, scores, _ = self.sam2.predictor.predict(
                    box=box_array,
                    multimask_output=True,
                )

                best_index = int(np.argmax(scores))

                mask = masks[best_index].astype(bool)

                mask_area = int(np.count_nonzero(mask))

                mask_path = output_dir / f"{object_id}_mask.png"

                Image.fromarray(
                    (mask * 255).astype(np.uint8)
                ).save(mask_path)

                results.append({
                    "object_id": object_id,
                    "label": detection["label"],
                    "detection_confidence": detection["confidence"],
                    "bounding_box": box,
                    "segmentation_score": float(scores[best_index]),
                    "mask_area_pixels": mask_area,
                    "mask_path": str(mask_path),
                })

                print(
                    f"{object_id} | {detection['label']} | "
                    f"DINO: {detection['confidence']:.3f} | "
                    f"SAM: {scores[best_index]:.3f}"
                )

            except Exception as error:

                print(f"Segmentation failed for {object_id}: {error}")

        # STEP 4: Create bounding-box annotation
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

        # STEP 5: Save structured results
        final_result = {
            "image_name": image_path.name,
            "image_width": image.width,
            "image_height": image.height,
            "prompt": prompt,
            "detection_count": len(detections),
            "segmentation_count": len(results),
            "objects": results,
            "annotated_image": str(annotated_path),
        }

        json_path = output_dir / "results.json"

        with open(json_path, "w", encoding="utf-8") as file:
            json.dump(final_result, file, indent=4)

        print("\nPipeline completed.")
        print(f"Segmented objects: {len(results)}")
        print(f"Results saved: {json_path}")

        return final_result
