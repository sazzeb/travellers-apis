from fastapi import APIRouter
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from travel.catalog.model import Destination
from travel.core.dependencies import DatabaseSession

router = APIRouter()


@router.get("/", include_in_schema=False)
def home():
    return RedirectResponse("docs")


@router.get("/health/live")
def live():
    return {"status": "alive"}


@router.get("/health/ready")
def ready(db: DatabaseSession):
    db.execute(select(Destination.id).limit(1))
    return {"status": "ready"}


