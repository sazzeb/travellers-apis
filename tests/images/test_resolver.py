import base64
import json
from io import BytesIO

import httpx
import pytest
from PIL import Image

from travel.images import ImagePolicy, resolve_image
from travel.images.__main__ import main
from travel.images.sources import dataset_sources
from travel.planning.places import Place

PAGE = "https://venue.example/place"
PHOTO = "https://cdn.example/scene.jpg"


@pytest.mark.parametrize(
    "record",
    [
        {},
        {"source": "no URL"},
        {"website": None, "image": "unavailable"},
        {"images": [None, {}, 1729, {"url": "file:///etc/hosts"}]},
        {"images": [{"url": PHOTO, "fallback": True}]},
        {"photos": ["https://cdn.example/no_image.jpg", "https://cdn.example/%70laceholder.jpg"]},
        {"seat_map": PHOTO, "details": {"venue_details": {"images": [PHOTO]}}},
    ],
)
def test_no_source_never_substitutes_an_image(web, record):
    result = resolve_image(record)
    assert result.image is result.image_url is None
    assert result.rejections[0].reason == "no_source"
    assert web[1] == []


@pytest.mark.parametrize("field", ["image", "photo", "image_bytes", "imageBase64"])
def test_embedded_data_precedes_website(photo, field, web):
    data = base64.b64encode(photo).decode()
    if field == "photo":
        data = "data:image/jpeg;base64," + data
    elif field != "imageBase64":
        data = photo
    result = resolve_image({field: data, "website": PAGE})
    assert result.image and result.origin == "dataset"
    assert result.image_url is None and web[1] == []


def test_place_multiple_photos_verified_in_order_then_website(photo, web):
    routes, requests = web
    bad = "https://cdn.example/broken.jpg"
    blank = "https://cdn.example/file"
    encoded = BytesIO()
    Image.new("RGB", (800, 600), "gray").save(encoded, "PNG")
    routes.update(
        {
            bad: b"not a photo",
            blank: encoded.getvalue(),
            PAGE: f'<meta property="og:image" content="{PHOTO}">',
            PHOTO: photo,
        }
    )
    place = Place(
        id="abc",
        name="Lunch",
        kind="eat",
        lat=20,
        lon=20,
        country="US",
        city="Dallas",
        photos=[bad, blank, bad],
        website=PAGE,
        source="guide",
        attribution="vendor",
    )
    result = resolve_image(place)
    assert result.image and result.origin == "source" and result.page_url == PAGE
    assert result.image_url == PHOTO
    assert [r.reason for r in result.rejections] == ["invalid_image", "flat_or_placeholder"]
    assert requests == [bad, blank, PAGE, PHOTO]
    assert place.photos == [bad, blank]


@pytest.mark.parametrize(
    "record",
    [
        {"main_image_url": PHOTO},
        {"images_urls": f"{PHOTO}, https://cdn.example/other"},
        {"eventImageUrl": PHOTO, "primaryEventUrl": PAGE},
        {"photos": [{"prefix": "https://cdn.example/", "suffix": "/photo.jpg"}]},
        {"properties": {"image_url": PHOTO}},
        {"details": {"photos": [PHOTO]}},
        {"media": {"images": [{"contentUrl": PHOTO}]}},
        {"media": [{"type": "video", "url": PAGE}, {"type": "image", "url": PHOTO}]},
        {
            "photos": [
                {"url": PAGE, "width": 300, "height": 200},
                {"url": PHOTO, "width": 1400, "height": 900},
            ]
        },
    ],
)
def test_provider_formats(record, photo, web):
    routes, requests = web
    expected = "https://cdn.example/original/photo.jpg" if "prefix" in str(record) else PHOTO
    routes[expected] = photo
    result = resolve_image({**record, "website": PAGE})
    assert result.origin == "dataset" and result.image_url == expected
    assert requests == [expected]


