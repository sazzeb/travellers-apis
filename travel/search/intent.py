"""Extract common travel constraints; explicit API fields override the text interpretation."""
import calendar
import re
from datetime import date
from typing import Literal
from functools import lru_cache

import geonamescache
from pydantic import BaseModel, ConfigDict, Field

from .geography import find_city, gazetteer, normalize
from travel.planning.builder import Builder

NUMBERS = dict(zip("one two three four five six seven eight nine ten eleven twelve".split(), range(1, 13)))
SOUTHERN_EUROPE = "AL AD BA HR GI GR IT MT ME MK PT SM RS SI ES VA".split()
INTERESTS = {
    "unesco": r"unesco|world heritage", "beach": r"beach|swimming at sea",
    "markets": r"markets?", "walkable": r"walkable|walking neighborhoods?",
    "hiking": r"hiking|hike|trails?", "quiet": r"quiet|peaceful|tranquil",
    "music": r"concerts?|live music", "nightlife": r"nightlife",
    "kayaking": r"kayak(?:ing)?|paddling", "pool": r"pool",
    "step_free": r"step[- ]free|wheelchair|accessible (?:room|hotel)",
    "short_walks": r"short distances|limited mobility", "museums": r"museums?",
}


class Origin(BaseModel):
    model_config = ConfigDict(extra="forbid")
    city: str = Field(min_length=1, max_length=100)
    travelers: int = Field(ge=1, le=100)


class Constraints(BaseModel):
    model_config = ConfigDict(extra="forbid")
    travelers: int = Field(default=1, ge=1, le=100)
    nights: int = Field(default=2, ge=0, le=60)
    month: int | None = Field(default=None, ge=1, le=12)
    year: int | None = Field(default=None, ge=2000, le=2100)
    mode: Literal["fly", "drive", "unspecified"] = "unspecified"
    origins: list[Origin] = Field(default_factory=list, max_length=10)
    countries: list[str] = Field(default_factory=list, max_length=250)
    us_states: list[str] = Field(default_factory=list, max_length=51)
    destination: str | None = Field(default=None, max_length=120)
    drive_hours: float | None = Field(default=None, gt=0, le=48)
    total_budget_usd: float | None = Field(default=None, gt=0, le=1e8)
    per_person_budget_usd: float | None = Field(default=None, gt=0, le=1e7)
    hotel_cap_usd: float | None = Field(default=None, gt=0, le=1e5)
    domestic_flight_usd: float = Field(default=350, gt=0, le=1e5)
    international_flight_usd: float = Field(default=900, gt=0, le=1e5)
    budget_scope: Literal["whole_trip", "transport_and_stay"] = "whole_trip"
    room_nightly_usd: float = Field(default=140, gt=0, le=1e5)
    shared_unit_nightly_usd: float = Field(default=300, gt=0, le=1e5)
    meals_daily_usd: float = Field(default=45, ge=0, le=1e4)
    activities_daily_usd: float = Field(default=20, ge=0, le=1e4)
    rooms: int | None = Field(default=None, ge=1, le=100)
    interests: list[str] = Field(default_factory=list, max_length=30)
    excluded_interests: list[str] = Field(default_factory=list, max_length=30)
    child_ages: list[int] = Field(default_factory=list)
    mornings_only: bool = False
    beach_day: bool = False
    rainy_day: bool = False
    shared_stay: bool = False

    def consistent(self):
        if self.origins and sum(o.travelers for o in self.origins) != self.travelers:
            raise ValueError("Origin group sizes must sum to travelers")
        if any(not find_city(o.city) for o in self.origins):
            raise ValueError("Unknown departure city; use a city name, or City, ST in the US")
        if self.drive_hours and (self.mode != "drive" or not self.origins):
            raise ValueError("A drive-time limit requires driving mode and a departure city")
        if any(c not in gazetteer()[1] for c in self.countries):
            raise ValueError("Use ISO two-letter country codes")
        if any(s not in state_names().values() for s in self.us_states):
            raise ValueError("Use US postal abbreviations for states")
        return self


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    query: str = Field(default="", max_length=3000)
    builder: Builder | None = None
    constraints: Constraints | None = None
    limit: int | None = Field(default=None, ge=1, le=10)
    live_data: bool = True


def city_prefix(words):
    tokens = re.findall(r"[\w'-]+", words.split(",")[0])[:5]
    for length in range(len(tokens), 0, -1):
        name = " ".join(tokens[:length])
        if city := find_city(name):
            return city
    return None


@lru_cache(maxsize=1)
def state_names():
    return {normalize(row["name"]): code for code, row in geonamescache.GeonamesCache().get_us_states().items()}


def destination_constraints(q, origins):
    countries = gazetteer()[1]
    named = {normalize(c["name"]): code for code, c in countries.items()}
    areas = [code for name, code in named.items() if re.search(r"\b" + re.escape(name) + r"\b", q)]
    if "southern europe" in q:
        areas = SOUTHERN_EUROPE
    elif not areas:
        for name, continent in [("europe", "EU"), ("asia", "AS"), ("africa", "AF"),
                                ("south america", "SA"), ("north america", "NA"), ("oceania", "OC")]:
            if name in q:
                areas = [code for code, c in countries.items() if c["continentcode"] == continent]
                break
    result = {"countries": areas}
    for m in re.finditer(r"(?:\b(?:in|near|visit|to)\s+|^)", q):
        phrase = q[m.end():]
        state = next((code for name, code in state_names().items()
                      if re.match(re.escape(name) + r"\b", phrase)), None)
        if state and not areas:
            result.update(countries=["US"], us_states=[state])
            break
        city = city_prefix(phrase)
        if city and city.market not in {o.city for o in origins} and normalize(city.name) not in named:
            if len(areas) == 1:
                city = find_city(f"{city.name}, {areas[0]}") or city
            result["destination"] = city.market if city.country == "US" else f"{city.name}, {city.country}"
            break
    return result


