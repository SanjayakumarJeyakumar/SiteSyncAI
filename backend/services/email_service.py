
import os

import resend
from dotenv import load_dotenv


# Load environment variables from project root.
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(PROJECT_ROOT / ".env")


# Configure Resend API key.
RESEND_API_KEY = os.getenv("RESEND_API_KEY")

if not RESEND_API_KEY:
    raise RuntimeError(
        "RESEND_API_KEY is missing from the environment."
    )

resend.api_key = RESEND_API_KEY


async def send_email(
    recipient: str,
    subject: str,
    html_content: str,
) -> dict:
    """
    Send an email using the Resend API.
    """

    params: resend.Emails.SendParams = {
        "from": "SiteSyncAI <onboarding@resend.dev>",
        "to": [recipient],
        "subject": subject,
        "html": html_content,
    }

    try:
        response = await resend.Emails.send_async(params)
        return {
            "success": True,
            "email_id": response.get("id"),
        }

    except Exception as error:
        print(f"Email delivery failed: {type(error).__name__}")
        print(f"Error details: {error}")

        return {
        "success": False,
        "email_id": None,
    }