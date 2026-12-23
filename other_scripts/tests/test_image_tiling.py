import unittest

from PIL import Image

from other_scripts.image_tiling import (
    compute_tile_positions,
    extract_tiles,
    generate_tile_specs,
    tile_box_to_image_box,
    validate_tile_config,
    verify_full_coverage,
)


class TestImageTiling(unittest.TestCase):
    def test_reference_drone_image_5472x3648_produces_24_even_tiles(self):
        tiles = generate_tile_specs(5472, 3648, tile_size=1024, overlap=0.10)
        self.assertEqual(len(tiles), 24)

        xs = sorted({t.x for t in tiles})
        ys = sorted({t.y for t in tiles})
        self.assertEqual(len(xs), 6)
        self.assertEqual(len(ys), 4)
        self.assertEqual(xs, [0, 890, 1779, 2669, 3558, 4448])
        self.assertEqual(ys, [0, 875, 1749, 2624])

        # Boundary alignment, exact size, no duplicates, full coverage
        self.assertEqual(max(t.x2 for t in tiles), 5472)
        self.assertEqual(max(t.y2 for t in tiles), 3648)
        self.assertTrue(all(t.width == 1024 and t.height == 1024 for t in tiles))
        self.assertEqual(len({(t.x, t.y) for t in tiles}), len(tiles))
        self.assertEqual(len({t.tile_id for t in tiles}), len(tiles))
        self.assertTrue(verify_full_coverage(tiles, 5472, 3648))

        # No tiny final stride
        x_strides = [xs[i + 1] - xs[i] for i in range(len(xs) - 1)]
        y_strides = [ys[i + 1] - ys[i] for i in range(len(ys) - 1)]
        self.assertLessEqual(max(x_strides) - min(x_strides), 1)
        self.assertLessEqual(max(y_strides) - min(y_strides), 1)

    def test_image_smaller_than_tile_size(self):
        img = Image.new("RGB", (640, 480), color=(10, 20, 30))
        tiles = extract_tiles(img, tile_size=1024, overlap=0.10)
        self.assertEqual(len(tiles), 1)
        self.assertEqual(tiles[0].box, (0, 0, 640, 480))
        self.assertEqual(tiles[0].image.size, (640, 480))
        self.assertTrue(verify_full_coverage(tiles, 640, 480))

    def test_exact_tile_size_image(self):
        tiles = generate_tile_specs(1024, 1024, tile_size=1024, overlap=0.10)
        self.assertEqual(len(tiles), 1)
        self.assertEqual(tiles[0].box, (0, 0, 1024, 1024))
        self.assertTrue(verify_full_coverage(tiles, 1024, 1024))

    def test_exact_multiples_no_overlap(self):
        tiles = generate_tile_specs(2048, 3072, tile_size=1024, overlap=0.0)
        self.assertEqual(len(tiles), 6)
        self.assertEqual(sorted({t.x for t in tiles}), [0, 1024])
        self.assertEqual(sorted({t.y for t in tiles}), [0, 1024, 2048])
        self.assertTrue(verify_full_coverage(tiles, 2048, 3072))

    def test_irregular_dimensions_and_bounds(self):
        for w, h in ((1025, 1025), (3333, 2111), (1920, 1080), (4000, 3000)):
            tiles = generate_tile_specs(w, h, tile_size=1024, overlap=0.10)
            self.assertTrue(verify_full_coverage(tiles, w, h))
            self.assertEqual(max(t.x2 for t in tiles), w)
            self.assertEqual(max(t.y2 for t in tiles), h)
            self.assertEqual(len({(t.x, t.y) for t in tiles}), len(tiles))

    def test_extract_tiles_does_not_resize_or_mutate_source(self):
        img = Image.new("RGB", (2000, 1500), color=(40, 80, 120))
        img.putpixel((1999, 1499), (255, 0, 0))
        tiles = extract_tiles(img, tile_size=1024, overlap=0.10)
        self.assertEqual(img.size, (2000, 1500))
        bottom_right = tiles[-1]
        self.assertEqual(bottom_right.image.size, (1024, 1024))
        self.assertEqual(bottom_right.image.getpixel((1023, 1023)), (255, 0, 0))

    def test_invalid_configurations_raise_value_error(self):
        with self.assertRaises(ValueError):
            validate_tile_config(0, 100, 1024, 0.10)
        with self.assertRaises(ValueError):
            validate_tile_config(100, -5, 1024, 0.10)
        with self.assertRaises(ValueError):
            validate_tile_config(100, 100, 0, 0.10)
        with self.assertRaises(ValueError):
            validate_tile_config(100, 100, 1024, -0.01)
        with self.assertRaises(ValueError):
            validate_tile_config(100, 100, 1024, 1.0)
        with self.assertRaises(ValueError):
            validate_tile_config(100, 100, 1024, float("nan"))
        with self.assertRaises(ValueError):
            compute_tile_positions(0, 1024, 0.10)

    def test_tile_box_to_image_box_restores_global_coordinates(self):
        tiles = generate_tile_specs(5472, 3648, tile_size=1024, overlap=0.10)
        tile = tiles[-1]  # (4448, 2624, 1024, 1024)
        global_box = tile_box_to_image_box(
            {"x1": 10.5, "y1": 20.25, "x2": 110.5, "y2": 220.25},
            tile,
            image_width=5472,
            image_height=3648,
        )
        self.assertEqual(
            global_box,
            {"x1": 4458.5, "y1": 2644.25, "x2": 4558.5, "y2": 2844.25},
        )

        # Clamping at boundary
        clamped = tile_box_to_image_box(
            {"x1": 900.0, "y1": 900.0, "x2": 1200.0, "y2": 1200.0},
            tile,
            image_width=5472,
            image_height=3648,
        )
        self.assertEqual(
            clamped,
            {"x1": 5348.0, "y1": 3524.0, "x2": 5472.0, "y2": 3648.0},
        )

        # Degenerate box rejected
        with self.assertRaises(ValueError):
            tile_box_to_image_box(
                {"x1": 100.0, "y1": 100.0, "x2": 100.0, "y2": 200.0},
                tile,
                image_width=5472,
                image_height=3648,
            )


if __name__ == "__main__":
    unittest.main()
