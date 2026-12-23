"""Standalone, reusable image tiling utility for high-resolution imagery.

Generates evenly distributed, clamped tiles in original-image pixel coordinates
without resizing images, modifying source files, or running model inference.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any

from PIL import Image


@dataclass(frozen=True)
class Tile:
    """One extracted tile with coordinates anchored in original-image pixels."""

    tile_id: str
    x: int
    y: int
    width: int
    height: int
    image: Any | None = None

    @property
    def x2(self) -> int:
        return self.x + self.width

    @property
    def y2(self) -> int:
        return self.y + self.height

    @property
    def box(self) -> tuple[int, int, int, int]:
        return (self.x, self.y, self.x2, self.y2)


def validate_tile_config(
    image_width: int,
    image_height: int,
    tile_size: int = 1024,
    overlap: float = 0.10,
) -> None:
    """Validate image dimensions, tile size, and overlap ratio."""
    if not isinstance(image_width, int) or isinstance(image_width, bool) or image_width <= 0:
        raise ValueError(f"image_width must be a positive integer, got {image_width!r}")
    if not isinstance(image_height, int) or isinstance(image_height, bool) or image_height <= 0:
        raise ValueError(f"image_height must be a positive integer, got {image_height!r}")
    if not isinstance(tile_size, int) or isinstance(tile_size, bool) or tile_size <= 0:
        raise ValueError(f"tile_size must be a positive integer, got {tile_size!r}")
    if (
        isinstance(overlap, bool)
        or not isinstance(overlap, (int, float))
        or not math.isfinite(overlap)
        or not (0.0 <= float(overlap) < 1.0)
    ):
        raise ValueError(f"overlap must be a finite number in [0.0, 1.0), got {overlap!r}")


def compute_tile_positions(
    length: int,
    tile_size: int = 1024,
    overlap: float = 0.10,
) -> list[int]:
    """Compute evenly distributed, clamped tile start coordinates along one axis.

    - Returns ``[0]`` when ``length <= tile_size``.
    - Ensures consecutive tiles achieve at least the target overlap and that the
      final tile aligns exactly with ``length`` without a tiny final stride.
    """
    if not isinstance(length, int) or isinstance(length, bool) or length <= 0:
        raise ValueError(f"length must be a positive integer, got {length!r}")
    validate_tile_config(length, length, tile_size=tile_size, overlap=overlap)

    if length <= tile_size:
        return [0]

    max_stride = tile_size * (1.0 - float(overlap))
    if max_stride < 1.0:
        raise ValueError("overlap is too large for the specified tile_size")

    span = length - tile_size
    count = math.ceil(span / max_stride) + 1
    positions = [int(round(i * span / (count - 1))) for i in range(count)]

    # Guarantee exact boundary alignment and strictly increasing positions.
    positions[0] = 0
    positions[-1] = span
    deduped = list(dict.fromkeys(positions))
    return deduped


def generate_tile_specs(
    image_width: int,
    image_height: int,
    tile_size: int = 1024,
    overlap: float = 0.10,
) -> list[Tile]:
    """Generate row-major tile metadata without cropping image pixels."""
    validate_tile_config(image_width, image_height, tile_size=tile_size, overlap=overlap)

    eff_w = min(tile_size, image_width)
    eff_h = min(tile_size, image_height)
    xs = compute_tile_positions(image_width, tile_size=tile_size, overlap=overlap)
    ys = compute_tile_positions(image_height, tile_size=tile_size, overlap=overlap)

    tiles: list[Tile] = []
    for row_idx, y in enumerate(ys):
        for col_idx, x in enumerate(xs):
            tiles.append(
                Tile(
                    tile_id=f"tile_r{row_idx:02d}_c{col_idx:02d}",
                    x=x,
                    y=y,
                    width=eff_w,
                    height=eff_h,
                    image=None,
                )
            )
    return tiles


def extract_tiles(
    image: Image.Image,
    tile_size: int = 1024,
    overlap: float = 0.10,
) -> list[Tile]:
    """Crop evenly distributed tiles from a PIL Image without resizing or mutating it."""
    if not isinstance(image, Image.Image):
        raise TypeError(f"Expected a PIL.Image.Image, got {type(image).__name__}")

    width, height = image.size
    specs = generate_tile_specs(width, height, tile_size=tile_size, overlap=overlap)
    return [
        Tile(
            tile_id=spec.tile_id,
            x=spec.x,
            y=spec.y,
            width=spec.width,
            height=spec.height,
            image=image.crop(spec.box),
        )
        for spec in specs
    ]


def tile_box_to_image_box(
    box: dict[str, float],
    tile: Tile,
    image_width: int,
    image_height: int,
) -> dict[str, float]:
    """Map a tile-relative ``{x1, y1, x2, y2}`` box into original-image coordinates."""
    x1 = float(max(0.0, min(box["x1"] + tile.x, float(image_width))))
    y1 = float(max(0.0, min(box["y1"] + tile.y, float(image_height))))
    x2 = float(max(0.0, min(box["x2"] + tile.x, float(image_width))))
    y2 = float(max(0.0, min(box["y2"] + tile.y, float(image_height))))
    if x2 <= x1 or y2 <= y1:
        raise ValueError(f"Mapped bounding box is degenerate: {(x1, y1, x2, y2)}")
    return {
        "x1": round(x1, 2),
        "y1": round(y1, 2),
        "x2": round(x2, 2),
        "y2": round(y2, 2),
    }


def verify_full_coverage(
    tiles: list[Tile],
    image_width: int,
    image_height: int,
) -> bool:
    """Return True iff the union of tile rectangles covers every pixel in bounds."""
    if not tiles or image_width <= 0 or image_height <= 0:
        return False

    # Validate bounds and verify contiguous coverage along both axes.
    xs = sorted({t.x for t in tiles})
    ys = sorted({t.y for t in tiles})

    for tile in tiles:
        if tile.x < 0 or tile.y < 0 or tile.width <= 0 or tile.height <= 0:
            return False
        if tile.x2 > image_width or tile.y2 > image_height:
            return False

    # Check horizontal coverage for every row start
    for y in ys:
        row_tiles = sorted((t for t in tiles if t.y == y), key=lambda t: t.x)
        if not row_tiles or row_tiles[0].x != 0:
            return False
        covered_x = row_tiles[0].x2
        for tile in row_tiles[1:]:
            if tile.x > covered_x:
                return False
            covered_x = max(covered_x, tile.x2)
        if covered_x < image_width:
            return False

    # Check vertical coverage for every column start
    for x in xs:
        col_tiles = sorted((t for t in tiles if t.x == x), key=lambda t: t.y)
        if not col_tiles or col_tiles[0].y != 0:
            return False
        covered_y = col_tiles[0].y2
        for tile in col_tiles[1:]:
            if tile.y > covered_y:
                return False
            covered_y = max(covered_y, tile.y2)
        if covered_y < image_height:
            return False

    return True
