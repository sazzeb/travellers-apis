import socket
from io import BytesIO

import httpx
import numpy as np
import pytest
from PIL import Image


@pytest.fixture(scope="session")
def scene():
    # Deterministic multiscale colour and texture, with both smooth and detailed areas.
    rng = np.random.default_rng(27)
    layers = []
    for width in (12, 72, 300):
        pixels = rng.integers(0, 256, (width * 3 // 5, width, 3), dtype=np.uint8)
        layers.append(Image.fromarray(pixels).resize((960, 576), Image.Resampling.BICUBIC))
    return Image.blend(Image.blend(layers[0], layers[1], 0.35), layers[2], 0.22)


@pytest.fixture(scope="session")
def photo(scene):
    buf = BytesIO()
    scene.save(buf, "JPEG", quality=92)
    return buf.getvalue()


@pytest.fixture
def web(monkeypatch):
    routes = {}
    requests = []

    def send(self, request):
        host = request.headers["host"]
        assert request.url.host == "93.184.216.34"
        assert request.extensions["sni_hostname"] == host
        assert request.method == "GET"
        assert "cookie" not in request.headers
        url = str(request.url.copy_with(host=host))
        if request.url.path == "/robots.txt" and url not in routes:
            return httpx.Response(404)
        requests.append(url)
        response = routes[url]
        if isinstance(response, Exception):
            raise response
        if isinstance(response, httpx.Response):
            return response
        if isinstance(response, str):
            return httpx.Response(200, html=response)
        return httpx.Response(200, content=response, headers={"content-type": "image/jpeg"})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda *a, **kw: [(0, 0, 0, "", ("93.184.216.34", 443))]
    )
    monkeypatch.setattr("travel.images.fetch.sleep", lambda delay: None)
    return routes, requests
