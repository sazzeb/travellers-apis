"""Use the existing seven-provider analytical release when published, without requiring it."""

import calendar
from datetime import date
from functools import lru_cache

import duckdb

from travel.core.settings import settings


def cell(base):
    x = min(719, int((base.longitude + 180) * 2))
    y = min(359, int((base.latitude + 90) * 2))
    return y * 720 + x


def signals_for(bases, trip):
    path = settings.dataset_store.resolve()
    if not path.is_file():
        return {}, "not published"
    cells = tuple(sorted({cell(base) for base in bases}))
    return read_signals(path, path.stat().st_mtime_ns, cells, trip.year, trip.month), "available"


@lru_cache(maxsize=8)
def read_signals(path, version, cells, year, month):
    signals = {}
    with duckdb.connect(str(path), read_only=True) as db:

        def collect(source, sql, params):
            for key, value in db.execute(sql, params).fetchall():
                signals.setdefault(key, {})[source] = value

        for source in ("wikidata", "foursquare", "overture", "openstreetmap"):
            collect(
                source,
                f"SELECT y*720+x, n FROM {source} WHERE y*720+x IN (SELECT unnest(?))",
                [cells],
            )
        if month:
            collect(
                "mild_day_fraction",
                """SELECT y*720+x, mild_fraction FROM open_meteo
                WHERE month=? AND y*720+x IN (SELECT unnest(?))""",
                [month, cells],
            )
        if year and month:
            collect(
                "ticketmaster_events",
                """SELECT y*720+x, sum(n)::BIGINT FROM ticketmaster
                WHERE day BETWEEN ? AND ? AND y*720+x IN (SELECT unnest(?)) GROUP BY 1""",
                [
                    date(year, month, 1),
                    date(year, month, calendar.monthrange(year, month)[1]),
                    cells,
                ],
            )
    return signals
