"""Validate requested occurrences before asking a supplier for a hold."""

from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException

from travel import booking_provider as provider
from travel.booking.schemas import Quote


def occurrence_key(item):
    return item["kind"], item["place"], item["day"], item["start"], item["until"]


def prepare_quote(body: Quote, order_id):
    hold, items, amount = None, [], body.amount or 0
    if body.kind == "booking":
        if not body.items or not body.trip or body.amount is not None:
            raise HTTPException(422)
        try:
            now = datetime.now(ZoneInfo(body.zone))
        except (ZoneInfoNotFoundError, ValueError):
            raise HTTPException(422) from None
        for item in body.items:
            stay = item.kind == "stay"
            if item.day < now.date() or (
                item.day == now.date()
                and item.start
                and len(item.start) == 5
                and item.start <= now.strftime("%H:%M")
            ):
                raise HTTPException(409, "Past item")
            if (
                stay
                and (
                    item.place != body.trip
                    or not item.until
                    or item.until <= item.day
                    or not item.rooms
                    or item.start
                )
            ) or (not stay and (item.rooms or item.until or item.room)):
                raise HTTPException(422)
        if len({occurrence_key(i.model_dump()) for i in body.items}) != len(body.items):
            raise HTTPException(409, "Duplicate item")
        hold, items = provider.hold(order_id, body.items)
        amount = sum(i["cents"] for i in items)
        if not 50 <= amount <= 99_999_999:
            raise HTTPException(422)
    elif body.items or body.trip or (body.kind == "fund") != bool(amount):
        raise HTTPException(422)
    return hold, items, amount
