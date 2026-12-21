
import uuid

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models.project import Project
from backend.models.project_member import ProjectMember, ProjectRole
from backend.schemas.project import ProjectCreate, ProjectUpdate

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


async def delete_project(
    db: AsyncSession,
    project_id: uuid.UUID,
    user_id: uuid.UUID,
) -> bool:
    """
    Delete a project only if the current user is its owner.
    """

    statement = select(Project).where(
        Project.id == project_id,
        Project.owner_id == user_id,
    )

    result = await db.execute(statement)
    project = result.scalar_one_or_none()

    if project is None:
        return False

    await db.delete(project)
    await db.commit()

    return True
