
import asyncio
import sys

from backend.database.connection import AsyncSessionLocal, engine
from backend.services.oauth_service import (
    generate_oauth_credentials,
    create_oauth_transaction,
    consume_oauth_transaction,
)


async def main():
    asyncio.set_event_loop_policy(
        asyncio.WindowsSelectorEventLoopPolicy()
    )

    credentials = generate_oauth_credentials()

    try:
        async with AsyncSessionLocal() as db:
            # 1. Create transaction
            created = await create_oauth_transaction(
                db,
                credentials,
            )

            print("Created transaction:", created.id)

            # 2. Consume transaction
            consumed = await consume_oauth_transaction(
                db,
                credentials.state,
            )

            print(
                "First consumption:",
                "SUCCESS" if consumed else "FAILED",
            )

            if consumed is None:
                raise RuntimeError("Transaction consumption failed")

            print(
                "PKCE verifier matches:",
                consumed.code_verifier == credentials.code_verifier,
            )

            # 3. Attempt replay
            replay = await consume_oauth_transaction(
                db,
                credentials.state,
            )

            print(
                "Second consumption:",
                "REJECTED" if replay is None else "UNEXPECTED SUCCESS",
            )

            if replay is not None:
                raise RuntimeError("OAuth transaction replay was accepted")

            if consumed.code_verifier != credentials.code_verifier:
                raise RuntimeError("Stored PKCE verifier mismatch")

            print("\nOAuth transaction lifecycle passed.")

    finally:
        await engine.dispose()


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(
            asyncio.WindowsSelectorEventLoopPolicy()
        )

    asyncio.run(main())
