
import logging
from pathlib import Path
import shutil
import uuid
from typing import Literal
from fastapi import HTTPException, status
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models.project import Project
from backend.models.project_file import ProjectFile
from backend.models.project_member import ProjectMember, ProjectRole
from backend.schemas.project import ProjectCreate, ProjectUpdate

PROJECT_READ_ROLES = frozenset(
    {"owner", ProjectRole.ADMIN, ProjectRole.ENGINEER, ProjectRole.VIEWER}
)
PROJECT_WRITE_ROLES = frozenset(
    {"owner", ProjectRole.ADMIN, ProjectRole.ENGINEER}
)
PROJECT_ADMIN_ROLES = frozenset({"owner", ProjectRole.ADMIN})
PROJECT_OWNER_ROLES = frozenset({"owner"})

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
UPLOAD_DIR = PROJECT_ROOT / "storage" / "uploads"
PROCESSED_DIR = PROJECT_ROOT / "storage" / "processed"



async def get_project_role(
    db: AsyncSession,
    project_id: uuid.UUID,
    user_id: uuid.UUID,
) -> ProjectRole | Literal["owner"] | None:
    """
    Return the user's role in a project.

    Ownership is stored in projects.owner_id.
    Membership roles are stored in project_members.
    """

    project_statement = select(Project).where(
        Project.id == project_id
    )

    project_result = await db.execute(project_statement)
    project = project_result.scalar_one_or_none()

    if project is None:
        return None

    if project.owner_id == user_id:
        return "owner"

    membership_statement = select(ProjectMember.role).where(
        ProjectMember.project_id == project_id,
        ProjectMember.user_id == user_id,
    )

    membership_result = await db.execute(membership_statement)

    return membership_result.scalar_one_or_none()


async def require_project_role(
    db: AsyncSession,
    project_id: uuid.UUID,
    user_id: uuid.UUID,
    allowed_roles: frozenset[ProjectRole | Literal["owner"]],
    *,
    forbidden_detail: str = "You do not have permission to perform this action.",
) -> ProjectRole | Literal["owner"]:
    """Verify the user's database-backed role for a project.

    Raises:
        404 Not Found when the project does not exist or the user is not a member.
        403 Forbidden when the user belongs to the project but lacks a required role
        (including unknown/invalid role values).
    """
    role = await get_project_role(db, project_id, user_id)
    if role is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found.",
        )
    if role not in allowed_roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=forbidden_detail,
        )
    return role



async def create_project(
    db: AsyncSession,
    project_data: ProjectCreate,
    owner_id: uuid.UUID,
) -> Project:
    """
    Create a project owned by the authenticated user.
    """

    project = Project(
        project_name=project_data.project_name,
        description=project_data.description,
        location=project_data.location,
        owner_id=owner_id,
    )

    db.add(project)

    await db.commit()
    await db.refresh(project)

    return project


async def get_user_projects(
    db: AsyncSession,
    user_id: uuid.UUID,
) -> list[Project]:
    """
    Retrieve projects owned by or shared with the user.
    """

    statement = (
        select(Project)
        .outerjoin(
            ProjectMember,
            ProjectMember.project_id == Project.id,
        )
        .where(
            or_(
                Project.owner_id == user_id,
                ProjectMember.user_id == user_id,
            )
        )
        .distinct()
        .order_by(Project.created_at.desc())
    )

    result = await db.execute(statement)

    return list(result.scalars().all())



async def get_project_by_id(
    db: AsyncSession,
    project_id: uuid.UUID,
    user_id: uuid.UUID,
) -> Project | None:
    """
    Retrieve one project if the user owns it or is a member.
    """

    statement = (
        select(Project)
        .outerjoin(
            ProjectMember,
            ProjectMember.project_id == Project.id,
        )
        .where(
            Project.id == project_id,
            or_(
                Project.owner_id == user_id,
                ProjectMember.user_id == user_id,
            ),
        )
        .distinct()
    )

    result = await db.execute(statement)

    return result.scalar_one_or_none()



