from typing import Annotated

from fastapi import APIRouter, Query
from fastapi.responses import HTMLResponse

router = APIRouter()


@router.get("/signup/open", response_class=HTMLResponse, include_in_schema=False)
def open_signup(challenge_id: Annotated[str, Query(pattern=r"^[A-Za-z0-9_-]{43}$")]):
    # Mail previews can fetch this page. Only the verification POST consumes a code.
    link = f"travelwise://auth/verify?challenge_id={challenge_id}"
    return HTMLResponse(
        f"""<!doctype html><html lang="en"><meta name="viewport" content="width=device-width, initial-scale=1">
        <title>Verify your TravelWise account</title><main style="font:18px system-ui;max-width:32em;margin:3em auto;padding:1em">
        <h1>Verify your TravelWise account</h1><p>Open the app and enter the eight-digit code from your email.</p>
        <a href="{link}" style="display:inline-block;padding:12px 20px;background:#7300cf;color:white">Open TravelWise</a>
        <p>If the app does not open, return to the signup screen and enter your code there.</p></main></html>""",
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )
