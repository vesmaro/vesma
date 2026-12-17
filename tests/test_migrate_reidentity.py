"""ADR-0058 §4 (wave Now-P0d) — unconditional instance-id re-mint on
``migrate-store``.

Identity per ADR-0049 is the pair (store home, endpoint): a store home
reached by the mover is a NEW instance. Incident 2026-12-17: the mover
copied the PROD instance-id (``e1fb52f1fefe``) into the system data root
— false attribution plus cross-instance confusion of ``aud``-bound agent
tokens. Pins:

(a) an apply to a different home NEVER lands the source id at the
    destination (copy-tree exclusion + fresh mint);
(b) the re-mint is deliberately NON-idempotent — every apply mints again;
(c) an in-place (same-home) run is refused and leaves identity untouched;
(d) the old→new provenance rides the report payload, the stdout price
    line and the destination's migration marker (the mover's journal
    artifact).

The system-target leg is exercised against a fake profile prefix (the
``test_store_migration_system`` dest-dir technique) — hermetic, no real
install-state is consulted.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import stat as stat_mod
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

import vesma.service.fhs as fhs_mod
import vesma.service.instance_registry as ir_mod
import vesma.store_migration as sm
from vesma.cli.main import app
from vesma.service.instance import (
    ID_FILE_NAME,
    InstanceIdError,
    id_file_path,
    re_mint_instance_id,
)
from vesma.storage.sqlite_store import _DB_SCHEMA

runner = CliRunner()

#: The incident's duplicated id — used as the fabricated source identity.
SOURCE_ID = "e1fb52f1fefe"


def _output(result: Any) -> str:
    """stdout + stderr of a CliRunner invocation (streams split on click 8.2+)."""
    try:
        return result.output + (result.stderr or "")
    except ValueError:  # pragma: no cover - click <8.2 mixes the streams
        return result.output


def _insert_records(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(_DB_SCHEMA)
        conn.execute(
            """INSERT INTO memories
               (id, content, title, tags, source, memory_type, created_at,
                updated_at, metadata, project, agent, status, marker_version)
               VALUES ('id-1', 'content-one — «юникод»', 'title-1',
                       '["project:mnemos","agent:user","mnemos:learning"]',
                       'mcp', 'note', '2026-10-17T00:00:00Z',
                       '2026-10-17T00:00:00Z', '{}', 'mnemos', 'user',
                       'published', 1)""",
            (),
        )
        conn.commit()
    finally:
        conn.close()


def make_source_home(
    tmp_path: Path,
    *,
    instance_id: str | None = SOURCE_ID,
    name: str = "old-home",
) -> Path:
    """A fabricated 5.x store home with a configurable instance-id."""
    home = tmp_path / name
    data = home / "data"
    data.mkdir(parents=True)
    _insert_records(data / "mnemos.db")
    if instance_id is not None:
        (data / ID_FILE_NAME).write_text(f"{instance_id}\n", encoding="utf-8")
    return home


def _apply_user(home: Path, target: Path, *, json_out: bool = False) -> Any:
    argv = ["migrate-store", "--from", str(home), "--to", str(target), "--apply"]
    if json_out:
        argv.append("--json")
    return runner.invoke(app, argv)


# ── (a) destination identity is always fresh ──────────────────────────────────


def test_apply_to_new_home_never_carries_source_id(tmp_path: Path) -> None:
    home = make_source_home(tmp_path)
    target = tmp_path / "new-home"
    result = _apply_user(home, target)
    assert result.exit_code == 0, _output(result)

    dest_id_file = target / "data" / ID_FILE_NAME
    assert dest_id_file.is_file(), "the destination must be minted an identity file"
    dest_id = dest_id_file.read_text(encoding="utf-8").strip()
    assert dest_id != SOURCE_ID, "a copied instance-id is the incident class (ADR-0058 §4)"

    # The source identity is untouched (the mover never re-identifies the
    # source) and the snapshot keeps the source id for rollback fidelity.
    assert id_file_path(home / "data").read_text(encoding="utf-8").strip() == SOURCE_ID
    snapshots = list(target.parent.glob("migrate-snapshot-*"))
    assert len(snapshots) == 1
    assert (snapshots[0] / "data" / ID_FILE_NAME).read_text(encoding="utf-8").strip() == SOURCE_ID


def test_plan_lists_no_identity_and_announces_the_remint(tmp_path: Path) -> None:
    home = make_source_home(tmp_path)
    target = tmp_path / "new-home"
    result = runner.invoke(
        app, ["migrate-store", "--from", str(home), "--to", str(target), "--json"]
    )
    assert result.exit_code == 0, _output(result)
    payload = json.loads(result.output)
    # plan listing == publish map (cascade P2-2): identity is not a carry.
    assert not any(f["target"].endswith(ID_FILE_NAME) for f in payload["planned_files"])
    assert payload["instance_id_remint_planned"] is True


# ── (d) provenance: payload + marker + stdout price line ──────────────────────


def test_rebind_provenance_rides_payload_marker_and_stdout(tmp_path: Path) -> None:
    home = make_source_home(tmp_path)
    target = tmp_path / "new-home"
    result = _apply_user(home, target, json_out=True)
    assert result.exit_code == 0, _output(result)
    payload = json.loads(result.output)
    dest_id = (target / "data" / ID_FILE_NAME).read_text(encoding="utf-8").strip()

    rebind = payload["instance_id"]
    assert rebind["old"] == SOURCE_ID
    assert rebind["new"] == dest_id
    assert rebind["destination_prior"] is None

    # The mover's journal artifact (the idempotence marker) carries the
    # same old→new provenance (ADR-0058 §4).
    marker = json.loads((target / "data" / ".migrate-store-applied.json").read_text())
    assert marker["instance_id"] == {"old": SOURCE_ID, "new": dest_id}


def test_stdout_price_line_names_old_and_aud_invalidation(tmp_path: Path) -> None:
    home = make_source_home(tmp_path)
    target = tmp_path / "new-home"
    result = _apply_user(home, target)
    assert result.exit_code == 0, _output(result)
    text = _output(result)
    assert "instance identity re-minted" in text
    assert f"aud={SOURCE_ID}" in text
    assert "invalidated" in text
    assert "token rotator" in text


def test_source_without_instance_id_reports_old_none(tmp_path: Path) -> None:
    home = make_source_home(tmp_path, instance_id=None)
    target = tmp_path / "new-home"
    result = _apply_user(home, target, json_out=True)
    assert result.exit_code == 0, _output(result)
    payload = json.loads(result.output)
    dest_id = (target / "data" / ID_FILE_NAME).read_text(encoding="utf-8").strip()
    assert payload["instance_id"]["old"] is None
    assert payload["instance_id"]["new"] == dest_id

    # Human output states the fresh mint without inventing an old id.
    # The repeat runs from its OWN parent dir: the timestamped snapshot
    # dir lands next to the source, and two applies within the same
    # second would collide on the snapshot name (pre-existing mover
    # property, out of scope here).
    run2 = tmp_path / "run2"
    run2.mkdir()
    home2 = make_source_home(run2, instance_id=None)
    human = _apply_user(home2, run2 / "new-home")
    assert human.exit_code == 0, _output(human)
    text = _output(human)
    assert "minted fresh" in text
    assert "aud=" not in text


def test_damaged_source_id_degrades_to_warning_not_failure(tmp_path: Path) -> None:
    home = make_source_home(tmp_path, instance_id="not a valid id!")
    target = tmp_path / "new-home"
    result = _apply_user(home, target, json_out=True)
    assert result.exit_code == 0, _output(result)
    payload = json.loads(result.output)
    assert payload["instance_id"]["old"] is None
    assert any("damaged" in w for w in payload["warnings"])
    # The destination is still minted fresh — a damaged source id must
    # not block the move nor leak its bytes anywhere.
    dest_id = (target / "data" / ID_FILE_NAME).read_text(encoding="utf-8").strip()
    assert dest_id != "not a valid id!"
    assert dest_id != ""


# ── (b) deliberately non-idempotent ───────────────────────────────────────────


def test_repeated_apply_mints_again_by_design(tmp_path: Path) -> None:
    home = make_source_home(tmp_path)
    first = tmp_path / "t1"
    assert _apply_user(home, first).exit_code == 0
    # The repeat carries the SAME source identity, from a copy in its own
    # parent dir (see the snapshot-name note in the previous test).
    run2 = tmp_path / "run2"
    shutil.copytree(home, run2 / "old-home")
    second = run2 / "t2"
    assert _apply_user(run2 / "old-home", second).exit_code == 0
    id1 = (first / "data" / ID_FILE_NAME).read_text(encoding="utf-8").strip()
    id2 = (second / "data" / ID_FILE_NAME).read_text(encoding="utf-8").strip()
    assert id1 != SOURCE_ID
    assert id2 != SOURCE_ID
    assert id1 != id2, "every apply mints AGAIN — no memoized identity anywhere"


# ── (c) in-place stays untouched ──────────────────────────────────────────────


def test_in_place_run_refused_and_identity_untouched(tmp_path: Path) -> None:
    home = make_source_home(tmp_path)
    result = runner.invoke(
        app, ["migrate-store", "--from", str(home), "--to", str(home), "--apply"]
    )
    assert result.exit_code == 2, _output(result)
    assert id_file_path(home / "data").read_text(encoding="utf-8").strip() == SOURCE_ID

    with pytest.raises(sm.UsageError):
        sm.build_plan(home, home, apply=False)


# ── helper unit contract ──────────────────────────────────────────────────────


def test_re_mint_helper_unit_contract(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    # Absent prior id: old is the empty string, the mint is fresh.
    old, new = re_mint_instance_id(data)
    assert old == ""
    assert new
    assert id_file_path(data).read_text(encoding="utf-8").strip() == new
    assert stat_mod.S_IMODE(id_file_path(data).stat().st_mode) == 0o600
    # Present prior id: replaced, old returned, never idempotent.
    id_file_path(data).write_text(f"{SOURCE_ID}\n", encoding="utf-8")
    old2, new2 = re_mint_instance_id(data)
    assert old2 == SOURCE_ID
    assert new2 != SOURCE_ID
    assert new2 != new
    assert id_file_path(data).read_text(encoding="utf-8").strip() == new2
    # A damaged prior identity refuses — the operator deletes it, not us.
    id_file_path(data).write_text("%%not-an-id%%\n", encoding="utf-8")
    with pytest.raises(InstanceIdError):
        re_mint_instance_id(data)
    assert id_file_path(data).read_text(encoding="utf-8").strip() == "%%not-an-id%%"


# ── system-target leg (fake profile prefix; hermetic) ─────────────────────────


def _make_system_prefix(tmp_path: Path) -> dict[str, Path]:
    prefix = tmp_path / "prefix"
    data_root = prefix / "var" / "lib" / "vesma"
    config_root = prefix / "etc" / "vesma"
    data_root.mkdir(parents=True)
    config_root.mkdir(parents=True)
    state = {
        "schema": 1,
        "profile": "system",
        "generation": "v2",
        "engine_version": "test",
        "prefix": str(prefix),
        "artifacts": [
            {
                "role": "data_root",
                "kind": "dir",
                "path": str(data_root),
                "mode": "0750",
                "owner": "vesma",
                "group": "vesma",
                "status": "created",
                "preserve": True,
                "remove_mode": "skip",
            },
            {
                "role": "config_root",
                "kind": "dir",
                "path": str(config_root),
                "mode": "0750",
                "owner": "root",
                "group": "vesma",
                "status": "created",
                "preserve": False,
                "remove_mode": "strict-dir",
            },
        ],
    }
    (data_root / "install-state.yaml").write_text(yaml.safe_dump(state), encoding="utf-8")
    return {
        "prefix": prefix,
        "data_root": data_root,
        "config_root": config_root,
        "config": config_root / "config.yaml",
    }


def test_system_target_publishes_fresh_identity_and_replaces_a_prior_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The incident shape: a system data root (booted-but-empty, carrying
    its own id) receives a migrated store whose source id is the PROD one.
    Both must end replaced: the published root carries a FRESH id, the
    report carries the full provenance including destination_prior."""
    env = _make_system_prefix(tmp_path)
    prior_system_id = "aaabbbcccddd"
    (env["data_root"] / ID_FILE_NAME).write_text(f"{prior_system_id}\n", encoding="utf-8")
    monkeypatch.setattr(fhs_mod, "default_prefix", lambda: env["prefix"])
    monkeypatch.setattr(
        sm, "_run_systemctl", lambda args: "inactive" if "is-active" in args else ""
    )
    home = make_source_home(tmp_path)

    plan = sm.build_plan(home, None, apply=True, target="system")
    report = sm.run_migration(plan)
    rebind = report.instance_id_rebind
    assert rebind is not None
    assert rebind.old == SOURCE_ID
    published = (env["data_root"] / ID_FILE_NAME).read_text(encoding="utf-8").strip()
    assert published == rebind.new
    assert published != SOURCE_ID
    assert published != prior_system_id
    assert rebind.destination_prior == prior_system_id
    # The journal artifact rides the published data root too.
    marker = json.loads((env["data_root"] / ".migrate-store-applied.json").read_text())
    assert marker["instance_id"]["old"] == SOURCE_ID
    assert marker["instance_id"]["new"] == published


