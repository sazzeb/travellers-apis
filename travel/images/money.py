"""Published price bounds. Never convert currencies or turn a starting price into a ceiling."""

import math
import re
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from geonamescache import GeonamesCache

from travel.planning.listing_html import CURRENCY, key
from travel.planning.venue_html import FREE

ISO_CODES = {
    row["currencycode"]
    for row in GeonamesCache().get_countries().values()
    if re.fullmatch("[A-Z]{3}", row["currencycode"])
}
SYMBOLS = {
    "€": "EUR",
    "£": "GBP",
    "US$": "USD",
    "₹": "INR",
    "A$": "AUD",
    "AU$": "AUD",
    "C$": "CAD",
    "CA$": "CAD",
    "S$": "SGD",
    "HK$": "HKD",
    "NZ$": "NZD",
    "R$": "BRL",
    "AR$": "ARS",
    "EC$": "XCD",
    "₩": "KRW",
    "₱": "PHP",
    "฿": "THB",
}
LOCAL = {
    "$": {"US": "USD", "CA": "CAD", "AU": "AUD", "NZ": "NZD", "SG": "SGD", "HK": "HKD"},
    "KR": {"DK": "DKK", "NO": "NOK", "SE": "SEK", "IS": "ISK"},
    "¥": {"CN": "CNY", "JP": "JPY"},
    "DIRHAM": {"AE": "AED", "MA": "MAD"},
    "DIRHAMS": {"AE": "AED", "MA": "MAD"},
    "QR": {"QA": "QAR"},
}
# Other currency codes must be uppercase in prose ("all" and "try" are also words).
CODES = "|".join(
    [
        CURRENCY,
        *(re.escape(s) for s in (*SYMBOLS, *LOCAL)),
        "(?-i:" + "|".join(sorted(ISO_CODES)) + ")",
    ]
)
CODE_TOKEN = re.compile(rf"(?<!\w)(?:{CODES})(?!\w)", re.I)
NUMBER = r"\d{1,9}(?:[.,]\d{3}){0,2}(?:[.,]\d{1,2})?"
MONEY = re.compile(
    rf"(?<![\w.,+–—-])(?:(?P<before>{CODES})\s*)?(?P<low>{NUMBER})"
    rf"(?:\s*(?P<middle>{CODES})(?!\w|\s*\d))?"
    rf"(?:\s*(?:[-–—]|to)\s*(?:(?P<second>{CODES})\s*)?(?P<high>{NUMBER})"
    rf"(?:\s*(?P<after>{CODES})(?!\w))?)?(?P<plus>\+)?(?![\w.,]\d|\w)",
    re.I,
)
STARTING = re.compile(r"\b(?:from|starting at|starts? at|as low as|desde|ab|à partir de)\b", re.I)
EXCLUDE = re.compile(
    r"\b(?:estimate[ds]?|approx(?:imately)?|average|avg|around|about|roughly|suggested|budget|typical|discount|"
    r"save|donation|deposit|parking|fee[s]? only|service fee|booking fee|surcharge|"
    r"credit|voucher|gift card|shipping|sold out|unavailable|cancelled|canceled|"
    r"cashback|tax only|refund|supplement|upgrade|insurance|contact us|up to(?! \d+ (?:guests?|people|adults?))|"
    r"price on request|starting soon|membership|donate|savings?)\b|[%~≈]|\bwas\b",
    re.I,
)


@dataclass(frozen=True)
class StayTerms:
    checkin: str
    checkout: str
    rooms: int
    expires_at: str


@dataclass(frozen=True)
class Price:
    category: str
    label: str | None
    currency: str | None
    minimum: float
    maximum: float | None
    unit: str
    origin: str
    source_url: str | None
    guests: int | None = None
    stay: StayTerms | None = None


@dataclass(frozen=True)
class PriceRange:
    currency: str | None
    unit: str
    minimum: float
    maximum: float | None


@dataclass(frozen=True)
class OptionRange(PriceRange):
    category: str
    label: str


def price_ranges(prices: tuple[Price, ...], *, by_option=False) -> tuple[PriceRange, ...]:
    groups = defaultdict(list)
    for price in prices:
        if by_option and not price.label:
            continue
        identity = (price.category, key(price.label)) if by_option else ()
        groups[price.currency, price.unit, identity].append(price)
    result = []
    for (code, unit, _), group in groups.items():
        high = None if any(p.maximum is None for p in group) else max(p.maximum for p in group)
        bounds = code, unit, min(p.minimum for p in group), high
        if by_option:
            result.append(OptionRange(*bounds, group[0].category, group[0].label))
        else:
            result.append(PriceRange(*bounds))
    return tuple(result)


