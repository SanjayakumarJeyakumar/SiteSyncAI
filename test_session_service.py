
import asyncio
import sys

from sqlalchemy import select

from backend.database.connection import AsyncSessionLocal, engine
from backend.models.user import User
from backend.models.user_session import UserSession
from backend.services.session_service import (
    create_session,
    get_valid_session,
    hash_session_token,
    revoke_session,
)


async def main():
    async with AsyncSessionLocal() as db:
        # 1. Find the existing development user.
        result = await db.execute(
            select(User).where(
                User.google_id == "local-development-user"
            )
        )
        user = result.scalar_one_or_none()

        if user is None:
            print("ERROR: Development user not found.")
            return

        print("Development user found:", user.email)

        # 2. Create a session.
        raw_token, session = await create_session(db, user)

        print("\nSESSION CREATED")
        print("Session ID:", session.id)
        print("Expiry:", session.expires_at)

        # 3. Verify raw token is not stored in database.
        stored_result = await db.execute(
            select(UserSession).where(
                UserSession.id == session.id
            )
        )
        stored_session = stored_result.scalar_one()

        assert stored_session.session_token_hash == hash_session_token(
            raw_token
        )
        assert stored_session.session_token_hash != raw_token

        print("PASS: Only the token hash is stored.")

        # 4. Validate the session.
        validation = await get_valid_session(db, raw_token)

        assert validation is not None
        assert validation[1].id == user.id

        print("PASS: Valid session accepted.")

        # 5. Revoke the session.
        revoked = await revoke_session(db, raw_token)

        assert revoked is True

        print("PASS: Session revoked.")

        # 6. Ensure revoked session is rejected.
        validation_after_revoke = await get_valid_session(
            db,
            raw_token,
        )

        assert validation_after_revoke is None

        print("PASS: Revoked session rejected.")

        print("\nALL SESSION TESTS PASSED.")


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(
            asyncio.WindowsSelectorEventLoopPolicy()
        )

    try:
        asyncio.run(main())
    finally:
        asyncio.run(engine.dispose())
