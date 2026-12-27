"""Reusable inventory records for planner and provider tests."""

from datetime import date

from travel.planning.places import Place

START = date(2027, 6, 1)


def place(identifier, kind="stay", **kwargs):
    return Place.model_validate(
        dict(
            id=identifier,
            name=identifier,
            kind=kind,
            country="FR",
            city="Example",
            source="https://example.org/places",
            attribution="Test inventory",
            lat=45,
            lon=2,
            **(
                {"stay_type": "hotel", "website": "https://hotel.example/"}
                if kind == "stay"
                else {}
            ),
        )
        | kwargs
    )
