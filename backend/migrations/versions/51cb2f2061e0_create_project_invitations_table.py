"""create project invitations table

Revision ID: 51cb2f2061e0
Revises: eb8245f1a7f5
Create Date: 2026-12-21 17:02:53.504160

"""
from typing import Sequence, Union
from sqlalchemy.dialects import postgresql
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '51cb2f2061e0'
down_revision: Union[str, Sequence[str], None] = 'eb8245f1a7f5'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None



def upgrade() -> None:
    """Upgrade schema."""

    invitation_status_enum = postgresql.ENUM(
        'pending',
        'accepted',
        'revoked',
        'expired',
        name='invitation_status',
    )

    invitation_status_enum.create(op.get_bind(), checkfirst=True)

    op.create_table(
        'project_invitations',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('project_id', sa.UUID(), nullable=False),
        sa.Column('invited_email', sa.String(length=320), nullable=False),
        sa.Column('invited_by', sa.UUID(), nullable=True),

        sa.Column(
            'role',
            postgresql.ENUM(
                'admin',
                'engineer',
                'viewer',
                name='project_role',
                create_type=False,
            ),
            nullable=False,
        ),

        sa.Column('token_hash', sa.String(length=64), nullable=False),

        sa.Column(
            'status',
            postgresql.ENUM(
                'pending',
                'accepted',
                'revoked',
                'expired',
                name='invitation_status',
                create_type=False,
            ),
            server_default='pending',
            nullable=False,
        ),

        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            'created_at',
            sa.DateTime(timezone=True),
            server_default=sa.text('now()'),
            nullable=False,
        ),

        sa.ForeignKeyConstraint(
            ['invited_by'], ['users.id'], ondelete='SET NULL'
        ),
        sa.ForeignKeyConstraint(
            ['project_id'], ['projects.id'], ondelete='CASCADE'
        ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('token_hash'),
    )

    op.create_index(
        op.f('ix_project_invitations_invited_by'),
        'project_invitations',
        ['invited_by'],
        unique=False,
    )

    op.create_index(
        op.f('ix_project_invitations_project_id'),
        'project_invitations',
        ['project_id'],
        unique=False,
    )

    op.create_index(
        'uq_pending_invitation_project_email',
        'project_invitations',
        ['project_id', 'invited_email'],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )




def downgrade() -> None:
    """Downgrade schema."""

    op.drop_index(
        'uq_pending_invitation_project_email',
        table_name='project_invitations',
        postgresql_where=sa.text("status = 'pending'"),
    )

    op.drop_index(
        op.f('ix_project_invitations_project_id'),
        table_name='project_invitations',
    )

    op.drop_index(
        op.f('ix_project_invitations_invited_by'),
        table_name='project_invitations',
    )

    op.drop_table('project_invitations')

    invitation_status_enum = postgresql.ENUM(
        'pending',
        'accepted',
        'revoked',
        'expired',
        name='invitation_status',
    )

    invitation_status_enum.drop(op.get_bind(), checkfirst=True)
