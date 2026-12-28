"""Dated homepage events, ticket offers and verified WebP photos."""

from alembic import op

revision = "0015"
down_revision = "0014"


def upgrade():
    op.execute("""
        CREATE TABLE weekly_event (
            week_start date NOT NULL CHECK (extract(dow FROM week_start) = 0),
            event_day date NOT NULL CHECK (event_day BETWEEN week_start AND week_start + 6),
            position smallint NOT NULL CHECK (position BETWEEN 0 AND 9),
            listing jsonb NOT NULL,
            event_id text GENERATED ALWAYS AS (listing->>'id') STORED NOT NULL,
            photo text GENERATED ALWAYS AS (listing->>'photo') STORED NOT NULL,
            webp bytea NOT NULL CHECK (octet_length(webp) > 0),
            CHECK (photo = encode(sha256(webp), 'hex')),
            PRIMARY KEY (event_day, position),
            UNIQUE (week_start, event_id),
            UNIQUE (photo, week_start)
        )
    """)


def downgrade():
    op.drop_table("weekly_event")
