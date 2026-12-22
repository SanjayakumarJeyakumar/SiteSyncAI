
import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models.user import User
from backend.models.user_session import UserSession


# Session lifetime: 7 days
SESSION_LIFETIME = timedelta(days=7)


def generate_session_token() -> str:
    """
    Generate a cryptographically secure random session token.

    token_urlsafe(32) generates 32 random bytes and encodes
    them into a URL-safe string.
    """
    return secrets.token_urlsafe(32)


def hash_session_token(raw_token: str) -> str:
    """
    Convert the raw session token into a SHA-256 hash.
    Only this hash is stored in PostgreSQL.
    """
    return hashlib.sha256(
        raw_token.encode("utf-8")
    ).hexdigest()


async def create_session(
    db: AsyncSession,
    user: User,
) -> tuple[str, UserSession]:
    """
    Create a new persistent session for a user.

    Returns:
        raw_token: Sent to the browser as an HTTP-only cookie.
        session: Database session record.
    """
    raw_token = generate_session_token()
    token_hash = hash_session_token(raw_token)

    expires_at = datetime.now(timezone.utc) + SESSION_LIFETIME

    session = UserSession(
        user_id=user.id,
        session_token_hash=token_hash,
        expires_at=expires_at,
    )

    db.add(session)
    await db.commit()
    await db.refresh(session)

    return raw_token, session


async def get_valid_session(
    db: AsyncSession,
    raw_token: str,
) -> tuple[UserSession, User] | None:
    """
    Validate a session token and return its session and user.

    Expired, revoked, missing, or inactive-user sessions
    are rejected.
    """
    if not raw_token:
        return None

    token_hash = hash_session_token(raw_token)
    now = datetime.now(timezone.utc)

    result = await db.execute(
        select(UserSession, User)
        .join(User, User.id == UserSession.user_id)
        .where(
            UserSession.session_token_hash == token_hash,
            UserSession.expires_at > now,
            UserSession.revoked_at.is_(None),
            User.is_active.is_(True),
        )
    )

    record = result.one_or_none()

    if record is None:
        return None

    session, user = record

    # Update last-used timestamp.
    await db.execute(
        update(UserSession)
        .where(UserSession.id == session.id)
        .values(last_used_at=now)
    )
    await db.commit()

    return session, user


async def revoke_session(
    db: AsyncSession,
    raw_token: str,
) -> bool:
    """
    Revoke a session using its original browser token.

    Returns True if a session was revoked.
    """
    if not raw_token:
        return False

    token_hash = hash_session_token(raw_token)
    now = datetime.now(timezone.utc)

    result = await db.execute(
        update(UserSession)
        .where(
            UserSession.session_token_hash == token_hash,
            UserSession.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    )

    await db.commit()

    return result.rowcount > 0


async def revoke_all_user_sessions(
    db: AsyncSession,
    user_id: UUID,
) -> int:
    """
    Revoke all active sessions belonging to a user.

    Useful for account-wide logout or security incidents.
    """
    now = datetime.now(timezone.utc)

    result = await db.execute(
        update(UserSession)
        .where(
            UserSession.user_id == user_id,
            UserSession.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    )

    await db.commit()

    return result.rowcount