# ── ADR-0058 fix-12: the registry loop closes after the re-mint ───────


@pytest.fixture(autouse=True)
def _hermetic_system_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The fix-round-2 hermeticity seam (QA note a): EVERY apply in this
    module runs the registry legs, and they read BOTH scopes — without
    this stub a machine that happens to carry /var/lib/vesma/instances.json
    (an installed system profile — the dev boxes and the incident machine
    DO) leaks real system rows and problem lines into the pins, and a
    root run could even take ownership of that file through an advisory
    write. AUTOUSE: hermeticity must not depend on each test remembering
    to request the seam. Same pattern as
    ``tests/test_instance_registry.py::_hermetic_system_registry``; the
    system-target tests stay doubly hermetic (the prefix-derived path
    already resolves under tmp)."""
    system_file = tmp_path / "system-state" / "instances.json"
    monkeypatch.setattr(
        "vesma.service.instance_registry.system_registry_path",
        lambda prefix=None: system_file,
        raising=False,
    )
    return system_file


def test_apply_repoints_the_recorded_claim_row_of_the_migrated_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _hermetic_system_registry: Path
) -> None:
    """A claim row recorded for the destination home (the incident
    class: the booted system profile / a previously installed instance)
    carries the OLD identity after the re-mint — status --all would
    report a «foreign instance-id» for a LEGITIMATELY migrated home.
    The mover re-points the row at the fresh identity (advisory)."""
    from vesma.service import instance_registry
    from vesma.service.instance_registry import InstanceClaim, claim, load_claims

    home = make_source_home(tmp_path)
    target = tmp_path / "new-home"
    target_data = target / "data"

    def fake_registry_path() -> Path:
        return tmp_path / "state" / "vesma" / "instances.json"

    monkeypatch.setattr(instance_registry, "registry_path", fake_registry_path)
    monkeypatch.setattr("vesma.service.instance_registry.user_registry_path", fake_registry_path)
    # a row for the destination home exists BEFORE the move (simulating
    # a pre-recorded claim — the booted-but-empty destination class)
    claim(
        InstanceClaim(
            instance_id="premove1",
            profile="user",
            home=str(target_data),
            ports=(8787,),
            unit="vesma.service",
            scope="user",
            updated_at="2026-12-17T00:00:00+00:00",
        )
    )

    result = _apply_user(home, target)
    assert result.exit_code == 0, _output(result)
    dest_id = (target_data / ID_FILE_NAME).read_text(encoding="utf-8").strip()

    state = load_claims()
    rows = [row for row in state.claims if row.home == str(target_data)]
    assert len(rows) == 1
    assert rows[0].instance_id == dest_id, (
        "the migrated home's registry row must carry the fresh identity — "
        "a stale row is a false «foreign instance-id» verdict (fix-12)"
    )
    assert rows[0].ports == (8787,)  # scope/home/ports untouched
    assert state.problems == ()


def test_apply_without_a_recorded_row_is_silent(
    tmp_path: Path, _hermetic_system_registry: Path
) -> None:
    """The fresh --to target has no rows — the advisory leg contributes
    nothing (no warnings about the registry at all)."""
    home = make_source_home(tmp_path)
    target = tmp_path / "fresh-target"
    result = _apply_user(home, target, json_out=True)
    assert result.exit_code == 0, _output(result)
    assert "registry" not in _output(result).lower()


# ── ADR-0058 fix round 2 (P2): the SOURCE rows are retired too ────────


def test_apply_drops_the_source_rows_and_keeps_the_destination_current(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _hermetic_system_registry: Path
) -> None:
    """The P2 cascade finding: rows recorded for the SOURCE home (claims
    + wave-0) keep the OLD identity after the move, and ``status --all``
    would compare them against the ports the MIGRATED home now serves —
    a false «foreign instance-id» verdict forever. The mover retires the
    source rows (DROPS them — the source keeps its old id file, so a
    refresh would make the row lie) and re-points the destination's."""
    from vesma.service import instance_registry
    from vesma.service.instance_registry import (
        InstanceClaim,
        InstanceEntry,
        claim,
        load_claims,
        load_registry,
        record_instance,
    )

    home = make_source_home(tmp_path)
    home_data = home / "data"
    target = tmp_path / "new-home"
    target_data = target / "data"

    def fake_registry_path() -> Path:
        return tmp_path / "state" / "vesma" / "instances.json"

    monkeypatch.setattr(instance_registry, "registry_path", fake_registry_path)
    monkeypatch.setattr("vesma.service.instance_registry.user_registry_path", fake_registry_path)
    # rows for BOTH homes, both shapes, recorded BEFORE the move
    claim(
        InstanceClaim(
            instance_id=SOURCE_ID,
            profile="user",
            home=str(home_data),
            ports=(8787, 8790),
            unit="vesma.service",
            scope="user",
            updated_at="2026-12-17T00:00:00+00:00",
        )
    )
    claim(
        InstanceClaim(
            instance_id="premove1",
            profile="user",
            home=str(target_data),
            ports=(8787,),
            unit="vesma.service",
            scope="user",
            updated_at="2026-12-17T00:00:00+00:00",
        )
    )
    assert (
        record_instance(
            InstanceEntry(
                profile="user",
                home=str(home_data),
                endpoint=None,
                unit="vesma.service",
                instance_id=SOURCE_ID,
                updated_at="2026-12-17T00:00:00+00:00",
            )
        )
        is None
    )

    result = _apply_user(home, target)
    assert result.exit_code == 0, _output(result)
    dest_id = (target_data / ID_FILE_NAME).read_text(encoding="utf-8").strip()

    # the destination row carries the FRESH identity
    state = load_claims()
    dest_rows = [row for row in state.claims if row.home == str(target_data)]
    assert len(dest_rows) == 1
    assert dest_rows[0].instance_id == dest_id
    # the source rows are GONE (claim + wave-0) — no false foreign holder
    assert all(row.home != str(home_data) for row in state.claims)
    assert all(entry.home != str(home_data) for entry in load_registry().entries)
    assert state.problems == ()


