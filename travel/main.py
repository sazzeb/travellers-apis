import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.exc import OperationalError, TimeoutError

from travel.bookings import router as booking_router
from travel.catalog.events import router as events_router
from travel.catalog.recommendations import router as recommendations_router
from travel.catalog.routes import router as catalog_router
from travel.catalog.stays import router as weekly_stays_router
from travel.catalog.weekly_events import router as weekly_events_router
from travel.catalog.weekly_interests import router as weekly_interests_router
from travel.catalog.weekly_scheduler import maintain_homepage
from travel.catalog.weekly_scheduler import router as weekly_schedule_router
from travel.core.cache import destination_cache
from travel.core.database import engine
from travel.core.health import router as health_router
from travel.core.settings import settings
from travel.esim import router as esim_router
from travel.identity.accounts import router as accounts_router
from travel.identity.passkeys import router as passkeys_router
from travel.identity.signup_link import router as signup_link_router
from travel.identity.social import router as social_router
from travel.invitations import router as invitation_router
from travel.reminders import dispatch
from travel.reminders import router as reminder_router
from travel.search.service import router as trip_search_router
from travel.support import router as support_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    stop = asyncio.Event()
    notifications = asyncio.create_task(dispatch(stop))
    homepage = asyncio.create_task(maintain_homepage(stop))
    try:
        yield
    finally:
        stop.set()
        await asyncio.gather(notifications, homepage)
        destination_cache.close()
        engine.dispose()


app = FastAPI(title="Travel Wise API", version="1.0.0", lifespan=lifespan)
accounts_router.include_router(passkeys_router)
accounts_router.include_router(social_router)
for router in (
    reminder_router,
    booking_router,
    invitation_router,
    esim_router,
    support_router,
    health_router,
    signup_link_router,
    accounts_router,
    catalog_router,
    weekly_schedule_router,
    weekly_stays_router,
    weekly_events_router,
    weekly_interests_router,
    events_router,
    recommendations_router,
    trip_search_router,
):
    app.include_router(router)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[str(url).rstrip("/") for url in settings.cors_origins],
    allow_methods=["GET", "POST", "PATCH"],
    allow_headers=["Authorization", "Content-Type"],
)


@app.exception_handler(OperationalError)
@app.exception_handler(TimeoutError)
async def database_unavailable(request, exc):
    return JSONResponse({"detail": "Catalog temporarily unavailable"}, status_code=503)


PRIVATE_PATHS = ("/api/v1/auth/", "/api/v1/trips/")
SENSITIVE_INPUT_PATHS = (
    "/api/v1/auth/",
    "/api/v1/trips/reminders",
    "/api/v1/trips/bookings",
    "/api/v1/trips/esim",
    "/api/v1/trips/invitations",
    "/api/v1/trips/support",
)


@app.middleware("http")
async def private_responses(request, call_next):
    response = await call_next(request)
    if request.url.path.startswith(PRIVATE_PATHS):
        # Validation errors may otherwise echo raw password, code or token inputs.
        if response.status_code == 422 and request.url.path.startswith(SENSITIVE_INPUT_PATHS):
            response = JSONResponse({"detail": "Invalid account request"}, status_code=422)
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
    return response
