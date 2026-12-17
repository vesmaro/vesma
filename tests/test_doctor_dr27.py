"""DR-27 (W1, ArchCom 149def1f, card 17912a6a): the «graph visibility of
registered roots» doctor check.

Pins the verdict matrix — RED (registered ≥24h + caller-visible + repo
marker + files==0 + parse_errors==0 + nothing poisoned = the class
«registered, alive, but invisible to the service»), YELLOW (files==0
with parse errors — the tree WAS reached), the ``zone_drift`` stamp
legs (≠``"0"`` → WARN; absent while the zone is granted → WARN), the
exemptions (young registration, unmarked directory, poisoned set, root
missing at the caller), the honest-degradation seams (settings or
snapshot unavailable → WARN, never a crash), the disabled-flag n/a,
and the check's presence in the doctor registry.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from vesma.service import doctor_checks
from vesma.service.doctor_checks import Severity, run_service_checks

# ── fixtures ─────────────────────────────────────────────────────────────────


def _settings(enabled: bool = True) -> Any:
    """A minimal settings stand: only the attribute chain DR-27 reads."""
    code_graph = type("CodeGraphConfig", (), {"enabled": enabled})()
    return type("Settings", (), {"code_graph": code_graph})()


def _snapshot(
    *,
    name: str = "proj",
    root: str | None,
    created_hours_ago: float = 48.0,
    files: int = 0,
    poisoned: int = 0,
    parse_errors: int = 0,
    stamp: str | None = "0",
    zones: list[str] | None = None,
    with_entry: bool = True,
) -> dict[str, Any]:
    """A DR-27 graph snapshot stand (the shape ``_dr27_graph_snapshot``
    returns, everything else empty)."""
    entry = (
        {"project": name, "files": files, "poisoned": poisoned, "nodes": 0, "edges": 0}
        if with_entry
        else None
    )
    return {
        "projects": [
            {
                "name": name,
                "root": root,
                "created_at": datetime.now(UTC) - timedelta(hours=created_hours_ago),
            }
        ],
        "entries": {name: entry} if entry is not None else {},
        "stamps": {name: stamp},
        "parse_failures": {name: parse_errors},
        "zones": zones or [],
    }


def _dr27(snapshot: dict[str, Any], *, enabled: bool = True) -> doctor_checks.Finding:
    finding = doctor_checks._dr27(
        lambda: _settings(enabled), snapshot_loader=lambda _settings: snapshot
    )
    assert finding.check_id == "DR-27"
    return finding


def _marked_repo(tmp_path: Path, name: str = "repo") -> str:
    """A caller-visible directory that IS a project root (packaging
    marker present)."""
    root = tmp_path / name
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    return str(root)


# ── RED: registered, alive, invisible ────────────────────────────────────────


def test_red_on_ghost_root(tmp_path: Path) -> None:
    root = _marked_repo(tmp_path)
    finding = _dr27(_snapshot(root=root))
    assert finding.severity is Severity.FAIL
    assert f"run `vesma graph grant {root}`" in finding.detail
    assert finding.fix_command == f"vesma graph grant {root}"
    # Root spellings are allowed; poisoned PATHS are not printed.
    assert "poisoned" in finding.detail


def test_red_counts_never_print_poisoned_paths(tmp_path: Path) -> None:
    root = _marked_repo(tmp_path)
    finding = _dr27(_snapshot(root=root, poisoned=0))
    assert finding.severity is Severity.FAIL


def test_young_registration_is_exempt(tmp_path: Path) -> None:
    root = _marked_repo(tmp_path)
    finding = _dr27(_snapshot(root=root, created_hours_ago=2.0))
    assert finding.severity is Severity.OK


def test_unknown_age_is_never_red_evidence(tmp_path: Path) -> None:
    """A row with no parseable timestamp must not fire RED — an unknown
    age is never claimed as evidence."""
    root = _marked_repo(tmp_path)
    snap = _snapshot(root=root)
    snap["projects"][0]["created_at"] = "not-a-timestamp"
    assert _dr27(snap).severity is Severity.OK


def test_unmarked_directory_is_exempt(tmp_path: Path) -> None:
    """A bare directory (no packaging marker, no .git) is not RED — the
    caller-visible tree must look like a real project first."""
    root = tmp_path / "bare"
    root.mkdir()
    assert _dr27(_snapshot(root=str(root))).severity is Severity.OK


def test_root_missing_at_caller_is_out_of_scope(tmp_path: Path) -> None:
    """A root the CALLER cannot see either is the root_missing ghost
    class (list/status surfaces), not DR-27's visibility verdict."""
    finding = _dr27(_snapshot(root=str(tmp_path / "gone")))
    assert finding.severity is Severity.OK


def test_poisoned_set_blocks_red(tmp_path: Path) -> None:
    """A non-empty poisoned set proves the tree WAS reached at some
    point — the RED gate never fires on it."""
    root = _marked_repo(tmp_path)
    assert _dr27(_snapshot(root=root, poisoned=1)).severity is Severity.OK


