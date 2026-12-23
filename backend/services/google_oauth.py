
import os
import base64
import hashlib
import hmac
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode

import httpx
from authlib.integrations.httpx_client import AsyncOAuth2Client
from dotenv import load_dotenv
from joserfc import jwk, jwt
from joserfc.errors import JoseError
from joserfc.jwt import JWTClaimsRegistry

from backend.services.oauth_service import hash_oauth_value


# --------------------------------------------------
# GOOGLE CONFIGURATION
# --------------------------------------------------

PROJECT_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(PROJECT_ROOT / ".env")

GOOGLE_DISCOVERY_URL = (
    "https://accounts.google.com/.well-known/openid-configuration"
)

GOOGLE_ISSUER = "https://accounts.google.com"


def _get_google_client_id() -> str:
    client_id = os.getenv("GOOGLE_CLIENT_ID")
    if not client_id:
        raise GoogleOAuthError(
            "Google OAuth configuration is incomplete."
        )
    return client_id


def _get_google_oauth_config() -> tuple[str, str, str]:
    client_id = os.getenv("GOOGLE_CLIENT_ID")
    client_secret = os.getenv("GOOGLE_CLIENT_SECRET")
    redirect_uri = os.getenv("GOOGLE_REDIRECT_URI")

    if not client_id or not client_secret or not redirect_uri:
        raise GoogleOAuthError(
            "Google OAuth configuration is incomplete."
        )

    return client_id, client_secret, redirect_uri


class GoogleOAuthError(Exception):
    """Raised when Google OAuth or ID-token verification fails."""


@dataclass(frozen=True)
class GoogleIdentity:
    google_id: str
    email: str
    full_name: str
    profile_picture: str | None
    email_verified: bool


# --------------------------------------------------
# DISCOVERY
# --------------------------------------------------

async def get_google_discovery():
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(GOOGLE_DISCOVERY_URL)
            response.raise_for_status()
            return response.json()

    except httpx.HTTPError as exc:
        raise GoogleOAuthError(
            "Unable to retrieve Google OpenID configuration."
        ) from exc


# --------------------------------------------------
# PKCE CHALLENGE
# --------------------------------------------------

def generate_code_challenge(code_verifier: str) -> str:
    digest = hashlib.sha256(
        code_verifier.encode("ascii")
    ).digest()

    return base64.urlsafe_b64encode(
        digest
    ).rstrip(b"=").decode("ascii")


# --------------------------------------------------
# GOOGLE AUTHORIZATION URL
# --------------------------------------------------

async def create_google_authorization_url(credentials):
    client_id, _, redirect_uri = _get_google_oauth_config()

    discovery = await get_google_discovery()

    # Explicitly generate the S256 challenge.
    code_challenge = generate_code_challenge(
        credentials.code_verifier
    )

    parameters = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "state": credentials.state,
        "nonce": credentials.nonce,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "prompt": "select_account",
    }

    return (
        discovery["authorization_endpoint"]
        + "?"
        + urlencode(parameters)
    )


# --------------------------------------------------
# GOOGLE AUTHORIZATION CODE EXCHANGE
# --------------------------------------------------

async def exchange_google_code(
    code: str,
    code_verifier: str,
):
    client_id, client_secret, redirect_uri = _get_google_oauth_config()

    discovery = await get_google_discovery()

    try:
        async with AsyncOAuth2Client(
            client_id=client_id,
            client_secret=client_secret,
            redirect_uri=redirect_uri,
            token_endpoint_auth_method="client_secret_post",
        ) as client:

            token = await client.fetch_token(
                discovery["token_endpoint"],
                code=code,
                code_verifier=code_verifier,
                grant_type="authorization_code",
                redirect_uri=redirect_uri,
            )

    except Exception as exc:
        raise GoogleOAuthError(
            "Google authorization code exchange failed."
        ) from exc

    id_token = token.get("id_token")

    if not id_token:
        raise GoogleOAuthError(
            "Google did not return an ID token."
        )

    return id_token


# --------------------------------------------------
# GOOGLE ID TOKEN VERIFICATION
# --------------------------------------------------

async def verify_google_id_token(
    id_token: str,
    expected_nonce_hash: str,
):
    client_id = _get_google_client_id()
    discovery = await get_google_discovery()

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(discovery["jwks_uri"])
            response.raise_for_status()
            key_set_data = response.json()

        key_set = jwk.KeySet.import_key_set(key_set_data)
        # extract_compact parses structure and protected header only. Do not use
        # its payload as identity data; jwt.decode below verifies the signature.
        from joserfc.jws import extract_compact
        unverified = extract_compact(id_token.encode("ascii"))
        unverified_header = unverified.protected

        if unverified_header.get("alg") != "RS256":
            raise GoogleOAuthError(
                "Unsupported Google ID-token algorithm."
            )

        kid = unverified_header.get("kid")

        if not kid:
            raise GoogleOAuthError(
                "ID token is missing its key identifier."
            )

        signing_key = key_set.get_by_kid(kid)

        if signing_key is None:
            raise GoogleOAuthError(
                "Google signing key was not found."
            )

        token = jwt.decode(
            id_token,
            signing_key,
            algorithms=["RS256"],
        )

        claims = token.claims

        registry = JWTClaimsRegistry(
            iss={
                "essential": True,
                "value": GOOGLE_ISSUER,
            },
            aud={
                "essential": True,
                "value": client_id,
            },
            exp={"essential": True},
            iat={"essential": True},
            sub={"essential": True},
        )

        registry.validate(claims)

    except GoogleOAuthError:
        raise

    except (JoseError, httpx.HTTPError, ValueError, KeyError) as exc:
        raise GoogleOAuthError(
            "Google ID-token verification failed."
        ) from exc

    # Verify the nonce against the original OAuth transaction.
    nonce = claims.get("nonce")

    if (
        not isinstance(nonce, str)
        or not nonce
        or not hmac.compare_digest(
            hash_oauth_value(nonce),
            expected_nonce_hash,
        )
    ):
        raise GoogleOAuthError("Invalid OAuth nonce.")

    # Require a verified Google email.
    if claims.get("email_verified") is not True:
        raise GoogleOAuthError(
            "Google email is not verified."
        )

    email = claims.get("email")
    google_id = claims.get("sub")

    if not email or not google_id:
        raise GoogleOAuthError(
            "Google identity is incomplete."
        )

    return GoogleIdentity(
        google_id=google_id,
        email=email,
        full_name=claims.get("name") or email.split("@")[0],
        profile_picture=claims.get("picture"),
        email_verified=True,
    )
