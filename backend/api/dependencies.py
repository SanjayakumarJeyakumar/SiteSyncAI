
import os

from fastapi import Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database.connection import get_db
from backend.models.user import User


async def get_current_user(
    db: AsyncSession = Depends(get_db),
) -> User:
    """
    Return the temporary development user.

    This dependency is strictly for local development.
    It must be replaced by Google OIDC authentication
    before production deployment.
    """

    app_env = os.getenv("APP_ENV", "").strip().lower()

    # Never allow this authentication bypass outside development.
    if app_env != "development":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Development authentication is disabled.",
        )

    dev_email = os.getenv("DEV_USER_EMAIL")

    if not dev_email:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="DEV_USER_EMAIL is not configured.",
        )

    # Find the existing development user.
    result = await db.execute(
        select(User).where(User.email == dev_email)
    )

    user = result.scalar_one_or_none()

    # Create the user if this is the first development request.
    if user is None:
        user = User(
            google_id="local-development-user",
            email=dev_email,
            full_name="SiteSyncAI Developer",
            is_active=True,
        )

        db.add(user)
        await db.commit()
        await db.refresh(user)

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This user account is inactive.",
        )

    return user