def test_guide_uses_only_exact_file_and_not_related_files(web, photo):
    routes, requests = web
    original = "https://commons.wikimedia.org/wiki/File:Aachen_Cathedral.jpg"
    routes[original] = f'<img src="/wrong.jpg"><div id="file"><a href="{PHOTO}"></a></div>'
    routes[PHOTO] = photo
    record = {
        "photos": ["https://commons.wikimedia.org/wiki/Special:FilePath/Aachen%20Cathedral.jpg"],
        "details": {"image": "Aachen Cathedral.jpg"},
        "source": "https://en.wikivoyage.org/wiki/Aachen",
    }
    result = resolve_image(record)
    assert result.origin == "dataset" and result.image_url == PHOTO
    assert requests == [original, PHOTO]
    assert dataset_sources(record).images == (original,)


def test_wikidata_and_osm_metadata():
    def claim(value):
        return {"mainsnak": {"datavalue": {"value": value}}}

    wiki = dataset_sources(
        {
            "claims": {
                "P18": [claim("A.jpg"), {**claim("Old.jpg"), "rank": "deprecated"}],
                "P856": [claim(PAGE)],
            }
        }
    )
    osm = dataset_sources({"tags": {"wikimedia_commons": "File:A.jpg", "contact:website": PAGE}})
    assert wiki == osm
    assert wiki.images == ("https://commons.wikimedia.org/wiki/File:A.jpg",)
    assert wiki.pages == (PAGE,)


def test_ignores_claimed_mime_and_dimensions(web, photo):
    routes, requests = web
    routes[PHOTO] = photo
    routes[PAGE] = httpx.Response(
        200, content=photo, headers={"Content-Type": "application/octet-stream"}
    )
    result = resolve_image(
        {"images": [{"url": PHOTO, "width": 5000, "height": 5000}], "url": PAGE},
        ImagePolicy(1200, 675),
    )
    assert result.image is None and [r.reason for r in result.rejections] == ["too_small"] * 2
    assert requests == [PHOTO, PAGE]


def test_tries_other_sources_and_handles_invalid_base64(web, photo):
    routes, requests = web
    routes[PAGE] = httpx.ConnectTimeout("offline")
    routes[PHOTO] = photo
    result = resolve_image(
        {
            "image": "data:image/png;base64,!!!",
            "website": PAGE,
            "booking_url": PAGE,
            "sources": [PHOTO],
        }
    )
    assert result.image and result.image_url == PHOTO
    assert requests == [PAGE, PHOTO]
    assert [r.reason for r in result.rejections] == ["invalid_base64", "ConnectTimeout"]


@pytest.mark.parametrize(
    "markup",
    [
        '<meta name="twitter:image" content="scene.jpg">',
        '<meta property="og:image:secure_url" content="//cdn.example/scene.jpg">',
        '<link rel="image_src" href="/scene.jpg">',
        '<img data-src="scene.jpg" src="/logo.png">',
        '<picture><source srcset="/scene.jpg 960w, /wrong.jpg 300w"><img src="tiny.jpg"></picture>',
        '<img data-srcset="/wrong.jpg 1x, /scene.jpg 2x">',
        '<img data-original="/scene.jpg">',
        '<img data-lazy="/scene.jpg" src="/smaller.jpg">',
        '<a href="/scene.jpg"><img src="/thumb.jpg"></a>',
        "<div style=\"background-image:url('scene.jpg')\"></div>",
        '<script type="application/ld+json">{"@graph":[{"image":{"contentUrl":"/scene.jpg"}}]}</script>',
        '<script type="application/ld+json">{bad json</script><main><img src="/scene.jpg"></main>',
    ],
)
def test_page_extraction(web, photo, markup):
    routes, requests = web
    routes[PAGE] = '<base href="https://cdn.example/sub/../">' + markup
    routes[PHOTO] = photo
    result = resolve_image({"url": PAGE})
    assert result.image and result.page_url == PAGE
    assert requests == [PAGE, PHOTO]


def test_embedded_page_image_keeps_provenance(web, photo):
    data = base64.b64encode(photo).decode()
    web[0][PAGE] = f'<img src="data:image/jpeg;base64,{data}">'
    result = resolve_image({"website": PAGE})
    assert result.image and result.page_url == PAGE and result.origin == "source"
    assert result.image_url is None and web[1] == [PAGE]


