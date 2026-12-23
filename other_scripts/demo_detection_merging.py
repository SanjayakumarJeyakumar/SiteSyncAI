"""Standalone evaluation script comparing cross-tile duplicate matching strategies.

Uses synthetic detections anchored to the real 5472x3648 DJI_0032.jpg tile grid
(1024x1024 tiles, 10% target overlap). Does NOT run inference or touch the DB.
"""

from __future__ import annotations

from other_scripts.detection_merging import (
    evaluate_clusters_against_truth,
    restore_detection,
    run_all_strategies,
)
from other_scripts.image_tiling import Tile

IMG_W = 5472
IMG_H = 3648


def build_synthetic_scenario():
    t00 = Tile("tile_r00_c00", 0, 0, 1024, 1024)
    t01 = Tile("tile_r00_c01", 890, 0, 1024, 1024)
    t10 = Tile("tile_r01_c00", 0, 875, 1024, 1024)
    t11 = Tile("tile_r01_c01", 890, 875, 1024, 1024)

    raw_items = [
        # GT1: Same excavator seen in all 4 corner-overlapping tiles
        (t00, {"object_id": 1, "label": "excavator", "confidence": 0.88, "box": {"x1": 910, "y1": 900, "x2": 1010, "y2": 990}}, "GT_excavator_1"),
        (t01, {"object_id": 1, "label": "excavator", "confidence": 0.84, "box": {"x1": 22, "y1": 902, "x2": 120, "y2": 992}}, "GT_excavator_1"),
        (t10, {"object_id": 1, "label": "excavator", "confidence": 0.80, "box": {"x1": 912, "y1": 26, "x2": 1009, "y2": 115}}, "GT_excavator_1"),
        (t11, {"object_id": 1, "label": "excavator", "confidence": 0.76, "box": {"x1": 21, "y1": 25, "x2": 119, "y2": 116}}, "GT_excavator_1"),
        # GT2 & GT3: Same bounding box, different classes (worker standing beside truck)
        (t00, {"object_id": 2, "label": "truck", "confidence": 0.86, "box": {"x1": 910, "y1": 300, "x2": 1000, "y2": 420}}, "GT_truck_2"),
        (t01, {"object_id": 2, "label": "excavator", "confidence": 0.72, "box": {"x1": 20, "y1": 300, "x2": 110, "y2": 420}}, "GT_excavator_3"),
        # GT4: Truck crossing right boundary of t00 (truncated fragment) and fully inside t01
        (t00, {"object_id": 3, "label": "truck", "confidence": 0.71, "box": {"x1": 950, "y1": 520, "x2": 1024, "y2": 660}}, "GT_truck_4"),
        (t01, {"object_id": 3, "label": "truck", "confidence": 0.89, "box": {"x1": 60, "y1": 520, "x2": 360, "y2": 660}}, "GT_truck_4"),
        # GT5 & GT6: Two distinct workers heavily overlapping inside the SAME tile
        (t00, {"object_id": 4, "label": "construction worker", "confidence": 0.84, "box": {"x1": 300, "y1": 200, "x2": 400, "y2": 360}}, "GT_worker_5"),
        (t00, {"object_id": 5, "label": "construction worker", "confidence": 0.80, "box": {"x1": 320, "y1": 202, "x2": 420, "y2": 362}}, "GT_worker_6"),
        # GT7 & GT8: Ambiguous partial overlap (IoU ~0.35) across tiles, not touching seam
        (t00, {"object_id": 6, "label": "crane", "confidence": 0.77, "box": {"x1": 895, "y1": 100, "x2": 995, "y2": 220}}, "GT_crane_7"),
        (t01, {"object_id": 4, "label": "crane", "confidence": 0.73, "box": {"x1": 45, "y1": 100, "x2": 145, "y2": 220}}, "GT_crane_8"),
    ]

    restored = []
    truth = {}
    for tile, det, gt_id in raw_items:
        g = restore_detection(det, tile=tile, image_width=IMG_W, image_height=IMG_H)
        restored.append(g)
        truth[g.detection_id] = gt_id

    return raw_items, restored, truth


def main() -> None:
    raw_items, restored, truth = build_synthetic_scenario()

    print("=== ORIGINAL TILE DETECTIONS ===")
    for tile, det, gt_id in raw_items:
        print(
            f"  {tile.tile_id} obj={det['object_id']} label={det['label']!r} "
            f"conf={det['confidence']:.2f} tile_box={det['box']} gt={gt_id}"
        )

    print("\n=== RESTORED GLOBAL DETECTIONS ===")
    for g in restored:
        print(
            f"  {g.detection_id} label={g.label!r} conf={g.confidence:.2f} "
            f"global_box={g.box} tile_edge={g.touches_tile_boundary}"
        )

    results = run_all_strategies(restored, iou_threshold=0.50, containment_threshold=0.85)

    print("\n=== STRATEGY COMPARISON (expected GT objects = 8) ===")
    for name, merged in results.items():
        ev = evaluate_clusters_against_truth(merged, truth)
        print(
            f"\n[{name}] output={ev['output_count']} "
            f"false_merges={ev['false_merges']} "
            f"missed_duplicates={ev['missed_duplicates']}"
        )
        if ev["false_merge_details"]:
            for fm in ev["false_merge_details"]:
                print(f"  FALSE MERGE: {fm['merged_id']} combined {fm['gt_ids']} from {fm['source_detection_ids']}")
        if ev["missed_duplicate_details"]:
            for md in ev["missed_duplicate_details"]:
                print(f"  MISSED DUP:  {md['gt_id']} split across {md['merged_ids']}")
        for m in merged:
            print(
                f"  {m.merged_id}: label={m.label!r} conf={m.confidence:.2f} "
                f"box={m.box} tiles={list(m.source_tile_ids)} "
                f"count={m.merged_from_count} reason={m.merge_reason}"
            )


if __name__ == "__main__":
    main()
