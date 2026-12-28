import json

import httpx
import pytest

from travel.images import PriceFilter, PriceRange, resolve_listing, verified_listings

PAGE = "https://venue.example/listing"
PHOTO = "https://cdn.example/scene.jpg"
TICKETS = "https://venue.example/tickets"
ROOMS = "https://venue.example/rooms"
SHOW = {"eventName": "Jazz Night", "primaryEventUrl": PAGE, "eventStartLocalDate": "2099-06-10"}


def schema(*nodes):
    return f'<script type="application/ld+json">{json.dumps(list(nodes))}</script>'


def test_missing_price_and_image_use_the_same_matching_event_only_once(web, photo):
    other = {
        "@type": "Event",
        "name": "Dinner",
        "image": "/wrong.jpg",
        "offers": {"price": 9, "priceCurrency": "USD"},
    }
    show = {
        "@type": "MusicEvent",
        "name": "Jazz Night",
        "startDate": "2099-06-10T21:00:00",
        "image": PHOTO,
        "offers": {
            "@type": "AggregateOffer",
            "lowPrice": "25.50",
            "highPrice": "140.00",
            "priceCurrency": "GBP",
            "offers": [
                {"name": "Balcony", "lowPrice": 25.50, "highPrice": 50},
                {"name": "Orchestra", "price": 95},
                {"name": "VIP", "price": 140},
                {"name": "Box", "price": 500, "availability": "https://schema.org/SoldOut"},
            ],
        },
    }
    web[0][PAGE] = schema(other, {**other, "name": "Jazz Night", "startDate": "2099-06-12"}, show)
    web[0][PHOTO] = photo
    resolved = resolve_listing(SHOW)
    assert resolved.image and resolved.image_url == PHOTO and web[1] == [PAGE, PHOTO]
    assert all(p.origin == "source" and p.source_url == PAGE for p in resolved.prices)
    assert [(p.label, p.minimum, p.maximum) for p in resolved.prices] == [
        (None, 25.5, 140),
        ("Balcony", 25.5, 50),
        ("Orchestra", 95, 95),
        ("VIP", 140, 140),
    ]
    assert resolved.price_ranges == (PriceRange("GBP", "ticket", 25.50, 140),)


def test_bad_dataset_prices_use_listed_url_and_follow_only_relevant_price_link(web, photo):
    web[0][PAGE] = (
        "<title>Jazz Night</title><p>Signed merch: £10</p><p>Tickets unavailable</p>"
        '<a href="https://other.example/tickets">Tickets</a>'
        '<a href="/parking">Parking tickets</a><a href="/unrelated">Other shows</a>'
        '<a href="/tickets">Ticket prices</a>'
    )
    web[0][TICKETS] = (
        "<h1>Jazz Night</h1><p>Balcony: £20–£60</p>"
        '<div data-section="Pit" data-currency="GBP" data-price="125"></div>'
        "<p>VIP - sold out £350</p><p>Ticket booking fee £4</p>"
        "<footer><p>VIP £2</p></footer><p hidden>Front row £180</p>"
        '<section class="related"><p>VIP £330</p></section>'
    )
    row = {**SHOW, "image": photo, "priceRanges": [{"currency": "USD", "min": 99, "max": 20}]}
    result = resolve_listing(row)
    assert result.image and result.origin == "dataset"
    assert web[1] == [PAGE, TICKETS]
    assert [(p.label, p.minimum, p.maximum) for p in result.prices] == [
        ("Balcony", 20, 60),
        ("Pit", 125, 125),
    ]
    assert all(p.source_url == TICKETS for p in result.prices)


