import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.boq_ocr_parser import group_regions_into_rows, normalize_ocr_regions

result_path = Path("tests/ocr_samples/rendered/boq_ocr_result.json")


def main() -> None:
    data = json.loads(result_path.read_text(encoding="utf-8"))
    for page in data:
        page_num = int(page.get("page_number", 1))
        res = page["result"]["res"]
        regions, warnings = normalize_ocr_regions(
            res["rec_texts"],
            res["rec_boxes"],
            res["rec_scores"],
            page_number=page_num,
        )
        for warning in warnings:
            print(f"WARNING: {warning}")

        rows = group_regions_into_rows(regions)
        print(f"\nPAGE {page_num} ({len(rows)} rows)")
        for row in rows:
            print(f"\nROW {row.row_index} (anchor_y={row.anchor_center_y:.1f})")
            print("-" * 80)
            for region in row.regions:
                flags = row.region_flags.get(region.region_id, [])
                flag_str = f" [{', '.join(flags)}]" if flags else ""
                print(
                    f"{region.text:<45}"
                    f"X={region.x1:.0f} "
                    f"Y={region.center_y:.0f}{flag_str}"
                )


if __name__ == "__main__":
    main()
