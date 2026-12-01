"""Create isolated derived-activity ledger and durable delivery outbox."""
from alembic import op
import sqlalchemy as sa
revision = "0028_oracle_activity_outbox"
down_revision = "0027_oracle_map_recovery"
branch_labels = None
depends_on = None

def upgrade() -> None:
    op.add_column("time_events", sa.Column("delivery_contract", sa.String(16), nullable=False, server_default="LEGACY"))
    op.add_column("actions", sa.Column("oracle_activity_mode", sa.String(16), nullable=True))
    op.create_table("oracle_activity_sources",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("factory_code", sa.String(64), nullable=False), sa.Column("badge", sa.String(80), nullable=False),
        sa.Column("source_type", sa.String(64), nullable=False), sa.Column("source_id", sa.String(200), nullable=False),
        sa.Column("source_at", sa.DateTime(timezone=True), nullable=False), sa.Column("source_payload", sa.JSON(), nullable=False),
        sa.Column("mapping_revision", sa.String(80), nullable=False), sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("planning_status", sa.String(16), nullable=False, server_default="PLANNED"), sa.Column("block_reason", sa.Text()),
        sa.UniqueConstraint("factory_code","badge","source_type","source_id",name="uq_oracle_activity_source_identity"),
        sa.UniqueConstraint("factory_code","badge","sequence",name="uq_oracle_activity_source_sequence"))
    op.create_index("ix_oracle_activity_source_stream","oracle_activity_sources",["factory_code","badge","source_at","sequence"])
    op.create_table("oracle_activity_messages",
        sa.Column("id",sa.Integer(),primary_key=True), sa.Column("source_id",sa.Integer(),sa.ForeignKey("oracle_activity_sources.id",ondelete="RESTRICT"),nullable=False),
        sa.Column("ordinal",sa.Integer(),nullable=False),sa.Column("physical_event_id",sa.String(36)),sa.Column("physical_perimeter_event_id",sa.String(36)),sa.Column("request_number",sa.String(80),nullable=False,unique=True),sa.Column("sequence",sa.Integer(),nullable=False),
        sa.Column("factory_code",sa.String(64),nullable=False),sa.Column("badge",sa.String(80),nullable=False),sa.Column("event_at",sa.DateTime(timezone=True),nullable=False),
        sa.Column("direction",sa.String(3),nullable=False),sa.Column("payload",sa.JSON(),nullable=False),sa.Column("payload_sha256",sa.String(64),nullable=False),
        sa.Column("mapping_revision",sa.String(80),nullable=False),sa.Column("delivery_status",sa.String(16),nullable=False,server_default="PENDING"),
        sa.Column("attempt_count",sa.Integer(),nullable=False,server_default="0"),sa.Column("next_attempt_at",sa.DateTime(timezone=True)),sa.Column("sent_at",sa.DateTime(timezone=True)),
        sa.Column("oracle_request_id",sa.String(128)),sa.Column("oracle_event_id",sa.String(128)),
        sa.UniqueConstraint("source_id","ordinal",name="uq_oracle_activity_source_ordinal"),sa.UniqueConstraint("factory_code","badge","sequence",name="uq_oracle_activity_message_sequence"),
        sa.CheckConstraint("direction IN ('IN','OUT')",name="ck_oracle_activity_direction"),
        sa.CheckConstraint("delivery_status IN ('PENDING','SENDING','RETRY','SENT','REJECTED','UNKNOWN')",name="ck_oracle_activity_status"))
    op.create_index("ix_oracle_activity_messages_physical_event_id","oracle_activity_messages",["physical_event_id"])
    op.create_index("ix_oracle_activity_messages_physical_perimeter_event_id","oracle_activity_messages",["physical_perimeter_event_id"])
    op.create_index("ix_oracle_activity_messages_delivery_status","oracle_activity_messages",["delivery_status"])
    op.create_index("ix_oracle_activity_delivery","oracle_activity_messages",["delivery_status","next_attempt_at","factory_code","badge","sequence"])
    op.create_table("oracle_activity_attempts",
        sa.Column("id",sa.Integer(),primary_key=True),sa.Column("message_id",sa.Integer(),sa.ForeignKey("oracle_activity_messages.id",ondelete="RESTRICT"),nullable=False),
        sa.Column("attempt_number",sa.Integer(),nullable=False),sa.Column("started_at",sa.DateTime(timezone=True),nullable=False),sa.Column("finished_at",sa.DateTime(timezone=True),nullable=False),
        sa.Column("endpoint",sa.String(512),nullable=False),sa.Column("http_status",sa.Integer()),sa.Column("result",sa.String(16),nullable=False),sa.Column("retryable",sa.Boolean(),nullable=False,server_default=sa.false()),
        sa.Column("ambiguous",sa.Boolean(),nullable=False,server_default=sa.false()),sa.Column("duration_ms",sa.Integer(),nullable=False),sa.Column("request_payload",sa.JSON(),nullable=False),
        sa.Column("response_payload",sa.JSON()),sa.Column("error_message",sa.Text()),sa.Column("oracle_request_id",sa.String(128)),sa.Column("oracle_event_id",sa.String(128)),
        sa.UniqueConstraint("message_id","attempt_number",name="uq_oracle_activity_attempt_number"))
    op.create_index("ix_oracle_activity_attempts_message_id","oracle_activity_attempts",["message_id"])
    op.create_table("oracle_activity_states",
        sa.Column("id",sa.Integer(),primary_key=True),sa.Column("factory_code",sa.String(64),nullable=False),sa.Column("badge",sa.String(80),nullable=False),
        sa.Column("state_json",sa.JSON(),nullable=False),sa.Column("cutover_after",sa.DateTime(timezone=True),nullable=False),sa.Column("last_at",sa.DateTime(timezone=True)),sa.Column("next_sequence",sa.Integer(),nullable=False,server_default="1"),sa.Column("next_source_sequence",sa.Integer(),nullable=False,server_default="1"),
        sa.Column("active_contract",sa.String(16),nullable=False,server_default="LEGACY"),sa.Column("blocked_reason",sa.Text()),
        sa.UniqueConstraint("factory_code","badge",name="uq_oracle_activity_state_stream"),
        sa.CheckConstraint("active_contract IN ('LEGACY','DERIVED')",name="ck_oracle_activity_contract"))
    op.create_table("oracle_activity_settings",
        sa.Column("id",sa.Integer(),primary_key=True),sa.Column("enabled",sa.Boolean(),nullable=False,server_default=sa.false()),
        sa.Column("transmission_enabled",sa.Boolean(),nullable=False,server_default=sa.false()),sa.Column("perimeter_transmission_enabled",sa.Boolean(),nullable=False,server_default=sa.false()),
        sa.Column("mapping_revision",sa.String(80)),sa.Column("activated_at",sa.DateTime(timezone=True)),sa.Column("cutover_after",sa.DateTime(timezone=True)),
        sa.CheckConstraint("id = 1",name="ck_oracle_activity_settings_singleton"),
        sa.CheckConstraint("NOT perimeter_transmission_enabled",name="ck_oracle_activity_factory_perimeter_disabled"))
    op.execute("INSERT INTO oracle_activity_settings (id, enabled, transmission_enabled, perimeter_transmission_enabled) VALUES (1, false, false, false)")

def downgrade() -> None:
    op.drop_table("oracle_activity_settings")
    op.drop_table("oracle_activity_states")
    op.drop_index("ix_oracle_activity_attempts_message_id",table_name="oracle_activity_attempts")
    op.drop_table("oracle_activity_attempts")
    op.drop_index("ix_oracle_activity_messages_physical_perimeter_event_id",table_name="oracle_activity_messages")
    op.drop_index("ix_oracle_activity_messages_physical_event_id",table_name="oracle_activity_messages")
    op.drop_index("ix_oracle_activity_delivery",table_name="oracle_activity_messages")
    op.drop_index("ix_oracle_activity_messages_delivery_status",table_name="oracle_activity_messages")
    op.drop_table("oracle_activity_messages")
    op.drop_index("ix_oracle_activity_source_stream",table_name="oracle_activity_sources")
    op.drop_table("oracle_activity_sources")
    op.drop_column("actions", "oracle_activity_mode")
    op.drop_column("time_events", "delivery_contract")
