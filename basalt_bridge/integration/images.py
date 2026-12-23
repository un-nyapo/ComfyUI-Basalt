"""Convert ComfyUI's IMAGE inputs to bounded, immutable RGB PNG data."""

from dataclasses import dataclass, field
from io import BytesIO

from ..types import BasaltError, ErrorCode

MAX_IMAGES = 16
MAX_IMAGE_PIXELS = 16 * 1024 * 1024
MAX_TOTAL_PIXELS = 64 * 1024 * 1024
MAX_PNG = 32 * 1024 * 1024
MAX_TOTAL_PNG = 64 * 1024 * 1024
IMAGE_NAMES = tuple(f"image_{index}" for index in range(1, MAX_IMAGES + 1))


@dataclass(frozen=True)
class EncodedImage:
    png: bytes = field(repr=False)
    pixels: int


def image_storage(images):
    pixels = size = 0
    seen = set()
    for image in images:
        if (type(image) is not EncodedImage or type(image.png) is not bytes or not image.png
                or type(image.pixels) is not int or not 1 <= image.pixels <= MAX_IMAGE_PIXELS
                or len(image.png) > MAX_PNG):
            raise BasaltError(ErrorCode.CONFIG, "Invalid or oversized encoded Basalt image.")
        if id(image.png) not in seen:
            seen.add(id(image.png))
            pixels += image.pixels
            size += len(image.png)
    if pixels > MAX_TOTAL_PIXELS or size > MAX_TOTAL_PNG:
        raise BasaltError(ErrorCode.CONFIG, "Images exceed the total retained Basalt pixel or PNG size limit.")
    return pixels, size


class _PngBuffer(BytesIO):
    def __init__(self, remaining):
        super().__init__()
        self.remaining = remaining

    def write(self, data):
        size = self.tell() + len(data)
        if size > MAX_PNG:
            raise BasaltError(ErrorCode.CONFIG, "One image exceeds the Basalt PNG size limit.")
        if size > self.remaining:
            raise BasaltError(ErrorCode.CONFIG, "Images exceed the total retained Basalt PNG size limit.")
        return super().write(data)


def validate_image_batch(batch):
    """Validate the ComfyUI IMAGE shape without copying or moving the tensor."""
    import torch

    if (not isinstance(batch, torch.Tensor) or batch.layout != torch.strided or batch.is_nested
            or batch.device.type == "meta" or not batch.is_floating_point() or batch.ndim != 4
            or batch.shape[-1] != 3 or min(batch.shape[:3]) < 1):
        raise BasaltError(ErrorCode.CONFIG, "Basalt requires nonempty floating-point RGB IMAGE tensors shaped [B,H,W,3].")
    return batch.shape


def encode_images(inputs, check, *, retained=()):
    if inputs is None:
        return ()
    if not isinstance(inputs, dict) or inputs.keys() - set(IMAGE_NAMES):
        raise BasaltError(ErrorCode.CONFIG, "Connect IMAGE tensors to Basalt's image_1 through image_16 inputs.")
    return _encode_batches([inputs[name] for name in IMAGE_NAMES if name in inputs], check, retained)


def encode_batch(images, check, *, retained=()):
    return _encode_batches((images,), check, retained)


def _encode_batches(batches, check, retained):
    if not batches:
        return ()

    import torch
    from PIL import Image

    pixels, retained_size = image_storage(retained)
    count = 0
    for batch in batches:
        check()
        length, height, width, _ = validate_image_batch(batch)
        if height * width > MAX_IMAGE_PIXELS:
            raise BasaltError(ErrorCode.CONFIG, "An image exceeds the Basalt per-image pixel limit.")
        count += length
        pixels += length * height * width
        if count > MAX_IMAGES:
            raise BasaltError(ErrorCode.CONFIG, "Basalt accepts at most 16 images across all inputs.")
        if pixels > MAX_TOTAL_PIXELS:
            raise BasaltError(ErrorCode.CONFIG, "Images exceed the total retained Basalt pixel limit.")

    images = []
    remaining = MAX_TOTAL_PNG - retained_size
    for batch in batches:
        _, height, width, _ = batch.shape
        for frame in batch:
            check()
            try:
                # Stage one independent frame. Float64 preserves the range check
                # for float64 input and makes the same rounding rule apply to all dtypes.
                staged = frame.detach().to(device="cpu", dtype=torch.float64, copy=True)
                low, high = torch.aminmax(staged)
                if not (0 <= low.item() <= high.item() <= 1):
                    raise BasaltError(ErrorCode.CONFIG, "Basalt IMAGE values must be finite and in [0, 1].")
                rgb = staged.mul_(255).round_().to(dtype=torch.uint8).numpy()
                del staged
                with _PngBuffer(remaining) as target, Image.fromarray(rgb) as image:
                    image.save(target, format="PNG")
                    png = target.getvalue()
            except (OSError, RuntimeError, ValueError):
                raise BasaltError(ErrorCode.CONFIG, "Could not convert a Basalt IMAGE to RGB PNG.") from None
            remaining -= len(png)
            images.append(EncodedImage(png, height * width))
            check()
    return tuple(images)
