"""Keep local test lines separate from carrier-issued profiles."""
from alembic import op

revision = "0009"
down_revision = "0008"


def upgrade():
    # Before this migration only live orders could create a profile.
    op.execute("""ALTER TABLE esim_profile ADD COLUMN environment text NOT NULL DEFAULT 'live'
        CHECK (environment IN ('test', 'live')),
        ADD CONSTRAINT esim_test_identifier CHECK ((environment='test') = (iccid LIKE 'test-%'))""")


def downgrade():
    # Older servers must never send a synthetic identifier to the carrier.
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM esim_profile WHERE environment='test') THEN
            RAISE EXCEPTION 'Cannot downgrade while test profiles exist';
        END IF;
    END $$""")
    op.drop_column("esim_profile", "environment")
