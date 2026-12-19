"""One shared exam printing calendar and department booking history."""
import sqlalchemy as sa

from alembic import op

revision = "019_exam_printing"
down_revision = "018_academic_communication"
branch_labels = None
depends_on = None


def actor(name, nullable=True):
    return sa.Column(name, sa.UUID(), sa.ForeignKey("users.id"), nullable=nullable)


def upgrade():
    op.create_table(
        "printing_slots",
        sa.Column("id", sa.UUID(), primary_key=True),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        actor("created_by_id", False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        actor("cancelled_by_id"),
        sa.Column("cancelled_at", sa.DateTime(timezone=True)),
        sa.Column("cancellation_reason", sa.String(500)),
        sa.CheckConstraint("ends_at > starts_at", name="ck_printing_duration"),
    )
    # PostgreSQL ranges default to [start, end), so adjacent appointments are valid.
    op.execute(
        """ALTER TABLE printing_slots ADD CONSTRAINT ex_printing_overlap
        EXCLUDE USING gist (tstzrange(starts_at, ends_at) WITH &&)
        WHERE (cancelled_at IS NULL)"""
    )
    op.create_index("ix_printing_start", "printing_slots", ["starts_at"])
    op.create_table(
        "printing_requests",
        sa.Column("id", sa.UUID(), primary_key=True),
        sa.Column("slot_id", sa.UUID(), sa.ForeignKey("printing_slots.id"), nullable=False),
        sa.Column("department_id", sa.UUID(), sa.ForeignKey("departments.id"), nullable=False),
        actor("requested_by_id", False),
        sa.Column(
            "requested_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("paper_count", sa.Integer()),
        sa.Column("estimated_pages", sa.Integer()),
        sa.Column("status", sa.String(16), nullable=False),
        actor("reviewed_by_id"),
        sa.Column("reviewed_at", sa.DateTime(timezone=True)),
        sa.Column("review_reason", sa.String(500)),
        actor("released_by_id"),
        sa.Column("released_at", sa.DateTime(timezone=True)),
        sa.Column("release_reason", sa.String(500)),
        sa.CheckConstraint(
            "status IN ('pending','approved','rejected','withdrawn','cancelled')",
            name="ck_printing_status",
        ),
        sa.CheckConstraint(
            "status <> 'rejected' OR coalesce(length(trim(review_reason)),0)>0",
            name="ck_printing_rejection",
        ),
    )
    op.create_index(
        "uq_printing_hold",
        "printing_requests",
        ["slot_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('pending','approved')"),
    )
    op.create_index(
        "ix_printing_department", "printing_requests", ["department_id", "requested_at"]
    )


def downgrade():
    op.drop_table("printing_requests")
    op.drop_table("printing_slots")
