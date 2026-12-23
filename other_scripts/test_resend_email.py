import asyncio

from backend.services.email_service import send_email


async def main():
    result = await send_email(
        recipient="sanjayakumarjks@gmail.com",
        subject="SiteSyncAI Email Integration Test",
        html_content="""
        <h2>SiteSyncAI Email Test</h2>
        <p>Resend email integration is working.</p>
        <p>This is a test email from the SiteSyncAI backend.</p>
        """,
    )

    print("Email result:", result)


if __name__ == "__main__":
    asyncio.run(main())