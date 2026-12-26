"""Verified SMS destination and pending trip notifications."""
from alembic import op

revision = "0004"
down_revision = "0003"


def upgrade():
    op.execute("ALTER TABLE traveler ADD COLUMN reminder_phone text")
    op.execute("""CREATE TABLE activity_reminder (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        traveler_id uuid NOT NULL REFERENCES traveler(id) ON DELETE CASCADE,
        trip_id text NOT NULL, title text NOT NULL,
        channel text NOT NULL CHECK (channel IN ('email','sms')),
        subject text NOT NULL, body text NOT NULL,
        due_at timestamptz NOT NULL, retry_at timestamptz NOT NULL,
        attempts integer NOT NULL DEFAULT 0)""")
    op.execute("CREATE INDEX reminder_due ON activity_reminder(retry_at,id)")
    op.execute("CREATE INDEX reminder_owner ON activity_reminder(traveler_id,trip_id)")


def downgrade():
    op.drop_table("activity_reminder")
    op.drop_column("traveler", "reminder_phone")
