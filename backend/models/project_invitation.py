
import uuid
from datetime import datetime
from enum import Enum
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.models.project import Project
from backend.models.user import User
from sqlalchemy import (
    DateTime,
    Enum as SQLAlchemyEnum,
    ForeignKey,
    Index,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from backend.database.base import Base
from backend.models.project_member import ProjectRole


class InvitationStatus(str, Enum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    REVOKED = "revoked"
    EXPIRED = "expired"


class ProjectInvitation(Base):
    __tablename__ = "project_invitations"

    __table_args__ = (
        Index(
            "uq_pending_invitation_project_email",
            "project_id",
            "invited_email",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    invited_email: Mapped[str] = mapped_column(
        String(320),
        nullable=False,
    )

    invited_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    role: Mapped[ProjectRole] = mapped_column(
        SQLAlchemyEnum(
            ProjectRole,
            name="project_role",
            values_callable=lambda enum: [
                member.value for member in enum
            ],
        ),
        nullable=False,
    )

    token_hash: Mapped[str] = mapped_column(
        String(64),
        unique=True,
        nullable=False,
    )

    status: Mapped[InvitationStatus] = mapped_column(
        SQLAlchemyEnum(
            InvitationStatus,
            name="invitation_status",
            values_callable=lambda enum: [
                member.value for member in enum
            ],
        ),
        default=InvitationStatus.PENDING,
        server_default="pending",
        nullable=False,
    )

    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


    project: Mapped["Project"] = relationship(
        "Project",
        foreign_keys=[project_id],
    )

    inviter: Mapped["User | None"] = relationship(
        "User",
        foreign_keys=[invited_by],
    )
