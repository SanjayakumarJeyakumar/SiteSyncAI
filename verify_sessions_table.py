
import asyncio
import sys

from sqlalchemy import text

from backend.database.connection import engine


async def main():
    async with engine.connect() as connection:
        result = await connection.execute(
            text("""
                SELECT
                    column_name,
                    data_type,
                    is_nullable,
                    column_default
                FROM information_schema.columns
                WHERE table_name = 'user_sessions'
                ORDER BY ordinal_position;
            """)
        )

        print("\nUSER_SESSIONS TABLE")
        print("-" * 75)

        for row in result.fetchall():
            print(row)

    await engine.dispose()


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(
            asyncio.WindowsSelectorEventLoopPolicy()
        )

    asyncio.run(main())
