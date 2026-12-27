"""Background catalog analysis. Only trusted operators publish to this broker."""

from celery import Celery

from travel.core.settings import settings

worker = Celery("travel", broker=str(settings.broker_url))
worker.conf.update(
    accept_content=["json"],
    task_serializer="json",
    task_ignore_result=True,
    broker_connection_retry_on_startup=True,
)


@worker.task(name="travel.profile_catalog")
def profile_catalog():
    import logging

    import duckdb
    import polars as pl
    from sqlalchemy import select

    from travel.db import Destination, engine

    # Stream batches rather than materializing the entire catalog in memory.
    total = 0
    with engine.connect() as db, duckdb.connect() as analytics:
        rows = db.execution_options(yield_per=4096).execute(select(Destination.latitude))
        for batch in rows.partitions(4096):
            frame = pl.DataFrame({"latitude": [row.latitude for row in batch]})
            analytics.register("batch", frame.to_arrow())
            total += analytics.sql("SELECT count(*) FROM batch WHERE latitude >= 0").fetchone()[0]
    logging.getLogger(__name__).info("Catalog destinations north of or on equator: %d", total)
