"""Store dated Discover selections and verified display images together."""

from alembic import op

revision = "0016"
down_revision = "0015"


def upgrade():
    op.execute("""
        CREATE TABLE weekly_interest (
            week_start date NOT NULL CHECK (extract(dow FROM week_start) = 0),
            display_day date NOT NULL CHECK (display_day BETWEEN week_start AND week_start + 6),
            position smallint NOT NULL CHECK (position BETWEEN 0 AND 49),
            listing jsonb NOT NULL,
            category text GENERATED ALWAYS AS (listing->>'category') STORED NOT NULL,
            listing_id text GENERATED ALWAYS AS (listing->>'id') STORED NOT NULL,
            photo text GENERATED ALWAYS AS (listing->>'photo') STORED NOT NULL,
            webp bytea NOT NULL CHECK (octet_length(webp) > 0),
            CHECK (photo = encode(sha256(webp), 'hex')),
            CHECK (category IN ('stay','heritage','restaurant','event','shopping','supermarket')),
            PRIMARY KEY (display_day, position),
            UNIQUE (week_start, listing_id),
            UNIQUE (photo, week_start)
        )
    """)


def downgrade():
    op.drop_table("weekly_interest")
