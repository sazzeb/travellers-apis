"""Account contact details and private profile photos."""
from alembic import op

revision = "0010"
down_revision = "0009"


def upgrade():
    op.execute("""ALTER TABLE traveler
        ADD COLUMN contact_phone varchar(16),
        ADD COLUMN photo bytea,
        ADD COLUMN photo_id uuid,
        ADD CONSTRAINT traveler_photo_pair CHECK ((photo IS NULL) = (photo_id IS NULL))""")
    op.execute("UPDATE traveler SET contact_phone=reminder_phone WHERE reminder_phone IS NOT NULL")


def downgrade():
    op.execute("ALTER TABLE traveler DROP COLUMN contact_phone, DROP COLUMN photo, DROP COLUMN photo_id")