def test_room_table_numeric_header_ranges_and_no_double_counting(web, photo):
    web[0][PAGE] = '<h1>Hotel Z</h1><a href="/rooms">Rooms and rates</a>'
    web[0][ROOMS] = """
        <title>Hotel Z | Rooms</title>
        <table><tr><th>Room</th><th>EUR per night</th></tr>
        <tr><td>City Suite</td><td>175.50</td></tr>
        <tr><td>Double Room</td><td>90–120</td></tr>
        <tr><td>Dining Room</td><td>15</td></tr></table>
        <article class="room"><h3>Garden King</h3><p class="price">€138/night</p></article>
        <div data-room="Pool Suite" data-room-price="179" data-unit="night" data-currency="EUR"></div>
        <p>Parking €19 per night</p>
        <p>Double Room <del>€150</del> €90</p>
        <p>Breakfast €8</p>"""
    result = resolve_listing({"kind": "stay", "name": "Hotel Z", "website": PAGE, "image": photo})
    assert web[1] == [PAGE, ROOMS] and result.image
    assert [(p.label, p.minimum, p.maximum) for p in result.prices] == [
        ("City Suite", 175.5, 175.5),
        ("Double Room", 90, 120),
        ("Garden King", 138, 138),
        ("Pool Suite", 179, 179),
    ]
    assert result.price_ranges == (PriceRange("EUR", "night", 90, 179),)


def test_room_schema_keeps_room_name_and_ignores_add_ons_and_other_properties(web, photo):
    web[0][PAGE] = schema(
        {"@type": "Hotel", "name": "Other", "offers": {"price": 1, "priceCurrency": "EUR"}},
        {
            "@type": "Hotel",
            "name": "The Inn",
            "containsPlace": [
                {
                    "@type": "HotelRoom",
                    "name": "Silk Suite",
                    "offers": {
                        "name": "Flexible",
                        "priceSpecification": {
                            "price": "165",
                            "priceCurrency": "GBP",
                            "unitText": "per night",
                        },
                    },
                },
                {
                    "@type": "HotelRoom",
                    "name": "Loft",
                    "offers": {"price": 220, "priceCurrency": "GBP", "validThrough": "2001-01-01"},
                },
            ],
            "makesOffer": [
                {
                    "itemOffered": {"@type": "HotelRoom", "name": "Garden Cottage"},
                    "price": 130,
                    "priceCurrency": "GBP",
                },
                {"name": "Parking", "price": 10, "priceCurrency": "GBP"},
            ],
        },
    )
    result = resolve_listing({"kind": "hotel", "name": "The Inn", "image": photo, "website": PAGE})
    assert result.image
    assert [(p.category, p.label, p.unit, p.minimum) for p in result.prices] == [
        ("room", "Silk Suite", "night", 165),
        ("room", "Garden Cottage", "room", 130),
    ]


def test_complete_dataset_wins_and_only_missing_named_room_is_supplemented(web, photo):
    web[0][PAGE] = (
        "<h1>The Inn</h1><p>Double Room: £100/night</p><p>Presidential Suite: £360/night</p>"
    )
    row = {
        "kind": "stay",
        "name": "The Inn",
        "image": photo,
        "website": PAGE,
        "base_price": "From £72",
        "room_types": ["Double Room", "Presidential Suite"],
        "room_rates": {"Double Room": "£91/night"},
    }
    result = resolve_listing(row)
    assert [(p.label, p.minimum, p.origin) for p in result.prices] == [
        (None, 72, "dataset"),
        ("Double Room", 91, "dataset"),
        ("Presidential Suite", 360, "source"),
    ]
    assert web[1] == [PAGE]
    result = resolve_listing(row, price_filter=PriceFilter(option="Double Room"))
    assert result.prices[0].minimum == 91 and web[1] == [PAGE]


def test_aggregate_price_is_not_a_seat_price(web, photo):
    web[0][PAGE] = "<title>Jazz Night</title><p>Balcony £30–45</p><p>VIP £100</p>"
    row = {**SHOW, "image": photo, "price": "£30-100", "sections": ["Balcony", "VIP"]}
    result = resolve_listing(row, price_filter=PriceFilter(option="VIP"))
    assert result.image and web[1] == [PAGE]
    assert [(p.origin, p.minimum, p.maximum) for p in result.prices] == [("source", 100, 100)]