async def update_project(
    db: AsyncSession,
    project_id: uuid.UUID,
    user_id: uuid.UUID,
    project_data: ProjectUpdate,
) -> Project | None:
    """
    Update a project if the user is its owner or an admin.
    """

    statement = (
        select(Project)
        .where(
            Project.id == project_id,
            or_(
                Project.owner_id == user_id,
                Project.id.in_(
                    select(ProjectMember.project_id).where(
                        ProjectMember.user_id == user_id,
                        ProjectMember.role == ProjectRole.ADMIN,
                    )
                ),
            ),
        )
    )

    result = await db.execute(statement)
    project = result.scalar_one_or_none()

    if project is None:
        return None

    update_data = project_data.model_dump(
        exclude_unset=True
    )

    if not update_data:
        raise ValueError("At least one field must be provided.")

    for field, value in update_data.items():
        setattr(project, field, value)

    await db.commit()
    await db.refresh(project)

    return project


def _collect_safe_storage_targets(storage_paths: list[str]) -> list[tuple[Path | None, Path | None]]:
    """Resolve upload files and processed directories strictly within storage roots."""
    uploads_root = UPLOAD_DIR.resolve()
    processed_root = PROCESSED_DIR.resolve()
    targets: list[tuple[Path | None, Path | None]] = []

    for raw_path in storage_paths:
        if not raw_path:
            continue
        source_path: Path | None = None
        processed_dir: Path | None = None

        candidate_source = Path(raw_path).resolve()
        try:
            candidate_source.relative_to(uploads_root)
            source_path = candidate_source
        except ValueError:
            logger.warning("Skipping out-of-root project storage path during deletion: %s", candidate_source)

        stem = candidate_source.stem
        if stem and source_path is not None:
            candidate_processed = (processed_root / stem).resolve()
            try:
                candidate_processed.relative_to(processed_root)
                if candidate_processed != processed_root:
                    processed_dir = candidate_processed
            except ValueError:
                logger.warning("Skipping out-of-root processed directory during deletion: %s", candidate_processed)

        if source_path is not None or processed_dir is not None:
            targets.append((source_path, processed_dir))

    return targets


def cleanup_project_storage_artifacts(
    project_id: uuid.UUID,
    targets: list[tuple[Path | None, Path | None]],
) -> None:
    """Best-effort post-commit cleanup of project upload files and processed dirs."""
    for source_path, processed_dir in targets:
        if source_path is not None:
            try:
                source_path.unlink(missing_ok=True)
            except OSError:
                logger.exception(
                    "Could not remove deleted project source file for project_id=%s path=%s",
                    project_id,
                    source_path,
                )

        if processed_dir is not None:
            try:
                shutil.rmtree(processed_dir)
            except FileNotFoundError:
                pass
            except OSError:
                logger.exception(
                    "Could not remove deleted project processed directory for project_id=%s path=%s",
                    project_id,
                    processed_dir,
                )


async def delete_project(
    db: AsyncSession,
    project_id: uuid.UUID,
    user_id: uuid.UUID,
) -> bool:
    """
    Delete a project only if the current user is its owner.

    Storage artifacts are gathered before deletion, the database commit happens
    first, and filesystem cleanup runs only after the commit succeeds so DB rows
    can never be left pointing at deleted files.
    """

    statement = select(Project).where(
        Project.id == project_id,
        Project.owner_id == user_id,
    )

    result = await db.execute(statement)
    project = result.scalar_one_or_none()

    if project is None:
        return False

    file_paths_result = await db.execute(
        select(ProjectFile.storage_path).where(ProjectFile.project_id == project_id)
    )
    storage_targets = _collect_safe_storage_targets(list(file_paths_result.scalars().all()))

    await db.delete(project)
    await db.commit()

    cleanup_project_storage_artifacts(project_id, storage_targets)
    return True
