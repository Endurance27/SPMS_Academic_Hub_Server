"""Support embedded lectures and timestamped attendance observations."""
import sqlalchemy as sa
from alembic import op

revision = "016_virtual_attendance"
down_revision = "015_graduation_file_storage"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("attendance_sessions", sa.Column("session_type", sa.String(16),
                                                   nullable=False, server_default="in-person"))
    op.add_column("attendance_sessions", sa.Column("jitsi_room_name", sa.String(64), unique=True))
    op.add_column("attendance_sessions", sa.Column("minimum_attendance_percent", sa.Integer(),
                                                   nullable=False, server_default="75"))
    op.add_column("attendance_sessions", sa.Column("jaas_session_id", sa.String(128)))
    op.create_table(
        "jaas_events",
        sa.Column("session_id", sa.UUID(), sa.ForeignKey("attendance_sessions.id", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("event_id", sa.String(128), primary_key=True),
        sa.Column("event_type", sa.String(32), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("user_id", sa.UUID()),
        sa.Column("participant_jid", sa.String(512)),
    )
    # Align the legacy Postgres enum with the ORM's string source column.
    op.execute("""
        ALTER TABLE attendance_records ALTER COLUMN source TYPE varchar(50)
        USING CASE source::text WHEN 'QR_SCAN' THEN 'QR scan'
              WHEN 'MANUAL_ENTRY' THEN 'Manual entry' ELSE source::text END
    """)


def downgrade():
    # The old schema cannot represent automatically generated records.
    op.execute("""
        ALTER TABLE attendance_records ALTER COLUMN source TYPE attendancerecordsource
        USING (CASE source WHEN 'QR scan' THEN 'QR_SCAN'
               WHEN 'Manual entry' THEN 'MANUAL_ENTRY' END)::attendancerecordsource
    """)
    op.drop_table("jaas_events")
    op.drop_column("attendance_sessions", "jaas_session_id")
    for name in ("minimum_attendance_percent", "jitsi_room_name", "session_type"):
        op.drop_column("attendance_sessions", name)
