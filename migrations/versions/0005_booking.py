"""Server-owned booking orders; balances derive only from settled payments."""
from alembic import op

revision = "0005"
down_revision = "0004"


def upgrade():
    op.execute("""CREATE TABLE booking_account (
        owner_id uuid NOT NULL REFERENCES traveler(id), environment text NOT NULL,
        customer text UNIQUE, PRIMARY KEY(owner_id,environment))""")
    op.execute("""CREATE TABLE booking_order (
        id uuid PRIMARY KEY, owner_id uuid NOT NULL, environment text NOT NULL,
        FOREIGN KEY(owner_id,environment) REFERENCES booking_account(owner_id,environment),
        kind text NOT NULL CHECK(kind IN ('booking','fund','card')),
        trip text, items jsonb NOT NULL, amount integer NOT NULL CHECK(amount >= 0),
        status text NOT NULL CHECK(status IN ('quoted','checkout','processing','confirmed',
            'cancelled','refunded','failed','refund_pending')),
        method text, session_id text UNIQUE, payment_id text UNIQUE, hold text,
        reference text, created timestamptz NOT NULL DEFAULT now(), expires timestamptz NOT NULL)""")
    op.execute("CREATE INDEX booking_history ON booking_order(owner_id,environment,created DESC)")


def downgrade():
    op.drop_table("booking_order")
    op.drop_table("booking_account")
