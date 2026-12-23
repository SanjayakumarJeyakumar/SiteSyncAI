
import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models.oauth_transaction import OAuthTransaction


# OAuth transactions should only remain valid briefly.
OAUTH_TRANSACTION_LIFETIME = timedelta(minutes=10)


@dataclass(frozen=True)
class OAuthCredentials:
    """Temporary values required to initiate Google OAuth."""

    state: str
    nonce: str
    code_verifier: str
    code_challenge: str


def hash_oauth_value(value: str) -> str:
    """Return the SHA-256 hash of an OAuth value."""
    return hashlib.sha256(
        value.encode("utf-8")
    ).hexdigest()


def generate_oauth_credentials() -> OAuthCredentials:
    """
    Generate cryptographically secure OAuth values.

    PKCE uses S256:
    code_challenge = BASE64URL(SHA256(code_verifier))
    """
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    code_verifier = secrets.token_urlsafe(64)

    challenge_digest = hashlib.sha256(
        code_verifier.encode("ascii")
    ).digest()

    import base64

    code_challenge = (
        base64.urlsafe_b64encode(challenge_digest)
        .rstrip(b"=")
        .decode("ascii")
    )

    return OAuthCredentials(
        state=state,
        nonce=nonce,
        code_verifier=code_verifier,
        code_challenge=code_challenge,
    )


async def create_oauth_transaction(
    db: AsyncSession,
    credentials: OAuthCredentials,
) -> OAuthTransaction:
    """Persist an OAuth transaction before redirecting to Google."""

    transaction = OAuthTransaction(
        state_hash=hash_oauth_value(credentials.state),
        nonce_hash=hash_oauth_value(credentials.nonce),
        code_verifier=credentials.code_verifier,
        expires_at=(
            datetime.now(timezone.utc)
            + OAUTH_TRANSACTION_LIFETIME
        ),
    )

    db.add(transaction)
    await db.commit()
    await db.refresh(transaction)

    return transaction


async def consume_oauth_transaction(
    db: AsyncSession,
    state: str,
) -> OAuthTransaction | None:
    """
    Validate and consume an OAuth transaction exactly once.

    DELETE ... RETURNING makes consumption atomic:
    concurrent callbacks cannot both retrieve the same transaction.
    """

    if not state:
        return None

    state_hash = hash_oauth_value(state)
    now = datetime.now(timezone.utc)

    statement = (
        delete(OAuthTransaction)
        .where(
            OAuthTransaction.state_hash == state_hash,
            OAuthTransaction.expires_at > now,
        )
        .returning(OAuthTransaction)
    )

    result = await db.execute(statement)
    transaction = result.scalar_one_or_none()

    await db.commit()

    return transaction


async def delete_expired_oauth_transactions(
    db: AsyncSession,
) -> int:
    """Remove expired OAuth transactions to prevent table buildup."""

    now = datetime.now(timezone.utc)

    result = await db.execute(
        delete(OAuthTransaction).where(
            OAuthTransaction.expires_at <= now
        )
    )

    await db.commit()

    return result.rowcount
