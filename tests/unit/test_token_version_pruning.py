"""Pruning of old token versions after each write (issue #61).

Runs the real store against an in-memory Secret Manager. Google bills for every
version that isn't destroyed, so each write keeps only the new version and the
one before it.
"""

from __future__ import annotations

import json
import logging
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from google.api_core import exceptions as gax_exc

from qbsvc.api.client import QBClient
from qbsvc.auth import secret_manager
from qbsvc.auth.oauth_state import OAuthStateStore
from qbsvc.auth.secret_manager import SecretManagerTokenStore
from qbsvc.auth.tokens import TokenData
from qbsvc.config import Settings, get_settings
from qbsvc.deps import get_oauth_state_store, get_token_store
from qbsvc.exceptions import TokenStoreError
from qbsvc.main import create_app

PARENT = "projects/test-project/secrets/test-token-secret"


def _tokens(label: str = "new", expires_in: float = 3600) -> TokenData:
    return TokenData(
        access_token=f"access-{label}",
        refresh_token=f"refresh-{label}",
        realm_id="realm-1",
        expires_at=time.time() + expires_in,
    )


class FakeSecretManager:
    def __init__(self, versions: dict[int, str] | None = None, next_number=None):
        self.states = dict(versions or {})
        self.payloads = {
            n: json.dumps(_tokens(f"v{n}").to_dict()).encode() for n in self.states
        }
        self.next_number = next_number or max(self.states, default=0) + 1
        self.destroy_calls: list[int] = []
        self.list_calls = 0
        self.add_error: Exception | None = None
        self.list_error: Exception | None = None
        self.destroy_errors: dict[int, Exception] = {}
        self.ignore_filter = False
        self.stale_latest: int | None = None

    def add_secret_version(self, request, **_):
        if self.add_error:
            raise self.add_error
        n = self.next_number
        self.next_number += 1
        self.states[n] = "ENABLED"
        self.payloads[n] = request["payload"]["data"]
        # The API answers with the project number, not the ID in the request.
        return SimpleNamespace(name=f"projects/42/secrets/s/versions/{n}")

    def list_secret_versions(self, request, **_):
        self.list_calls += 1
        if self.list_error:
            raise self.list_error
        hide_destroyed = request.get("filter") and not self.ignore_filter
        # Lexicographic order, so code relying on list order gets 9 vs 10 wrong.
        for n in sorted(self.states, key=str):
            if hide_destroyed and self.states[n] == "DESTROYED":
                continue
            yield SimpleNamespace(
                name=f"{PARENT}/versions/{n}",
                state=SimpleNamespace(name=self.states[n]),
            )

    def destroy_secret_version(self, request, **_):
        n = int(request["name"].rsplit("/", 1)[-1])
        self.destroy_calls.append(n)
        if n in self.destroy_errors:
            raise self.destroy_errors[n]
        self.states[n] = "DESTROYED"

    def access_secret_version(self, request, **_):
        key = request["name"].rsplit("/", 1)[-1]
        if key == "latest":
            if not self.states:
                raise gax_exc.NotFound("no versions")
            n = self.stale_latest or max(self.states)
        else:
            n = int(key)
        if self.states[n] != "ENABLED":
            raise gax_exc.FailedPrecondition(f"version is {self.states[n]}")
        return SimpleNamespace(payload=SimpleNamespace(data=self.payloads[n]))

    @property
    def live(self) -> list[int]:
        return sorted(n for n, s in self.states.items() if s != "DESTROYED")


def _enabled(*numbers: int) -> dict[int, str]:
    return {n: "ENABLED" for n in numbers}


def _store(fake: FakeSecretManager) -> SecretManagerTokenStore:
    return SecretManagerTokenStore("test-project", "test-token-secret", client=fake)


