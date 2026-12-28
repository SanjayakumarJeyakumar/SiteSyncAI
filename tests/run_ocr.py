
from pathlib import Path
import json

# IMPORTANT: Import PyTorch before Paddle because of
# the Windows DLL import-order issue we diagnosed.
import torch
import paddle
from paddleocr import PaddleOCR

image_path = Path(
    "tests/ocr_samples/rendered/boq_page_1.png"
)

output_path = Path(
    "tests/ocr_samples/rendered/boq_ocr_result.json"
)

if not image_path.exists():
    raise FileNotFoundError(
        f"Image not found: {image_path.resolve()}"
    )

print("PyTorch:", torch.__version__)
print("PaddlePaddle:", paddle.__version__)

# Initialize OCR on CPU
ocr = PaddleOCR(
    lang="en",
    device="cpu"
)

print("\nStarting OCR inference...")

# Run OCR
results = ocr.predict(str(image_path))

# Convert prediction results to JSON-compatible data
all_results = []

for page_number, result in enumerate(results, start=1):
    page_data = result.json

    all_results.append({
        "page_number": page_number,
        "image": str(image_path),
        "result": page_data
    })

    print(f"\n--- OCR PAGE {page_number} ---")
    print(json.dumps(
        page_data,
        indent=2,
        ensure_ascii=False
    ))

# Save structured results
output_path.write_text(
    json.dumps(
        all_results,
        indent=2,
        ensure_ascii=False
    ),
    encoding="utf-8"
)

print("\nOCR completed.")
print("Results saved to:", output_path)
