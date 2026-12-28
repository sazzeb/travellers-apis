"""Keep each weekly listing and its verified photo in the same row."""

from alembic import op

revision = "0014"
down_revision = "0013"


def upgrade():
    op.execute("""
        CREATE TABLE weekly_stay (
            starts bigint NOT NULL,
            position smallint NOT NULL CHECK (position BETWEEN 0 AND 31),
            listing jsonb NOT NULL,
            country text GENERATED ALWAYS AS (listing->>'country') STORED NOT NULL,
            listing_id text GENERATED ALWAYS AS (listing->>'id') STORED NOT NULL,
            photo text GENERATED ALWAYS AS (listing->>'photo') STORED NOT NULL,
            webp bytea NOT NULL CHECK (octet_length(webp) > 0),
            CHECK (photo = encode(sha256(webp), 'hex')),
            PRIMARY KEY (starts, position),
            UNIQUE (starts, country),
            UNIQUE (starts, listing_id),
            UNIQUE (photo, starts)
        )
    """)


def downgrade():
    op.drop_table("weekly_stay")
