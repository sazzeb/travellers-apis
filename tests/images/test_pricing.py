import json
from decimal import Decimal

import pytest

from travel.images import OptionRange, PriceFilter, PriceRange, resolve_listing, verified_listings
from travel.images.__main__ import main
from travel.images.money import parse_money
from travel.images.prices import dataset_prices
from travel.images.sources import dataset_sources, normalized_fields
from travel.planning.places import Place

PAGE = "https://venue.example/listing"
PHOTO = "https://cdn.example/scene.jpg"


def prices(row):
    return dataset_prices(normalized_fields(row), dataset_sources(row))[1]


@pytest.mark.parametrize(
    "line,country,expected",
    [
        ("€1.250,75", "", (1250.75, 1250.75, "EUR")),
        ("US$1,230.25", "", (1230.25, 1230.25, "USD")),
        ("From £85 per night", "", (85, None, "GBP")),
        ("€92+", "", (92, None, "EUR")),
        ("Single: €82–€95", "", (82, 95, "EUR")),
        ("Double $90 to 120", "CA", (90, 120, "CAD")),
        ("CAD $90", "US", (90, 90, "CAD")),
        ("$18 - $22", "US", (18, 22, "USD")),
        ("Section 101 $ 45", "US", (45, 45, "USD")),
        ("35-60 USD", "", (35, 60, "USD")),
        ("120–140 dirhams/adult", "AE", (120, 140, "AED")),
        ("C$20", "", (20, 20, "CAD")),
        ("¥1500", "JP", (1500, 1500, "JPY")),
        ("¥20", "CN", (20, 20, "CNY")),
        ("From QR 200 per night", "QA", (200, None, "QAR")),
        ("US$84 and up", "MX", (84, None, "USD")),
        ("kr 385", "DK", (385, 385, "DKK")),
        ("Free admission", "", (0, 0, None)),
    ],
)
def test_published_amounts(line, country, expected):
    assert parse_money(line, country)[:3] == expected


@pytest.mark.parametrize(
    "line",
    [
        "€20 to €15",
        "€20 — USD 80",
        "20 - 80",
        "£100–",
        "EUR -12",
        "-$15",
        "USD 12.3456",
        "Up to €120",
        "VIP USD 45 / USD 65",
        "$45",
        "$$$",
        "€ 1 200",
        "10 000 EUR",
        "CAD 1,23,45",
        "€90/€120",
        "€90/140",
        "Free parking",
        "avg. €30 per meal",
        "around €30",
        "About €10",
        "20% off £80",
        "donation £10",
        "service fee £10",
        "USD 49 - EUR 50",
        "Sold out €10",
        "Save USD 90",
        "estimated USD 10",
        "£2 deposit",
        "free with purchase",
        "US$15/EC$40",
    ],
)
def test_rejects_ambiguous_and_incidental_prices(line):
    assert parse_money(line) is None


@pytest.mark.parametrize(
    "offer",
    [
        {"price": None},
        {"price": True},
        {"price": -1},
        {"price": float("inf")},
        {"price": Decimal("NaN")},
        {"price": "n/a"},
        {"price": 10, "currency": "XYZ"},
        {"price": 9, "availability": "https://schema.org/SoldOut"},
        {"price": 12, "available": False},
        {"price": 12, "estimated": True},
        {"price": 12, "conflict": True},
        {"price": 12, "validThrough": "2001-01-01"},
        {"price": 12, "validFrom": "2099-03-04"},
        {"price": 12, "expiresAt": "invalid"},
        {"price": 12, "priceValidUntil": "2000-01-01T12:00:00Z"},
        {"lowPrice": 80, "highPrice": 10},
        {"min": 1, "max": None},
        {"max": 100},
        {"price": 20, "name": "Booking fees"},
        {"price": 9, "name": "Parking"},
        {"price": 25, "basis": "party estimate"},
        {"guests": 2},
        {"id": 1234},
    ],
)
def test_invalid_offers_are_not_prices(offer):
    assert not prices({"kind": "event", "currency": "USD", "offers": offer})


