from io import BytesIO

import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageOps

from travel.images import ImagePolicy, ImageRejectedError, analyze_image
from travel.images.quality import MAX_BYTES


def encode(image, fmt="PNG", **kwargs):
    buf = BytesIO()
    image.save(buf, fmt, **kwargs)
    return buf.getvalue()


def rejected(data, reason=None):
    with pytest.raises(ImageRejectedError, match=reason):
        analyze_image(data)


@pytest.mark.parametrize("color", ["black", "white", "gray", "#fdfdfd", "#111111", "#01afba"])
def test_plain_images(color):
    rejected(encode(Image.new("RGB", (1024, 640), color)), "flat_or_placeholder")


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"not an image",
        b"<html>Error</html>",
        b"<svg/>",
        b"\x89PNG\r\n\x1a\n" + bytes(128),
        bytes(MAX_BYTES + 1),
    ],
    ids=["empty", "text", "html", "svg", "fake-png", "huge"],
)
def test_non_images(data):
    rejected(data)


def test_corrupted_or_truncated_data(scene, photo):
    rejected(photo[:-2], "truncated")
    rejected(photo[:200] + photo[-2:])
    png = bytearray(encode(scene))
    rejected(bytes(png[:-3]), "truncated")
    png[len(png) // 2] ^= 0xFF
    rejected(bytes(png))
    rejected(encode(scene, "WEBP")[:-50])


def test_sparse_glyph_on_gray():
    im = Image.new("RGB", (1000, 600), "#ccc")
    draw = ImageDraw.Draw(im)
    draw.rectangle((350, 225, 650, 375), fill="#777")
    draw.text((407, 285), "Photo not available", fill="white", font_size=20)
    rejected(encode(im, "JPEG"), "flat_or_placeholder")


def test_gradients_noise_and_patterns():
    ramp = Image.linear_gradient("L").resize((1000, 600))
    rejected(encode(ramp))
    rng = np.random.default_rng(12)
    for low, high in ((0, 256), (115, 135)):
        noise = rng.integers(low, high, (512, 960), dtype=np.uint8)
        rejected(encode(Image.fromarray(noise)))
    checks = np.indices((480, 800)).sum(axis=0) % 2
    rejected(encode(Image.fromarray((checks * 255).astype("uint8"))))


def test_enlarged_pixels_and_checkerboards_are_not_real_detail(scene):
    enlarged = scene.resize((80, 48)).resize(scene.size, Image.Resampling.NEAREST)
    rejected(encode(enlarged), "noise_or_pattern")
    y, x = np.indices((500, 900))
    checks = ((x // 16 + y // 16) % 2 * 150 + 50).astype("uint8")
    rejected(encode(Image.fromarray(checks)), "noise_or_pattern")


def test_rejects_irrecoverable_inputs(scene):
    rejected(encode(scene.resize((128, 80))), "too_small")
    rejected(encode(scene.resize((2200, 375))), "extreme_aspect_ratio")
    rejected(encode(scene.filter(ImageFilter.GaussianBlur(16))))
    rejected(encode(scene, "JPEG", quality=5), "severe_compression")
    rejected(encode(ImageEnhance.Brightness(scene).enhance(0.12)))
    rejected(encode(ImageEnhance.Brightness(scene).enhance(4)))
    rejected(encode(scene, save_all=True, append_images=[ImageOps.mirror(scene)]), "animated")


def test_decode_limits_before_pixel_load(monkeypatch, photo):
    monkeypatch.setattr("travel.images.quality.MAX_PIXELS", 200_000)
    monkeypatch.setattr(Image.Image, "load", lambda self: pytest.fail("decoded oversized file"))
    rejected(photo, "pixel_limit")


def test_transparency_and_hidden_pixels(scene):
    rgba = scene.convert("RGBA")
    rgba.putalpha(0)
    rejected(encode(rgba), "transparent")
    rgba.putalpha(128)
    rejected(encode(rgba), "transparent")
    rgba.putalpha(255)
    assert analyze_image(encode(rgba)).final.format == "WEBP"


@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "WEBP", "AVIF"])
def test_decodes_contents_and_rechecks_encoded_rendition(scene, fmt):
    data = encode(scene, fmt, quality=92)
    result = analyze_image(data, ImagePolicy(640, 360, 800))
    assert result.original.format == fmt
    assert result.original.byte_size == len(data)
    with Image.open(BytesIO(result.content)) as output:
        output.load()
        assert output.format == result.final.format == "WEBP"
        assert output.size == (result.final.width, result.final.height) == (800, 480)
        assert len(result.content) == result.final.byte_size


def test_exif_orientation_applied_before_size_check_and_metadata_stripped(scene):
    exif = Image.Exif()
    exif[274] = 6
    exif[270] = "private information"
    data = encode(scene, "JPEG", exif=exif)
    rejected(data, "too_small")
    result = analyze_image(data, ImagePolicy(480, 800))
    with Image.open(BytesIO(result.content)) as image:
        assert image.size == (576, 960)
        assert not image.getexif()


def test_detailed_monochrome_is_not_a_gray_placeholder(scene):
    assert analyze_image(encode(scene.convert("L"))).final.detailed_fraction > 0.5


def test_recovers_washed_out_photos_without_upscaling(scene):
    washed = ImageEnhance.Contrast(scene).enhance(0.54)
    result = analyze_image(encode(washed))
    assert "contrast" in result.adjustments
    assert result.final.contrast > result.original.contrast
    assert result.final.tonal_range >= 105
    assert result.final.width == result.original.width


def test_corrects_exposure_and_softness(scene):
    dim = ImageEnhance.Brightness(scene).enhance(0.48)
    result = analyze_image(encode(dim))
    assert result.final.brightness > result.original.brightness
    soft = scene.filter(ImageFilter.GaussianBlur(1.4))
    result = analyze_image(encode(soft))
    assert "sharpen" in result.adjustments
    assert result.final.sharpness > result.original.sharpness


def test_quality_cannot_be_bypassed_by_enhancement(monkeypatch, photo):
    def broken(image, quality):
        return Image.new("RGB", image.size, "white"), ("contrast",)

    monkeypatch.setattr("travel.images.quality._enhance", broken)
    rejected(photo, "flat_or_placeholder")
