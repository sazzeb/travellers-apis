"""Bounded, read-only access to dataset URLs, redirects and public image hosts."""

from dataclasses import dataclass
from time import monotonic, sleep
from urllib.parse import urljoin
from urllib.robotparser import RobotFileParser

import httpx

from travel.planning.hotel_http import AGENT, absolute, public_address

from .quality import MAX_BYTES

PAGE_LIMIT = 2_500_000
ROBOTS_LIMIT = 512_000
HTML = {"text/html", "application/xhtml+xml"}
JSON = {"application/json", "application/ld+json"}


@dataclass(frozen=True)
class Resource:
    url: str
    data: bytes
    html: bool = False
    structured: bool = False


class PublicFetcher:
    def __init__(self, seconds: float = 25):
        self.deadline = monotonic() + seconds
        self.remaining = 3 * MAX_BYTES
        self.reserve_for_pages = False
        self.rules: dict[str, RobotFileParser] = {}
        self.next_request: dict[str, float] = {}
        self._client = None

    @property
    def client(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(
                trust_env=False,
                follow_redirects=False,
                limits=httpx.Limits(max_keepalive_connections=0),
                headers={
                    "User-Agent": f"{AGENT}/1.0 (https://github.com/sazzeb/travellers-apis)",
                    "Accept-Encoding": "identity",
                },
            )
        return self._client

    def close(self):
        if self._client is not None:
            self._client.close()

    @property
    def _available(self):
        return self.remaining - (MAX_BYTES if self.reserve_for_pages else 0)

    def _time_left(self):
        seconds = self.deadline - monotonic() - (8 if self.reserve_for_pages else 0)
        if seconds <= 0 or self._available <= 0:
            raise TimeoutError("fetch_budget")
        return seconds

    def _allowed(self, url: str):
        root = urljoin(url, "/robots.txt")
        if root not in self.rules:
            data = self.get(root, robots=True).data
            rules = RobotFileParser()
            rules.parse(data.decode("utf-8", "replace").splitlines())
            self.rules[root] = rules
        rules = self.rules[root]
        if not rules.can_fetch(AGENT, url):
            raise ValueError("robots_disallowed")
        delay = self.next_request.get(root, 0) - monotonic()
        if delay > 0:
            if delay >= self._time_left():
                raise TimeoutError("crawl_delay")
            sleep(delay)
        self.next_request[root] = monotonic() + max(0.35, rules.crawl_delay(AGENT) or 0)

    def get(self, url: str, *, robots: bool = False) -> Resource:
        seen = set()
        for _ in range(5):
            self._time_left()
            url = absolute("", url)
            if not url or url in seen:
                raise ValueError("invalid_url_or_redirect")
            seen.add(url)
            if not robots:
                self._allowed(url)
            # Resolve every hop, then connect to that IP, not a second DNS answer.
            target = httpx.URL(url)
            host = target.raw_host.decode("ascii")
            ip = public_address(host, 443 if target.scheme == "https" else 80)
            self.client.cookies.clear()
            with self.client.stream(
                "GET",
                target.copy_with(host=ip),
                headers={"Host": host},
                extensions={"sni_hostname": host},
                timeout=min(5.0, self._time_left()),
            ) as response:
                if response.status_code in (301, 302, 303, 307, 308):
                    dest = absolute(url, response.headers.get("location"))
                    if not dest or (target.scheme == "https" and not dest.startswith("https://")):
                        raise ValueError("unsafe_redirect")
                    url = dest
                    continue
                if robots and response.status_code in (404, 410):
                    return Resource(url, b"")
                if response.status_code != 200:
                    raise ValueError(f"http_{response.status_code}")
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise ValueError("unexpected_encoding")
                mime = response.headers.get("content-type", "").partition(";")[0].strip().lower()
                html = mime in HTML
                structured = mime in JSON
                if (
                    not robots
                    and not html
                    and not structured
                    and not mime.startswith("image/")
                    and mime not in ("", "application/octet-stream")
                ):
                    raise ValueError("unsupported_content")
                limit = ROBOTS_LIMIT if robots else PAGE_LIMIT if html or structured else MAX_BYTES
                limit = min(limit, self._available)
                if int(response.headers.get("content-length", 0)) > limit:
                    raise ValueError("response_too_large")
                data = bytearray()
                for chunk in response.iter_bytes():
                    self._time_left()
                    self.remaining -= len(chunk)
                    if len(data) + len(chunk) > limit:
                        raise ValueError("response_too_large")
                    data.extend(chunk)
                return Resource(url, bytes(data), html, structured)
        raise ValueError("too_many_redirects")