def test_ticketmaster_and_multiple_seating_sections(photo, web):
    row = {
        "id": "gig",
        "kind": "event",
        "name": "Show",
        "image": photo,
        "website": PAGE,
        "details": {
            "priceRanges": [{"type": "standard", "currency": "USD", "min": 25, "max": 240}]
        },
        "inventory": {"currency": "CAD", "price_ranges": [{"min": 30, "max": 310}]},
        "currencyCode": "USD",
        "seating_prices": {"Balcony": {"min": 25, "max": 55}, "Front row": [165, 240]},
        "tickets": [{"seatPosition": "Box", "price": {"amount": "195.50", "currency": "USD"}}],
    }
    result = resolve_listing(row)
    assert result.image and not web[1]
    assert [p.label for p in result.prices] == [
        "Balcony",
        "Front row",
        "Front row",
        "Box",
        "standard",
        None,
    ]
    assert all(p.origin == "dataset" and p.category == "ticket" for p in result.prices)
    assert OptionRange("USD", "ticket", 165, 240, "ticket", "Front row") in result.option_ranges
    assert result.price_ranges == (
        PriceRange("USD", "ticket", 25, 240),
        PriceRange("CAD", "ticket", 30, 310),
    )
    filtered = resolve_listing(row, price_filter=PriceFilter("usd", 40, 50, "balcony", "ticket"))
    assert filtered.image
    assert filtered.price_ranges == (PriceRange("USD", "ticket", 25, 55),)
    assert len(filtered.prices) == 1
    filtered = resolve_listing(row, price_filter=PriceFilter(option="Front row"))
    assert filtered.price_ranges == (PriceRange("USD", "ticket", 165, 240),)
    rejected = resolve_listing(row, price_filter=PriceFilter("USD", 56, 80, "Balcony"))
    assert not rejected.image and not rejected.prices and not web[1]
    assert rejected.rejections[-1].reason == "price_filtered"


def test_property_base_room_ranges_and_stay_total_are_not_interchangeable(photo, web):
    web[0][PHOTO] = photo
    stay = Place(
        id="hotel",
        name="Seaside",
        country="US",
        city="Miami",
        lat=25,
        lon=-80,
        kind="stay",
        attribution="supplier",
        source=PAGE,
        photos=[PHOTO],
        room_types=["King", "Twin", "Ocean Suite"],
        published_price="From US$70; Ocean Suite: US$250–US$290 per night",
        details={
            "room_rates": {"King": {"amount": 95, "currency": "USD", "per_night": True}},
            "official_site": {
                "rooms": [
                    {
                        "name": "Twin",
                        "guests": 2,
                        "rate": {"amount": 110, "currency": "USD", "per_night": True},
                    },
                    {
                        "name": "Unavailable",
                        "conflict": True,
                        "rate": {"amount": 5, "currency": "USD"},
                    },
                ]
            },
        },
        quote={
            "checkin": "2098-08-03",
            "checkout": "2098-08-08",
            "guests": 2,
            "rooms": 1,
            "total_usd_including_fees": 635,
            "expires_at": "2098-08-02T08:00:00Z",
            "booking_url": PAGE,
        },
    )
    result = resolve_listing(stay)
    assert web[1] == [PHOTO]
    assert result.image and result.prices[0].category == "base"
    assert result.prices[0].label is None
    assert result.price_ranges == (
        PriceRange("USD", "room", 70, None),
        PriceRange("USD", "night", 95, 290),
        PriceRange("USD", "stay", 635, 635),
    )
    assert {p.label: p.minimum for p in result.prices if p.category == "room"} == {
        "King": 95,
        "Twin": 110,
        "Ocean Suite": 250,
    }
    total = next(p for p in result.prices if p.category == "stay_total")
    assert total.stay.checkin == "2098-08-03" and total.stay.rooms == 1 and total.guests == 2
    twin = resolve_listing(stay, price_filter=PriceFilter("USD", 100, 120, "Twin", "night"))
    assert len(twin.prices) == 1 and twin.prices[0].guests == 2
    assert twin.price_ranges == (PriceRange("USD", "night", 110, 110),)