def test_multiple_events_do_not_share_posters(web, photo):
    routes, requests = web
    events = [
        {"@type": "Event", "name": "Concert", "startDate": "2026-05-03", "image": "/wrong.jpg"},
        {"@type": "Event", "name": "Other", "image": "/other.jpg"},
        {"@type": "MusicEvent", "name": "Concert", "startDate": "2026-05-02", "image": [PHOTO]},
    ]
    routes[PAGE] = f'<script type="application/ld+json">{json.dumps(events)}</script>'
    routes[PHOTO] = photo
    record = {"eventName": "Concert", "eventStartLocalDate": "2026-05-02", "primaryEventUrl": PAGE}
    assert resolve_image(record).image_url == PHOTO
    assert resolve_image({**record, "eventName": "Another event"}).image is None
    assert requests == [PAGE, PHOTO, PAGE]


def test_wrong_dated_event_cannot_fall_back_to_poster_with_matching_alt(web):
    web[0][PAGE] = (
        '<title>Concert</title><img src="/bad.jpg" alt="Concert">'
        '<script type="application/ld+json">'
        '{"@type":"Event","name":"Concert","startDate":"2026-05-02"}</script>'
    )
    result = resolve_image(
        {"eventName": "Concert", "eventStartLocalDate": "2026-05-03", "url": PAGE}
    )
    assert not result.image and web[1] == [PAGE]


def test_skips_advertising_and_related_listings_before_full_size_photo(web, photo):
    web[0][PAGE] = (
        '<div class="promo-gallery"><picture><source srcset="/big.png 2x">'
        '<img alt="Shop online now" src="/small.png"></picture></div>'
        '<section class="related-hotels"><img src="/other.jpg"></section>'
        '<img alt="Book your party" src="/sale.jpg">'
        f'<img data-lazy="{PHOTO}" src="/smaller.jpg">'
    )
    web[0][PHOTO] = photo
    assert resolve_image({"url": PAGE}).image_url == PHOTO
    assert web[1] == [PAGE, PHOTO]


@pytest.mark.parametrize(
    "url,markup",
    [
        ("https://en.wikivoyage.org/wiki/Austin", '<title>Austin</title><img src="/downtown.jpg">'),
        (PAGE, '<title>Access denied</title><img src="/gate.jpg">'),
        (
            PAGE,
            '<nav><img src="/nav.jpg"></nav><aside><img src="/sale.jpg"></aside>'
            '<img alt="No photo available" src="/missing.jpg"><img src="/icon.png">'
            '<img width="15" src="/tiny.jpg"><footer><img src="/more.jpg"></footer>',
        ),
        (PAGE, '<script>loadSomeImages()</script><a href="/other">More</a>'),
    ],
)
def test_rejects_non_listing_pages(web, url, markup):
    routes, requests = web
    routes[url] = markup
    result = resolve_image({"name": "Hotel Z", "source": url})
    assert not result.image and result.rejections[0].reason == "no_relevant_images"
    assert requests == [url]


def test_command_line_streams_dataset_and_writes_only_verified_webp(tmp_path, capsys, web, photo):
    web[0][PHOTO] = photo
    rows = [{"id": "b"}, {"id": "a", "url": PHOTO, "price": "EUR 45"}, {"id": "c", "url": PAGE}]
    path = tmp_path / "dataset.json"
    path.write_text(json.dumps(rows))
    target = tmp_path / "verified"
    main(["--dataset", str(path), "--output-dir", str(target), "--limit", "1"])
    yes = json.loads(capsys.readouterr().out)
    assert yes["id"] == "a" and yes["accepted"] and yes["final"]["format"] == "WEBP"
    assert yes["prices"][0]["minimum"] == 45 and web[1] == [PHOTO]
    assert len(list(target.iterdir())) == 1
    with Image.open(yes["file"]) as image:
        image.load()
        assert image.format == "WEBP"
