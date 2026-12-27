"""Filter and rank eligible venues before scheduling any stops."""

import re
from urllib.parse import urlsplit

from travel.search.geography import normalize

from .experience import themes, visit_price
from .places import DINING
from .preferences import EVENT_TYPES, GROUPS, canonical

MENU_DIETS = {
    "VeganDiet": {"vegan", "vegetarian"},
    "VegetarianDiet": {"vegetarian"},
    "GlutenFreeDiet": {"gluten free"},
    "HalalDiet": {"halal"},
    "KosherDiet": {"kosher"},
}


def menu_matches(items, required):
    """One named dish must meet the entire request. Never pool separate dishes."""
    for item in items:
        if not (item.get("name") or item.get("item")):
            continue
        labels = item.get("suitableForDiet")
        tags = set()
        for label in labels if isinstance(labels, list) else [labels]:
            if isinstance(label, str):
                tags.update(MENU_DIETS.get(label.rsplit("/", 1)[-1], ()))
        if required <= tags:
            return True
    return False


def eligible_places(places, trip, prefs, *, contacts=None):
    motion_rules = prefs.selected.get("ACCESSIBILITY", set()) | prefs.selected.get(
        "PRACTICAL_NEEDS", set()
    )
    family = bool(
        trip.child_ages
        or prefs.builder.children
        or motion_rules & {"children", "infants"}
        or (prefs.builder.party or "").lower() == "family"
    )
    dietary = {canonical(v) for v in prefs.builder.labels("FOOD_DRINK", "Dietary needs")}
    access = {
        canonical(v) for v in prefs.builder.labels("ACCESSIBILITY", "Movement & facilities")
    } - {"accessible room"}
    access.update(
        canonical(v) for v in prefs.builder.labels("ACCESSIBILITY", "Sensory & communication")
    )
    place_scores = {}
    place_reviews = {}
    place_themes = {}
    allowed = []
    for place in places:
        tags = themes(place)
        if "step free entrance" in prefs.required and "step free entrance" not in tags:
            continue
        if (
            "verified access only" in prefs.selected.get("SEARCH_RULES", set())
            or "Verified details only" in prefs.builder.labels("ACCESSIBILITY")
        ) and access - tags:
            continue
        if (
            place.kind == "see"
            and "free entry" in prefs.selected.get("CULTURE_HISTORY", set())
            and "free entry" not in tags
        ):
            continue
        text = normalize(" ".join([place.name, place.description or "", *place.tags]))
        if prefs.excluded & tags or (
            family
            and (
                re.search(r"strip club|adults.only|nightclub|gentlemen.s club", text)
                or (place.details.get("ageRestrictions") or {}).get("legalAgeEnforced")
            )
        ):
            continue
        if (
            "short_walks" in trip.interests
            or motion_rules & {"low walking distance", "wheelchair accessible route"}
            or "strenuous activities" in prefs.excluded
        ) and re.search("strenuous|challenging hike|rock climbing", text):
            continue
        if place.kind == "event":
            event_themes = prefs.themes & EVENT_TYPES
            if event_themes and not tags.intersection(event_themes):
                continue
            if not place.event_start:
                continue
            hour = place.event_start.hour
            windows = prefs.selected.get("EVENTS_NIGHTLIFE", set())
            if windows & {"matinee", "evening", "late night"} and not (
                ("matinee" in windows and 12 <= hour < 17)
                or ("evening" in windows and 17 <= hour < 22)
                or ("late night" in windows and (hour >= 22 or hour < 4))
            ):
                continue
            if "free admission" in windows and visit_price(place, 1) != 0:
                continue
            if "ticketed" in windows and "ticketed" not in tags:
                continue
        if place.kind in DINING and dietary - tags and menu_matches(place.menu_items, dietary):
            tags.update(dietary)
        relevant = access | (dietary if place.kind in DINING else set())
        unverified = relevant - tags
        if prefs.strict and unverified:
            continue
        if dietary and place.kind in DINING and not dietary.issubset(tags):
            # A menu description is not sufficient evidence of dietary suitability.
            if contacts is not None:
                for link in (place.menu, place.website):
                    if not link:
                        continue
                    try:
                        parsed = urlsplit(link)
                        if (
                            parsed.scheme in {"https", "http"}
                            and parsed.hostname
                            and parsed.username is None
                        ):
                            # Guide text can prioritize an enquiry, never qualify a meal.
                            hints = sum(1 for term in dietary - tags if term in text)
                            contacts.append((place, link, (len(dietary & tags), hints), tags))
                            break
                    except ValueError:
                        continue
            continue
        place_reviews[place.id] = sorted(unverified)
        group_match = any(GROUPS.get(g) == place.kind for g in prefs.selected)
        place_scores[place.id] = (
            3 * len(prefs.interests_at(place, tags))
            + 2 * len(prefs.matches(place, tags))
            + sum(t in text for t in prefs.themes)
            + int(group_match)
        )
        place_themes[place.id] = tags
        allowed.append(place)
    allowed.sort(
        key=lambda place: (
            place_scores[place.id],
            place.rating_out_of_five if place.rating_out_of_five is not None else 2.5,
        ),
        reverse=True,
    )
    return allowed, place_scores, place_reviews, place_themes
