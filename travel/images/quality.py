"""Decode untrusted raster data and return only a checked, display-ready rendition."""

import struct
from dataclasses import dataclass, field
from io import BytesIO

import numpy as np
from PIL import Image, ImageFilter, ImageOps

MAX_BYTES = 16 * 1024 * 1024
MAX_PIXELS = 32_000_000
FORMATS = ("JPEG", "PNG", "WEBP", "AVIF")


@dataclass(frozen=True)
class ImagePolicy:
    min_width: int = 640
    min_height: int = 360
    max_side: int = 2560

    def __post_init__(self):
        if not all(
            128 <= side <= self.max_side <= 4096 for side in (self.min_width, self.min_height)
        ):
            raise ValueError("Invalid image dimensions")


@dataclass(frozen=True)
class Quality:
    width: int
    height: int
    format: str
    byte_size: int
    brightness: float
    contrast: float
    tonal_range: float
    entropy: float
    dominant_fraction: float
    clipped_fraction: float
    detailed_fraction: float
    sharpness: float
    roughness: float
    edge_concentration: float


@dataclass(frozen=True)
class VerifiedImage:
    content: bytes = field(repr=False)
    original: Quality
    final: Quality
    adjustments: tuple[str, ...]


class ImageRejectedError(ValueError):
    def __init__(self, reason: str, quality: Quality | None = None):
        super().__init__(reason)
        self.quality = quality


def _decode(data: bytes, policy: ImagePolicy) -> tuple[Image.Image, str]:
    if not isinstance(data, bytes) or not data or len(data) > MAX_BYTES:
        raise ImageRejectedError("empty_or_oversized")
    try:
        with Image.open(BytesIO(data), formats=FORMATS) as header:
            if header.width * header.height > MAX_PIXELS:
                raise ImageRejectedError("pixel_limit")
            if getattr(header, "n_frames", 1) != 1:
                raise ImageRejectedError("animated")
            fmt = header.format
            if fmt == "JPEG" and not data.rstrip(b"\0\r\n\t ").endswith(b"\xff\xd9"):
                raise ImageRejectedError("truncated")
            if fmt == "PNG" and not data.endswith(b"IEND\xaeB\x60\x82"):
                raise ImageRejectedError("truncated")
            header.verify()

        # verify() alone need not decode any pixels (notably for JPEG).
        with Image.open(BytesIO(data), formats=FORMATS) as image:
            image.load()
            ImageOps.exif_transpose(image, in_place=True)
            if image.width < policy.min_width or image.height < policy.min_height:
                raise ImageRejectedError("too_small")
            if max(image.size) > 5 * min(image.size):
                raise ImageRejectedError("extreme_aspect_ratio")
            if fmt == "JPEG" and image.quantization.get(0, [0])[0] > 50:
                raise ImageRejectedError("severe_compression")
            if image.has_transparency_data:
                rgba = image.convert("RGBA")
                alpha = rgba.getchannel("A")
                if sum(alpha.histogram()[:240]) > image.width * image.height * 0.1:
                    raise ImageRejectedError("transparent")
                rgb = Image.new("RGB", rgba.size, "white")
                rgb.paste(rgba, mask=alpha)
            else:
                rgb = image.convert("RGB")
            rgb.info.clear()
            return rgb, fmt
    except ImageRejectedError:
        raise
    except (
        OSError,
        ValueError,
        SyntaxError,
        EOFError,
        OverflowError,
        IndexError,
        struct.error,
        Image.DecompressionBombError,
    ) as exc:
        raise ImageRejectedError("invalid_image") from exc


