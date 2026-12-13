import hashlib
import json
import logging
from collections.abc import Mapping
from typing import Any

import pytest

from asistente_personal import auth


class FakeTokenCache:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    def deserialize(self, state: str) -> None:
        self.data = json.loads(state)

    def serialize(self) -> str:
        return json.dumps(self.data)


class FakeApplication:
    def __init__(self, client_id: str, **kwargs: Any) -> None:
        self.client_id = client_id
        self.authority = kwargs["authority"]
        self.token_cache = kwargs["token_cache"]
        self.accounts: list[dict[str, str]] = []
        self.device_result: Mapping[str, Any] = {}
        self.silent_result: Mapping[str, Any] | None = None
        self.device_flow = {"device_code": "synthetic-device-secret"}
        self.initiated_scopes: list[str] | None = None

    def initiate_device_flow(self, scopes: list[str]) -> dict[str, str]:
        self.initiated_scopes = scopes
        return self.device_flow

    def acquire_token_by_device_flow(
        self, flow: dict[str, Any]
    ) -> Mapping[str, Any]:
        assert flow is self.device_flow
        return self.device_result

    def get_accounts(self) -> list[dict[str, str]]:
        return self.accounts

    def acquire_token_silent(
        self, scopes: list[str], account: dict[str, str]
    ) -> Mapping[str, Any] | None:
        assert scopes == list(auth.SCOPES)
        assert account is self.accounts[0]
        return self.silent_result


@pytest.fixture
def keyring_backend(monkeypatch: pytest.MonkeyPatch) -> dict[tuple[str, str], str]:
    values: dict[tuple[str, str], str] = {}

    def get_password(service: str, username: str) -> str | None:
        return values.get((service, username))

    def set_password(service: str, username: str, password: str) -> None:
        values[(service, username)] = password

    def delete_password(service: str, username: str) -> None:
        del values[(service, username)]

    monkeypatch.setattr(auth.keyring, "get_password", get_password)
    monkeypatch.setattr(auth.keyring, "set_password", set_password)
    monkeypatch.setattr(auth.keyring, "delete_password", delete_password)
    monkeypatch.setattr(auth.msal, "SerializableTokenCache", FakeTokenCache)
    monkeypatch.setattr(auth.msal, "PublicClientApplication", FakeApplication)
    return values


def new_provider() -> tuple[auth.MicrosoftAuthProvider, FakeApplication]:
    provider = auth.MicrosoftAuthProvider(client_id="synthetic-client-id")
    return provider, provider.application


def token_result(tenant_id: str = auth.MSA_TENANT_ID) -> dict[str, Any]:
    return {
        "access_token": "synthetic-access-token",
        "id_token_claims": {"tid": tenant_id},
    }


def test_device_flow_uses_consumer_authority_scopes_and_secure_cache(
    keyring_backend: dict[tuple[str, str], str], caplog: pytest.LogCaptureFixture
) -> None:
    provider, application = new_provider()
    application.device_result = token_result()

    with caplog.at_level(logging.DEBUG):
        flow = provider.begin_device_flow()
        token = provider.complete_device_flow(flow)

    assert application.client_id == "synthetic-client-id"
    assert application.authority == auth.AUTHORITY
    assert application.initiated_scopes == list(auth.SCOPES)
    assert token == "synthetic-access-token"
    assert keyring_backend[(auth.KEYRING_SERVICE, auth.KEYRING_USERNAME)]
    assert "synthetic-access-token" not in caplog.text
    assert "synthetic-device-secret" not in caplog.text


def test_silent_acquisition_refreshes_with_minimal_scopes(
    keyring_backend: dict[tuple[str, str], str],
) -> None:
    provider, application = new_provider()
    account = {"username": "synthetic@example.test"}
    application.accounts = [account]
    application.silent_result = token_result()

    assert provider.acquire_token_silent() == "synthetic-access-token"
    assert keyring_backend[(auth.KEYRING_SERVICE, auth.KEYRING_USERNAME)]


def test_account_key_is_a_stable_hash_of_home_account_id(
    keyring_backend: dict[tuple[str, str], str],
) -> None:
    provider, application = new_provider()
    application.accounts = [{"home_account_id": "synthetic-home-account"}]

    account_key = provider.account_key()

    assert account_key == hashlib.sha256(
        b"synthetic-home-account"
    ).hexdigest()
    assert "synthetic-home-account" not in account_key


def test_expired_silent_token_returns_none(
    keyring_backend: dict[tuple[str, str], str],
) -> None:
    provider, application = new_provider()
    application.accounts = [{"username": "synthetic@example.test"}]
    application.silent_result = None

    assert provider.acquire_token_silent() is None


def test_organizational_tenant_is_rejected_and_cached_tokens_are_cleared(
    keyring_backend: dict[tuple[str, str], str],
) -> None:
    key = (auth.KEYRING_SERVICE, auth.KEYRING_USERNAME)
    keyring_backend[key] = json.dumps({"old": "synthetic-cached-token"})
    provider, application = new_provider()
    application.device_result = token_result(
        "00000000-0000-0000-0000-000000000001"
    )

    with pytest.raises(auth.AuthenticationError, match="personal accounts"):
        provider.complete_device_flow(provider.begin_device_flow())

    assert provider.cache.serialize() == "{}"
    assert key not in keyring_backend


def test_keyring_cache_roundtrips_between_provider_instances(
    keyring_backend: dict[tuple[str, str], str],
) -> None:
    provider, application = new_provider()
    application.device_result = token_result()
    application.token_cache.data = {"cached": "synthetic-cache-value"}
    provider.complete_device_flow(provider.begin_device_flow())
    serialized = keyring_backend[(auth.KEYRING_SERVICE, auth.KEYRING_USERNAME)]

    restored_provider, _ = new_provider()

    assert restored_provider.cache.data == {"cached": "synthetic-cache-value"}
    assert serialized == restored_provider.cache.serialize()


def test_client_id_must_be_configured(
    monkeypatch: pytest.MonkeyPatch,
    keyring_backend: dict[tuple[str, str], str],
) -> None:
    monkeypatch.delenv(auth.CLIENT_ID_ENV, raising=False)

    with pytest.raises(auth.AuthenticationError, match="not configured"):
        auth.MicrosoftAuthProvider()


def test_client_id_can_be_read_from_environment(
    monkeypatch: pytest.MonkeyPatch,
    keyring_backend: dict[tuple[str, str], str],
) -> None:
    monkeypatch.setenv(auth.CLIENT_ID_ENV, "synthetic-environment-client-id")

    provider = auth.MicrosoftAuthProvider()

    assert provider.application.client_id == "synthetic-environment-client-id"
