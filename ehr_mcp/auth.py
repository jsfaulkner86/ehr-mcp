"""
SMART-on-FHIR Backend Services Authentication

Implements the SMART Backend Services Authorization spec:
https://hl7.org/fhir/smart-app-launch/backend-services.html

Vendor-agnostic: works with any conformant FHIR R4 server.
Used by Epic (SMART v2), Cerner, Oracle Health, and others.

Flow:
  1. Load RSA private key
  2. Build a signed JWT client assertion (RS384)
  3. POST to token endpoint with client_credentials grant
  4. Receive and cache the bearer token
  5. Auto-refresh when token expires
"""

import asyncio
import os
import time
import uuid
import logging
from pathlib import Path

import jwt
import httpx

logger = logging.getLogger(__name__)


class ConfigurationError(RuntimeError):
    """EHR-MCP is missing a setting. The message names the setting, never a value."""

# Without AKSP enforcement: read access to every resource type get_patient_context
# can assemble. Under enforcement the scope is derived per agent (smart_scopes.py).
DEFAULT_SCOPE = (
    "system/Patient.read system/Condition.read system/MedicationRequest.read "
    "system/AllergyIntolerance.read system/Observation.read system/Encounter.read "
    "system/DiagnosticReport.read"
)


class SMARTBackendAuth:
    """
    SMART-on-FHIR Backend Services token manager.
    Thread-safe, auto-refreshing bearer token cache.
    """

    def __init__(
        self,
        token_url: str | None = None,
        client_id: str | None = None,
        private_key_path: str | None = None,
        scope: str | None = None,
    ):
        self.token_url = token_url or os.getenv("SMART_TOKEN_URL")
        self.client_id = client_id or os.getenv("SMART_CLIENT_ID")
        self.private_key_path = private_key_path or os.getenv("SMART_PRIVATE_KEY_PATH", "./keys/private_key.pem")
        self.scope = scope or os.getenv("SMART_SCOPE", DEFAULT_SCOPE)

        self._token: str | None = None
        self._token_expires_at: float = 0
        self._private_key: str | None = None
        # One token request at a time: parallel FHIR calls that all find the
        # token expired wait for one refresh instead of each requesting a token.
        self._lock = asyncio.Lock()

        self._load_private_key()

    def _load_private_key(self):
        key_path = Path(self.private_key_path)
        if key_path.exists():
            self._private_key = key_path.read_text()
            logger.info(f"Loaded SMART private key from {key_path}")
        else:
            logger.warning(
                f"Private key not found at {key_path}. "
                "Generate with: openssl genrsa -out keys/private_key.pem 2048"
            )

    def _require_config(self) -> tuple[str, str]:
        """The token URL and private key, or ConfigurationError naming what is missing."""
        if not self.token_url:
            raise ConfigurationError("SMART_TOKEN_URL is not set")
        if not self.client_id:
            raise ConfigurationError("SMART_CLIENT_ID is not set")
        if not self._private_key:
            raise ConfigurationError("SMART private key not loaded (SMART_PRIVATE_KEY_PATH)")
        return self.token_url, self._private_key

    def _build_client_assertion(self) -> str:
        """Build a signed JWT for the client_credentials grant."""
        token_url, private_key = self._require_config()
        now = int(time.time())
        payload = {
            "iss": self.client_id,
            "sub": self.client_id,
            "aud": token_url,
            "jti": str(uuid.uuid4()),
            "iat": now,
            "exp": now + 300,  # 5 minute expiry per SMART spec
        }
        return jwt.encode(payload, private_key, algorithm="RS384")

    def _cached_token(self) -> str | None:
        """The cached token if it is valid for at least another 60 seconds."""
        if self._token and time.time() < self._token_expires_at - 60:
            return self._token
        return None

    def invalidate(self) -> None:
        """Drop the cached token, e.g. after the FHIR server rejected it (HTTP 401)."""
        self._token = None
        self._token_expires_at = 0

    async def get_token(self) -> str:
        """Return a valid bearer token, refreshing if expired."""
        token = self._cached_token()
        if token:
            return token
        async with self._lock:
            # Another caller may have refreshed it while this one waited.
            return self._cached_token() or await self._request_token()

    async def _request_token(self) -> str:
        logger.info("Requesting new SMART backend services token...")
        assertion = self._build_client_assertion()

        async with httpx.AsyncClient() as client:
            response = await client.post(
                self._require_config()[0],
                data={
                    "grant_type": "client_credentials",
                    "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
                    "client_assertion": assertion,
                    "scope": self.scope,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=30,
            )
            response.raise_for_status()
            token_data = response.json()

        token: str = token_data["access_token"]
        self._token = token
        self._token_expires_at = time.time() + token_data.get("expires_in", 3600)
        logger.info("SMART token acquired successfully.")
        return token