def test_flat_source_rows_are_retired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _hermetic_system_registry: Path
) -> None:
    """Fix round 4 (Security F-W4-SEC-1): a FLAT pre-2.1 source keeps its
    db at the home root — ``_resolve_layout`` yields ``data_dir == home``
    — and its registry rows record home == the home root. Round 3 aimed
    the retirement at ``plan.source_home / "data"``: a path that does not
    exist for a flat source, so the flat rows silently survived the move
    (each kept the OLD identity — false «foreign instance-id» noise).
    The retirement must target the SHAPE-AWARE ``layout.data_dir``, and
    the flat-form row key must be dropped."""
    from vesma.service import instance_registry
    from vesma.service.instance_registry import (
        InstanceClaim,
        InstanceEntry,
        claim,
        load_claims,
        record_instance,
    )

    home = make_source_home(tmp_path)
    flat_data_root = home  # data_dir == home for the flat pre-2.1 layout
    target = tmp_path / "new-home"

    def fake_registry_path() -> Path:
        return tmp_path / "state" / "vesma" / "instances.json"

    monkeypatch.setattr(instance_registry, "registry_path", fake_registry_path)
    monkeypatch.setattr("vesma.service.instance_registry.user_registry_path", fake_registry_path)
    # flat-form rows: recorded against the home ROOT, before the move
    claim(
        InstanceClaim(
            instance_id=SOURCE_ID,
            profile="user",
            home=str(flat_data_root),
            ports=(8787, 8790),
            unit="vesma.service",
            scope="user",
            updated_at="2026-12-18T00:00:00+00:00",
        )
    )
    assert (
        record_instance(
            InstanceEntry(
                profile="user",
                home=str(flat_data_root),
                endpoint=None,
                unit="vesma.service",
                instance_id=SOURCE_ID,
                updated_at="2026-12-18T00:00:00+00:00",
            )
        )
        is None
    )

    # flatten the source to the pre-2.1 layout: db AND id file at the root
    (home / "data" / "mnemos.db").rename(home / "mnemos.db")
    (home / "data" / ID_FILE_NAME).rename(home / ID_FILE_NAME)
    (home / "data").rmdir()

    result = _apply_user(home, target)
    assert result.exit_code == 0, _output(result)
    dest_id = (target / "data" / ID_FILE_NAME).read_text(encoding="utf-8").strip()
    assert dest_id != SOURCE_ID

    # the flat-form source rows are GONE (claim + wave-0) — the round-3
    # defect left BOTH behind (the retirement path <home>/data does not
    # exist for a flat source, so forget_home_rows matched nothing)
    state = load_claims()
    surviving_source_claims = [row for row in state.claims if row.home == str(flat_data_root)]
    assert surviving_source_claims == [], (
        f"{len(surviving_source_claims)} flat-form claim row(s) survived the move — "
        "the retirement must target the shape-aware layout.data_dir "
        "(fix round 4, Security F-W4-SEC-1)"
    )
    surviving_source_entries = [
        entry
        for entry in instance_registry.load_registry().entries
        if entry.home == str(flat_data_root)
    ]
    assert surviving_source_entries == [], (
        f"{len(surviving_source_entries)} flat-form wave-0 row(s) survived the move — "
        "the retirement must target the shape-aware layout.data_dir "
        "(fix round 4, Security F-W4-SEC-1)"
    )


