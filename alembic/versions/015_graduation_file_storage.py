"""Store graduation uploads as files instead of candidate records.

Revision ID: 015_graduation_file_storage
Revises: 014_fix_attendance_record_status
"""
import sqlalchemy as sa
from alembic import op

revision = "015_graduation_file_storage"
down_revision = "014_fix_attendance_record_status"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("graduation_submissions", sa.Column("file_content", sa.LargeBinary(), nullable=True))
    op.add_column("graduation_submissions", sa.Column("content_type", sa.String(length=255), nullable=True))
    op.add_column("graduation_submissions", sa.Column("file_size", sa.Integer(), nullable=True))
    op.add_column("graduation_submissions", sa.Column("year_group", sa.String(length=50), nullable=True))
    op.execute("UPDATE graduation_submissions SET year_group = academic_year")
    op.alter_column("graduation_submissions", "year_group", nullable=False)
    op.drop_table("graduation_candidates")


def downgrade() -> None:
    op.create_table(
        "graduation_candidates",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("submission_id", sa.UUID(), nullable=False),
        sa.Column("student_number", sa.String(length=50), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("programme", sa.String(length=255), nullable=True),
        sa.Column("student_id", sa.UUID(), nullable=True),
        sa.Column("academic_clearance", sa.Boolean(), nullable=True),
        sa.Column("financial_clearance", sa.Boolean(), nullable=True),
        sa.Column("issues", sa.ARRAY(sa.String()), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
        sa.ForeignKeyConstraint(["student_id"], ["users.id"]),
        sa.ForeignKeyConstraint(["submission_id"], ["graduation_submissions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("id"),
    )
    op.drop_column("graduation_submissions", "file_size")
    op.drop_column("graduation_submissions", "content_type")
    op.drop_column("graduation_submissions", "file_content")
    op.drop_column("graduation_submissions", "year_group")
