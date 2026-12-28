"""change progress audit and evidence source FKs from SET NULL to RESTRICT

Revision ID: a8d3f5c19e42
Revises: f1c7a9e3b204
Create Date: 2026-12-24 15:56:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "a8d3f5c19e42"
down_revision: Union[str, Sequence[str], None] = "f1c7a9e3b204"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# (constraint_name, source_table, local_col, ref_table, ref_col)
_TARGET_FKS = (
    ("progress_baselines_created_by_fkey", "progress_baselines", "created_by", "users", "id"),
    ("progress_baselines_approved_by_fkey", "progress_baselines", "approved_by", "users", "id"),
    ("progress_evidence_inspection_id_fkey", "progress_evidence", "inspection_id", "inspections", "id"),
    ("progress_evidence_project_file_id_fkey", "progress_evidence", "project_file_id", "project_files", "id"),
    ("progress_evidence_inference_job_id_fkey", "progress_evidence", "inference_job_id", "inference_jobs", "id"),
    ("progress_evidence_recorded_by_fkey", "progress_evidence", "recorded_by", "users", "id"),
    ("progress_evidence_reviews_reviewed_by_fkey", "progress_evidence_reviews", "reviewed_by", "users", "id"),
)


def upgrade() -> None:
    """Switch progress evidence source and audit actor FKs to ON DELETE RESTRICT."""
    for name, src_table, local_col, ref_table, ref_col in _TARGET_FKS:
        op.drop_constraint(name, src_table, type_="foreignkey")
        op.create_foreign_key(
            name,
            src_table,
            ref_table,
            [local_col],
            [ref_col],
            ondelete="RESTRICT",
        )


def downgrade() -> None:
    """Restore previous ON DELETE SET NULL policies on the affected FKs."""
    for name, src_table, local_col, ref_table, ref_col in reversed(_TARGET_FKS):
        op.drop_constraint(name, src_table, type_="foreignkey")
        op.create_foreign_key(
            name,
            src_table,
            ref_table,
            [local_col],
            [ref_col],
            ondelete="SET NULL",
        )
