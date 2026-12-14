"""stage8_constraints_and_indexes

Revision ID: 237dd5b86c97
Revises: d36a794611aa
Create Date: 2026-12-14 21:42:25.843503

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "237dd5b86c97"
down_revision: Union[str, None] = "d36a794611aa"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Close older duplicate active special status windows per project before adding partial unique index
    op.execute(
        """
        WITH ranked AS (
            SELECT
                id,
                ROW_NUMBER() OVER (
                    PARTITION BY project_id
                    ORDER BY start_time DESC, id DESC
                ) AS rn
            FROM special_status_windows
            WHERE actual_end_time IS NULL
        )
        UPDATE special_status_windows AS ssw
        SET
            actual_end_time = NOW(),
            close_comment = COALESCE(
                ssw.close_comment,
                'Автоматически закрыто при дедупликации миграцией'
            )
        FROM ranked
        WHERE ssw.id = ranked.id AND ranked.rn > 1
        """
    )

    # Deduplicate (type_id, sequence_order) in stage_templates before adding unique constraint
    op.execute(
        """
        WITH ranked AS (
            SELECT
                id,
                ROW_NUMBER() OVER (
                    PARTITION BY type_id, sequence_order
                    ORDER BY updated_at DESC, id DESC
                ) AS rn
            FROM stage_templates
        )
        DELETE FROM stage_templates
        WHERE id IN (SELECT id FROM ranked WHERE rn > 1)
        """
    )

    op.create_index(
        "ix_camera_frame_analyses_project_camera_captured_desc",
        "camera_frame_analyses",
        ["project_id", "camera_id", sa.literal_column("captured_at DESC")],
        unique=False,
    )
    op.create_index(
        op.f("ix_refresh_tokens_expires_at"),
        "refresh_tokens",
        ["expires_at"],
        unique=False,
    )
    op.create_index(
        "ix_special_status_windows_active_deadline",
        "special_status_windows",
        ["target_deadline"],
        unique=False,
        postgresql_where=sa.text("actual_end_time IS NULL"),
    )
    op.create_index(
        "uq_active_special_window_per_project",
        "special_status_windows",
        ["project_id"],
        unique=True,
        postgresql_where=sa.text("actual_end_time IS NULL"),
    )
    op.create_unique_constraint(
        "uq_stage_templates_type_order",
        "stage_templates",
        ["type_id", "sequence_order"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "uq_stage_templates_type_order", "stage_templates", type_="unique"
    )
    op.drop_index(
        "uq_active_special_window_per_project",
        table_name="special_status_windows",
        postgresql_where=sa.text("actual_end_time IS NULL"),
    )
    op.drop_index(
        "ix_special_status_windows_active_deadline",
        table_name="special_status_windows",
        postgresql_where=sa.text("actual_end_time IS NULL"),
    )
    op.drop_index(op.f("ix_refresh_tokens_expires_at"), table_name="refresh_tokens")
    op.drop_index(
        "ix_camera_frame_analyses_project_camera_captured_desc",
        table_name="camera_frame_analyses",
    )
