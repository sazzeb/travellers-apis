"""Keep reusable carrier profiles separate from trips and wallet receipts."""
from alembic import op

revision = "0008"
down_revision = "0007"


def upgrade():
    op.execute("ALTER TABLE booking_order DROP CONSTRAINT booking_order_kind_check")
    op.execute("""ALTER TABLE booking_order ADD CONSTRAINT booking_order_kind_check
        CHECK(kind IN ('booking','fund','card','esim'))""")
    op.execute("""CREATE TABLE esim_profile (
        id uuid PRIMARY KEY, owner_id uuid NOT NULL REFERENCES traveler,
        iccid text NOT NULL UNIQUE, created timestamptz NOT NULL DEFAULT now(),
        snapshot jsonb, synced timestamptz,
        audio_mb integer NOT NULL DEFAULT 0, video_mb integer NOT NULL DEFAULT 0,
        readings_at timestamptz)""")
    op.execute("CREATE INDEX esim_owner ON esim_profile(owner_id)")
    op.execute("""CREATE TABLE esim_purchase (
        id uuid PRIMARY KEY REFERENCES booking_order, profile uuid REFERENCES esim_profile,
        plan jsonb NOT NULL, carrier_ref text UNIQUE)""")


def downgrade():
    op.execute("""ALTER TABLE booking_order DROP CONSTRAINT booking_order_kind_check,
        ADD CONSTRAINT booking_order_kind_check CHECK(kind IN ('booking','fund','card'))""")
    op.drop_table("esim_purchase")
    op.drop_table("esim_profile")
