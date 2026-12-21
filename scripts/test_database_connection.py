
import asyncio

# Windows compatibility for Psycopg 3 async connections.
if __import__("sys").platform == "win32":
    asyncio.set_event_loop_policy(
        asyncio.WindowsSelectorEventLoopPolicy()
    )

from sqlalchemy import text

from backend.database.connection import engine


async def test_database_connection():
    try:
        async with engine.connect() as connection:
            result = await connection.execute(text("SELECT 1"))
            value = result.scalar_one()

            print("Database connection: SUCCESS")
            print("Test query result:", value)

            database_info = await connection.execute(
                text("""
                    SELECT
                        current_database(),
                        current_user,
                        version()
                """)
            )

            database, user, version = database_info.one()

            print("Database:", database)
            print("User:", user)
            print("PostgreSQL:", version.split(",")[0])

    except Exception as error:
        print("Database connection: FAILED")
        print("Error:", str(error))
        raise

    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(test_database_connection())
