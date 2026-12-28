import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.boq_ocr_parser import parse_boq_document

INPUT = Path("tests/ocr_samples/rendered/boq_ocr_result.json")
OUTPUT = Path("tests/ocr_samples/rendered/structured_boq.json")


def main() -> None:
    if not INPUT.exists():
        raise FileNotFoundError(INPUT)

    data = json.loads(INPUT.read_text(encoding="utf-8"))
    output = parse_boq_document(data)

    OUTPUT.write_text(
        json.dumps(output, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    print(json.dumps(output, indent=2, ensure_ascii=False))
    print(f"\nSaved structured BOQ to: {OUTPUT}")


if __name__ == "__main__":
    main()