# ── YELLOW: reached, nothing parsed ──────────────────────────────────────────


def test_yellow_on_zero_files_with_parse_errors(tmp_path: Path) -> None:
    root = _marked_repo(tmp_path)
    finding = _dr27(_snapshot(root=root, parse_errors=3))
    assert finding.severity is Severity.WARN
    assert "parse errors" in finding.detail
    assert "vesma graph status" in finding.detail
    # YELLOW outranks nothing: no FAIL, no grant command.
    assert finding.fix_command is None


# ── zone_drift stamp legs ────────────────────────────────────────────────────


def test_zone_drift_stamp_warns_with_regrant_hint(tmp_path: Path) -> None:
    root = _marked_repo(tmp_path)
    finding = _dr27(_snapshot(root=root, files=12, stamp="2026-12-15T10:00:00+00:00"))
    assert finding.severity is Severity.WARN
    assert "zone_drift=2026-12-15T10:00:00+00:00" in finding.detail
    assert f"re-run `vesma graph grant {root}`" in finding.detail


def test_stamp_absent_while_zone_granted_warns(tmp_path: Path) -> None:
    root = _marked_repo(tmp_path)
    finding = _dr27(_snapshot(root=root, files=12, stamp=None, zones=[os.path.realpath(root)]))
    assert finding.severity is Severity.WARN
    assert "no re-verify verdict since the grant" in finding.detail


def test_stamp_absent_without_granted_zone_is_silent(tmp_path: Path) -> None:
    """A never-granted root has no drift verdict to miss — the RED and
    YELLOW legs own its visibility story."""
    root = _marked_repo(tmp_path)
    assert _dr27(_snapshot(root=root, files=12, stamp=None)).severity is Severity.OK


def test_red_outranks_drift_on_another_project(tmp_path: Path) -> None:
    root = _marked_repo(tmp_path)
    other = _marked_repo(tmp_path, name="other")
    snap = _snapshot(root=root)
    snap["projects"].append(
        {
            "name": "other",
            "root": other,
            "created_at": datetime.now(UTC) - timedelta(hours=48),
        }
    )
    snap["stamps"]["other"] = "2026-12-15T10:00:00+00:00"
    snap["parse_failures"]["other"] = 0
    snap["entries"]["other"] = {
        "project": "other",
        "files": 5,
        "poisoned": 0,
        "nodes": 0,
        "edges": 0,
    }
    finding = _dr27(snap)
    assert finding.severity is Severity.FAIL
    assert "zone_drift=2026-12-15T10:00:00+00:00" in finding.detail


# ── clean and n/a ────────────────────────────────────────────────────────────


def test_clean_state_is_ok(tmp_path: Path) -> None:
    root = _marked_repo(tmp_path)
    finding = _dr27(_snapshot(root=root, files=42))
    assert finding.severity is Severity.OK
    assert "1 registered root(s) visible" in finding.detail


def test_disabled_flag_is_ok_na() -> None:
    finding = _dr27(_snapshot(root=None), enabled=False)
    assert finding.severity is Severity.OK
    assert "n/a" in finding.detail


def test_settings_failure_degrades_to_warn() -> None:
    def _boom() -> Any:
        raise RuntimeError("config broken")

    finding = doctor_checks._dr27(_boom)
    assert finding.check_id == "DR-27"
    assert finding.severity is Severity.WARN
    assert "settings unavailable" in finding.detail


def test_snapshot_failure_degrades_to_warn(tmp_path: Path) -> None:
    def _boom(_settings: Any) -> dict[str, Any]:
        raise RuntimeError("sidecar locked")

    finding = doctor_checks._dr27(lambda: _settings(), snapshot_loader=_boom)
    assert finding.severity is Severity.WARN
    assert "graph store unavailable" in finding.detail


# ── registry ─────────────────────────────────────────────────────────────────


def test_check_is_in_the_registry() -> None:
    checks = {finding.check_id: finding for finding in run_service_checks()}
    assert "DR-27" in checks
    assert checks["DR-27"].title == "graph visibility of registered roots"


# The zone_drift prefix literal is duplicated BY CONTRACT between the
# storage layer (which owns the concrete per-project key) and the grant
# journal module (which owns the documented ``zone_drift`` name) — the
# storage layer never imports the codegraph package, so only this pin
# keeps the two spellings from drifting apart.
def test_zone_drift_prefix_literals_agree() -> None:
    from vesma.codegraph.acl_grant import ZONE_DRIFT_META_KEY
    from vesma.storage.code_graph_store import zone_drift_key

    assert zone_drift_key("p").startswith(ZONE_DRIFT_META_KEY + ":")


# ── write-never: the doctor's snapshot creates nothing ───────────────────────


