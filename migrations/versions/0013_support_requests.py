"""Private, account-owned support conversations."""
from alembic import op

revision = "0013"
down_revision = "0012"


def upgrade():
    op.execute("""CREATE TABLE support_request (
        id uuid PRIMARY KEY,
        traveler_id uuid NOT NULL REFERENCES traveler(id) ON DELETE CASCADE,
        topic text NOT NULL,
        subject text NOT NULL,
        status text NOT NULL DEFAULT 'open' CHECK (status IN ('open','answered','resolved')),
        messages jsonb NOT NULL,
        created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
    )""")
    op.execute("CREATE INDEX support_owner ON support_request(traveler_id, created_at DESC, id DESC)")
    op.execute("CREATE INDEX support_inbox ON support_request(updated_at) WHERE status='open'")


def downgrade():
    op.drop_table("support_request")
