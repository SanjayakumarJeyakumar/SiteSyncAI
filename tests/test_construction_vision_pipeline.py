
from backend.services.construction_vision_pipeline import (
    ConstructionVisionPipeline,
)


pipeline = ConstructionVisionPipeline()

result = pipeline.process_image(
    image_path=(
        "datasets/site_images/"
        "pexels-keat007-32858871.jpg"
    ),
    prompt="excavator . construction worker .",
)

print("\nFINAL SUMMARY")
print("Detections:", result["detection_count"])
print("Segmentations:", result["segmentation_count"])