def test_structured_range_and_visible_seating_table_on_one_page(web, photo):
    web[0][PAGE] = (
        "<h1>Jazz Night</h1>"
        + schema(
            {
                "@type": "Event",
                "name": "Jazz Night",
                "offers": {
                    "@type": "AggregateOffer",
                    "lowPrice": "20",
                    "highPrice": "100",
                    "priceCurrency": "GBP",
                },
            }
        )
        + "<table><tr><th>Section</th><th>Ticket price (GBP)</th></tr>"
        "<tr><td>Balcony</td><td>20–40</td></tr><tr><td>VIP</td><td>100</td></tr></table>"
    )
    result = resolve_listing({**SHOW, "image": photo})
    assert [(r.label, r.minimum, r.maximum) for r in result.option_ranges] == [
        ("Balcony", 20, 40),
        ("VIP", 100, 100),
    ]
    assert result.price_ranges == (PriceRange("GBP", "ticket", 20, 100),)


def test_missing_price_in_a_seat_map_uses_only_that_source_section(web, photo):
    web[0][PAGE] = "<h1>Jazz Night</h1><p>VIP £160</p><p>Balcony £65</p>"
    row = {**SHOW, "image": photo, "seat_prices": {"Balcony": None, "VIP": "£125"}}
    result = resolve_listing(row)
    assert [(p.label, p.minimum, p.origin) for p in result.prices] == [
        ("VIP", 125, "dataset"),
        ("Balcony", 65, "source"),
    ]


@pytest.mark.parametrize(
    "markup",
    [
        "<title>Other concert</title><p>VIP £75</p>",
        "<title>Jazz Night</title><p>Tickets from approximately £50</p>",
        '<title>Jazz Night</title><p>Tickets £80</p><time itemprop="startDate" datetime="2099-06-12"></time>',
        "<title>Jazz Night</title><p>Tickets from £100</p>"
        + schema({"@type": "Event", "name": "Jazz Night", "startDate": "2099-06-11"}),
        "<title>Jazz Night</title><p>Tickets £20</p>"
        + schema(
            {
                "@type": "Event",
                "name": "Jazz Night",
                "offers": {
                    "price": 20,
                    "priceCurrency": "GBP",
                    "priceValidUntil": "2000-01-01",
                },
            }
        ),
        "<title>Jazz Night</title><p>Tickets £20</p>"
        + schema(
            {
                "@type": "Event",
                "name": "Jazz Night",
                "eventStatus": "https://schema.org/EventCancelled",
            }
        ),
        "<title>Jazz Night</title><p>Parking ticket £10</p><p>Gift card £50</p><p>Ticket refund £65</p>",
        '<title>Jazz Night</title><div style="display:none"><p>VIP £50</p></div>',
        "<title>Jazz Night</title><p>Seats: 350</p><p>Start time: 20:00</p>",
        "<title>Jazz Night</title><p>Free parking with ticket</p>",
        "<title>Access denied</title><p>VIP £75</p>",
        "<title>Jazz Night</title><nav><p>Balcony £100</p></nav><aside><p>Tickets £4</p></aside>",
    ],
)
def test_no_matching_event_price_means_no_result(markup, web, photo):
    web[0][PAGE] = markup
    result = resolve_listing({**SHOW, "image": photo})
    assert not result.image and not result.prices and web[1] == [PAGE]
    assert result.rejections[-1].reason == "no_price"


@pytest.mark.parametrize("status", ["off_sale", "Cancelled", "Sold Out", "postponed"])
def test_unavailable_event_does_not_get_revived_from_a_website(status, web, photo):
    result = resolve_listing(
        {
            **SHOW,
            "dates": {"status": {"code": status}},
            "currency": "GBP",
            "price": 10,
            "image": photo,
        }
    )
    assert not result.image and result.rejections[0].reason == "unavailable" and not web[1]


def test_menu_items_from_official_source(web, photo):
    web[0][PAGE] = '<title>The Bay</title><a href="/menu">Menu</a>'
    web[0]["https://venue.example/menu"] = (
        "<title>The Bay Menu</title><p>Rice bowl: €10</p><p>Tea: €3</p><p>Delivery fee €4</p>"
    )
    result = resolve_listing({"kind": "eat", "name": "The Bay", "image": photo, "website": PAGE})
    assert [(p.label, p.minimum) for p in result.prices] == [("Rice bowl", 10), ("Tea", 3)]
    assert result.price_ranges == (PriceRange("EUR", "item", 3, 10),)


