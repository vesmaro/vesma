"""W1 startup zone re-verify (ArchCom 149def1f, card 17912a6a): the
API service's ``_reverify_graph_zones`` leg.

Pins the §W1 re-verify contract: the GRANTED zones (grant journal) are
re-verified read-only against the live ACLs; the verdict is stamped
into the sidecar ``graph_meta`` of the project each zone root resolves
to — an ISO timestamp on drift, ``"0"`` when clean — ONCE per project
per lifespan cycle; an unregistered granted root is a log line only;
``GrantError``/OSError fail open (log + next zone, startup never
breaks); ``unknown`` getfacl rows are no evidence; a disabled
``code_graph`` flag is a silent no-op; the audit row rides only a real
drift; an exploding registry never breaks startup.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from vesma.api import main as api_main
from vesma.codegraph import acl_grant
from vesma.codegraph.service import grant_hint
from vesma.storage.code_graph_store import zone_drift_key

# ── stands ───────────────────────────────────────────────────────────────────


class FakeStore:
    def __init__(self) -> None:
        self.meta: dict[str, str] = {}
        self.set_calls: list[str] = []

    def get_meta(self, key: str) -> str | None:
        return self.meta.get(key)

    def set_meta(self, key: str, value: str) -> None:
        self.set_calls.append(key)
        self.meta[key] = value


class FakeAudit:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def record(self, *args: Any, **kwargs: Any) -> None:
        self.rows.append({"args": args, "kwargs": kwargs})


def _service() -> SimpleNamespace:
    return SimpleNamespace(store=FakeStore(), audit=FakeAudit())


def _project(name: str, root: str) -> SimpleNamespace:
    return SimpleNamespace(name=name, paths=[root])


def _mgr(*projects: SimpleNamespace, enabled: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        settings=SimpleNamespace(code_graph=SimpleNamespace(enabled=enabled)),
        sqlite=SimpleNamespace(list_projects=lambda: list(projects)),
    )


def _rows(state: str) -> list[dict[str, str]]:
    """One traversal-wall entry in the given state."""
    return [{"path": "/home/abyss/wall", "spec": "u:4242:--x", "state": state}]


@pytest.fixture
def service() -> SimpleNamespace:
    return _service()


@pytest.fixture
def zones(monkeypatch: pytest.MonkeyPatch, service: SimpleNamespace) -> dict[str, Any]:
    """Wire the lazy imports of ``_reverify_graph_zones`` to stands: the
    journal yields whatever ``zones["granted"]`` holds, every root
    verifies to whatever ``zones["rows"][root]`` holds (default: all
    granted), and the graph service is the shared stand."""
    state: dict[str, Any] = {"granted": [], "rows": {}}

    def _rows_for(root: str, uid: int) -> list[dict[str, str]]:
        rows = state["rows"].get(root)
        if isinstance(rows, Exception):
            raise rows
        return list(rows) if rows is not None else _rows("granted")

    monkeypatch.setattr(acl_grant, "resolve_service_uid", lambda: 4242)
    monkeypatch.setattr(acl_grant, "granted_zone_roots", lambda: list(state["granted"]))
    monkeypatch.setattr(acl_grant, "zone_drift_rows", _rows_for)
    import vesma.codegraph.service as cg_service

    monkeypatch.setattr(cg_service, "get_graph_service", lambda _mgr: service)
    return state


# ── the stamp contract ───────────────────────────────────────────────────────


def test_drift_stamps_iso_once_per_project(zones: dict[str, Any], service: SimpleNamespace) -> None:
    repo = "/home/abyss/proj"
    zones["granted"] = [repo]
    zones["rows"] = {repo: _rows("MISSING (ACL absent)")}
    api_main._reverify_graph_zones(_mgr(_project("proj", repo)))
    assert service.store.set_calls == [zone_drift_key("proj")]
    stamp = service.store.meta[zone_drift_key("proj")]
    assert stamp != "0"
    datetime.fromisoformat(stamp)  # an ISO timestamp, parseable
    assert len(service.audit.rows) == 1  # the drift audit row


def test_multiple_bad_rows_still_one_stamp(zones: dict[str, Any], service: SimpleNamespace) -> None:
    repo = "/home/abyss/proj"
    zones["granted"] = [repo]
    zones["rows"] = {repo: _rows("MISSING (ACL absent)") + _rows("drifted (perm rwx")}
    api_main._reverify_graph_zones(_mgr(_project("proj", repo)))
    assert service.store.set_calls == [zone_drift_key("proj")]


def test_clean_state_writes_zero(zones: dict[str, Any], service: SimpleNamespace) -> None:
    repo = "/home/abyss/proj"
    zones["granted"] = [repo]
    zones["rows"] = {repo: _rows("granted")}
    api_main._reverify_graph_zones(_mgr(_project("proj", repo)))
    assert service.store.set_calls == [zone_drift_key("proj")]
    assert service.store.meta[zone_drift_key("proj")] == "0"
    assert service.audit.rows == []  # clean re-verify audits nothing


def test_unknown_getfacl_is_not_drift(zones: dict[str, Any], service: SimpleNamespace) -> None:
    """A failed getfacl probe is NO evidence — never reported as drift."""
    repo = "/home/abyss/proj"
    zones["granted"] = [repo]
    zones["rows"] = {repo: _rows("unknown (getfacl failed)")}
    api_main._reverify_graph_zones(_mgr(_project("proj", repo)))
    assert service.store.meta[zone_drift_key("proj")] == "0"
    assert service.audit.rows == []


def test_unregistered_zone_root_is_a_log_only(
    zones: dict[str, Any],
    service: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
) -> None:
    repo = "/home/abyss/orphan-zone"
    zones["granted"] = [repo]
    zones["rows"] = {repo: _rows("MISSING (ACL absent)")}
    api_main._reverify_graph_zones(_mgr())  # no registered projects
    assert service.store.set_calls == []
    assert "UNREGISTERED" in caplog.text


# ── fail-open ────────────────────────────────────────────────────────────────


def test_grant_error_fails_open_to_the_next_zone(
    zones: dict[str, Any], service: SimpleNamespace
) -> None:
    broken, good = "/home/abyss/broken", "/home/abyss/good"
    zones["granted"] = [broken, good]
    zones["rows"] = {
        broken: acl_grant.GrantError("root does not exist on disk"),
        good: _rows("MISSING (ACL absent)"),
    }
    api_main._reverify_graph_zones(_mgr(_project("good", good)))  # no raise
    assert service.store.meta[zone_drift_key("good")] != "0"


def test_os_error_fails_open(zones: dict[str, Any], service: SimpleNamespace) -> None:
    repo = "/home/abyss/proj"
    zones["granted"] = [repo]
    zones["rows"] = {repo: OSError("getfacl vanished")}
    api_main._reverify_graph_zones(_mgr(_project("proj", repo)))  # no raise
    assert service.store.set_calls == []


def test_no_zones_is_a_no_op(zones: dict[str, Any], service: SimpleNamespace) -> None:
    api_main._reverify_graph_zones(_mgr(_project("proj", "/home/abyss/proj")))
    assert service.store.set_calls == []


def test_disabled_flag_is_silent(monkeypatch: pytest.MonkeyPatch, service: SimpleNamespace) -> None:
    def _explode() -> int:
        raise AssertionError("disabled code_graph must not reach the re-verify")

    monkeypatch.setattr(acl_grant, "resolve_service_uid", _explode)
    api_main._reverify_graph_zones(_mgr(enabled=False))
    assert service.store.set_calls == []


# ── the exception wall ───────────────────────────────────────────────────────


def test_registry_explosion_never_breaks_startup(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def _boom() -> list[SimpleNamespace]:
        raise RuntimeError("db locked")

    mgr = SimpleNamespace(
        settings=SimpleNamespace(code_graph=SimpleNamespace(enabled=True)),
        sqlite=SimpleNamespace(list_projects=_boom),
    )
    api_main._reverify_graph_zones(mgr)  # must not raise
    assert "startup continues" in caplog.text


def test_hint_seam_shape() -> None:
    """Pin the shared refusal-hint seam the re-verify's surfaces rely on."""
    assert grant_hint("/r") == "run `vesma graph grant /r`"
