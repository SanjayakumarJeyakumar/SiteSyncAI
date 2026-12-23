"""Non-destructive visual demonstration for Phase C Step 2 image tiling.

Generates 24 tile previews and a labeled contact sheet inside a brand-new
temporary directory. Never modifies original images, storage/, or PostgreSQL.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import tempfile

from PIL import Image, ImageDraw, ImageOps

from other_scripts.image_tiling import extract_tiles, verify_full_coverage


def build_contact_sheet(
    tiles,
    cols: int,
    rows: int,
    thumb_size: int = 240,
    pad: int = 12,
    header_h: int = 24,
) -> Image.Image:
    cell_w = thumb_size
    cell_h = thumb_size + header_h
    sheet_w = cols * cell_w + (cols + 1) * pad
    sheet_h = rows * cell_h + (rows + 1) * pad

    sheet = Image.new("RGB", (sheet_w, sheet_h), color=(246, 245, 241))
    draw = ImageDraw.Draw(sheet)

    for idx, tile in enumerate(tiles):
        r = idx // cols
        c = idx % cols
        ox = pad + c * (cell_w + pad)
        oy = pad + r * (cell_h + pad)

        draw.rectangle(
            [ox - 1, oy - 1, ox + cell_w, oy + cell_h],
            outline=(195, 192, 184),
            width=1,
        )
        draw.text(
            (ox + 4, oy + 5),
            f"{tile.tile_id} ({tile.x},{tile.y})",
            fill=(24, 26, 23),
        )
        thumb = tile.image.resize((thumb_size, thumb_size), Image.Resampling.LANCZOS)
        sheet.paste(thumb, (ox, oy + header_h))

    return sheet


def main() -> None:
    parser = argparse.ArgumentParser(description="Create tile previews and contact sheet in a temp dir.")
    parser.add_argument(
        "--image",
        type=Path,
        default=Path("storage/uploads/a2728447-53dc-4f1a-828b-dbeb02aead17.jpg"),
        help="Path to DJI_0032.jpg (read-only)",
    )
    parser.add_argument("--tile-size", type=int, default=1024)
    parser.add_argument("--overlap", type=float, default=0.10)
    args = parser.parse_args()

    out_dir = Path(tempfile.mkdtemp(prefix="sitesync_tiling_demo_"))
    tiles_dir = out_dir / "tiles"
    tiles_dir.mkdir(parents=True, exist_ok=True)

    with Image.open(args.image) as raw:
        image = ImageOps.exif_transpose(raw).convert("RGB")
        width, height = image.size
        tiles = extract_tiles(image, tile_size=args.tile_size, overlap=args.overlap)

    cols = len({t.x for t in tiles})
    rows = len({t.y for t in tiles})
    covered = verify_full_coverage(tiles, width, height)

    for tile in tiles:
        tile_path = tiles_dir / f"{tile.tile_id}_x{tile.x}_y{tile.y}.jpg"
        tile.image.save(tile_path, format="JPEG", quality=85)

    sheet = build_contact_sheet(tiles, cols=cols, rows=rows)
    sheet_path = out_dir / "contact_sheet.jpg"
    sheet.save(sheet_path, format="JPEG", quality=90)

    print(f"Image size:    {width} x {height}")
    print(f"Grid:          {cols} x {rows} = {len(tiles)} tiles")
    print(f"Full coverage: {covered}")
    print(f"x_starts:      {sorted({t.x for t in tiles})}")
    print(f"y_starts:      {sorted({t.y for t in tiles})}")
    print(f"Tiles dir:     {tiles_dir}")
    print(f"Contact sheet: {sheet_path}")


if __name__ == "__main__":
    main()
