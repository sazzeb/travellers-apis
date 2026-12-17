# Trip search response

Use POST `/api/v1/trips/search`, not the destination overview. Example:

```json
{
  "builder": {
    "departure_from": "DFW", "city": "Chicago", "countries": ["US"],
    "start_date": "2027-06-04", "end_date": "2027-06-07",
    "adults": 2, "total_budget_usd": 2200, "require_complete_stay": false
  },
  "query": "museums, concerts and restaurants", "limit": 10, "live_data": false
}
```

Use the same response for the results list, map, stay, and itinerary. Each recommendation
includes `fit`, with matched and unmatched interests, stop and event counts, missing stay
fields, map and hotel search links. The search link is not a booking link. Only use
`accommodation.booking_url` for booking options. Set `require_complete_stay` to true to omit
stays without ratings, a booking URL or two distinct photo URLs. This may return no matches.
A dated quote must also match the dates, guest count and rooms and be unexpired.

`costs.remaining_usd` is signed and null if the comparison or budget is unknown.
`known_minimum_usd` sums known components in the selected budget scope, including
allowances; it is not a price guarantee. Do not add the transport extras twice.
The event summary is the first scheduled event. For all events read itinerary stops of
kind event. USD ticket estimates are included separately as `costs.event_tickets_usd`
using a supplied per-person price or the highest reported USD range ceiling. A missing
price is not proof of free admission. Ticket fees and availability require confirmation.
Open-Meteo values are historical, not a forecast.

## Budget-adaptive experience selection

There are no budget bands or user classes. Supply a total in the builder or constraints,
or `constraints.per_person_budget_usd`. The tighter party limit applies. Optional
`constraints.reserve_percent` defaults to zero. For example, a $4,000 cap with a 10%
reserve makes $3,600 spendable. The reserve is not a cost. For `transport_and_stay`,
meals, attractions, purchases and tickets remain visible but outside that spending limit.

Use `builder.selections[group][section]` for the filter labels returned by the
options endpoint. The web form's fallback `section: choice, choice; ...` is also
recognized for unambiguous catalog matches. A sport venue is not a dated game.
The web form sends its ceiling in `builder.total_budget_usd`. When
`BUDGET_CURRENCY / Apply to` is selected, the server multiplies that amount by
party size, calendar days or nights for Per person, Per day or Per night.
Total trip is the default. No cap removes the builder ceiling, not an independent
constraint. Convert non-USD ceilings before submission; no live FX calls are made.
Use `MUST_HAVES_EXCLUSIONS` for the web form's separate rules step. A required
Step-free entrance needs listed evidence for the hotel and every scheduled visit.
Earliest/latest start constrain starts, not finish times; named weekdays require dates.

Nightclubs can match nightlife without requiring a ticketed event. The planner
prefers new selected categories before repeating the same experience, protects
funds for requested upcoming ticket types, and compares flexible stops against
the cheapest priced options for other uncovered categories. This last check is
a preference, not a reservation or proof that every stop fits the schedule.

`SHOPPING / Purchase budget` is a single party-wide merchandise allowance for
the trip. Under $25/$50/$100 reserves $24.99/$49.99/$99.99 respectively. For
Custom amount pass `builder.shopping_budget_usd`. No cap or a missing amount
does not invent a purchase. The allowance appears once in
`costs.shopping_allowance_usd`; shop visit fees are separate activity expenses.
The total is transport + lodging + meals + activities + event tickets + shopping.

The planner compares a bounded set of local stays and feasible schedules before
enriching the shortlist. It ranks budget fit, requested events, interest coverage,
unresolved preferences and experience score, preferring lower cost on a tie.
Geographic spacing is enforced on the final list. Known totals above the spendable
limit are excluded. Without a budget or known transport cost, no paid upgrades
are assumed. Unknown transport can leave a flagged incomplete estimate.

The per-recommendation `experience` object includes:

- `spending_usd`: a breakdown of the same full trip estimate, not additional costs.
  It assigns each priced stop and selected extra once, separates remaining pooled
  allowances, and keeps unknown transport null. Missing stop prices are not free.
- `matched_filters`: canonical labels grouped by filter group and section,
  supported by the stay, scheduled stops or selected upgrades. Check
  `preference_review` for unresolved choices. Timing and budget controls are
  not venue attributes. Unverified needs do not automatically incur a fee.
- `score` and `components`: a 0–100 planning heuristic, not a guest rating.
  The score weights stay quality (15), listing evidence (5), day coverage (10),
  convenience (7), dining and activities (6.5 each), upgrades (10), interests (25)
  and events (15). Unrequested interest/event components are removed and the
  remainder normalized. Missing ratings use neutral scoring, never a fabricated rating.
- `upgrades`: selected incremental options already reflected in the cost breakdown.
  A hotel quote still describes its original room, not the extra services.
- `upgrade_targets_usd`: suggested uses of remaining headroom only. Do not add these
  to the estimate or present them as available products. Unpriced stops are counted
  separately. A higher budget may legitimately retain the same best itinerary.

Supplier Place records can include `visit_price_per_person_usd` for a stop and optional
mutually exclusive upgrades valid for that exact visit or stay, for example:

```json
{"visit_price_per_person_usd": 20, "upgrades": [
  {"name":"Guided tour","unit":"person","extra_usd":15,"benefit":12,"tags":["museums"]},
  {"name":"Private guide","unit":"party","extra_usd":90,"benefit":25,"tags":["museums"]}
]}
```

Use `room_night` for room supplements. Benefits are curated incremental points
(1–100), not inferred from price. A directly matching upgrade receives triple
weight; otherwise an upgrade at a matching stay or stop receives double weight.
For each fixed itinerary, a sparse multiple-choice knapsack chooses the best combined
benefit within remaining cents, breaking ties by lower price. It considers eligible
flight improvements from the same provider response. The schedule itself is heuristic,
not an exhaustive search of all possible destinations or time permutations.
Known meal and non-ticket activity costs raise the respective allowance only when
their sum exceeds it. Prices for missing stops and actual totals can differ.

## Optional hotel inventory

With authorized [Booking.com Demand 3.2 details](https://developers.booking.com/demand/docs/open-api/3.2/demand-api/accommodations/accommodations/details)
responses, request English and the photos, rooms, facilities and policies extras.
Supply a local label catalog, e.g. (illustrative IDs; use your provider mappings):

```json
{"cities":{"-12":{"name":"Example","country":"FR","regions":[]}},
 "types":{"204":"hotel"},"facilities":{"1":"Pool"}}
```

Rebuild from the existing guide dump and all batches together:

```sh
python -m travel.planning.import_guides --booking-catalog catalog.json --booking-details batch-*.json
```

This replaces the local index on success. Include any existing `--supplier` JSONL
inventory each time. Batch metadata does not imply room availability, reviews text or
a dated price. The importer maps guest review scores, not property stars. Keep
supplier exports current and observe provider storage and display terms.
No Booking.com requests are made at search time. Live search uses at most one
Foursquare area request per trip, not one per result. A cache hit can use zero.
