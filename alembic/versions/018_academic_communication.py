"""Missing-grade workflow and announcement history."""
import sqlalchemy as sa

from alembic import op

revision = "018_academic_communication"
down_revision = "017_attendance_proximity"
branch_labels = None
depends_on = None


def reference(name, table):
    return sa.Column(name, sa.UUID(), sa.ForeignKey(table + ".id"), nullable=False)


def timestamp(name="created_at"):
    return sa.Column(name, sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)


def upgrade():
    op.create_table(
        "grade_cases",
        sa.Column("id", sa.UUID(), primary_key=True),
        reference("student_id", "users"),
        reference("course_id", "courses"),
        reference("semester_id", "semesters"),
        sa.Column("escalated_at", sa.DateTime(timezone=True)),
        sa.Column("component", sa.String(120), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        timestamp(),
        timestamp("updated_at"),
        sa.UniqueConstraint(
            "student_id", "course_id", "semester_id", "component", name="uq_grade_component"
        ),
    )
    op.create_index("ix_grade_cases_course_id", "grade_cases", ["course_id"])
    op.create_table(
        "grade_events",
        reference("case_id", "grade_cases"),
        sa.Column("version", sa.Integer(), nullable=False),
        reference("actor_id", "users"),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        timestamp(),
        sa.PrimaryKeyConstraint("case_id", "version"),
    )
    op.create_table(
        "announcements",
        sa.Column("id", sa.UUID(), primary_key=True),
        reference("author_id", "users"),
        sa.Column("title", sa.String(180), nullable=False),
        sa.Column("priority", sa.String(10), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("audience", sa.JSON(), nullable=False),
        sa.Column("recipient_count", sa.Integer(), nullable=False),
        timestamp(),
        sa.Column("withdrawn_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_announcements_author_id", "announcements", ["author_id"])
    op.create_index(
        "ix_notifications_entity", "notifications", ["entity_type", "entity_id", "recipient_id"]
    )
    op.create_index(
        "ix_attendance_session_student", "attendance_records", ["session_id", "student_id"]
    )


def downgrade():
    op.drop_index("ix_attendance_session_student", table_name="attendance_records")
    op.drop_index("ix_notifications_entity", table_name="notifications")
    for table in ("announcements", "grade_events", "grade_cases"):
        op.drop_table(table)
