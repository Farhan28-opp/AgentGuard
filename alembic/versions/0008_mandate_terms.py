"""Signed, tenant-scoped mandate terms. Each mandate has one root grant."""

from alembic import op

revision = "0008_mandate_terms"
down_revision = "0007_api_credentials"
branch_labels = depends_on = None


def upgrade():
    op.execute("""
    CREATE TABLE ag_mandates(id text PRIMARY KEY,tenant text NOT NULL,owner text NOT NULL,agent text NOT NULL,
      terms text NOT NULL,proof text NOT NULL,revoked boolean NOT NULL DEFAULT false,mode text NOT NULL);
    CREATE INDEX ag_delegation ON ag_mandates(tenant,agent);
    """)


def downgrade():
    op.execute("DROP TABLE ag_mandates")