@dataclass(frozen=True)
class PriceFilter:
    currency: str | None = None
    minimum: float | None = None
    maximum: float | None = None
    option: str | None = None
    unit: str | None = None
    category: str | None = None

    def __post_init__(self):
        amounts = [v for v in (self.minimum, self.maximum) if v is not None]
        if amounts and not self.currency:
            raise ValueError("Specify a currency for a price filter")
        if self.currency and self.currency.upper() not in ISO_CODES:
            raise ValueError("Specify an ISO currency code")
        if any(
            isinstance(v, bool) or not math.isfinite(v) or v < 0 for v in amounts
        ) or amounts != sorted(amounts):
            raise ValueError("Invalid price range")

    def matches(self, price: Price) -> bool:
        # Intersect published intervals without inventing prices at the filter boundaries.
        return (
            (not self.currency or self.currency.upper() == price.currency)
            and (not self.unit or self.unit == price.unit)
            and (not self.category or self.category == price.category)
            and (not self.option or key(self.option) == key(price.label or ""))
            and (self.maximum is None or price.minimum <= self.maximum)
            and (
                self.minimum is None
                or (price.maximum if price.maximum is not None else price.minimum) >= self.minimum
            )
        )


def currency(value, country="", default=None):
    if not isinstance(value, str):
        return None
    code = value.strip().upper()
    if code in LOCAL:
        if default in LOCAL[code].values():
            return default
        return LOCAL[code].get(country)
    return SYMBOLS.get(code, code if code in ISO_CODES else None)


def amount(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        return None
    if isinstance(value, str):
        text = value.strip()
        if not re.fullmatch(NUMBER, text):
            return None
        if not re.fullmatch(
            r"\d+(?:[.,]\d{1,2})?|\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?",
            text,
        ):
            return None
        parts = re.split("[.,]", text)
        fraction = parts.pop() if len(parts) > 1 and len(parts[-1]) <= 2 else "0"
        value = Decimal("".join(parts) + "." + fraction)
    if isinstance(value, Decimal) and not value.is_finite():
        return None
    if not 0 <= value <= 1_000_000_000:
        return None
    return float(value)


def parse_money(text, country="", default=None):
    """Return one unambiguous amount/range and the surrounding label, or None."""
    text = " ".join(text.split()).strip(" .")
    if len(text) > 240 or EXCLUDE.search(text) or re.search(r"\d\s+\d", text):
        return None
    if FREE.fullmatch(text):
        return 0.0, 0.0, default, ""
    # Explicit denominations such as CAD $40 take precedence over the location.
    text = re.sub(r"\b(USD|CAD|AUD|SGD|HKD|NZD)\s*\$", r"\1 ", text, flags=re.I)
    matches = []
    for hit in MONEY.finditer(text):
        codes = [hit[k] for k in ("before", "middle", "second", "after") if hit[k]]
        if not codes and not (
            default
            and hit.end() == len(text)
            and (not hit.start() or STARTING.fullmatch(text[: hit.start()].strip()))
        ):
            continue
        resolved = {currency(code, country, default) for code in codes}
        if default:
            resolved.add(default)
        if len(resolved) != 1 or None in resolved:
            return None
        low = amount(hit["low"])
        high = amount(hit["high"]) if hit["high"] else low
        if low is None or high is None or high < low:
            return None
        left, right = text[: hit.start()].strip(), text[hit.end() :].strip()
        # A separator after a label is not the sign on a negative amount.
        left = re.sub(r"(?<=[^\W\d_])\s+[-–—]$", "", left)
        if (
            left.endswith(("-", "–", "—", "+", "−"))
            or right.startswith(("-", "–", "—", "+"))
            or re.match(r"^(?:to\b|[/+]\s*\d+\s*(?:$|[€£$]))", right, re.I)
            or re.search(r"(?:\d\s*/|[€£$])$", left)
            or CODE_TOKEN.search(left)
            or CODE_TOKEN.search(right)
        ):
            return None
        if re.fullmatch(r"(?:and up|and above|upwards?)", right, re.I):
            right = ""
            high = None
        if not hit["high"] and (STARTING.search(left) or hit["plus"]):
            high = None
        label = STARTING.sub("", left).strip(" :") or right.strip(" :()/")
        matches.append((low, high, resolved.pop(), label))
    return matches[0] if len(matches) == 1 else None
