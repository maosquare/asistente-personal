"""Microsoft personal-account authentication with OS-secured token storage."""

import hashlib
import os
from collections.abc import Mapping
from typing import Any

import keyring
import msal

KEYRING_SERVICE = "asistente-personal"
KEYRING_USERNAME = "msal-token-cache"
CLIENT_ID_ENV = "ASSISTANT_MSAL_CLIENT_ID"
AUTHORITY = "https://login.microsoftonline.com/consumers"
SCOPES = ("Files.Read", "offline_access")
MSA_TENANT_ID = "9188040d-6c67-4c5b-b112-36a304b66dad"


class AuthenticationError(Exception):
    """Raised when personal-account authentication cannot be completed."""


class MicrosoftAuthProvider:
    """Acquire Microsoft personal-account tokens and persist cache in keyring."""

    def __init__(self, client_id: str | None = None) -> None:
        configured_client_id = client_id or os.environ.get(CLIENT_ID_ENV)
        if not configured_client_id:
            raise AuthenticationError("Microsoft client ID is not configured.")

        self.cache = msal.SerializableTokenCache()
        try:
            serialized_cache = keyring.get_password(
                KEYRING_SERVICE, KEYRING_USERNAME
            )
            if serialized_cache:
                self.cache.deserialize(serialized_cache)
        except Exception as error:
            raise AuthenticationError("Secure token cache is unavailable.") from error

        try:
            self.application = msal.PublicClientApplication(
                configured_client_id,
                authority=AUTHORITY,
                token_cache=self.cache,
            )
        except Exception as error:
            raise AuthenticationError("Microsoft authentication is unavailable.") from error

    def begin_device_flow(self) -> dict[str, Any]:
        """Start a device-code flow; the caller displays its user instructions."""
        try:
            flow = self.application.initiate_device_flow(scopes=list(SCOPES))
        except Exception as error:
            raise AuthenticationError("Device-code authentication failed.") from error
        if not isinstance(flow, dict) or not flow.get("device_code"):
            raise AuthenticationError("Device-code authentication failed.")
        return flow

    def complete_device_flow(self, flow: dict[str, Any]) -> str:
        """Complete a device-code flow and return its verified access token."""
        try:
            result = self.application.acquire_token_by_device_flow(flow)
        except Exception as error:
            raise AuthenticationError("Device-code authentication failed.") from error
        return self._accept_token_result(result)

    def acquire_token_silent(self) -> str | None:
        """Return a cached/refreshed token, or None when silent auth is unavailable."""
        try:
            accounts = self.application.get_accounts()
            if not accounts:
                return None
            result = self.application.acquire_token_silent(
                list(SCOPES), account=accounts[0]
            )
        except Exception as error:
            raise AuthenticationError("Silent authentication failed.") from error
        if result is None:
            return None
        return self._accept_token_result(result)

    def account_key(self) -> str:
        """Return a stable, non-reversible key for the cached account."""
        try:
            accounts = self.application.get_accounts()
        except Exception as error:
            raise AuthenticationError("Silent authentication failed.") from error
        account_id = accounts[0].get("home_account_id") if accounts else None
        if not isinstance(account_id, str) or not account_id:
            raise AuthenticationError("Personal account identity is unavailable.")
        return hashlib.sha256(account_id.encode("utf-8")).hexdigest()

    def _accept_token_result(self, result: Mapping[str, Any]) -> str:
        access_token = result.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise AuthenticationError("Microsoft did not return an access token.")

        claims = result.get("id_token_claims")
        tenant_id = claims.get("tid") if isinstance(claims, Mapping) else None
        if not isinstance(tenant_id, str) or tenant_id.casefold() != MSA_TENANT_ID:
            self._clear_cache()
            raise AuthenticationError("Only Microsoft personal accounts are allowed.")

        self._persist_cache()
        return access_token

    def _persist_cache(self) -> None:
        try:
            keyring.set_password(
                KEYRING_SERVICE, KEYRING_USERNAME, self.cache.serialize()
            )
        except Exception as error:
            raise AuthenticationError("Secure token cache could not be saved.") from error

    def _clear_cache(self) -> None:
        try:
            self.cache.deserialize("{}")
            if keyring.get_password(KEYRING_SERVICE, KEYRING_USERNAME) is not None:
                keyring.delete_password(KEYRING_SERVICE, KEYRING_USERNAME)
        except Exception as error:
            raise AuthenticationError("Secure token cache could not be cleared.") from error