def test_base_is_not_assigned_to_unpriced_rooms(photo):
    row = {
        "kind": "accommodation",
        "basePrice": {"amount": 79, "currency": "EUR"},
        "roomTypes": ["King", "Suite"],
        "image": photo,
    }
    result = resolve_listing(row)
    assert result.image and len(result.prices) == 1
    assert result.prices[0].label is None and result.prices[0].category == "base"
    assert not resolve_listing(row, price_filter=PriceFilter(option="King")).image


def test_bounded_price_map_and_generic_base_stay_rate(photo):
    row = {
        "kind": "stay",
        "currency": "GBP",
        "per_night": True,
        "image": photo,
        "room_types": [
            {"name": "Rooms and apartments", "rate": {"amount": 65, "from_price": True}}
        ],
        "rooms": {"Family Room (sleeps up to 4 guests)": [120, 165], "Twin": 75},
    }
    result = resolve_listing(row)
    assert result.image and result.prices[-1].category == "base"
    assert result.prices[-1].maximum is None
    assert result.option_ranges == (
        OptionRange("GBP", "night", 120, 165, "room", "Family Room (sleeps up to 4 guests)"),
        OptionRange("GBP", "night", 75, 75, "room", "Twin"),
    )
    specific = resolve_listing(row, price_filter=PriceFilter(category="room"))
    assert specific.price_ranges == (PriceRange("GBP", "night", 75, 165),)


@pytest.mark.parametrize(
    "name, value",
    [
        ("seats", 450),
        ("tickets", 12),
        ("sections", [101, 102]),
        ("tiers", ["101", "102"]),
        ("seating", {"available": True, "capacity": 500}),
        ("seatPrices", {"id": 123, "guests": 5}),
        ("prices", {"category": "upper", "quantity": 7}),
        ("tickets", {"name": "Box", "capacity": 10}),
    ],
)
def test_availability_counts_and_category_ids_are_not_prices(name, value):
    assert not prices({"kind": "event", "currency": "GBP", name: value})


def test_from_price_with_structured_currency_and_range_with_label_separator():
    assert parse_money("From 85", default="USD") == (85, None, "USD", "")
    assert parse_money("Balcony – £35–£45") == (35, 45, "GBP", "Balcony")


def test_nested_ticket_fares_keep_the_parent_seating_position(photo):
    row = {
        "kind": "event",
        "currency": "USD",
        "image": photo,
        "seating_sections": [
            {
                "section": "Floor",
                "offers": [
                    {"name": "Adult", "seat_price": 120},
                    {"name": "Student", "price": 85},
                    {"name": "Service fee", "price": 10},
                ],
            }
        ],
    }
    result = resolve_listing(row)
    assert result.option_ranges == (OptionRange("USD", "ticket", 85, 120, "ticket", "Floor"),)
    assert len(result.prices) == 2


def test_rates_only_when_a_real_amount_and_room_are_supplied():
    data = {
        "kind": "stay",
        "currency": "EUR",
        "rooms": [
            {"name": "Queen", "price": 95},
            {"name": "King", "rate": "€115/night"},
            {"name": "Hotel Suite", "price": "€40 per person"},
            {"name": "Parking", "price": 5},
            {"name": "City Suite", "price": "€90 for 3 nights"},
            {"name": "Spa package", "price": 50},
            {"name": "Single Room", "price": 0},
            {"price": 150},
            {"guests": 3},
        ],
        "quote": {"total_usd_including_fees": 125, "expires_at": "2000-01-01T12:00:00Z"},
    }
    found = prices(data)
    assert [(p.label, p.unit, p.minimum) for p in found] == [
        ("Queen", "room", 95),
        ("King", "night", 115),
    ]