def test_keeps_the_new_and_previous_versions_and_destroys_the_rest():
    fake = FakeSecretManager(_enabled(1, 2, 3, 4))
    _store(fake).save(_tokens())
    assert fake.live == [4, 5]
    assert fake.states[4] == "ENABLED"
    assert sorted(fake.destroy_calls) == [1, 2, 3]


@pytest.mark.parametrize("existing", [(), (7,)])
def test_nothing_destroyed_with_two_or_fewer_versions(existing):
    fake = FakeSecretManager(_enabled(*existing))
    _store(fake).save(_tokens())
    assert fake.destroy_calls == []
    assert len(fake.live) == len(existing) + 1


def test_repeated_saves_settle_at_two_versions():
    fake = FakeSecretManager()
    store = _store(fake)
    for _ in range(12):
        store.save(_tokens())
    assert fake.live == [11, 12]


def test_previous_version_is_found_across_gaps():
    fake = FakeSecretManager(_enabled(2, 5, 9), next_number=20)
    _store(fake).save(_tokens())
    assert fake.live == [9, 20]


def test_versions_are_ordered_numerically():
    # As strings, "9" > "10" > "11", which would keep 9 and destroy 10.
    fake = FakeSecretManager(_enabled(8, 9, 10))
    _store(fake).save(_tokens())
    assert fake.live == [10, 11]


def test_higher_versions_from_another_instance_are_kept():
    fake = FakeSecretManager(_enabled(1, 2, 3, 5, 6), next_number=4)
    _store(fake).save(_tokens())
    assert fake.live == [3, 4, 5, 6]


@pytest.mark.parametrize("ignore_filter", [False, True])
def test_destroyed_versions_are_skipped_and_never_count_as_previous(ignore_filter):
    fake = FakeSecretManager(
        {1: "DESTROYED", 2: "ENABLED", 3: "ENABLED", 4: "DESTROYED"}
    )
    fake.ignore_filter = ignore_filter
    _store(fake).save(_tokens())
    assert fake.destroy_calls == [2]
    assert fake.live == [3, 5]


def test_disabled_versions_are_destroyed_too():
    fake = FakeSecretManager({1: "DISABLED", 2: "ENABLED"})
    _store(fake).save(_tokens())
    assert fake.live == [2, 3]


@pytest.mark.parametrize("error", [gax_exc.NotFound, gax_exc.FailedPrecondition])
def test_losing_a_destroy_race_is_not_a_failure(error, caplog):
    fake = FakeSecretManager(_enabled(1, 2, 3))
    fake.destroy_errors[1] = error("already destroyed")
    with caplog.at_level(logging.WARNING):
        _store(fake).save(_tokens())
    assert sorted(fake.destroy_calls) == [1, 2]
    assert caplog.records == []


@pytest.mark.parametrize("write", ["save", "clear"])
def test_nothing_is_listed_or_destroyed_when_the_add_fails(write):
    fake = FakeSecretManager(_enabled(1, 2, 3))
    fake.add_error = gax_exc.ServiceUnavailable("503")
    store = _store(fake)
    with pytest.raises(TokenStoreError):
        store.save(_tokens()) if write == "save" else store.clear()
    assert fake.list_calls == 0
    assert fake.destroy_calls == []


def test_clear_prunes_too():
    fake = FakeSecretManager(_enabled(1, 2, 3))
    store = _store(fake)
    store.clear()
    assert fake.live == [3, 4]
    assert store.load() is None


def test_one_failed_destroy_does_not_block_the_others_and_is_retried(caplog):
    fake = FakeSecretManager(_enabled(1, 2, 3))
    fake.destroy_errors[1] = gax_exc.ServiceUnavailable("503")
    store = _store(fake)
    with caplog.at_level(logging.WARNING):
        store.save(_tokens())
    assert fake.live == [1, 3, 4]
    assert [r.message for r in caplog.records] == ["token_version_prune_failed"]

    fake.destroy_errors.clear()
    store.save(_tokens())
    assert fake.live == [4, 5]


