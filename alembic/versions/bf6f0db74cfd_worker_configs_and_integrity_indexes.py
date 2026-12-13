"""worker_configs_and_integrity_indexes

Revision ID: bf6f0db74cfd
Revises: a1b2c3d4e5f6
Create Date: 2026-12-14 01:52:29.454644

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "bf6f0db74cfd"
down_revision: Union[str, None] = "a1b2c3d4e5f6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "worker_configs",
        sa.Column("id", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("capture_interval_sec", sa.Integer(), server_default=sa.text("3"), nullable=False),
        sa.Column("analytics_interval_sec", sa.Integer(), server_default=sa.text("6"), nullable=False),
        sa.Column("window_frames_count", sa.Integer(), server_default=sa.text("10"), nullable=False),
        sa.Column("idle_pixel_threshold", sa.Float(), server_default=sa.text("15.0"), nullable=False),
        sa.Column("reid_similarity_threshold", sa.Float(), server_default=sa.text("0.78"), nullable=False),
        sa.Column("frame_retention_minutes", sa.Integer(), server_default=sa.text("5"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_worker_configs_singleton"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.execute("INSERT INTO worker_configs (id) VALUES (1) ON CONFLICT (id) DO NOTHING")

    op.create_index(
        "ix_camera_frame_analyses_project_captured_at_desc",
        "camera_frame_analyses",
        ["project_id", sa.literal_column("captured_at DESC")],
        unique=False,
    )
    op.create_index(
        "ix_camera_interval_analytics_project_interval_end_desc",
        "camera_interval_analytics",
        ["project_id", sa.literal_column("interval_end DESC")],
        unique=False,
    )

    # Deduplicate any legacy duplicate assignments before enforcing UNIQUE(project_id, user_id)
    op.execute(
        """
        DELETE FROM project_assignments
        WHERE id IN (
            SELECT id FROM (
                SELECT id,
                       ROW_NUMBER() OVER (
                           PARTITION BY project_id, user_id
                           ORDER BY assigned_at DESC, id DESC
                       ) AS rn
                FROM project_assignments
            ) ranked
            WHERE ranked.rn > 1
        )
        """
    )
    op.create_unique_constraint(
        "uq_project_assignments_project_user",
        "project_assignments",
        ["project_id", "user_id"],
    )

    # Deduplicate any legacy duplicate global SystemSetting rows (project_id IS NULL)
    op.execute(
        """
        DELETE FROM system_settings
        WHERE id IN (
            SELECT id FROM (
                SELECT id,
                       ROW_NUMBER() OVER (
                           ORDER BY updated_at DESC, id DESC
                       ) AS rn
                FROM system_settings
                WHERE project_id IS NULL
            ) ranked
            WHERE ranked.rn > 1
        )
        """
    )
    op.create_index(
        "uq_system_settings_global",
        "system_settings",
        [sa.literal_column("(1)")],
        unique=True,
        postgresql_where=sa.text("project_id IS NULL"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_system_settings_global",
        table_name="system_settings",
        postgresql_where=sa.text("project_id IS NULL"),
    )
    op.drop_constraint(
        "uq_project_assignments_project_user",
        "project_assignments",
        type_="unique",
    )
    op.drop_index(
        "ix_camera_interval_analytics_project_interval_end_desc",
        table_name="camera_interval_analytics",
    )
    op.drop_index(
        "ix_camera_frame_analyses_project_captured_at_desc",
        table_name="camera_frame_analyses",
    )
    op.drop_table("worker_configs")
