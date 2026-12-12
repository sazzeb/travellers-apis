"""Translate selected UI labels and free text to evidence checks, never treating unknown as true."""

from dataclasses import dataclass
from datetime import date
import re

from travel.search.geography import normalize
from .builder import Builder


def key(text):
    return normalize(text).replace("_", " ").replace("-", " ").strip()


ALIASES = {
    "local markets": "markets",
    "farmers markets": "markets",
    "unesco heritage": "unesco",
    "beaches": "beach",
    "art galleries": "gallery",
    "concerts": "music",
    "live music": "music",
    "festivals": "festival",
    "nightclubs": "nightlife",
    "tea & coffee": "coffee",
    "cafés": "coffee",
    "malls": "mall",
    "department stores": "department store",
    "bakeries": "bakery",
    "vineyards": "vineyard",
    "morning activities": "morning",
    "step free room": "accessible room",
    "step free": "accessible room",
    "wifi": "wi fi",
    "accessible lodging": "accessible room",
    "verified accessibility": "accessible room",
    "pets": "pet friendly",
    "shopping break": "shopping",
    "rating 4+": "rating",
    "local festivals": "festival",
    "beach escape": "beach",
    "beach time": "beach",
    "spas": "spa",
    "family holiday": "family",
    "nature getaway": "hiking",
    "botanical gardens": "gardens",
    "farmers market": "markets",
    "museum": "museums",
    "shopping mall": "mall",
    "coffee shop": "coffee",
    "hotels": "hotel",
}
GROUPS = {
    "SHOPPING": "buy",
    "CULTURE_HISTORY": "see",
    "FOOD_DRINK": "eat",
    "WELLNESS_RELAXATION": "do",
    "NATURE_OUTDOORS": "do",
    "ACTIVITIES_RECREATION": "do",
    "EVENTS_NIGHTLIFE": "event",
}
WORDS = {
    "hotel": "hotel",
    "villa": "villa",
    "cabin": "cabin",
    "hostel": "hostel",
    "resort": "resort",
    "boutique hotel": "boutique hotel",
    "campsite": "campsite",
    "apartment": "apartment",
    "shopping": "shopping",
    "restaurants?": "restaurant",
    "comedy": "comedy",
    "concerts?": "music",
    "festivals?": "festival",
    "coffee": "coffee",
    "exercise": "exercise",
    "malls?": "mall",
    "pet[ -]friendly": "pet friendly",
    "step[ -]free": "accessible room",
    "spas?": "spa",
}


def canonical(value):
    term = key(value)
    return ALIASES.get(term, term)


@dataclass
class Preferences:
    builder: Builder
    themes: set[str]
    selected: dict[str, set[str]]
    stay_types: set[str]
    facilities: set[str]
    required: set[str]
    excluded: set[str]
    rating: float | None
    strict: bool

    @classmethod
    def from_request(cls, request, trip):
        b = request.builder or Builder()
        labels = {g: {canonical(v) for v in b.labels(g)} for g in b.selections}
        words = {
            tag
            for pat, tag in WORDS.items()
            if re.search(r"\b(?:" + pat + r")\b", request.query, re.I)
        }
        types = {key(v) for v in b.labels("ACCOMMODATION", "Stay type")}
        if not types:
            types = words.intersection(
                WORDS[k]
                for k in (
                    "hotel",
                    "villa",
                    "cabin",
                    "hostel",
                    "resort",
                    "campsite",
                    "apartment",
                    "boutique hotel",
                )
            )
        themes = {canonical(i) for i in trip.interests} | (words - types)
        for group in GROUPS:
            themes.update(labels.get(group, set()))
        themes.update(
            labels.get("TRIP_STYLE", set())
            & {"shopping", "beach", "hiking", "wellness", "family"}
        )
        themes.update(canonical(v) for v in b.labels("SEARCH_RULES", "Preferred"))
        amenities = {
            canonical(v) for v in b.labels("ACCOMMODATION", "Room & facilities")
        }
        amenities.update(
            (themes | labels.get("ACCESSIBILITY", set()))
            & {"accessible room", "pool", "pet friendly"}
        )
        required = {canonical(v) for v in b.labels("SEARCH_RULES", "Must have")}
        if "Verified details only" in b.labels(
            "ACCESSIBILITY"
        ) or "Save as must-have" in b.labels("ACCESSIBILITY"):
            required.update(
                canonical(v) for v in b.labels("ACCESSIBILITY", "Movement & facilities")
            )
            required.update(
                canonical(v)
                for v in b.labels("ACCESSIBILITY", "Sensory & communication")
            )
        required.update(
            canonical(v)
            for v in b.labels("ACCOMMODATION", "Requirements")
            if v != "Unknown price OK"
        )
        if re.search(r"\b(?:need|must|required)\b", request.query, re.I):
            required.update(amenities)
        strict = "Hide for strict filters" in b.labels(
            "SEARCH_RULES"
        ) or "Verified details only" in b.labels("ACCESSIBILITY")
        return cls(
            b,
            themes,
            labels,
            types,
            amenities,
            required,
            {
                canonical(v)
                for v in trip.excluded_interests + b.labels("SEARCH_RULES", "Exclude")
            },
            b.minimum_rating
            if b.minimum_rating is not None
            else (4 if "rating" in required else None),
            strict,
        )


def start_date(request, trip):
    if request.builder and request.builder.start_date:
        return request.builder.start_date
    match = re.search(r"\b(20\d\d-\d\d-\d\d)\b", request.query)
    return date.fromisoformat(match[1]) if match else None
