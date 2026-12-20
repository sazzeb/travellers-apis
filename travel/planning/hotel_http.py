"""Small, read-only public-site client for guide contact URLs."""

import ipaddress
import socket
from time import monotonic, sleep
from urllib.parse import urljoin, urlsplit, urldefrag
from urllib.robotparser import RobotFileParser

import httpx

AGENT = "TravelWise"


def domain(url):
    return (urlsplit(url).hostname or "").lower().removeprefix("www.")


def absolute(base, value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        # Guide links sometimes contain invisible line-break hints in hostnames.
        url = urldefrag(
            urljoin(base.replace("\xad", ""), value.strip().replace("\xad", ""))
        ).url
        parsed = urlsplit(url)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or "\\" in url
            or len(url) > 2000
            or parsed.port not in (None, 443 if parsed.scheme == "https" else 80)
        ):
            return None
        host = parsed.hostname.lower().rstrip(".")
        if (
            host.endswith((".local", ".localhost", ".internal"))
            or "." not in host
            or "%" in host
        ):
            return None
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            if host.split(".")[-1].isdigit():
                return None
        else:
            if not address.is_global or address.is_multicast or address.is_reserved:
                return None
        if domain(url) == domain(base) and base.startswith("https://"):
            url = parsed._replace(scheme="https", netloc=parsed.hostname).geturl()
        return str(httpx.URL(url))
    except (ValueError, httpx.InvalidURL):
        return None


def public_address(host, port):
    # Pin the validated address for the connection, including every redirect.
    addresses = [
        ipaddress.ip_address(r[4][0])
        for r in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    ]
    if not addresses or any(
        not a.is_global or a.is_multicast or a.is_reserved for a in addresses
    ):
        raise ValueError("Non-public host")
    return str(min(addresses, key=lambda addr: addr.version))


class Site:
    def __init__(self, url, seconds=18):
        self.domain = domain(url)
        self.page_timeout = 7
        self.end = monotonic() + seconds
        self.robots = {}
        self.last = 0
        self.client = httpx.Client(
            trust_env=False,
            limits=httpx.Limits(max_keepalive_connections=0),
            headers={
                "User-Agent": "TravelWise/1.0 (https://github.com/sazzeb/travellers-apis)",
                "Accept-Language": "en,it;q=0.8,*;q=0.5",
                "Accept-Encoding": "identity",
            },
        )

    def _get(self, url, robots=False):
        if monotonic() >= self.end:
            raise TimeoutError("Site deadline")
        u = httpx.URL(url)
        address = public_address(u.host, 443 if u.scheme == "https" else 80)
        timeout = min(7 if robots else self.page_timeout, self.end - monotonic())
        if timeout <= 0:
            raise TimeoutError("Site deadline")
        with self.client.stream(
            "GET",
            u.copy_with(host=address),
            headers={"Host": u.host},
            extensions={"sni_hostname": u.host},
            timeout=timeout,
        ) as res:
            if res.is_redirect:
                return res.status_code, res.headers.get("location", "")
            if not res.is_success:
                return res.status_code, ""
            mime = res.headers.get("content-type", "").lower()
            if (
                not robots
                and "html" not in mime
                and not (u.path.endswith(".xml") and "xml" in mime)
            ):
                raise ValueError("Not an HTML page")
            data = bytearray()
            for chunk in res.iter_bytes(32768):
                data.extend(chunk)
                if monotonic() > self.end:
                    raise TimeoutError("Site deadline")
                if len(data) > (512000 if robots else 2500000):
                    raise ValueError("Page exceeded fetch limit")
            return 200, bytes(data)

    def get(self, url, robots=False, *, landing=False):
        for _ in range(5):
            if not url or domain(url) != self.domain:
                raise ValueError("Off-site redirect")
            if not robots:
                root = urljoin(url, "/robots.txt")
                if root not in self.robots:
                    rules = RobotFileParser()
                    rules.parse(
                        self.get(root, True)[1].decode("utf-8", "replace").splitlines()
                    )
                    self.robots[root] = rules
                rules = self.robots[root]
                if not rules.can_fetch(AGENT, url):
                    raise ValueError("Disallowed by robots.txt")
                delay = max(0.35, rules.crawl_delay(AGENT) or 0)
                remaining = self.last + delay - monotonic()
                if remaining > 0:
                    if monotonic() + remaining >= self.end:
                        raise TimeoutError("Crawl delay exceeds deadline")
                    sleep(remaining)
                self.last = monotonic()
            status, body = self._get(url, robots)
            if status == 200:
                return url, body
            if robots and status in (404, 410):
                return url, b""
            if status not in (301, 302, 303, 307, 308):
                raise ValueError(
                    f"HTTP {status}" + (" on robots.txt" if robots else "")
                )
            url = absolute(url, body)
            # Only the initial contact URL may move to a new official domain.
            # Start with that domain's robots rules; never follow off-site links
            # from child pages, booking engines or robots redirects.
            if landing and not robots and url and domain(url) != self.domain:
                if not url.startswith("https://"):
                    raise ValueError("Insecure off-site redirect")
                self.domain = domain(url)
                landing = False
        raise ValueError("Too many redirects")