def _edge_concentration(gray: Image.Image) -> float:
    # Nearest-neighbour enlargement can look very sharp to a Laplacian filter.
    # Measure how much native detail lies on just 1/8 of the rows AND columns.
    def concentration(array):
        sample = array[:: max(1, len(array) // 128)].astype(np.int16)
        edges = np.abs(np.diff(sample, axis=1)).sum(axis=0)
        count = max(1, len(edges) // 8)
        return float(np.partition(edges, -count)[-count:].sum() / max(1, edges.sum()))

    pixels = np.asarray(gray)
    return min(concentration(pixels), concentration(pixels.T))


def _measure(image: Image.Image, fmt: str, byte_size: int) -> Quality:
    # Compare detail at a common viewing scale, not at the camera's pixel density.
    gray = image.convert("L")
    concentration = _edge_concentration(gray)
    gray.thumbnail((640, 640), Image.Resampling.LANCZOS)
    pixels = np.asarray(gray, dtype=np.float32)
    low, high = np.percentile(pixels, (2, 98))
    contrast = float(pixels.std())
    center = pixels[1:-1, 1:-1]
    dx = pixels[1:-1, 2:] - center
    dy = pixels[2:, 1:-1] - center
    lap = dx + dy + pixels[1:-1, :-2] + pixels[:-2, 1:-1] - 2 * center
    gradient = np.maximum(np.abs(dx), np.abs(dy))
    # A small glyph on a blank canvas must not count as a detailed scene.
    rows, cols = (n // 8 for n in gradient.shape)
    tiles = gradient[: rows * 8, : cols * 8].reshape(8, rows, 8, cols)
    detailed = (tiles > 3).mean(axis=(1, 3)) > 0.08
    hist = np.asarray(gray.histogram())
    return Quality(
        width=image.width,
        height=image.height,
        format=fmt,
        byte_size=byte_size,
        brightness=round(float(pixels.mean()), 2),
        contrast=round(contrast, 2),
        tonal_range=round(float(high - low), 2),
        entropy=round(gray.entropy(), 3),
        dominant_fraction=round(
            float(np.convolve(hist, np.ones(12), mode="valid").max() / pixels.size), 4
        ),
        clipped_fraction=round(float(((pixels < 6) | (pixels > 249)).mean()), 4),
        detailed_fraction=round(float(detailed.mean()), 4),
        sharpness=round(float(np.abs(lap).mean()), 3),
        roughness=round(float(np.sqrt(((dx**2 + dy**2) / 2).mean())) / max(contrast, 1), 3),
        edge_concentration=round(concentration, 3),
    )


def _check(q: Quality, *, final: bool) -> None:
    if q.dominant_fraction > 0.75 or q.entropy < 3.5 or q.tonal_range < 40:
        raise ImageRejectedError("flat_or_placeholder", q)
    if q.clipped_fraction > 0.55 or not 22 <= q.brightness <= 233:
        raise ImageRejectedError("bad_exposure", q)
    if q.roughness > 0.95 or q.edge_concentration > 0.65:
        raise ImageRejectedError("noise_or_pattern", q)
    if q.detailed_fraction < 0.16 or q.sharpness < 1.3:
        raise ImageRejectedError("insufficient_detail", q)
    if final:
        if not 55 <= q.brightness <= 205 or q.contrast < 28 or q.tonal_range < 105:
            raise ImageRejectedError("poor_tones", q)
        if q.sharpness < 3 or q.detailed_fraction < 0.25:
            raise ImageRejectedError("too_soft", q)


def _enhance(image: Image.Image, q: Quality) -> tuple[Image.Image, tuple[str, ...]]:
    changes = []
    if q.contrast < 35 or q.tonal_range < 130:
        image = ImageOps.autocontrast(image, cutoff=1, preserve_tone=True)
        changes.append("contrast")
    histogram = np.array(image.convert("L").histogram())
    levels = np.arange(256) / 255
    brightness = np.average(levels * 255, weights=histogram)
    if brightness < 70 or brightness > 190:
        # Apply the mildest bounded correction likely to recover a usable exposure.
        gammas = (0.9, 0.8, 0.7, 0.6, 0.55) if brightness < 70 else (1.15, 1.35, 1.55, 1.8)
        for gamma in gammas:
            table = np.rint(255 * levels**gamma).astype(int)
            if 75 <= np.average(table, weights=histogram) <= 185:
                break
        image = image.point(table.tolist() * 3)
        changes.append("exposure")
    if q.sharpness < 5:
        image = image.filter(ImageFilter.UnsharpMask(radius=1.6, percent=95, threshold=2))
        changes.append("sharpen")
    return image, tuple(changes)


def analyze_image(data: bytes, policy: ImagePolicy = ImagePolicy()) -> VerifiedImage:
    image, fmt = _decode(data, policy)
    original = _measure(image, fmt, len(data))
    _check(original, final=False)
    image.thumbnail((policy.max_side, policy.max_side), Image.Resampling.LANCZOS)
    if image.width < policy.min_width or image.height < policy.min_height:
        raise ImageRejectedError("too_small_after_resize", original)
    image, changes = _enhance(image, original)
    output = BytesIO()
    image.save(output, "WEBP", quality=90, method=4)
    content = output.getvalue()
    # Judge the exact bytes consumers will display, including encoding losses.
    rendered, fmt = _decode(content, policy)
    final = _measure(rendered, fmt, len(content))
    _check(final, final=True)
    return VerifiedImage(content, original, final, changes)