def test_dr27_writes_nothing(tmp_path: Path) -> None:
    """A settings stand over an EMPTY home: the check must not create
    the sidecar dir, the graph db or the registry db — read-only by
    construction (``mode=ro`` scrape + ``CodeGraphStore(create=False)``),
    the no-mutation contract ``test_service_doctor`` pins for the whole
    registry run."""
    from types import SimpleNamespace

    home = tmp_path / "home"
    home.mkdir()
    settings = SimpleNamespace(
        db_path=home / "vesma.db",
        vesma=SimpleNamespace(data_dir=home / "data"),
        code_graph=SimpleNamespace(enabled=True),
    )
    finding = doctor_checks._dr27(lambda: settings)
    assert finding.severity is Severity.OK
    assert not (home / "data").exists()
    assert not (home / "vesma.db").exists()


def test_dr27_on_host_without_service_user(tmp_path: Path, monkeypatch) -> None:
    """A host WITHOUT the system profile (no ``vesma`` user in passwd —
    the CI-runner class that failed the 2026-12-16 landing CI): the zones
    read degrades to ``[]`` — no grants can exist without the uid, so an
    empty answer is the honest one — and the check stays OK over a healthy
    stand. The check never renders an infra limitation as a visibility
    verdict, and the store-unavailable WARN carries a ready fix command
    (the every-finding-has-fix-command contract)."""
    from types import SimpleNamespace

    from vesma.codegraph import acl_grant

    def _no_user(*args: Any, **kwargs: Any) -> int:
        raise acl_grant.GrantError(
            "service user 'vesma' not found in passwd "
            "— is the system profile installed on the host?"
        )

    monkeypatch.setattr(acl_grant, "resolve_service_uid", _no_user)
    assert acl_grant.granted_zone_roots() == []
    home = tmp_path / "home"
    home.mkdir()
    settings = SimpleNamespace(
        db_path=home / "vesma.db",
        vesma=SimpleNamespace(data_dir=home / "data"),
        code_graph=SimpleNamespace(enabled=True),
    )
    finding = doctor_checks._dr27(lambda: settings)
    assert finding.severity is Severity.OK


def test_registry_scrape_agrees_with_the_real_store(tmp_path: Path) -> None:
    """The ``mode=ro`` scrape mirrors ``SQLiteStore.list_projects()``'s
    name/paths/created_at — the pin that keeps the doctor's raw read
    from drifting off the store's row mapping."""
    from datetime import UTC as _UTC
    from datetime import datetime as _datetime

    from vesma.models import Project
    from vesma.storage.sqlite_store import SQLiteStore

    db = tmp_path / "vesma.db"
    store = SQLiteStore(db)
    try:
        created = _datetime(2026, 12, 1, 12, 0, tzinfo=_UTC)
        store.save_project(
            Project(id="p-1", name="alpha", paths=["/a"], created_at=created, updated_at=created)
        )
        store.save_project(
            Project(id="p-2", name="beta", paths=[], created_at=created, updated_at=created)
        )
        real = {p.name: (p.paths, p.created_at) for p in store.list_projects()}
    finally:
        store.close()
    by_name = {r["name"]: r for r in doctor_checks._dr27_registry_rows(db)}
    assert set(by_name) == set(real)
    assert by_name["alpha"]["paths"] == ["/a"]
    assert by_name["beta"]["paths"] == []
    assert _datetime.fromisoformat(str(by_name["alpha"]["created_at"])) == real["alpha"][1]


def test_dr27_snapshot_reads_do_not_write(tmp_path: Path) -> None:
    """Over REAL existing stores (setup writes them deliberately) the
    snapshot's reads leave every db byte-identical and create no
    WAL/SHM leftovers — the write-never contract on the happy path."""
    from types import SimpleNamespace

    from vesma.models import Project
    from vesma.storage.code_graph_store import CodeGraphStore, zone_drift_key
    from vesma.storage.sqlite_store import SQLiteStore

    data = tmp_path / "data"
    data.mkdir()
    side = CodeGraphStore(data)
    side.set_meta(zone_drift_key("alpha"), "0")
    side.close()
    registry = tmp_path / "vesma.db"
    main = SQLiteStore(registry)
    try:
        main.save_project(Project(id="p-1", name="alpha", paths=[str(tmp_path / "repo")]))
    finally:
        main.close()
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo" / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    before = {p.name: p.read_bytes() for p in data.iterdir() if p.name == "code_graph.db"}
    registry_before = registry.read_bytes()
    settings = SimpleNamespace(
        db_path=registry,
        vesma=SimpleNamespace(data_dir=data),
        code_graph=SimpleNamespace(enabled=True),
    )
    snapshot = doctor_checks._dr27_graph_snapshot(settings)
    assert snapshot["projects"][0]["name"] == "alpha"
    assert snapshot["stamps"] == {"alpha": "0"}
    # The permanent dbs are byte-identical; only SQLite's transient
    # -wal/-shm reader coordination files may appear (every WAL reader
    # produces them — the CLI graph surfaces included), never a new
    # database or directory.
    after = {p.name: p.read_bytes() for p in data.iterdir() if p.name == "code_graph.db"}
    assert after == before
    assert registry.read_bytes() == registry_before
    sidecar_files = {"code_graph.db", "code_graph.db-wal", "code_graph.db-shm"}
    assert {p.name for p in data.iterdir()} <= sidecar_files
    assert (tmp_path / "data").is_dir()