def test_prune_stops_at_its_time_budget_and_the_next_write_continues(monkeypatch):
    fake = FakeSecretManager(_enabled(*range(1, 11)))
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(
        secret_manager, "time", SimpleNamespace(monotonic=lambda: clock.now)
    )
    destroy = fake.destroy_secret_version

    def slow_destroy(request, **kwargs):
        clock.now += 0.5
        destroy(request, **kwargs)

    fake.destroy_secret_version = slow_destroy
    store = _store(fake)
    store.save(_tokens())
    assert fake.destroy_calls == [1, 2, 3, 4]
    for _ in range(3):
        store.save(_tokens())
    assert fake.live == [13, 14]


@pytest.mark.parametrize("step", ["list", "destroy"])
def test_refresh_succeeds_when_cleanup_fails(step, monkeypatch, caplog):
    fake = FakeSecretManager(_enabled(1, 2, 3))
    fake.payloads[3] = json.dumps(_tokens("old", expires_in=-60).to_dict()).encode()
    if step == "list":
        fake.list_error = gax_exc.PermissionDenied("denied")
    else:
        fake.destroy_errors = {n: gax_exc.PermissionDenied("denied") for n in (1, 2)}
    monkeypatch.setattr(
        "qbsvc.auth.oauth.httpx.post",
        lambda url, **_: httpx.Response(
            200,
            json={
                "access_token": "access-rotated",
                "refresh_token": "refresh-rotated",
                "expires_in": 3600,
            },
            request=httpx.Request("POST", url),
        ),
    )
    store = _store(fake)
    settings = Settings(intuit_client_id="id", intuit_client_secret="shh")
    client = QBClient(token_store=store, settings=settings)
    try:
        with caplog.at_level(logging.INFO):
            client.ensure_ready()
    finally:
        client.close()

    saved = store.load()
    assert saved is not None and saved.refresh_token == "refresh-rotated"
    warnings = [r for r in caplog.records if r.message == "token_version_prune_failed"]
    assert len(warnings) == 1
    logged = " ".join(str(r.__dict__) for r in caplog.records)
    assert "rotated" not in logged and "access-" not in logged


def test_admin_oauth_callback_prunes(monkeypatch):
    get_settings.cache_clear()
    monkeypatch.setattr(
        "qbsvc.routes.admin_oauth.oauth_mod.exchange_code", lambda **_: _tokens()
    )
    fake = FakeSecretManager(_enabled(1, 2, 3))
    states = OAuthStateStore(ttl_seconds=600)
    app = create_app()
    app.dependency_overrides[get_oauth_state_store] = lambda: states
    app.dependency_overrides[get_token_store] = lambda: _store(fake)
    resp = TestClient(app, follow_redirects=False).get(
        "/admin/oauth/callback",
        params={"code": "c", "realmId": "realm-1", "state": states.create()},
    )
    assert resp.status_code < 400
    assert fake.live == [3, 4]


# --- `latest` lagging behind a prune ---------------------------------------


def test_load_reads_newest_by_number_when_latest_points_at_a_destroyed_version():
    fake = FakeSecretManager({9: "DESTROYED", 10: "ENABLED", 11: "ENABLED"})
    fake.stale_latest = 9
    loaded = _store(fake).load()
    assert loaded is not None and loaded.access_token == "access-v11"


def test_load_uses_the_version_it_wrote_when_the_listing_is_unavailable():
    fake = FakeSecretManager(_enabled(1, 2, 3))
    store = _store(fake)
    store.save(_tokens("mine"))
    fake.stale_latest = 1
    fake.list_error = gax_exc.ServiceUnavailable("503")
    loaded = store.load()
    assert loaded is not None and loaded.access_token == "access-mine"


@pytest.mark.parametrize("state", ["DISABLED", "DESTROYED"])
def test_load_never_falls_back_to_an_older_token(state):
    fake = FakeSecretManager({1: "ENABLED", 2: state})
    assert _store(fake).load() is None
