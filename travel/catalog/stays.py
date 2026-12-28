"""Public, read-only access to the homepage's verified accommodations."""

from time import time

from fastapi import APIRouter, HTTPException, Path, Response
from fastapi.responses import JSONResponse

from .stay_store import photo_at
from .weekly import CURRENCIES
from .weekly_stays import read_pool

router = APIRouter(prefix="/api/v1/weekly-stays", tags=["catalog"])


@router.get("")
def weekly_stays(response: Response):
    now = int(time())
    pool = read_pool(now)
    if not pool or pool["expires"] <= now:
        return JSONResponse(
            {"status": "preparing"},
            status_code=202,
            headers={"Retry-After": "5", "Cache-Control": "no-store"},
        )
    response.headers["Cache-Control"] = "no-store"
    return {**pool, "currencies": CURRENCIES}


@router.get("/{photo}")
def stay_photo(photo: str = Path(pattern="^[a-f0-9]{64}$")):
    content = photo_at(photo, int(time()))
    if not content:
        raise HTTPException(404, "Photo not found")
    return Response(
        content,
        media_type="image/webp",
        headers={"Cache-Control": "no-store"},
    )