@pytest.mark.parametrize(
    "row,category,unit,amount",
    [
        ({"kind": "esim", "price": {"amount": "9.95", "currency": "EUR"}}, "plan", "plan", 9.95),
        ({"kind": "eat", "menu_items": [{"item": "Rice", "USD": 8}]}, "menu", "item", 8),
        (
            {"kind": "buy", "merchandise": [{"item": "Scarf", "price": 18, "currency": "GBP"}]},
            "merchandise",
            "item",
            18,
        ),
        ({"kind": "drink", "published_price": "Coffee: €3.25"}, "menu", "item", 3.25),
        ({"kind": "see", "visit_price_per_person_usd": 18}, "admission", "person", 18),
        ({"kind": "culture", "published_price": "Free entry"}, "admission", "person", 0),
        ({"kind": "event", "isAccessibleForFree": True}, "ticket", "ticket", 0),
        ({"kind": "event", "currency": "USD", "price": "$20"}, "ticket", "ticket", 20),
        (
            {"eventId": "gig", "currencyCode": "USD", "ticketMinPrice": 29, "ticketMaxPrice": 120},
            "ticket",
            "ticket",
            29,
        ),
        ({"kind": "stay", "price_per_night": 99, "currency": "GBP"}, "base", "night", 99),
    ],
)
def test_shared_across_inventory(row, category, unit, amount):
    (price,) = prices(row)
    assert (price.category, price.unit, price.minimum) == (category, unit, amount)


@pytest.mark.parametrize(
    "row",
    [
        {"fsq_place_id": "x", "price": 3, "currency": "USD"},
        {"price": 120},
        {"price_level": 4},
        {"kind": "stay", "price": "Free"},
        {"kind": "stay", "published_price": "Breakfast €18"},
        {"kind": "event", "prices": []},
        {"kind": "event", "seat_map": PHOTO},
        {"price": "$$"},
        {"estimated_price": 25, "currency": "USD"},
        {"price": 0, "currency": None},
        {"price": "USD 450", "price_type": "estimate"},
        {"min": 9, "max": 12, "currency": "EUR"},
    ],
)
def test_no_price_discards_the_entire_record_without_fetching_the_image(row, web):
    result = resolve_listing({**row, "photos": [PHOTO]})
    assert not result.image and not result.prices and not result.price_ranges
    assert result.rejections[-1].reason == "no_price" and not web[1]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"minimum": 12},
        {"maximum": 120},
        {"minimum": float("nan"), "currency": "USD"},
        {"currency": "XYZ"},
        {"currency": "USD", "minimum": -1},
        {"currency": "USD", "minimum": 2, "maximum": 1},
    ],
)
def test_invalid_filters(kwargs):
    with pytest.raises(ValueError):
        PriceFilter(**kwargs)


def test_rejected_image_and_price_cannot_be_merged_or_consume_limit(photo):
    def candidates():
        yield {"id": "unpriced", "image": photo}
        yield {"id": "priced", "price": "USD 20", "image": b"invalid"}
        yield {"id": "complete", "image": photo, "price": "USD 75"}
        raise AssertionError("must stop at requested number of accepted listings")

    [(record, result)] = verified_listings(candidates(), limit=1)
    assert record["id"] == "complete" and result.image and result.prices[0].minimum == 75
    result = resolve_listing({"price": "USD 20", "image": b"invalid"})
    assert not result.prices and not result.image


def test_command_line_falls_through_datasets_and_filters_options(tmp_path, web, capsys, photo):
    web[0][PHOTO] = photo
    first = tmp_path / "first.jsonl"
    first.write_text('{"id": "unpriced"}\n{"id":"wrong currency", "price":"CHF 39"}\n')
    second = tmp_path / "second.json"
    second.write_text(
        json.dumps(
            [
                {
                    "id": "gig",
                    "currency": "GBP",
                    "seatPrices": {"Pit": 30.75, "VIP": 99},
                    "image": PHOTO,
                },
                {"id": "end", "url": PAGE},
            ]
        )
    )
    main(
        [
            "--dataset",
            str(first),
            "--dataset",
            str(second),
            "--currency",
            "GBP",
            "--option",
            "Pit",
            "--max-price",
            "40",
            "--limit",
            "1",
        ]
    )
    row = json.loads(capsys.readouterr().out)
    assert row["id"] == "gig" and row["accepted"] and web[1] == [PHOTO]
    assert row["prices"][0]["label"] == "Pit"
    assert row["price_ranges"] == [
        {"currency": "GBP", "minimum": 30.75, "maximum": 30.75, "unit": "ticket"}
    ]
