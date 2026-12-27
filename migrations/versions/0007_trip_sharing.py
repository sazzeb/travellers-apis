"""Account-bound trip invitations and shared planning."""
from alembic import op

revision = "0007"
down_revision = "0006"


def upgrade():
    op.execute("""CREATE TABLE trip_defaults (
        owner_id uuid PRIMARY KEY REFERENCES traveler, permissions text[] NOT NULL)""")
    op.execute("""CREATE TABLE trip_space (
        id uuid PRIMARY KEY, owner_id uuid NOT NULL REFERENCES traveler,
        trip_key text NOT NULL, UNIQUE(owner_id, trip_key))""")
    op.execute("""CREATE TABLE trip_invite (
        id uuid PRIMARY KEY, space uuid NOT NULL REFERENCES trip_space,
        email text NOT NULL, guest uuid REFERENCES traveler,
        summary jsonb NOT NULL, permissions text[] NOT NULL,
        status text NOT NULL DEFAULT 'pending'
            CHECK (status IN ('pending','accepted','approved','rejected','revoked')),
        created timestamptz NOT NULL DEFAULT now())""")
    op.execute("""CREATE UNIQUE INDEX active_invitation ON trip_invite(space,email)
        WHERE status IN ('pending','accepted','approved')""")
    op.execute("CREATE INDEX trip_inbox ON trip_invite(email)")
    op.execute("""CREATE TABLE trip_post (
        id uuid PRIMARY KEY, space uuid NOT NULL REFERENCES trip_space,
        author uuid NOT NULL REFERENCES traveler, kind text NOT NULL,
        details jsonb NOT NULL, created timestamptz NOT NULL DEFAULT now())""")
    op.execute("CREATE INDEX trip_feed ON trip_post(space,created)")
    op.execute("""CREATE TABLE trip_allocation (
        id uuid PRIMARY KEY, space uuid NOT NULL REFERENCES trip_space,
        owner_id uuid NOT NULL, environment text NOT NULL,
        FOREIGN KEY(owner_id,environment) REFERENCES booking_account(owner_id,environment),
        amount integer NOT NULL CHECK(amount > 0), released timestamptz)""")
    op.execute("""CREATE INDEX wallet_allocations ON trip_allocation(owner_id,environment)
        WHERE released IS NULL""")


def downgrade():
    for table in ("trip_allocation", "trip_post", "trip_invite", "trip_space", "trip_defaults"):
        op.drop_table(table)
