"""Translate selected UI labels and free text to evidence checks, never treating unknown as true."""

import re
from dataclasses import dataclass
from datetime import date
from functools import cached_property

from travel.search.geography import normalize

from .builder import Builder


def key(text):
    return normalize(text).replace("_", " ").replace("-", " ").strip()


ALIASES = {
    "concert": "music",
    "theater": "theatre",
    "events": "event",
    "exhibition": "exhibitions",
    "convention": "conventions",
    "conference": "conferences",
    "family show": "family shows",
    "community event": "community events",
    "local markets": "markets",
    "farmers markets": "farmers market",
    "unesco heritage": "unesco",
    "beaches": "beach",
    "art galleries": "gallery",
    "concerts": "music",
    "live music": "music",
    "festivals": "festival",
    "nightclubs": "nightlife",
    "tea & coffee": "coffee",
    "cafes": "coffee",
    "cafe": "coffee",
    "nightclub": "nightlife",
    "stadium": "sports venues",
    "sports venue": "sports venues",
    "fine dining restaurant": "fine dining",
    "art gallery": "gallery",
    "national park": "national parks",
    "botanical garden": "botanical gardens",
    "garden": "gardens",
    "theme park": "theme parks",
    "escape room": "escape rooms",
    "pub": "pubs",
    "independent boutique": "independent boutiques",
    "boat tour": "boat tours",
    "thermal bath": "thermal baths",
    "sporting event": "sports",
    "sporting events": "sports",
    "sport": "sports",
    "remote work space": "workspace",
    "reliable wi fi": "wi fi",
    "pay at arrival": "pay at property",
    "malls": "mall",
    "department stores": "department store",
    "bakeries": "bakery",
    "vineyards": "vineyard",
    "morning activities": "morning",
    "step free room": "accessible room",
    "step free main entrance": "step free entrance",
    "no step entrance": "step free entrance",
    "stufenloser eingang": "step free entrance",
    "entree sans marche": "step free entrance",
    "entrada sin escalones": "step free entrance",
    "ingresso senza gradini": "step free entrance",
    "step free access": "step free",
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
    "farmer's market": "farmers market",
    "museum": "museums",
    "shopping mall": "mall",
    "coffee shop": "coffee",
    "hotels": "hotel",
}
EVENT_TYPES = {
    "music",
    "festival",
    "comedy",
    "sports",
    "theatre",
    "conventions",
    "exhibitions",
    "conferences",
    "community events",
    "family shows",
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
CONTROL_SECTIONS = {
    "Purchase budget",
    "Availability rules",
    "Suggested windows",
    "Duration & buffer",
    "Evidence",
    "If a field is missing",
    "Exclude",
    "Time preferences",
    "Pace",
    "Typical duration",
}
KINDS = {
    "SHOPPING": {"buy"},
    "CULTURE_HISTORY": {"see", "do", "event"},
    "FOOD_DRINK": {"eat", "drink", "do", "buy"},
    "WELLNESS_RELAXATION": {"do", "see"},
    "NATURE_OUTDOORS": {"do", "see"},
    "ACTIVITIES_RECREATION": {"do", "see"},
    "EVENTS_NIGHTLIFE": {"event", "drink", "do"},
    "ACCOMMODATION": {"stay"},
}
WORDS = {
    "sporting events?": "sports",
    "recreation": "recreation",
    "fine dining": "fine dining",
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
    dated_interests: set[str]

    @cached_property
    def priorities(self):
        """Keep section identity: an indoor shop isn't an indoor concert."""
        return {
            (group, section, canonical(label))
            for group, sections in self.builder.selections.items()
            if group not in {"BUDGET_CURRENCY", "ACTIVITY_TIMES", "MUST_HAVES_EXCLUSIONS"}
            for section, labels in sections.items()
            if section not in CONTROL_SECTIONS
            for label in labels
            if canonical(label) not in self.excluded
        }

    @cached_property
    def priorities_by_tag(self):
        index = {}
        for item in self.priorities:
            index.setdefault(item[2], []).append(item)
        return index

    @cached_property
    def activity_priorities(self):
        return {t for g, _, t in self.priorities if g in GROUPS}

    def matches(self, place, tags):
        hits = set()
        for tag in tags:
            for group, section, _ in self.priorities_by_tag.get(tag, ()):
                if group in KINDS and place.kind not in KINDS[group]:
                    continue
                if group == "EVENTS_NIGHTLIFE" and place.kind != "event" and tag != "nightlife":
                    continue
                if group == "TRANSPORTATION" and section != "Getting around":
                    continue
                hits.add((group, section, tag))
        return hits

    def interests_at(self, place, tags):
        selected = self.activity_priorities
        scoped = {t for g, _, t in self.matches(place, tags) if g in GROUPS}
        hits = (tags & self.themes) - (selected - scoped)
        return hits if place.kind == "event" else hits - self.dated_interests

    @cached_property
    def discovery_tags(self):
        return self.themes | {
            tag
            for group, _, tag in self.priorities
            if group in GROUPS or group in {"PRACTICAL_NEEDS", "ACCESSIBILITY", "TRIP_STYLE"}
        }

    @property
    def wants_events(self):
        return bool(
            "event" not in self.excluded
            and (
                self.themes & (EVENT_TYPES | {"event"})
                or (self.selected.get("EVENTS_NIGHTLIFE") and "nightlife" not in self.themes)
            )
        )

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
        themes = {
            "accessible room" if i == "step_free" else canonical(i) for i in trip.interests
        } | (words - types)
        for group in GROUPS:
            if group == "EVENTS_NIGHTLIFE":
                themes.update(canonical(v) for v in b.labels(group, "Event type"))
            else:
                themes.update(
                    canonical(v)
                    for section, values in b.selections.get(group, {}).items()
                    if section not in CONTROL_SECTIONS
                    for v in values
                )
        if b.shopping_budget_usd is not None or b.labels("SHOPPING", "Purchase budget"):
            themes.add("shopping")
        themes.update(
            labels.get("TRIP_STYLE", set()) & {"shopping", "beach", "hiking", "wellness", "family"}
        )
        themes.update(canonical(v) for v in b.labels("SEARCH_RULES", "Preferred"))
        amenities = {canonical(v) for v in b.labels("ACCOMMODATION", "Room & facilities")}
        amenities.update(labels.get("TRAVEL_PARTY", set()))
        amenities.update(
            (themes | labels.get("ACCESSIBILITY", set()))
            & {"accessible room", "pool", "pet friendly"}
        )
        amenities.update(
            labels.get("PRACTICAL_NEEDS", set())
            & {
                "pet friendly",
                "wi fi",
                "workspace",
                "luggage storage",
                "free cancellation",
                "pay at property",
            }
        )
        required = {canonical(v) for v in b.labels("SEARCH_RULES", "Must have")}
        verified_access = "Verified access only" in b.labels("SEARCH_RULES")
        if (
            verified_access
            or "Verified details only" in b.labels("ACCESSIBILITY")
            or "Save as must-have" in b.labels("ACCESSIBILITY")
        ):
            required.update(
                canonical(v) for v in b.labels("ACCESSIBILITY", "Movement & facilities")
            )
            required.update(
                canonical(v) for v in b.labels("ACCESSIBILITY", "Sensory & communication")
            )
        required.update(
            canonical(v)
            for v in b.labels("ACCOMMODATION", "Requirements")
            if v != "Unknown price OK"
        )
        if re.search(r"\b(?:need|must|required)\b", request.query, re.I):
            required.update(amenities)
        # Accessibility evidence is scoped to the requested access features,
        # not to unrelated missing prices, room details or attraction hours.
        strict = "Hide for strict filters" in b.labels("SEARCH_RULES")
        excluded = {
            canonical(v) for v in trip.excluded_interests + b.labels("SEARCH_RULES", "Exclude")
        }
        dated = {canonical(v) for v in b.labels("EVENTS_NIGHTLIFE", "Event type")} & EVENT_TYPES
        if re.search(r"\bconcerts?\b", request.query, re.I):
            dated.add("music")
        if "sports" in themes:
            dated.add("sports")
        return cls(
            b,
            themes - excluded,
            labels,
            types,
            amenities,
            required,
            excluded,
            b.minimum_rating
            if b.minimum_rating is not None
            else (4 if "rating" in required else None),
            strict,
            dated - excluded,
        )


def start_date(request, trip):
    if request.builder and request.builder.start_date:
        return request.builder.start_date
    match = re.search(r"\b(20\d\d-\d\d-\d\d)\b", request.query)
    return date.fromisoformat(match[1]) if match else None
