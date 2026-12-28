"""harden progress composite foreign keys

Revision ID: f1c7a9e3b204
Revises: e9b4c2d71a08
Create Date: 2026-12-24 15:50:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "f1c7a9e3b204"
down_revision: Union[str, Sequence[str], None] = "e9b4c2d71a08"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Enforce composite ownership FKs on element_progress and progress_snapshots."""
    # Supporting unique keys for 2-column snapshot FKs.
    op.create_unique_constraint(
        "uq_progress_baselines_id_project",
        "progress_baselines",
        ["id", "project_id"],
    )
    op.create_unique_constraint(
        "uq_work_packages_id_baseline",
        "work_packages",
        ["id", "baseline_id"],
    )

    # Replace single-column evidence FKs on element_progress with same-WPE composite FKs.
    op.drop_constraint(
        "element_progress_last_accepted_evidence_id_fkey",
        "element_progress",
        type_="foreignkey",
    )
    op.drop_constraint(
        "element_progress_last_measurement_evidence_id_fkey",
        "element_progress",
        type_="foreignkey",
    )
    op.create_foreign_key(
        "fk_element_progress_last_accepted_same_wpe",
        "element_progress",
        "progress_evidence",
        ["last_accepted_evidence_id", "work_package_element_id"],
        ["id", "work_package_element_id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_element_progress_last_measurement_same_wpe",
        "element_progress",
        "progress_evidence",
        ["last_measurement_evidence_id", "work_package_element_id"],
        ["id", "work_package_element_id"],
        ondelete="RESTRICT",
    )

    # Replace single-column baseline/package FKs on progress_snapshots with composite FKs.
    op.drop_constraint(
        "progress_snapshots_baseline_id_fkey",
        "progress_snapshots",
        type_="foreignkey",
    )
    op.drop_constraint(
        "progress_snapshots_work_package_id_fkey",
        "progress_snapshots",
        type_="foreignkey",
    )
    op.create_foreign_key(
        "fk_progress_snapshots_baseline_project",
        "progress_snapshots",
        "progress_baselines",
        ["baseline_id", "project_id"],
        ["id", "project_id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_progress_snapshots_package_baseline",
        "progress_snapshots",
        "work_packages",
        ["work_package_id", "baseline_id"],
        ["id", "baseline_id"],
        ondelete="RESTRICT",
    )


def downgrade() -> None:
    """Restore single-column FKs and drop supporting unique constraints."""
    op.drop_constraint(
        "fk_progress_snapshots_package_baseline",
        "progress_snapshots",
        type_="foreignkey",
    )
    op.drop_constraint(
        "fk_progress_snapshots_baseline_project",
        "progress_snapshots",
        type_="foreignkey",
    )
    op.create_foreign_key(
        "progress_snapshots_baseline_id_fkey",
        "progress_snapshots",
        "progress_baselines",
        ["baseline_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "progress_snapshots_work_package_id_fkey",
        "progress_snapshots",
        "work_packages",
        ["work_package_id"],
        ["id"],
        ondelete="RESTRICT",
    )

    op.drop_constraint(
        "fk_element_progress_last_measurement_same_wpe",
        "element_progress",
        type_="foreignkey",
    )
    op.drop_constraint(
        "fk_element_progress_last_accepted_same_wpe",
        "element_progress",
        type_="foreignkey",
    )
    op.create_foreign_key(
        "element_progress_last_accepted_evidence_id_fkey",
        "element_progress",
        "progress_evidence",
        ["last_accepted_evidence_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "element_progress_last_measurement_evidence_id_fkey",
        "element_progress",
        "progress_evidence",
        ["last_measurement_evidence_id"],
        ["id"],
        ondelete="RESTRICT",
    )

    op.drop_constraint(
        "uq_work_packages_id_baseline",
        "work_packages",
        type_="unique",
    )
    op.drop_constraint(
        "uq_progress_baselines_id_project",
        "progress_baselines",
        type_="unique",
    )
