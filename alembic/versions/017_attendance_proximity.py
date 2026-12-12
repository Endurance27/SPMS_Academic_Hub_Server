"""Optional venue radius and fixed check-in location for physical attendance."""
import sqlalchemy as sa
from alembic import op

revision = "017_attendance_proximity"
down_revision = "016_virtual_attendance"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("attendance_sessions", sa.Column("proximity_radius_m", sa.Integer()))
    op.add_column("attendance_sessions", sa.Column("venue_latitude", sa.Float()))
    op.add_column("attendance_sessions", sa.Column("venue_longitude", sa.Float()))


def downgrade():
    for name in ("venue_longitude", "venue_latitude", "proximity_radius_m"):
        op.drop_column("attendance_sessions", name)
