"""Enable controlled Model B company time and optional cell auto closure."""
from alembic import op
import sqlalchemy as sa

revision = "0029_model_b_company_time"
down_revision = "0028_oracle_activity_outbox"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Existing factories retain the historical automatic EXIT behaviour.
    op.add_column("factory_perimeter_settings", sa.Column(
        "auto_cell_exit_enabled", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.add_column("oracle_activity_sources", sa.Column(
        "domain", sa.String(16), nullable=False, server_default="WORKSTATION"))
    op.add_column("oracle_activity_messages", sa.Column(
        "domain", sa.String(16), nullable=False, server_default="WORKSTATION"))
    op.drop_constraint("uq_oracle_activity_source_sequence", "oracle_activity_sources", type_="unique")
    op.drop_constraint("uq_oracle_activity_message_sequence", "oracle_activity_messages", type_="unique")
    op.create_unique_constraint("uq_oracle_activity_source_domain_sequence", "oracle_activity_sources",
                                ["factory_code", "badge", "domain", "sequence"])
    op.create_unique_constraint("uq_oracle_activity_message_domain_sequence", "oracle_activity_messages",
                                ["factory_code", "badge", "domain", "sequence"])
    op.drop_constraint("ck_oracle_activity_factory_perimeter_disabled", "oracle_activity_settings", type_="check")
    op.create_check_constraint("ck_oracle_activity_source_domain", "oracle_activity_sources",
                               "domain IN ('WORKSTATION','COMPANY')")
    op.create_check_constraint("ck_oracle_activity_message_domain", "oracle_activity_messages",
                               "domain IN ('WORKSTATION','COMPANY')")


def downgrade() -> None:
    op.drop_constraint("ck_oracle_activity_message_domain", "oracle_activity_messages", type_="check")
    op.drop_constraint("ck_oracle_activity_source_domain", "oracle_activity_sources", type_="check")
    op.create_check_constraint("ck_oracle_activity_factory_perimeter_disabled", "oracle_activity_settings",
                               "NOT perimeter_transmission_enabled")
    op.drop_constraint("uq_oracle_activity_message_domain_sequence", "oracle_activity_messages", type_="unique")
    op.drop_constraint("uq_oracle_activity_source_domain_sequence", "oracle_activity_sources", type_="unique")
    op.create_unique_constraint("uq_oracle_activity_message_sequence", "oracle_activity_messages",
                                ["factory_code", "badge", "sequence"])
    op.create_unique_constraint("uq_oracle_activity_source_sequence", "oracle_activity_sources",
                                ["factory_code", "badge", "sequence"])
    op.drop_column("oracle_activity_messages", "domain")
    op.drop_column("oracle_activity_sources", "domain")
    op.drop_column("factory_perimeter_settings", "auto_cell_exit_enabled")