@pytest.mark.parametrize(
    "fields",
    [
        {"price": 74, "currency": "USD", "estimated": True},
        {"price": 74, "currency": "USD", "priceValidUntil": "2001-01-01"},
        {"price": "$$"},
    ],
)
def test_unusable_amount_does_not_block_a_valid_source_rate(fields, web, photo):
    web[0][PAGE] = "<title>Jazz Night</title><p>Balcony US$65</p>"
    result = resolve_listing({**SHOW, **fields, "image": photo})
    assert result.image and result.prices[0].minimum == 65
    assert result.prices[0].origin == "source"


def test_landing_page_base_and_linked_room_prices_are_both_kept(web, photo):
    web[0][PAGE] = '<h1>Hotel Z</h1><p>Rooms from €75/night</p><a href="/rooms">Rooms</a>'
    web[0][ROOMS] = "<h1>Hotel Z</h1><p>King Room: €120/night</p><p>Loft Suite: €190/night</p>"
    result = resolve_listing({"kind": "stay", "name": "Hotel Z", "image": photo, "url": PAGE})
    assert [(p.category, p.minimum, p.source_url) for p in result.prices] == [
        ("base", 75, PAGE),
        ("room", 120, ROOMS),
        ("room", 190, ROOMS),
    ]
    assert result.prices[0].maximum is None
    assert web[1] == [PAGE, ROOMS]


def test_json_source_keeps_price_and_image_on_same_event(web, photo):
    web[0][PAGE] = httpx.Response(
        200,
        json=[
            {
                "eventId": "wrong",
                "eventName": "Jazz Night",
                "image": "/wrong.jpg",
                "price": "GBP 1",
            },
            {
                "eventId": "007",
                "eventName": "Jazz Night",
                "eventStartLocalDate": "2099-06-10",
                "eventImageUrl": "/scene.jpg",
                "priceRanges": [{"currency": "GBP", "min": 35, "max": 90}],
            },
        ],
    )
    web[0]["https://venue.example/scene.jpg"] = photo
    result = resolve_listing({**SHOW, "id": "tm:007"})
    assert web[1] == [PAGE, "https://venue.example/scene.jpg"]
    assert result.image and result.prices[0].source_url == PAGE and result.origin == "source"
    assert result.price_ranges == (PriceRange("GBP", "ticket", 35, 90),)


def test_unnamed_feed_cannot_supply_a_price_for_an_unrelated_event(web, photo):
    web[0][PAGE] = httpx.Response(200, json={"eventId": "wrong", "price": "USD 50"})
    result = resolve_listing({**SHOW, "id": "tm:123", "image": photo})
    assert not result.image and not result.prices and web[1] == [PAGE]


def test_an_unavailable_first_source_is_not_fetched_twice(web, photo):
    web[0][PAGE] = httpx.Response(404)
    web[0][TICKETS] = f'<title>Jazz Night</title><p>Tickets £20</p><img src="{PHOTO}">'
    web[0][PHOTO] = photo
    result = resolve_listing({**SHOW, "tickets_url": TICKETS})
    assert result.image and web[1] == [PAGE, TICKETS, PHOTO]
    assert result.prices[0].minimum == 20


def test_tries_another_record_after_missing_or_blocked_prices(web, photo):
    web[0][PAGE] = httpx.ConnectTimeout("offline")
    web[0][TICKETS] = "<h1>Jazz Night</h1><p>Check prices at box office</p>"
    web[0]["https://gallery.example/visit"] = "<h1>Gallery</h1><p>Admission: £9</p>"
    rows = [
        {**SHOW, "image": photo, "booking_url": TICKETS},
        {"kind": "stay", "image": photo, "url": "http://127.0.0.1/rooms"},
        {"kind": "see", "name": "Gallery", "url": "https://gallery.example/visit", "image": photo},
    ]
    [(row, result)] = verified_listings(rows, limit=1)
    assert web[1] == [PAGE, TICKETS, "https://gallery.example/visit"]
    assert row["name"] == "Gallery" and result.prices[0].minimum == 9
    assert not result.rejections
