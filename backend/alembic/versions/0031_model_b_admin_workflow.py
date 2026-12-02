"""Authenticated Model B operational activation and dispositions."""
from alembic import op
import sqlalchemy as sa

revision = "0031_model_b_admin_workflow"
down_revision = "0030_oracle_domain_holds"
branch_labels = None
depends_on = None

def upgrade() -> None:
    op.add_column("oracle_activity_states", sa.Column("workstation_active", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("oracle_activity_states", sa.Column("company_active", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("oracle_activity_settings", sa.Column("workstation_transmission_enabled", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_table(
        "oracle_activity_admin_config",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("mapping_revision", sa.String(80), nullable=False),
        sa.Column("mapping_json", sa.JSON(), nullable=False),
        sa.Column("company_time_reviewed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("review_reference", sa.String(200), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_by", sa.String(160), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_oracle_activity_admin_config_singleton"),
    )
    op.create_table(
        "oracle_activity_eligibility",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("factory_code", sa.String(64), nullable=False),
        sa.Column("badge", sa.String(80), nullable=False),
        sa.Column("eligible", sa.Boolean(), nullable=False),
        sa.Column("review_reference", sa.String(200), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_by", sa.String(160), nullable=False),
        sa.UniqueConstraint("factory_code", "badge", name="uq_oracle_activity_eligibility"),
    )
    op.create_table(
        "oracle_activity_legacy_dispositions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("event_id", sa.String(36), sa.ForeignKey("time_events.id", ondelete="RESTRICT"), nullable=False, unique=True),
        sa.Column("disposition", sa.String(32), nullable=False),
        sa.Column("reason", sa.String(500), nullable=False),
        sa.Column("review_reference", sa.String(200), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by", sa.String(160), nullable=False),
        sa.CheckConstraint("disposition IN ('EXCLUDED_TEST','QUARANTINED_HISTORICAL','RECONCILIATION_HOLD')", name="ck_oracle_legacy_disposition"),
    )
    op.add_column("oracle_activity_legacy_dispositions", sa.Column("resolution", sa.String(24), nullable=True))
    op.add_column("oracle_activity_legacy_dispositions", sa.Column("resolution_reason", sa.String(500), nullable=True))
    op.add_column("oracle_activity_legacy_dispositions", sa.Column("resolution_reference", sa.String(200), nullable=True))
    op.add_column("oracle_activity_legacy_dispositions", sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("oracle_activity_legacy_dispositions", sa.Column("resolved_by", sa.String(160), nullable=True))
    op.create_table(
        "oracle_activity_admin_audit",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("actor", sa.String(160), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("detail", sa.JSON(), nullable=False),
    )

def downgrade() -> None:
    op.drop_table("oracle_activity_admin_audit")
    op.drop_column("oracle_activity_legacy_dispositions", "resolved_by")
    op.drop_column("oracle_activity_legacy_dispositions", "resolved_at")
    op.drop_column("oracle_activity_legacy_dispositions", "resolution_reference")
    op.drop_column("oracle_activity_legacy_dispositions", "resolution_reason")
    op.drop_column("oracle_activity_legacy_dispositions", "resolution")
    op.drop_table("oracle_activity_legacy_dispositions")
    op.drop_table("oracle_activity_eligibility")
    op.drop_table("oracle_activity_admin_config")
    op.drop_column("oracle_activity_states", "company_active")
    op.drop_column("oracle_activity_states", "workstation_active")
    op.drop_column("oracle_activity_settings", "workstation_transmission_enabled")
