"""Pixel and PNG checks run in the existing real ComfyUI CPU matrix."""

import unittest
from io import BytesIO
from unittest.mock import patch

import torch
from PIL import Image

from basalt_bridge.integration import images
from basalt_bridge.types import BasaltError


def frame_batch(colors, height, width):
    return torch.tensor(colors, dtype=torch.float32)[:, None, None, :].expand(-1, height, width, -1)


class ImageEncodingTests(unittest.TestCase):
    def encode(self, values):
        return images.encode_images(values, lambda: None)

    def test_image_order_size_rgb_and_rounding(self):
        red = (1, 0, 0)
        green = (0, 1, 0)
        much_later = (0, 0, 1)
        frames = frame_batch([red, green], 2, 3)
        original = frames.clone()
        encoded = self.encode({"image_10": frame_batch([much_later], 4, 1), "image_2": frames})
        self.assertTrue(torch.equal(frames, original))
        for png, size, pixel in zip(encoded, [(3, 2), (3, 2), (1, 4)], [(255, 0, 0), (0, 255, 0), (0, 0, 255)]):
            with Image.open(BytesIO(png.png)) as image:
                self.assertEqual((image.format, image.mode, image.size, image.getpixel((0, 0))),
                                 ("PNG", "RGB", size, pixel))
        rounded = self.encode({"image_1": frame_batch([(0.5, 0.25, 0.75)], 1, 1)})
        with Image.open(BytesIO(rounded[0].png)) as image:
            self.assertEqual(image.getpixel((0, 0)), (128, 64, 191))
        self.assertEqual(self.encode({}), ())

    def test_reject_invalid_shapes_types_and_values(self):
        for batch in (None, "image.png", torch.zeros(1, 1, 3), torch.zeros(0, 1, 1, 3), torch.zeros(1, 0, 1, 3),
                      torch.zeros(1, 1, 1, 1), torch.zeros(1, 1, 1, 4), torch.zeros(1, 1, 1, 3, dtype=torch.int8),
                      torch.zeros(1, 1, 1, 3, device="meta"),
                      *(torch.full((1, 1, 1, 3), v, dtype=torch.float64)
                        for v in (float("nan"), float("inf"), -0.01, 1.0000000000000002))):
            with self.assertRaises(BasaltError):
                self.encode({"image_1": batch})

    def test_individual_and_combined_limits(self):
        small = torch.zeros(1, 2, 2, 3)
        png_size = len(self.encode({"image_1": small})[0].png)
        for setting, boundary, error in (
            ("MAX_IMAGE_PIXELS", 4, "per-image pixel"),
            ("MAX_PNG", png_size, "One image"),
        ):
            with patch.object(images, setting, boundary):
                self.assertEqual(len(self.encode({"image_1": small})), 1)
            with patch.object(images, setting, boundary - 1), self.assertRaisesRegex(BasaltError, error):
                self.encode({"image_1": small})
        for setting, boundary, error in (
            ("MAX_TOTAL_PIXELS", 8, "total retained Basalt pixel"),
            ("MAX_TOTAL_PNG", 2 * png_size, "total retained Basalt PNG"),
        ):
            two_images = {"image_1": small, "image_2": small}
            with patch.object(images, setting, boundary):
                self.assertEqual(len(self.encode(two_images)), 2)
            with patch.object(images, setting, boundary - 1), self.assertRaisesRegex(BasaltError, error):
                self.encode(two_images)
        self.assertEqual(len(self.encode({"image_1": small.expand(16, -1, -1, -1)})), 16)
        with self.assertRaisesRegex(BasaltError, "at most 16"):
            self.encode({"image_1": small.expand(16, -1, -1, -1), "image_2": small})

    def test_encoding_honors_interrupt(self):
        interrupt = KeyboardInterrupt()
        checks = []

        def check():
            checks.append(True)
            if len(checks) == 3:
                raise interrupt

        with self.assertRaises(KeyboardInterrupt) as caught:
            images.encode_images({"image_1": torch.zeros(2, 1, 1, 3)}, check)
        self.assertIs(caught.exception, interrupt)