def interpret(request):
    q = normalize(request.query)
    q = re.sub(r"\b(" + "|".join(NUMBERS) + r")\b", lambda m: str(NUMBERS[m[1]]), q)
    q = re.sub(r"(?<=\d)-(?=hour|night|year)", " ", q)
    parsed = {}
    def capture(key, pattern):
        if m := re.search(pattern, q):
            parsed[key] = int(m[1])

    capture("nights", r"(\d+)\s+nights?\b")
    if "nights" not in parsed and (days := re.search(r"(\d+)[ -]days?\b", q)):
        parsed["nights"] = int(days[1]) - 1
    capture("drive_hours", r"(\d+)\s+hours?\s+(?:drive|of|driving)")
    capture("travelers", r"(\d+)\s+(?:adults?|friends|people|travelers)\b")
    ages = [int(n) for n in re.findall(r"(\d+)[ -]year[ -]old", q)]
    if ages:
        parsed["child_ages"] = ages
        parsed["travelers"] = parsed.get("travelers", 0) + len(ages)
    if re.search(r"\ba grandparent\b", q):
        parsed["travelers"] = parsed.get("travelers", 0) + 1
    if re.search(r"\b(driv\w*|road trip)\b", q):
        parsed["mode"] = "drive"
    elif re.search(r"\b(fly\w*|flights?)\b", q):
        parsed["mode"] = "fly"
    origins = []
    for m in re.finditer(r"(?:(\d+)\s+(?:of us\s+)?(?:are\s+)?(?:flying\s+)?)?(?:from|drive of)\s+", q):
        city = city_prefix(q[m.end():])
        if city and not any(o.city == city.market for o in origins):
            origins.append(Origin(city=city.market, travelers=int(m[1] or parsed.get("travelers", 1))))
    parsed["origins"] = origins
    if origins and "travelers" not in parsed:
        parsed["travelers"] = sum(o.travelers for o in origins)
    for m in re.finditer(r"\$\s*([\d,]+(?:\.\d+)?)", q):
        tail = q[m.end():m.end()+25]
        key = "total_budget_usd"
        if re.match(r"\s*(?:per person|each|/person)", tail):
            key = "per_person_budget_usd"
        elif re.match(r"\s*(?:a night|per night|/night|nightly)", tail):
            key = "hotel_cap_usd"
        parsed[key] = float(m[1].replace(",", ""))
    for i in range(1, 13):
        if m := re.search(r"\b(?:" + calendar.month_name[i].lower() + "|" + calendar.month_abbr[i].lower() + r")\b(?:\s+(20\d\d))?", q):
            parsed["month"] = i
            parsed["year"] = int(m[1]) if m[1] else date.today().year + (i < date.today().month)
            break
    parsed.update(destination_constraints(q, origins))
    excluded = [k for k, v in INTERESTS.items() if re.search(r"\b(?:no|avoid|without)\s+(?:" + v + r")\b", q)]
    parsed.update(interests=[k for k, v in INTERESTS.items() if k not in excluded and re.search(r"\b(?:" + v + r")\b", q)],
                  excluded_interests=excluded,
                  mornings_only=bool(re.search(r"only (?:in the )?mornings?|mornings? only|afternoons? open|open afternoons?|naps", q)),
                  beach_day=bool(re.search(r"\bbeach day\b|\bday at the beach\b", q)) and "beach" not in excluded,
                  rainy_day=bool(re.search(r"rainy[ -]day", q)),
                  shared_stay="shared stay" in q)
    if "shared stay" in q and "including flights" in q and "meals" not in q:
        parsed["budget_scope"] = "transport_and_stay"
    if request.constraints:
        parsed.update(request.constraints.model_dump(exclude_unset=True))
    if request.builder:
        parsed.update(request.builder.overrides())
        if len(origins) == 1 and not (request.constraints and "origins" in request.constraints.model_fields_set):
            parsed["origins"] = [Origin(city=origins[0].city, travelers=parsed.get("travelers", 1))]
    if not (request.builder and request.builder.start_date):
        iso_dates = [date.fromisoformat(v) for v in re.findall(r"\b20\d\d-\d\d-\d\d\b", q)]
        if iso_dates:
            parsed.update(month=iso_dates[0].month, year=iso_dates[0].year)
        if len(iso_dates)==2 and not (request.builder and request.builder.days):
            parsed["nights"] = (iso_dates[1]-iso_dates[0]).days
    if not q.strip() and not (request.builder or request.constraints):
        raise ValueError("Provide a query, builder or constraints")
    if parsed.get("month") and not parsed.get("year"):
        parsed["year"] = date.today().year + (parsed["month"] < date.today().month)
    count = re.search(r"\b(?:compare|show|suggest|recommend|top)\s+(\d+)\s+(?:destinations?|places?|options?|cities|trips?|getaways?|recommendations?)\b", q)
    limit = request.limit or (max(1, min(10, int(count[1]))) if count else 10)
    return Constraints.model_validate(parsed).consistent(), limit
