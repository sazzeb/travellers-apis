"""Turn guide keyword hints into activity evidence, not claims about nearby landmarks."""

import re

BEACH = re.compile(r"\b(beach(?:es)?|plages?|playas?|praias?|spiagge?|spiaggia|strand)\b", re.I)
TRAIL = re.compile(r"\b(?:hik(?:e|es|ing)|trailheads?|(?:walking|hiking|nature) trails?)\b", re.I)
MARKET = re.compile(r"\b(?:markets?|bazaar|mercat[oi]?|mercados?|march[eé]|markt)\b", re.I)


def activity_tags(identifier, kind, name, description, tags):
    tags = set(tags)
    if kind == "eat" and re.search(
        r"\b(?:restaurant|bistro|pizzeria|diner|steakhouse|ristorante)\b", name, re.I
    ):
        tags.add("restaurant")
    if not identifier.startswith("wv:"):
        return tags
    # Guide prose also mentions nearby, proposed and former World Heritage sites.
    # The planner uses the official UNESCO dataset to substantiate that preference.
    tags.difference_update({"unesco", "beach", "markets", "hiking"})
    if kind in {"see", "do"}:
        if BEACH.search(name):
            tags.add("beach")
        if TRAIL.search(name) or TRAIL.search(description or ""):
            tags.add("hiking")
    if kind == "buy" and (MARKET.search(name) or MARKET.search(description or "")):
        tags.add("markets")
    return tags
