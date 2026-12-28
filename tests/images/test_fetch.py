import socket

import httpx
import pytest

from travel.images import resolve_image
from travel.images.fetch import PublicFetcher
from travel.images.quality import MAX_BYTES

PAGE = "https://venue.example/place"


@pytest.mark.parametrize(
    "url",
    [
        "file:///tmp/example.jpg",
        "javascript:alert(1)",
        "http://127.0.0.1/p",
        "http://[::1]/p",
        "https://169.254.169.254/p",
        "https://192.168.1.12/p",
        "https://user:secret@venue.example/p",
        "https://localhost/p",
        "https://venue.example:8443/",
        "http://[broken",
        "https://venue.example\\@example.net",
        "http://[ff02::1]/p",
    ],
)
def test_untrusted_urls_are_not_requested(web, url):
    assert resolve_image({"image": url, "url": url}).image is None
    assert web[1] == []


def test_mixed_public_and_private_dns_is_rejected(web, monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **kw: [(0, 0, 0, "", ("93.184.216.34", 443)), (0, 0, 0, "", ("10.0.0.1", 443))],
    )
    result = resolve_image({"url": PAGE})
    assert not result.image and result.rejections[0].reason == "Non-public host"
    assert not web[1]


@pytest.mark.parametrize("location", ["http://127.0.0.1/p", "http://other.example/p", PAGE])
def test_blocks_private_downgrade_or_loop_redirects(web, location):
    web[0][PAGE] = httpx.Response(302, headers={"Location": location})
    assert resolve_image({"url": PAGE}).image is None
    assert web[1] == [PAGE]


def test_resolves_relative_media_against_final_url_without_cookies(web, photo):
    routes, requests = web
    dest = "https://www.venue.example/guide/page"
    image = "https://www.venue.example/guide/city.jpg"
    routes[PAGE] = httpx.Response(301, headers={"Location": dest, "Set-Cookie": "id=test"})
    routes[dest] = '<img src="city.jpg">'
    routes[image] = photo
    result = resolve_image({"website": PAGE})
    assert result.image_url == image and result.page_url == dest
    assert requests == [PAGE, dest, image]


def test_respects_robots_even_on_redirect(web):
    routes, requests = web
    target = "https://cdn.example/private"
    robots = "https://cdn.example/robots.txt"
    routes[PAGE] = httpx.Response(302, headers={"Location": target})
    routes[robots] = httpx.Response(200, text="User-agent: *\nDisallow: /private")
    result = resolve_image({"url": PAGE})
    assert result.image is None and result.rejections[0].reason == "robots_disallowed"
    assert requests == [PAGE, robots]


@pytest.mark.parametrize(
    "status,headers,reason",
    [
        (404, {}, "http_404"),
        (206, {}, "http_206"),
        (200, {"content-type": "application/pdf"}, "unsupported_content"),
        (200, {"content-encoding": "some-codec"}, "unexpected_encoding"),
        (200, {"content-length": str(MAX_BYTES + 1)}, "response_too_large"),
    ],
)
def test_response_limits(web, status, headers, reason):
    web[0][PAGE] = httpx.Response(status, headers=headers)
    result = resolve_image({"url": PAGE})
    assert result.image is None and result.rejections[0].reason == reason


def test_stream_limit_without_content_length(web, monkeypatch):
    monkeypatch.setattr("travel.images.fetch.MAX_BYTES", 1024)
    web[0][PAGE] = httpx.Response(200, stream=httpx.ByteStream(b"x" * 1025))
    assert resolve_image({"image": PAGE}).rejections[0].reason == "response_too_large"


def test_expired_deadline_prevents_network_calls(web):
    fetcher = PublicFetcher(seconds=0)
    try:
        with pytest.raises(TimeoutError):
            fetcher.get(PAGE)
        assert not web[1]
    finally:
        fetcher.close()


def test_stale_gallery_leaves_time_for_the_official_website(web, photo, monkeypatch):
    now = [0]
    monkeypatch.setattr("travel.images.fetch.monotonic", lambda: now[0])
    original = httpx.HTTPTransport.handle_request

    def slow(self, request):
        if request.url.path == "/stale":
            now[0] += 18
            raise httpx.ReadTimeout("slow provider")
        return original(self, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", slow)
    web[0][PAGE] = photo
    result = resolve_image(
        {"photos": ["https://cdn.example/stale", "https://cdn.example/second"], "website": PAGE}
    )
    assert result.image and web[1] == [PAGE]
