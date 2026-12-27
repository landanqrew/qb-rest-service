from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any

from qbsvc.auth.tokens import TokenData
from qbsvc.exceptions import TokenStoreError

# Bound on each token read so a stalled Secret Manager call fails fast instead
# of hanging the request past the caller's own deadline. Writes keep the client
# default: a save persists a refresh token Intuit has already rotated, so giving
# up on it early is worse than waiting.
_LOAD_TIMEOUT_SECONDS = 10.0

# Pruning runs inline, inside the request that triggered the save, because Cloud
# Run throttles CPU once the response is sent. Normally it is one list and one
# destroy. The budget caps the added latency when there is a backlog; whatever
# is left over is picked up by the next write.
_PRUNE_BUDGET_SECONDS = 2.0
_DESTROY_TIMEOUT_SECONDS = 1.0

# Written by clear() to mark the connection as torn down. An empty JSON object
# has none of TokenData's required keys, so load() resolves it to None.
_TOMBSTONE = b"{}"

_log = logging.getLogger("qbsvc.token_store")


def _version_number(name: str) -> int:
    """Numeric version from `projects/*/secrets/*/versions/<n>`."""
    return int(name.rsplit("/", 1)[-1])


class SecretManagerTokenStore:
    """GCP Secret Manager-backed TokenStore.

    Persists the QBO token blob as JSON. Each write adds a new secret version
    and then destroys all but one of the older ones, because Google bills for
    each version that isn't destroyed. The version before the newest is kept,
    still enabled, as a manual fallback.

    Exposes `refresh_lock` (a `threading.Lock`) so the synchronous
    `QBClient` refresh path can serialize concurrent refreshes. Two
    concurrent refreshes against the same realm would otherwise race:
    the first invalidates the refresh token Intuit issued, and the
    second fails on a now-stale value. FastAPI runs sync route handlers
    in a threadpool, so `threading.Lock` is the right primitive for the
    current sync client.
    """

    def __init__(
        self,
        project_id: str,
        secret_name: str,
        *,
        client: Any,
    ):
        if not project_id:
            raise ValueError("project_id is required")
        if not secret_name:
            raise ValueError("secret_name is required")
        if client is None:
            raise ValueError("client is required")
        self._project = project_id
        self._secret = secret_name
        self._client = client
        self._lock = threading.Lock()
        # Highest version this process has written; see _load_newest_by_number.
        self._last_written = 0

    @property
    def refresh_lock(self) -> "threading.Lock":
        """Lock the synchronous refresh path holds across load → refresh →
        save. Memoized at the deps layer so every per-request QBClient
        injection shares the same lock instance.
        """
        return self._lock

    @property
    def _parent(self) -> str:
        return f"projects/{self._project}/secrets/{self._secret}"

    def _access(self, name: str) -> Any:
        return self._client.access_secret_version(
            request={"name": name}, timeout=_LOAD_TIMEOUT_SECONDS
        )

    def load(self) -> TokenData | None:
        from google.api_core import exceptions as gax_exc

        name = f"{self._parent}/versions/latest"
        try:
            response = self._access(name)
        except gax_exc.NotFound:
            return None
        except gax_exc.FailedPrecondition:
            response = self._load_newest_by_number()
            if response is None:
                return None
        except gax_exc.PermissionDenied as exc:
            raise TokenStoreError(
                f"Permission denied reading {name}: "
                "confirm the runtime service account has "
                "roles/secretmanager.secretAccessor on this secret."
            ) from exc

        try:
            data = json.loads(response.payload.data.decode("utf-8"))
            return TokenData.from_dict(data)
        except (json.JSONDecodeError, KeyError, TypeError, UnicodeDecodeError):
            return None

    def _load_newest_by_number(self) -> Any | None:
        """Read the newest version by number when `latest` is unusable.

        `latest` is not strongly consistent after an add, so when two writes
        land close together it can briefly point at a version that the second
        one's prune has just destroyed. Access by number is
        strongly consistent. Only the newest version is ever tried: if that one
        was disabled or destroyed, falling back to an older token would undo a
        disconnect or an operator's change.
        """
        from google.api_core import exceptions as gax_exc

        try:
            versions = {
                _version_number(v.name): v.state.name
                for v in self._client.list_secret_versions(
                    request={"parent": self._parent}, timeout=_LOAD_TIMEOUT_SECONDS
                )
            }
        except Exception as exc:
            _log.warning(
                "token_version_fallback_list_failed",
                extra={"secret": self._secret, "error": type(exc).__name__},
            )
            versions = {}

        newest = max(versions, default=0)
        if self._last_written > newest:
            newest = self._last_written
        elif versions.get(newest) != "ENABLED":
            return None

        try:
            return self._access(f"{self._parent}/versions/{newest}")
        except (gax_exc.NotFound, gax_exc.FailedPrecondition):
            return None

    def save(self, tokens: TokenData) -> None:
        from google.api_core import exceptions as gax_exc

        parent = self._parent
        payload = json.dumps(tokens.to_dict()).encode("utf-8")
        try:
            added = self._client.add_secret_version(
                request={"parent": parent, "payload": {"data": payload}}
            )
        except gax_exc.GoogleAPICallError as exc:
            # Intuit has already rotated the refresh token on its side. If we
            # cannot persist it, the next cold start dies on a now-invalid
            # token — surface the failure loudly instead of swallowing it.
            raise TokenStoreError(
                f"Failed to persist rotated token to {parent}: {exc}"
            ) from exc
        self._prune(added)

    def clear(self) -> None:
        from google.api_core import exceptions as gax_exc

        # Append a tombstone version: an empty JSON object that `load()` parses
        # back to None (no required keys), so the store reads as
        # not-authenticated. The secret itself must survive for a re-connect,
        # and the previous version only holds the token Intuit just revoked.
        parent = self._parent
        try:
            added = self._client.add_secret_version(
                request={"parent": parent, "payload": {"data": _TOMBSTONE}}
            )
        except gax_exc.GoogleAPICallError as exc:
            raise TokenStoreError(
                f"Failed to write disconnect tombstone to {parent}: {exc}"
            ) from exc
        self._prune(added)

    def _prune(self, added: Any) -> None:
        """Destroy every version below the one just added, except the highest.

        Best effort: the new version is already saved, so nothing here may
        raise. Higher versions are left alone because another instance may have
        just written them. The version to keep comes from the listing because
        numbers can have gaps. Destroying everything below it means a missed
        cleanup is corrected by the next write.
        """
        from google.api_core import exceptions as gax_exc

        deadline = time.monotonic() + _PRUNE_BUDGET_SECONDS
        destroyed = failed = remaining = 0
        error: str | None = None
        try:
            written = _version_number(added.name)
            self._last_written = max(self._last_written, written)

            # Destroyed versions stay listed forever, so filter them out on the
            # server; the state check below is what guarantees they are skipped.
            older = [
                v.name
                for v in self._client.list_secret_versions(
                    request={
                        "parent": self._parent,
                        "filter": "state:(ENABLED OR DISABLED)",
                    },
                    timeout=_PRUNE_BUDGET_SECONDS,
                )
                if v.state.name != "DESTROYED" and _version_number(v.name) < written
            ]
            stale = sorted(older, key=_version_number)[:-1]
            for index, name in enumerate(stale):
                if time.monotonic() >= deadline:
                    remaining = len(stale) - index
                    break
                try:
                    self._client.destroy_secret_version(
                        request={"name": name}, timeout=_DESTROY_TIMEOUT_SECONDS
                    )
                    destroyed += 1
                except (gax_exc.NotFound, gax_exc.FailedPrecondition):
                    # Another instance got to it first.
                    continue
                except Exception as exc:
                    failed += 1
                    error = f"{type(exc).__name__}: {exc}"
        except Exception as exc:
            failed += 1
            error = f"{type(exc).__name__}: {exc}"

        extra = {
            "secret": self._secret,
            "destroyed": destroyed,
            "failed": failed,
            "remaining": remaining,
        }
        if failed:
            _log.warning("token_version_prune_failed", extra={**extra, "error": error})
        elif destroyed or remaining:
            _log.info("token_versions_pruned", extra=extra)
