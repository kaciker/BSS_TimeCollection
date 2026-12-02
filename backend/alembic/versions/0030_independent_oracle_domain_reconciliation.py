"""Separate Company and workstation reconciliation holds."""
from alembic import op
import sqlalchemy as sa

revision = "0030_independent_oracle_domain_reconciliation"
down_revision = "0029_model_b_company_time"
branch_labels = None
depends_on = None

def upgrade() -> None:
    op.add_column("oracle_activity_states", sa.Column("workstation_blocked_reason", sa.Text()))
    op.add_column("oracle_activity_states", sa.Column("company_blocked_reason", sa.Text()))

def downgrade() -> None:
    op.drop_column("oracle_activity_states", "company_blocked_reason")
    op.drop_column("oracle_activity_states", "workstation_blocked_reason")
