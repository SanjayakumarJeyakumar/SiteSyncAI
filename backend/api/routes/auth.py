
import os
import logging
from typing import Annotated

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
)
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.dependencies import SESSION_COOKIE_NAME, get_current_user
from backend.database.connection import get_db
from backend.models.user import User

from backend.services.oauth_service import (
    generate_oauth_credentials,
    create_oauth_transaction,
    consume_oauth_transaction,
)

from backend.services.google_oauth import (
    GoogleOAuthError,
    create_google_authorization_url,
    exchange_google_code,
    verify_google_id_token,
)

from backend.services.session_service import (
    create_session,
    revoke_session,
)


# --------------------------------------------------
# LOGGING
# --------------------------------------------------

logger = logging.getLogger(__name__)


# --------------------------------------------------
# ROUTER CONFIGURATION
# --------------------------------------------------

router = APIRouter(
    prefix="/api/v1/auth",
    tags=["Authentication"],
)


# --------------------------------------------------
# CONFIGURATION
# --------------------------------------------------

SESSION_LIFETIME_SECONDS = 7 * 24 * 60 * 60

FRONTEND_URL = os.getenv(
    "FRONTEND_URL",
    "http://localhost:5173",
)

APP_ENV = os.getenv("APP_ENV", "development")


# --------------------------------------------------
# SESSION COOKIE
# --------------------------------------------------

def set_session_cookie(response: Response, token: str):
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        secure=APP_ENV == "production",
        samesite="lax",
        max_age=SESSION_LIFETIME_SECONDS,
        path="/",
    )


# --------------------------------------------------
# GOOGLE LOGIN
# --------------------------------------------------

@router.get("/google/login")
async def google_login(
    db: Annotated[AsyncSession, Depends(get_db)],
):
    credentials = generate_oauth_credentials()

    await create_oauth_transaction(db, credentials)

    try:
        authorization_url = await create_google_authorization_url(
            credentials
        )

    except Exception:
        logger.exception("Failed to create Google authorization URL")

        raise HTTPException(
            status_code=502,
            detail="Unable to start Google authentication.",
        )

    return RedirectResponse(
        url=authorization_url,
        status_code=302,
    )


# --------------------------------------------------
# GOOGLE CALLBACK
# --------------------------------------------------

@router.get("/google/callback")
async def google_callback(
    db: Annotated[AsyncSession, Depends(get_db)],
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
):
    # Consume OAuth transaction exactly once.
    transaction = await consume_oauth_transaction(db, state)

    if transaction is None:
        logger.warning("OAuth callback rejected: invalid or expired state")

        return RedirectResponse(
            url=f"{FRONTEND_URL}/?login=invalid_state",
            status_code=303,
        )

    if error or not code:
        logger.warning("Google authorization was cancelled or failed")

        return RedirectResponse(
            url=f"{FRONTEND_URL}/?login=failed",
            status_code=303,
        )

    # Exchange authorization code and verify Google identity.
    try:
        id_token = await exchange_google_code(
            code=code,
            code_verifier=transaction.code_verifier,
        )

        identity = await verify_google_id_token(
            id_token=id_token,
            expected_nonce_hash=transaction.nonce_hash,
        )

    except GoogleOAuthError:
        logger.exception("Google OAuth verification failed")

        return RedirectResponse(
            url=f"{FRONTEND_URL}/?login=failed",
            status_code=303,
        )

    except Exception:
        logger.exception("Unexpected Google callback error")

        return RedirectResponse(
            url=f"{FRONTEND_URL}/?login=failed",
            status_code=303,
        )

    # --------------------------------------------------
    # FIND EXISTING USER
    # --------------------------------------------------

    result = await db.execute(
        select(User).where(
            User.google_id == identity.google_id
        )
    )

    user = result.scalar_one_or_none()

    # --------------------------------------------------
    # CREATE NEW USER IF NECESSARY
    # --------------------------------------------------

    if user is None:

        # Never automatically link accounts using email alone.
        result = await db.execute(
            select(User).where(
                User.email == identity.email
            )
        )

        existing_email_user = result.scalar_one_or_none()

        if existing_email_user is not None:
            logger.warning(
                "Google login rejected due to existing email account."
            )

            return RedirectResponse(
                url=f"{FRONTEND_URL}/?login=account_conflict",
                status_code=303,
            )

        user = User(
            google_id=identity.google_id,
            email=identity.email,
            full_name=identity.full_name,
            profile_picture=identity.profile_picture,
            email_verified=identity.email_verified,
            is_active=True,
        )

        db.add(user)

        try:
            await db.commit()
            await db.refresh(user)

        except Exception:
            await db.rollback()

            logger.exception("Failed to create Google user")

            return RedirectResponse(
                url=f"{FRONTEND_URL}/?login=failed",
                status_code=303,
            )

    # --------------------------------------------------
    # CHECK USER STATUS
    # --------------------------------------------------

    if not user.is_active:
        logger.warning(
            "Login rejected for inactive user: %s",
            user.id,
        )

        return RedirectResponse(
            url=f"{FRONTEND_URL}/?login=account_disabled",
            status_code=303,
        )

    # --------------------------------------------------
    # CREATE DATABASE-BACKED SESSION
    # --------------------------------------------------

    try:
        raw_token, user_session = await create_session(
            db,
            user,
        )

    except Exception:
        await db.rollback()

        logger.exception("Failed to create user session")

        return RedirectResponse(
            url=f"{FRONTEND_URL}/?login=failed",
            status_code=303,
        )

    # --------------------------------------------------
    # SET COOKIE AND REDIRECT
    # --------------------------------------------------

    response = RedirectResponse(
        url=f"{FRONTEND_URL}/?login=success",
        status_code=303,
    )

    set_session_cookie(response, raw_token)

    logger.info(
        "Google login successful for user ID: %s",
        user.id,
    )

    return response


# --------------------------------------------------
# CURRENT USER
# --------------------------------------------------

@router.get("/me")
async def get_me(
    current_user: Annotated[User, Depends(get_current_user)],
):
    return {
        "id": str(current_user.id),
        "email": current_user.email,
        "full_name": current_user.full_name,
        "profile_picture": current_user.profile_picture,
        "email_verified": current_user.email_verified,
    }


# --------------------------------------------------
# LOGOUT
# --------------------------------------------------

@router.post("/logout")
async def logout(
    request: Request,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    token = request.cookies.get(SESSION_COOKIE_NAME)

    if token:
        await revoke_session(
            db,
            token,
        )

    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        secure=APP_ENV == "production",
        samesite="lax",
    )

    return {
        "message": "Logged out successfully."
    }