def test_system_target_retires_the_source_registry_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """QF-4 (cascade round 3): the SYSTEM migration leg wires the source
    retirement — rows recorded for the source home (user registry +
    claims) do not survive the move as foreign-instance noise. Fix
    round 4 (QF-4 repair): the claim fixture records the PRODUCTION row
    key (``<home>/data``) — the plain-home spelling never occurs in
    production claims and made the claim assert vacuous."""
    state = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    monkeypatch.setattr(
        ir_mod, "system_registry_path", lambda prefix=None: state / "system-instances.json"
    )
    env = _make_system_prefix(tmp_path)
    monkeypatch.setattr(fhs_mod, "default_prefix", lambda: env["prefix"])
    monkeypatch.setattr(
        sm, "_run_systemctl", lambda args: "inactive" if "is-active" in args else ""
    )
    home = make_source_home(tmp_path)
    problem = ir_mod.record_instance(
        ir_mod.InstanceEntry(
            profile="user",
            home=str(home / "data"),  # the canonical row key (<home>/data)
            endpoint=None,
            unit="vesma-core.service",
            instance_id=SOURCE_ID,
            updated_at="2026-12-18T00:00:00+00:00",
            ports=(8787, 8790),
        )
    )
    assert problem is None
    claim_problem = ir_mod.claim(
        ir_mod.InstanceClaim(
            instance_id=SOURCE_ID,
            profile="user",
            home=str(home / "data"),  # the production row key (<home>/data)
            ports=(8787, 8790),
            unit="vesma-core.service",
            scope="user",
            updated_at="2026-12-18T00:00:00+00:00",
        )
    )
    assert claim_problem is None

    plan = sm.build_plan(home, None, apply=True, target="system")
    report = sm.run_migration(plan)
    assert report.instance_id_rebind is not None
    # the source rows are RETIRED (deletion-not-refresh: the source keeps
    # its old id file by design — the row would lie about the identity).
    # The user wave-0 registry is what load_registry reads here; the
    # system-scope registry file is the hermetic-seam stub (empty in this
    # scenario — its retirement leg is covered by the stub's own tests).
    assert ir_mod.load_registry().entries == ()
    source_claims = [c for c in ir_mod.iter_claims() if c.home == str(home / "data")]
    assert source_claims == [], (
        f"{len(source_claims)} claim row(s) survived the move keyed on the "
        "source data home — a retired row keeps the OLD identity and reads "
        "as a foreign holder (fix round 4, QF-4)"
    )


