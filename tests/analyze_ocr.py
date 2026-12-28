
import json
from pathlib import Path

result_path = Path(
    "tests/ocr_samples/rendered/boq_ocr_result.json"
)

data = json.loads(result_path.read_text(encoding="utf-8"))

for page in data:
    result = page["result"]["res"]

    texts = result["rec_texts"]
    scores = result["rec_scores"]
    boxes = result["rec_boxes"]

    print(f"\nPAGE {page['page_number']}")
    print("=" * 70)

    for index, (text, score, box) in enumerate(
        zip(texts, scores, boxes), start=1
    ):
        print(f"\nRegion: {index}")
        print(f"Text: {text}")
        print(f"Confidence: {score:.4f}")
        print(f"Coordinates: {box}")

    print("\nTotal recognized regions:", len(texts))

    average_confidence = sum(scores) / len(scores)

    print(
        "Average recognition confidence:",
        round(average_confidence, 4)
    )
