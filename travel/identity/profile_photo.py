"""Decode and normalize a traveler profile image before persistence."""

import base64
from io import BytesIO

from fastapi import HTTPException
from PIL import Image, ImageOps


def clean_photo(encoded):
    # Accept a small browser crop, never store the original file or its metadata.
    try:
        with Image.open(
            BytesIO(base64.b64decode(encoded, validate=True)), formats=["JPEG"]
        ) as image:
            if max(image.size) > 1024:
                raise ValueError
            crop = ImageOps.fit(image.convert("RGB"), (320, 320))
            crop.info.clear()
            output = BytesIO()
            crop.save(output, format="JPEG", quality=88)
            return output.getvalue()
    except (OSError, ValueError, Image.DecompressionBombError):
        raise HTTPException(400, "Invalid profile image") from None