def test_system_target_retires_flat_source_rows_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _hermetic_system_registry: Path
) -> None:
    """Quality (cascade round 5): the SYSTEM leg wires the same shape-aware
    retirement — a flat source's rows (recorded against the home ROOT by
    a plain-user source install) are retired by the system leg as well.
    A regression to a hardcoded ``<home>/data`` retirement path leaves
    them behind silently (the flat path does not exist)."""
    from vesma.service.instance_registry import (
        InstanceClaim,
        InstanceEntry,
        claim,
        load_claims,
        record_instance,
    )

    env = _make_system_prefix(tmp_path)
    monkeypatch.setattr(fhs_mod, "default_prefix", lambda: env["prefix"])
    monkeypatch.setattr(
        sm, "_run_systemctl", lambda args: "inactive" if "is-active" in args else ""
    )

    home = make_source_home(tmp_path)
    flat_data_root = home  # data_dir == home for the flat pre-2.1 layout

    def fake_registry_path() -> Path:
        return tmp_path / "state" / "vesma" / "instances.json"

    monkeypatch.setattr(ir_mod, "registry_path", fake_registry_path)
    monkeypatch.setattr("vesma.service.instance_registry.user_registry_path", fake_registry_path)

    claim(
        InstanceClaim(
            instance_id=SOURCE_ID,
            profile="user",
            home=str(flat_data_root),
            ports=(8787, 8790),
            unit="vesma.service",
            scope="user",
            updated_at="2026-12-18T00:00:00+00:00",
        )
    )
    assert (
        record_instance(
            InstanceEntry(
                profile="user",
                home=str(flat_data_root),
                endpoint=None,
                unit="vesma.service",
                instance_id=SOURCE_ID,
                updated_at="2026-12-18T00:00:00+00:00",
            )
        )
        is None
    )

    # flatten the source to the pre-2.1 layout: db AND id file at the root
    (home / "data" / "mnemos.db").rename(home / "mnemos.db")
    (home / "data" / ID_FILE_NAME).rename(home / ID_FILE_NAME)
    (home / "data").rmdir()

    plan = sm.build_plan(home, None, apply=True, target="system")
    report = sm.run_migration(plan)
    assert report.instance_id_rebind is not None

    surviving_claims = [row for row in load_claims().claims if row.home == str(flat_data_root)]
    assert surviving_claims == [], (
        f"{len(surviving_claims)} flat-form claim row(s) survived the SYSTEM-leg "
        "move — the retirement must target the shape-aware layout.data_dir"
    )
    surviving_entries = [
        entry for entry in ir_mod.load_registry().entries if entry.home == str(flat_data_root)
    ]
    assert surviving_entries == [], (
        f"{len(surviving_entries)} flat-form wave-0 row(s) survived the SYSTEM-leg "
        "move — the retirement must target the shape-aware layout.data_dir"
    )
