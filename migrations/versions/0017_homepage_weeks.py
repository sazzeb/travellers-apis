"""Attach all homepage pools to one Chicago calendar and retention boundary."""

from alembic import op

revision = "0017"
down_revision = "0016"

TABLES = ("weekly_stay", "weekly_event", "weekly_interest")


def upgrade():
    op.execute("""
        CREATE TABLE homepage_week (
            week_start date PRIMARY KEY CHECK (extract(dow FROM week_start)=0),
            ends_on date GENERATED ALWAYS AS (week_start+7) STORED NOT NULL,
            delete_on date GENERATED ALWAYS AS (week_start+14) STORED NOT NULL
        )
    """)
    # Existing pools started at an arbitrary instant. Identify their local Sunday,
    # retaining their listing JSON and photo bytes without re-downloading them.
    op.execute("""
        ALTER TABLE weekly_stay ALTER COLUMN starts TYPE date USING
            (date_trunc('week', (to_timestamp(starts) AT TIME ZONE 'America/Chicago')
              + interval '1 day')::date - 1)
    """)
    op.execute("ALTER TABLE weekly_stay RENAME COLUMN starts TO week_start")
    op.execute("""
        INSERT INTO homepage_week(week_start)
        SELECT week_start FROM weekly_stay
        UNION SELECT week_start FROM weekly_event
        UNION SELECT week_start FROM weekly_interest
    """)
    for table in TABLES:
        op.create_foreign_key(
            f"{table}_homepage_week",
            table,
            "homepage_week",
            ["week_start"],
            ["week_start"],
            ondelete="CASCADE",
        )


def downgrade():
    for table in TABLES:
        op.drop_constraint(f"{table}_homepage_week", table, type_="foreignkey")
    op.drop_table("homepage_week")
    op.execute("ALTER TABLE weekly_stay RENAME COLUMN week_start TO starts")
    op.execute("""
        ALTER TABLE weekly_stay ALTER COLUMN starts TYPE bigint USING
            extract(epoch FROM (starts::timestamp AT TIME ZONE 'America/Chicago'))::bigint
    """)
