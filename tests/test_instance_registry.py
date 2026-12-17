"""ADR-0049 wave 0: the instance registry skeleton (XDG state, JSON).

Pins: round-trip upsert/load/forget, the advisory contract (a corrupt or
unwritable registry never fails a reader with an exception and never
fails an install), atomic 0600 writes, and the settings-derived user
profile writer.

ADR-0058 (Now-P0c) extends the file additively: scoped claims, the
live-probe judge, and the T4 contract surface (InstanceClaim / claim /
iter_claims / find_conflicts) — see the tail sections.
"""

from __future__ import annotations

import dataclasses
import json
import logging
from pathlib import Path
from typing import Any

import pytest

from vesma.service.instance_registry import (
    CLAIMS_KEY,
    ClaimsState,
    Conflict,
    InstanceClaim,
    InstanceEntry,
    RegistryClaimError,
    _claim_from_json,
    claim,
    find_conflicts,
    forget_home_rows,
    forget_instance,
    forget_profile_instance,
    from_json_mapping,
    iter_claims,
    judge_install_ports,
    load_claims,
    load_registry,
    record_instance,
    record_system_profile_instance,
    record_user_profile_instance,
    refresh_claim_instance_id,
    registry_path,
    system_registry_confirms,
    to_json_mapping,
)


@pytest.fixture(autouse=True)
def _hermetic_state_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))


def _entry(profile: str = "user", home: str = "/h1") -> InstanceEntry:
    return InstanceEntry(
        profile=profile,
        home=home,
        endpoint="http://127.0.0.1:8787",
        unit="vesma.service",
        instance_id=None,
        updated_at="2026-10-28T00:00:00+00:00",
    )


def test_missing_registry_reads_empty() -> None:
    state = load_registry()
    assert state.entries == ()
    assert state.problem is None


def test_round_trip_upsert_load_forget() -> None:
    assert record_instance(_entry()) is None
    state = load_registry()
    assert len(state.entries) == 1
    row = state.entries[0]
    assert row.profile == "user"
    assert row.home == "/h1"
    assert row.endpoint == "http://127.0.0.1:8787"
    assert row.instance_id is None

    # Upsert by (profile, home): the row is REPLACED, not duplicated.
    updated = InstanceEntry(
        profile="user",
        home="/h1",
        endpoint=None,
        unit="new.service",
        instance_id=None,
        updated_at="2026-10-28T01:00:00+00:00",
    )
    assert record_instance(updated) is None
    state = load_registry()
    assert len(state.entries) == 1
    assert state.entries[0].unit == "new.service"

    assert forget_instance(profile="user", home="/h1") is None
    assert load_registry().entries == ()
    # Forgetting an absent row is not an error.
    assert forget_instance(profile="user", home="/h1") is None


def test_two_profiles_coexist(_hermetic_system_registry: Path) -> None:
    # Fix wave (ADR-0058 §3): each row lives in its OWN profile's registry.
    assert record_instance(_entry(profile="user", home="/h1")) is None
    assert record_instance(_entry(profile="system", home="/var/lib/vesma")) is None
    assert [item.profile for item in load_registry().entries] == ["user"]
    system_rows = json.loads(_hermetic_system_registry.read_text(encoding="utf-8"))["instances"]
    assert [row["profile"] for row in system_rows] == ["system"]
    merged = load_claims()
    assert [(row.scope, row.home) for row in merged.claims] == [
        ("system", "/var/lib/vesma"),
        ("user", "/h1"),
    ]
    assert merged.problems == ()


def test_corrupt_registry_reads_empty_with_problem() -> None:
    path = registry_path()
    path.parent.mkdir(parents=True)
    path.write_text("{ not json", encoding="utf-8")
    state = load_registry()
    assert state.entries == ()
    assert state.problem is not None and "unreadable" in state.problem


def test_unparsable_row_reads_empty_with_problem() -> None:
    path = registry_path()
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"version": 1, "instances": [{"nope": 1}]}), encoding="utf-8")
    state = load_registry()
    assert state.entries == ()
    assert state.problem is not None and "unparsable row" in state.problem


def test_write_is_atomic_0600() -> None:
    assert record_instance(_entry()) is None
    path = registry_path()
    assert (path.stat().st_mode & 0o777) == 0o600
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["version"] == 1
    assert len(payload["instances"]) == 1
    assert not list(path.parent.glob("*.tmp")), "no tmp residue"


def test_forget_profile_drops_whole_profile(_hermetic_system_registry: Path) -> None:
    assert record_instance(_entry(profile="user", home="/h1")) is None
    assert forget_profile_instance(profile="user") is None
    assert load_registry().entries == ()
    assert forget_profile_instance(profile="user") is None  # already absent


def test_forget_profile_drops_claim_rows_too(_hermetic_system_registry: Path) -> None:
    """The §3 fix wave: the whole-profile uninstall drops the CLAIM rows
    of the profile as well, in every registry they sit in (the claim-keyed
    counterpart of the wave-0 row drop)."""
    assert record_instance(_entry(profile="user", home="/h1")) is None  # wave-0 row
    claim(_claim(scope="user", home="/h1"))
    claim(_claim(scope="system", home="/var/lib/vesma", instance_id="sys999"))
    assert forget_profile_instance(profile="system") is None
    merged = load_claims()
    assert [(row.scope, row.home) for row in merged.claims] == [("user", "/h1")]
    assert load_registry().entries != ()  # the user profile's rows survive


def test_user_profile_writer_uses_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VESMA_DATA_DIR", str(tmp_path / "custom-data"))
    monkeypatch.setenv("VESMA_API__PORT", "9001")
    assert record_user_profile_instance("vesma.service") is None
    state = load_registry()
    assert len(state.entries) == 1
    row = state.entries[0]
    assert row.profile == "user"
    assert row.home == str((tmp_path / "custom-data").resolve())
    assert row.endpoint == "http://127.0.0.1:9001"
    assert row.unit == "vesma.service"


def test_unwritable_registry_reports_problem_not_raise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("file", encoding="utf-8")  # parent exists as a FILE
    monkeypatch.setattr(
        "vesma.service.instance_registry.registry_path",
        lambda: blocker / "vesma" / "instances.json",
    )
    problem = record_instance(_entry())
    assert problem is not None and "update failed" in problem


# ── wave 1 (ADR-0049 Lock 3): instance_id is minted and recorded ──────


class TestWave1InstanceIdFill:
    def test_user_writer_mints_and_records(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vesma.service.instance import id_file_path

        home = tmp_path / "home" / ".vesma" / "data"
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.delenv("VESMA_INSTANCE_ID", raising=False)
        assert record_user_profile_instance("vesma.service") is None
        state = load_registry()
        assert len(state.entries) == 1
        row = state.entries[0]
        assert row.instance_id is not None
        # the SAME identity is persisted in the store home (stable across
        # restarts; the boot path re-reads exactly this file)
        assert id_file_path(home).read_text(encoding="utf-8").strip() == row.instance_id

    def test_user_writer_records_env_claimed_identity(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("VESMA_INSTANCE_ID", "work")
        # The assertion targets the DEFAULT endpoint: ambient VESMA_API__*
        # overrides (e.g. leaked by an earlier in-process serve invocation)
        # must not redefine what "default" means here.
        monkeypatch.delenv("VESMA_API__HOST", raising=False)
        monkeypatch.delenv("VESMA_API__PORT", raising=False)
        assert record_user_profile_instance("vesma.service") is None
        row = load_registry().entries[0]
        assert row.instance_id == "work"
        assert row.endpoint == "http://127.0.0.1:8787"

    def test_system_writer_mints_and_records(
        self,
        tmp_path: Path,
        _hermetic_system_registry: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import grp
        import os
        import pwd

        from vesma.service import fhs

        system_root = tmp_path / "var" / "lib" / "vesma"
        monkeypatch.setattr(fhs, "system_data_root", lambda prefix=None: system_root, raising=False)
        # Ownership resolves to THIS test account: a non-root chown to
        # another account would be refused — the assertion targets the
        # mint + readability, the root-only account transfer is an
        # installer-flow concern.
        monkeypatch.setattr("vesma.service.unitgen.SYSTEM_USER", pwd.getpwuid(os.geteuid()).pw_name)
        monkeypatch.setattr("vesma.service.unitgen.SYSTEM_GROUP", grp.getgrgid(os.getgid()).gr_name)

        result = record_system_profile_instance("vesma.service")
        # Fix wave (ADR-0058 §3): the SYSTEM writer writes the SYSTEM
        # registry — the user file is never touched by a root install.
        payload = json.loads(_hermetic_system_registry.read_text(encoding="utf-8"))
        assert len(payload["instances"]) == 1
        row_raw = payload["instances"][0]
        assert row_raw["profile"] == "system"
        assert row_raw["instance_id"] is not None, result
        assert (_hermetic_system_registry.stat().st_mode & 0o777) == 0o644
        assert not registry_path().exists()
        id_file = system_root / "instance-id"
        assert id_file.exists()
        assert id_file.read_text(encoding="utf-8").strip() == row_raw["instance_id"]
        assert id_file.stat().st_mode & 0o777 == 0o644


# ── ADR-0058 (Now-P0c): scoped claims + the live-probe judge ──────────


@pytest.fixture()
def _hermetic_system_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    system_file = tmp_path / "system-state" / "instances.json"
    monkeypatch.setattr(
        "vesma.service.instance_registry.system_registry_path",
        lambda prefix=None: system_file,
        raising=False,
    )
    return system_file


def _claim(
    scope: str = "user",
    home: str = "/opt/instances/one",
    instance_id: str = "aaa111",
    ports: tuple[int, ...] = (8787, 8790),
    unit: str = "vesma.service",
    updated_at: str = "2026-12-17T00:00:00+00:00",
) -> InstanceClaim:
    return InstanceClaim(
        instance_id=instance_id,
        profile=scope,
        home=home,
        ports=ports,
        unit=unit,
        scope=scope,
        updated_at=updated_at,
    )


def _listen(monkeypatch: pytest.MonkeyPatch, ports: set[int]) -> None:
    monkeypatch.setattr(
        "vesma.service.instance_registry.port_listening",
        lambda host, port, **_: port in ports,
    )


def _holder(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    # The judge dials the PUBLIC identity primitive (fix wave): the seam
    # moved off the private name when it stopped being cross-module.
    monkeypatch.setattr(
        "vesma.service.instance.identify_http_holder",
        lambda host, port, **_: value,
    )


class TestClaimsContract:
    def test_instance_claim_field_pin(self) -> None:
        """T4 codes against this shape VERBATIM (wave brief) — a field
        drift here is a contract break, not a refactor."""
        assert [f.name for f in dataclasses.fields(InstanceClaim)] == [
            "instance_id",
            "profile",
            "home",
            "ports",
            "unit",
            "scope",
            "updated_at",
        ]

    def test_conflict_leading_fields_pin(self) -> None:
        """Conflict = claim + live_holder_id first; anything later is
        additive and defaulted."""
        names = [f.name for f in dataclasses.fields(Conflict)]
        assert names[:2] == ["claim", "live_holder_id"]
        positional = Conflict(_claim(), "id")  # 2-arg construction keeps working
        assert positional.live_holder_id == "id"
        assert positional.listening_ports == ()

    def test_claims_state_shape_pin(self) -> None:
        assert [f.name for f in dataclasses.fields(ClaimsState)] == [
            "claims",
            "stale_claims",
            "problems",
        ]


class TestScopedClaimWrites:
    def test_claim_round_trip_user_scope(self) -> None:
        claim_row = _claim()
        assert claim(claim_row) is None
        path = registry_path()
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert payload["version"] == 1  # the version key is preserved
        rows = payload[CLAIMS_KEY]
        assert len(rows) == 1
        assert rows[0]["ports"] == [8787, 8790]
        assert rows[0]["scope"] == "user"
        assert rows[0]["instance_id"] == "aaa111"
        assert (path.stat().st_mode & 0o777) == 0o600
        assert iter_claims() == [claim_row]

    def test_claim_system_scope_targets_system_registry(
        self, _hermetic_system_registry: Path
    ) -> None:
        system_row = _claim(
            scope="system", home="/var/lib/vesma", instance_id="sys999", unit="vesma.service"
        )
        assert claim(system_row) is None
        assert _hermetic_system_registry.exists()
        payload = json.loads(_hermetic_system_registry.read_text(encoding="utf-8"))
        assert payload["version"] == 1
        assert payload[CLAIMS_KEY][0]["scope"] == "system"
        assert (_hermetic_system_registry.stat().st_mode & 0o777) == 0o644  # discoverable read
        assert not registry_path().exists()  # the user registry stays untouched

    def test_iter_claims_merges_both_scopes_sorted(self, _hermetic_system_registry: Path) -> None:
        claim(_claim(scope="user", home="/home/x"))
        claim(_claim(scope="system", home="/var/lib/vesma", instance_id="sys999"))
        merged = iter_claims()
        assert [(row.scope, row.home) for row in merged] == [
            ("system", "/var/lib/vesma"),
            ("user", "/home/x"),
        ]

    def test_claim_upsert_by_scope_home(self) -> None:
        claim(_claim(ports=(8787,)))
        claim(_claim(ports=(9001, 9002), updated_at="2026-12-17T09:00:00+00:00"))
        loaded = iter_claims()
        assert len(loaded) == 1
        assert loaded[0].ports == (9001, 9002)
        assert loaded[0].updated_at == "2026-12-17T09:00:00+00:00"

    def test_claim_stamps_empty_updated_at(self) -> None:
        claim(_claim(updated_at=""))
        assert iter_claims()[0].updated_at  # stamped, not empty

    def test_wave0_rows_surface_as_derived_claims(self) -> None:
        assert record_instance(_entry()) is None
        derived = iter_claims()
        assert len(derived) == 1
        assert derived[0].profile == "user"
        assert derived[0].scope == "user"
        assert derived[0].ports == ()
        assert derived[0].instance_id == ""  # wave-0 None → unminted view
        # an explicit claim for the same (scope, home) overrides the derived view
        claim(_claim(instance_id="minted1", home="/h1"))
        merged = iter_claims()
        assert len(merged) == 1
        assert merged[0].instance_id == "minted1"
        assert merged[0].ports == (8787, 8790)

    def test_unknown_scope_raises(self) -> None:
        with pytest.raises(RegistryClaimError, match="unknown claim scope"):
            claim(_claim(scope="podman"))

    def test_claim_refuses_over_half_read_registry(self) -> None:
        path = registry_path()
        path.parent.mkdir(parents=True)
        path.write_text("{ not json", encoding="utf-8")
        with pytest.raises(RegistryClaimError, match="half-read"):
            claim(_claim())

    def test_claim_read_failure_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        blocker = tmp_path / "not-a-dir"
        blocker.write_text("file", encoding="utf-8")
        monkeypatch.setattr(
            "vesma.service.instance_registry.registry_path",
            lambda: blocker / "vesma" / "instances.json",
        )
        with pytest.raises(RegistryClaimError, match="half-read"):
            claim(_claim())

    def test_claim_write_failure_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "vesma.service.instance_registry._write_doc",
            lambda *a, **k: "instance registry update failed (injected)",
        )
        with pytest.raises(RegistryClaimError, match="injected"):
            claim(_claim())


class TestClaimsReadAdvisory:
    def test_missing_registries_read_empty(self, _hermetic_system_registry: Path) -> None:
        state = load_claims()
        assert state == ClaimsState()
        assert iter_claims() == []

    def test_corrupt_registry_degrades_to_problem_line(
        self, _hermetic_system_registry: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        path = registry_path()
        path.parent.mkdir(parents=True)
        path.write_text("{ not json", encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger="vesma.service.instance_registry"):
            merged = iter_claims()
        assert merged == []
        assert any("unreadable" in rec.message for rec in caplog.records)

    def test_unparsable_claim_row_becomes_problem_not_crash(
        self, _hermetic_system_registry: Path
    ) -> None:
        path = registry_path()
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps({"version": 1, "instances": [], CLAIMS_KEY: [{"nope": 1}]}),
            encoding="utf-8",
        )
        state = load_claims()
        assert state.claims == ()
        assert any("unparsable claim row" in p for p in state.problems)


class TestProbeJudge:
    def test_live_holder_conflict_names_the_holder(
        self, _hermetic_system_registry: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        claim(_claim(instance_id="aaa111", ports=(8787,)))
        _listen(monkeypatch, {8787})
        _holder(monkeypatch, "bbb222")
        conflicts = find_conflicts([8787], scope="user")
        assert conflicts == [
            Conflict(
                claim=_claim(instance_id="aaa111", ports=(8787,)),
                live_holder_id="bbb222",
                listening_ports=(8787,),
            )
        ]

    def test_silence_marks_own_scope_stale_and_warns(
        self,
        _hermetic_system_registry: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        claim(_claim(instance_id="aaa111", ports=(8787,)))
        _listen(monkeypatch, set())
        with caplog.at_level(logging.WARNING, logger="vesma.service.instance_registry"):
            conflicts = find_conflicts([8787], scope="user")
        assert conflicts == [
            Conflict(claim=_claim(instance_id="aaa111", ports=(8787,)), live_holder_id=None)
        ]
        state = load_claims()
        assert state.claims == ()  # sanitized out of the live view...
        assert [row.instance_id for row in state.stale_claims] == ["aaa111"]  # ...not deleted
        assert any("stale claim sanitized" in rec.message for rec in caplog.records)

    def test_silence_in_foreign_scope_is_not_sanitized(
        self, _hermetic_system_registry: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        claim(_claim(scope="system", home="/var/lib/vesma", instance_id="sys999"))
        _listen(monkeypatch, set())
        conflicts = find_conflicts([8787], scope="user")
        assert conflicts[0].live_holder_id is None
        state = load_claims()
        # read-only across the privilege boundary: the system row keeps its liveness
        assert [row.instance_id for row in state.claims] == ["sys999"]
        assert state.stale_claims == ()

    def test_unidentified_listener_is_occupied_never_stale(
        self, _hermetic_system_registry: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        claim(_claim(instance_id="aaa111", ports=(8787,)))
        _listen(monkeypatch, {8787})
        _holder(monkeypatch, None)
        conflicts = find_conflicts([8787], scope="user")
        assert conflicts[0].live_holder_id is None
        assert conflicts[0].listening_ports == (8787,)
        state = load_claims()
        assert [row.instance_id for row in state.claims] == ["aaa111"]
        assert state.stale_claims == ()

    def test_stale_row_probing_live_self_heals(
        self, _hermetic_system_registry: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        claim(_claim(instance_id="aaa111", ports=(8787,)))
        _listen(monkeypatch, set())
        assert find_conflicts([8787], scope="user")
        _listen(monkeypatch, {8787})
        _holder(monkeypatch, "aaa111")
        conflicts = find_conflicts([8787], scope="user")
        assert conflicts[0].live_holder_id == "aaa111"
        state = load_claims()
        assert [row.instance_id for row in state.claims] == ["aaa111"]
        assert state.stale_claims == ()  # un-marked

    def test_both_scopes_are_searched(
        self, _hermetic_system_registry: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        claim(_claim(scope="system", home="/var/lib/vesma", instance_id="sys999"))
        _listen(monkeypatch, {8790})
        _holder(monkeypatch, "sys999")
        conflicts = find_conflicts([8790], scope="user")  # USER caller vs SYSTEM claim
        assert len(conflicts) == 1
        assert conflicts[0].claim.instance_id == "sys999"
        assert conflicts[0].live_holder_id == "sys999"

    def test_non_intersecting_claims_are_not_probed(
        self, _hermetic_system_registry: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        claim(_claim(ports=(9001,)))
        probed: list[int] = []

        def _spy(host: str, port: int, **_: Any) -> bool:
            probed.append(port)
            return False

        monkeypatch.setattr("vesma.service.instance_registry.port_listening", _spy)
        assert find_conflicts([8787], scope="user") == []
        assert probed == []  # silence is cheap: no probe, no side effects

    def test_unknown_scope_raises(self) -> None:
        with pytest.raises(RegistryClaimError, match="unknown conflict scope"):
            find_conflicts([8787], scope="root")

    def test_reclaim_clears_the_stale_mark(self, _hermetic_system_registry: Path) -> None:
        claim(_claim(instance_id="aaa111"))
        state = load_claims()
        row = state.claims[0]
        from vesma.service.instance_registry import _set_claim_stale

        assert _set_claim_stale(row, stale=True) is None
        assert load_claims().stale_claims != ()
        claim(_claim(instance_id="aaa111", updated_at="2026-12-17T09:00:00+00:00"))
        fresh = load_claims()
        assert [r.instance_id for r in fresh.claims] == ["aaa111"]
        assert fresh.stale_claims == ()


# ── ADR-0058 integration: installer-published ports ride the claim ──────────


def test_wave0_row_ports_roundtrip() -> None:
    """The wave-0 writer's row carries the installer's port inventory and
    round-trips through JSON; the claim view inherits it (Now-P0c)."""
    entry = InstanceEntry(
        profile="user",
        home="/tmp/vesma-h",
        endpoint="http://127.0.0.1:8787",
        unit="vesma.service",
        instance_id="abc123def456",
        updated_at="2026-12-17T00:00:00+00:00",
        ports=(8787, 8790, 8792),
    )
    raw = to_json_mapping(entry)
    assert list(raw["ports"]) == [8787, 8790, 8792]  # json.dumps renders the array
    raw = json.loads(json.dumps(raw))  # the honest wire round-trip
    assert from_json_mapping(raw) == entry


def test_wave0_row_ports_absent_parses_empty() -> None:
    """A pre-ADR-0058 row WITHOUT the ports key parses ports=() (additive
    schema: old rows stay readable, the claim view degrades honestly)."""
    raw = {
        "profile": "system",
        "home": "/var/lib/vesma",
        "endpoint": None,
        "unit": "vesma.service",
        "instance_id": "abc123def456",
        "updated_at": "2026-12-17T00:00:00+00:00",
    }
    parsed = from_json_mapping(raw)
    assert parsed is not None
    assert parsed.ports == ()
    # garbage ports entries are dropped, not fatal
    raw2 = dict(raw)
    raw2["ports"] = [8787, "x", 0, 99999, 8787, 8790]
    parsed2 = from_json_mapping(raw2)
    assert parsed2 is not None
    assert parsed2.ports == (8787, 8790)


# ── ADR-0058 §3 (fix wave): the installer judge (judge_install_ports) ─


class TestInstallJudge:
    @pytest.fixture
    def real_judge(self, no_claim_judge_probes: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
        """Re-arm the REAL find_conflicts for judge pins (the suite-wide
        autouse stub answers no-conflicts for installer wiring tests)."""
        from vesma.service import instance_registry as reg

        monkeypatch.setattr(reg, "find_conflicts", no_claim_judge_probes)
        return no_claim_judge_probes

    def test_foreign_live_holder_refuses_with_holder_named(
        self,
        _hermetic_system_registry: Path,
        real_judge: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        claim(_claim(instance_id="bbb222", ports=(8787,)))
        _listen(monkeypatch, {8787})
        _holder(monkeypatch, "bbb222")
        refusals, problems = judge_install_ports([8787, 9001], scope="user", own_instance_id=None)
        assert len(refusals) == 1
        assert "bbb222" in refusals[0]
        assert "/opt/instances/one" in refusals[0]  # the claim home names the holder row
        assert "status --all" in refusals[0]
        assert problems == ()

    def test_own_live_instance_is_skipped(
        self,
        _hermetic_system_registry: Path,
        real_judge: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        claim(_claim(instance_id="mine123", ports=(8787,)))
        _listen(monkeypatch, {8787})
        _holder(monkeypatch, "mine123")
        refusals, problems = judge_install_ports([8787], scope="user", own_instance_id="mine123")
        assert refusals == ()  # the profile itself — idempotent re-install
        assert problems == ()

    def test_foreign_id_still_refuses_when_own_id_given(
        self,
        _hermetic_system_registry: Path,
        real_judge: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        claim(_claim(instance_id="bbb222", ports=(8787,)))
        _listen(monkeypatch, {8787})
        _holder(monkeypatch, "bbb222")
        refusals, _problems = judge_install_ports([8787], scope="user", own_instance_id="mine123")
        assert refusals != ()

    def test_registry_problems_ride_the_verdict(
        self, _hermetic_system_registry: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "vesma.service.instance_registry.load_claims",
            lambda: ClaimsState(problems=("half-read (injected)",)),
        )
        refusals, problems = judge_install_ports([8787], scope="user", own_instance_id=None)
        assert refusals == ()  # no candidates — the file is advisory
        assert problems == ("half-read (injected)",)  # ...but never silently judged

    def test_unknown_scope_raises(self, real_judge: Any) -> None:
        # The scope validation lives in the (real) find_conflicts — the
        # stub would silently search nothing, so this pin re-arms it.
        with pytest.raises(RegistryClaimError, match="unknown conflict scope"):
            judge_install_ports([8787], scope="root", own_instance_id=None)

    def test_own_instance_id_is_keyword_required_no_implicit_opt_out(self, real_judge: Any) -> None:
        """QA pin (fix round 2, wave-2 item 8): dropping the id from a
        call-site is a TypeError, not a silent no-skip judge — every
        caller decides explicitly (``None`` = deliberate opt-out)."""
        with pytest.raises(TypeError):
            judge_install_ports([8787], scope="user")  # type: ignore[call-arg]


# ── ADR-0058 fix round 2 (Security F-2): the SYSTEM self-skip is ──────
# ── corroborated by the root-written registry                        ──


class TestSystemSelfSkipConfirmation:
    """A live holder answering with the system home's id is trusted as
    "the profile itself" ONLY when the root-written system registry
    records the id — a same-uid squatter can mint a matching id file
    (0644 by design), never a row in the 0750 registry. No row → NO
    skip: the loud WARN + the normal refusal. The USER scope keeps the
    plain id match (same-uid registry — a row there proves nothing)."""

    @pytest.fixture
    def real_judge(self, no_claim_judge_probes: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
        from vesma.service import instance_registry as reg

        monkeypatch.setattr(reg, "find_conflicts", no_claim_judge_probes)
        return no_claim_judge_probes

    def test_confirmed_system_self_answer_skips(
        self,
        _hermetic_system_registry: Path,
        real_judge: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        claim(
            _claim(
                scope="system",
                home="/var/lib/vesma",
                instance_id="sysown1",
                ports=(8787,),
            )
        )
        _listen(monkeypatch, {8787})
        _holder(monkeypatch, "sysown1")
        refusals, problems = judge_install_ports([8787], scope="system", own_instance_id="sysown1")
        assert refusals == ()  # corroborated — the idempotent re-install
        assert problems == ()

    def test_unconfirmed_system_self_answer_refuses_with_warn(
        self,
        _hermetic_system_registry: Path,
        real_judge: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The pin from the finding: a CONFLICT row (here: a user-scope
        claim — both scopes are searched) whose holder answers with the
        system home's id, but NO corroborating row in the root-written
        system registry → refusal + loud WARN line (never a silent
        skip)."""
        claim(_claim(scope="user", home="/home/squatter", instance_id="squatt9", ports=(8787,)))
        _listen(monkeypatch, {8787})
        _holder(monkeypatch, "sysown1")
        refusals, problems = judge_install_ports([8787], scope="system", own_instance_id="sysown1")
        assert refusals != ()  # the normal refusal path
        assert any("self-skip REFUSED" in p for p in problems)
        assert any("sysown1" in p for p in problems)
        assert any("no claim row" in p for p in problems)

    def test_unreadable_system_registry_never_confirms(
        self,
        _hermetic_system_registry: Path,
        real_judge: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        claim(_claim(scope="user", home="/home/squatter", instance_id="squatt9", ports=(8787,)))
        _hermetic_system_registry.parent.mkdir(parents=True, exist_ok=True)
        _hermetic_system_registry.write_text("{ not json", encoding="utf-8")
        _listen(monkeypatch, {8787})
        _holder(monkeypatch, "sysown1")
        refusals, problems = judge_install_ports([8787], scope="system", own_instance_id="sysown1")
        assert refusals != ()  # the conservative side: half-read never confirms
        assert any("self-skip REFUSED" in p for p in problems)

    def test_user_scope_keeps_the_plain_id_match(
        self,
        _hermetic_system_registry: Path,
        real_judge: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The documented difference: the user registry is same-uid
        writable — a claim row there proves nothing extra, so the
        self-skip fires on the live id match alone (no confirmation)."""
        _listen(monkeypatch, {8787})
        _holder(monkeypatch, "mine123")
        refusals, problems = judge_install_ports([8787], scope="user", own_instance_id="mine123")
        assert refusals == ()
        assert problems == ()

    def test_confirms_accepts_claim_and_wave0_system_rows(
        self, _hermetic_system_registry: Path
    ) -> None:
        assert not system_registry_confirms("sysown1")  # absent file
        claim(_claim(scope="system", home="/var/lib/vesma", instance_id="sysown1"))
        assert system_registry_confirms("sysown1")
        # a wave-0 system row confirms too (the root wave-0 writer)
        _hermetic_system_registry.parent.mkdir(parents=True, exist_ok=True)
        _hermetic_system_registry.write_text(
            json.dumps(
                {
                    "version": 1,
                    "instances": [
                        {
                            "profile": "system",
                            "home": "/var/lib/vesma",
                            "endpoint": None,
                            "unit": "vesma.service",
                            "instance_id": "syswave0",
                            "updated_at": "2026-12-17T00:00:00+00:00",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        assert system_registry_confirms("syswave0")

    def test_confirms_rejects_foreign_shapes(self, _hermetic_system_registry: Path) -> None:
        """A user-scope row (whatever file it sits in) never confirms a
        SYSTEM identity; an unparsable claim row neither."""
        _hermetic_system_registry.parent.mkdir(parents=True, exist_ok=True)
        _hermetic_system_registry.write_text(
            json.dumps(
                {
                    "version": 1,
                    "instances": [],
                    CLAIMS_KEY: [
                        {
                            "instance_id": "sysown1",
                            "profile": "user",
                            "home": "/home/x",
                            "ports": [8787],
                            "unit": "vesma.service",
                            "scope": "user",
                            "updated_at": "2026-12-17T00:00:00+00:00",
                        },
                        {"nope": 1},
                    ],
                }
            ),
            encoding="utf-8",
        )
        assert not system_registry_confirms("sysown1")
        assert not system_registry_confirms("")  # empty id never confirms


# ── ADR-0058 §3 (fix wave): scope follows the file of origin ──────────


class TestScopeFileOfOrigin:
    def test_wave0_row_in_foreign_file_is_drift_not_claim(
        self, _hermetic_system_registry: Path
    ) -> None:
        """A wave-0 row sitting in the OTHER scope's registry (the
        pre-fix writers' legacy) is honest drift: problem line, and the
        row is never turned into a claim whose scope would lie."""
        path = registry_path()
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "instances": [
                        {
                            "profile": "system",
                            "home": "/var/lib/vesma",
                            "endpoint": None,
                            "unit": "vesma.service",
                            "instance_id": "sys888",
                            "updated_at": "2026-12-17T00:00:00+00:00",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        merged = load_claims()
        assert merged.claims == ()  # never a lying claim
        assert any("drift" in p and "system" in p for p in merged.problems)
        state = load_registry()
        assert len(state.entries) == 1  # the rows stay readable
        assert state.problem is not None and "drift" in state.problem

    def test_system_writer_row_does_not_leak_into_user_registry(
        self, tmp_path: Path, _hermetic_system_registry: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import grp
        import os
        import pwd

        from vesma.service import fhs

        system_root = tmp_path / "var" / "lib" / "vesma"
        monkeypatch.setattr(fhs, "system_data_root", lambda prefix=None: system_root, raising=False)
        monkeypatch.setattr("vesma.service.unitgen.SYSTEM_USER", pwd.getpwuid(os.geteuid()).pw_name)
        monkeypatch.setattr("vesma.service.unitgen.SYSTEM_GROUP", grp.getgrgid(os.getgid()).gr_name)
        assert record_system_profile_instance("vesma.service") is None
        # The merged read carries the row exactly ONCE — from the system
        # file it was written to.
        merged = load_claims()
        assert [(row.scope, row.home) for row in merged.claims] == [("system", str(system_root))]
        assert merged.problems == ()


class TestForeignScopeField:
    def test_claim_row_with_foreign_scope_field_is_unparsable(
        self, _hermetic_system_registry: Path
    ) -> None:
        """A row claiming scope='system' while sitting in the USER file is
        never displayed as a system claim (scope = file of origin); it is
        an honest problem line instead — the Security P3 display-lie fix."""
        path = registry_path()
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "instances": [],
                    CLAIMS_KEY: [
                        {
                            "instance_id": "intruder",
                            "profile": "system",
                            "home": "/var/lib/vesma",
                            "ports": [8787],
                            "unit": "vesma.service",
                            "scope": "system",
                            "updated_at": "2026-12-17T00:00:00+00:00",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        merged = load_claims()
        assert merged.claims == ()
        assert any("foreign scope field" in p for p in merged.problems)
        # the user-scope judge never sees it either
        assert iter_claims() == []


class TestWave0PortsDiscipline:
    """Fix-7: the wave-0 parser drops invalid ports but never silently —
    the drop rides the ClaimsState problems; the claims parser stays
    strict (one bad port = the whole row unparsable)."""

    def test_dropped_ports_surface_as_problem_lines(self, _hermetic_system_registry: Path) -> None:
        path = registry_path()
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "instances": [
                        {
                            "profile": "user",
                            "home": "/h1",
                            "endpoint": None,
                            "unit": "vesma.service",
                            "instance_id": "id000",
                            "updated_at": "2026-12-17T00:00:00+00:00",
                            "ports": [8787, "x", 0, 99999],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        merged = load_claims()
        assert len(merged.claims) == 1  # the row survives, leniently
        # the wave-0 derived view carries no ports by design (T3), but the
        # ENTRY parsed the surviving port — visible through load_registry
        assert load_registry().entries[0].ports == (8787,)
        assert any("row /h1: dropped 3 invalid port value(s)" in p for p in merged.problems)

    def test_claim_row_ports_cap_at_sixteen(self, _hermetic_system_registry: Path) -> None:
        """Fix-9a's parser half: more than 16 ports on a claim row makes
        the whole row unparsable (strict discipline — a claim is the
        collision guard, not legacy reference data)."""
        path = registry_path()
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "instances": [],
                    CLAIMS_KEY: [
                        {
                            "instance_id": "greedy1",
                            "profile": "user",
                            "home": "/h1",
                            "ports": list(range(1001, 1018)),  # 17 ports
                            "unit": "vesma.service",
                            "scope": "user",
                            "updated_at": "2026-12-17T00:00:00+00:00",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        merged = load_claims()
        assert merged.claims == ()
        assert any("unparsable claim row" in p for p in merged.problems)


class TestClaimRewriteKeepsUnparsable:
    """Fix-8: a claim() rewrite must never launder an unparsable row out
    of existence — the raw row is kept verbatim + a problem line."""

    def test_upsert_preserves_the_unparsable_neighbor(
        self, _hermetic_system_registry: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        path = registry_path()
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps({"version": 1, "instances": [], CLAIMS_KEY: [{"nope": 1}, 42]}),
            encoding="utf-8",
        )
        import logging

        with caplog.at_level(logging.WARNING, logger="vesma.service.instance_registry"):
            claim(_claim(instance_id="fresh1"))
        rows = json.loads(path.read_text(encoding="utf-8"))[CLAIMS_KEY]
        kept = [row for row in rows if isinstance(row, dict) and row.get("nope") == 1]
        assert kept == [{"nope": 1}]  # raw dict preserved verbatim
        assert 42 in rows  # raw scalar preserved verbatim
        assert [
            row["instance_id"] for row in rows if isinstance(row, dict) and "instance_id" in row
        ]
        assert any("unparsable row" in rec.message for rec in caplog.records)


# ── ADR-0058 fix-12: the migrate loop closes on the registry row ──────


class TestRefreshClaimInstanceId:
    def test_updates_claim_and_wave0_rows_in_both_scopes(
        self, _hermetic_system_registry: Path
    ) -> None:
        claim(_claim(scope="user", home="/moved/home", instance_id="oldone1"))
        claim(
            _claim(scope="system", home="/moved/home", instance_id="sysold1", unit="vesma.service")
        )
        assert record_instance(_entry(profile="user", home="/moved/home")) is None
        problem = refresh_claim_instance_id(home="/moved/home", instance_id="fresh9")
        assert problem is None
        merged = load_claims()
        by_scope = {row.scope: row for row in merged.claims}
        # the explicit claim rows moved to the new identity...
        assert by_scope["user"].instance_id == "fresh9"
        assert by_scope["user"].ports == (8787, 8790)  # scope/home/ports untouched
        assert by_scope["system"].instance_id == "fresh9"
        # ...and so did the wave-0 derived row underneath
        wave0 = [e for e in load_registry().entries if e.home == "/moved/home"]
        assert wave0[0].instance_id == "fresh9"

    def test_missing_row_is_the_normal_case(self, _hermetic_system_registry: Path) -> None:
        assert refresh_claim_instance_id(home="/never/recorded", instance_id="fresh9") is None

    def test_unreadable_registry_reports_not_raises(self, _hermetic_system_registry: Path) -> None:
        path = registry_path()
        path.parent.mkdir(parents=True)
        path.write_text("{ not json", encoding="utf-8")
        problem = refresh_claim_instance_id(home="/h1", instance_id="fresh9")
        assert problem is not None and "unreadable" in problem


# ── ADR-0058 fix round 2 (P2): the migrate SOURCE rows are retired ────


class TestForgetHomeRows:
    def test_drops_claim_and_wave0_rows_in_both_scopes_only_for_the_home(
        self, _hermetic_system_registry: Path
    ) -> None:
        claim(_claim(scope="user", home="/moved/home", instance_id="oldone1"))
        claim(
            _claim(scope="system", home="/moved/home", instance_id="sysold1", unit="vesma.service")
        )
        assert record_instance(_entry(profile="user", home="/moved/home")) is None
        # neighbors that must survive
        claim(_claim(scope="user", home="/other/home", instance_id="keep001"))
        assert record_instance(_entry(profile="user", home="/other/home")) is None

        problem = forget_home_rows(home="/moved/home")
        assert problem is None
        merged = load_claims()
        assert [(row.scope, row.home) for row in merged.claims] == [("user", "/other/home")]
        assert merged.problems == ()
        wave0 = [e for e in load_registry().entries if e.home == "/moved/home"]
        assert wave0 == []
        assert [e.home for e in load_registry().entries] == ["/other/home"]

    def test_realpath_normalized_matching(self, _hermetic_system_registry: Path) -> None:
        """The operator's ``--from`` spelling may differ from the recorded
        row (trailing slash, a redundant ``.`` leg) — the same physical
        home must match (the DR-30 realpath discipline)."""
        claim(_claim(scope="user", home="/srv/store", instance_id="oldone1"))
        assert forget_home_rows(home="/srv/store/") is None
        assert load_claims().claims == ()

    def test_data_dir_spelling_matches_too(self, _hermetic_system_registry: Path) -> None:
        """Fix round 4 (Security F-W4-SEC-1): rows recorded under the
        canonical ``<home>/data`` spelling retire when the caller hands
        the retirement the plain home — a shape disagreement between the
        writer and the mover (the flat pre-2.1 source class) must not
        leave stale rows behind. The never-raises advisory contract is
        untouched (no real paths are consulted)."""
        claim(_claim(scope="user", home="/srv/store/data", instance_id="oldone1"))
        assert record_instance(_entry(profile="user", home="/srv/store/data")) is None
        assert forget_home_rows(home="/srv/store") is None
        assert load_claims().claims == ()
        assert load_registry().entries == ()

    def test_canonical_caller_over_match_is_the_documented_residual(
        self, _hermetic_system_registry: Path
    ) -> None:
        """Cascade round 6 (Design): the canonical caller ALSO retires a
        pathologically nested separate install whose own home equals
        ``<home>/data/data`` (one ``/data`` leg below this caller's
        target) — the documented accepted residual, executable
        form (registry rows only; the live probe re-judges)."""
        claim(_claim(scope="user", home="/srv/store/data/data", instance_id="nest0001"))
        assert record_instance(_entry(profile="user", home="/srv/store/data/data")) is None
        assert forget_home_rows(home="/srv/store/data") is None
        assert load_claims().claims == ()
        assert load_registry().entries == ()

    def test_canonical_caller_never_matches_a_plain_home_row(
        self, _hermetic_system_registry: Path
    ) -> None:
        """The boundary (cascade round 6, Quality; exact-equality per the
        round-7 review): the extension is DOWNWARD only — a canonical
        caller must not retire or alter a row recorded under the plain
        home spelling. The hermetic registry holds exactly that one row,
        so exact equality pins the survivor count, its identity fields
        AND the profile — cascade round 10, Design/QA/Docs: a flipped
        profile must not pass silently; cascade round 11, Security/
        Quality: profile-scope TRANSPOSITIONS are pinned separately on
        the parser
        (``TestClaimProfileScopeDistinctFields.test_parser_keeps_profile_and_scope_distinct``). The
        keep-filter preserves survivor rows as their original dicts,
        never rewriting them; the fixtures' remaining fields — endpoint,
        ports, unit, updated_at — are unasserted."""
        claim(_claim(scope="user", home="/srv/store", instance_id="plain001"))
        assert record_instance(_entry(profile="user", home="/srv/store")) is None
        assert forget_home_rows(home="/srv/store/data") is None
        assert [(c.profile, c.scope, c.home, c.instance_id) for c in load_claims().claims] == [
            ("user", "user", "/srv/store", "plain001")  # the claim fixture carries the id
        ]
        assert [(e.profile, e.home, e.instance_id) for e in load_registry().entries] == [
            ("user", "/srv/store", None)  # the _entry() fixture records an unminted id
        ]

    def test_flat_caller_leaves_a_two_legs_down_nested_row_alive(
        self, _hermetic_system_registry: Path
    ) -> None:
        """Docs (cascade round 7): a FLAT-root caller reaches exactly one
        ``/data`` leg — the canonical spelling retires, but a nested
        install two legs below (its home equals ``<home>/data/data``)
        SURVIVES. The docstring claims this side; this pin makes the
        claim executable (the live probe re-judges in production)."""
        claim(_claim(scope="user", home="/srv/store/data/data", instance_id="nest0002"))
        assert record_instance(_entry(profile="user", home="/srv/store/data/data")) is None
        assert forget_home_rows(home="/srv/store") is None
        surviving_claims = [c for c in load_claims().claims if c.home == "/srv/store/data/data"]
        assert surviving_claims, (
            "the two-legs-down nested row must survive a flat-root retirement "
            "(the matcher reaches exactly one /data leg — ADR-0058 residual)"
        )
        # round 8 (Design/Security/Quality): the entries side rides the same
        # _matches loop — pin it symmetrically with the claims side.
        surviving_entries = [e for e in load_registry().entries if e.home == "/srv/store/data/data"]
        assert surviving_entries, (
            "the two-legs-down nested ENTRY must survive a flat-root retirement "
            "(the matcher reaches exactly one /data leg — ADR-0058 residual)"
        )

    def test_claim_write_side_keeps_profile_and_scope_distinct(
        self, _hermetic_system_registry: Path
    ) -> None:
        """Design (cascade round 12): the WRITE side mirrors the read pin —
        a contract-legal claim with distinct fields (profile≠scope)
        round-trips into the system registry under BOTH keys, not
        silently rewritten to the coincidence spelling."""
        assert (
            claim(
                InstanceClaim(
                    instance_id="wrt0001",
                    profile="user",
                    home="/srv/system-store",
                    ports=(8787,),
                    unit="vesma.service",
                    scope="system",
                    updated_at="2026-12-18T00:00:00+00:00",
                )
            )
            is None
        )
        surviving = [
            (row.profile, row.scope) for row in load_claims().claims if row.instance_id == "wrt0001"
        ]
        assert surviving == [("user", "system")]
        raw_row = json.loads(_hermetic_system_registry.read_text(encoding="utf-8"))
        claim_rows = [
            raw for raw in raw_row.get(CLAIMS_KEY, []) if raw.get("instance_id") == "wrt0001"
        ]
        assert claim_rows == [
            {
                "instance_id": "wrt0001",
                "profile": "user",
                "home": "/srv/system-store",
                "ports": [8787],
                "unit": "vesma.service",
                "scope": "system",
                "updated_at": "2026-12-18T00:00:00+00:00",
            }
        ]

    def test_no_row_is_the_normal_case(self, _hermetic_system_registry: Path) -> None:
        assert forget_home_rows(home="/never/recorded") is None

    def test_unreadable_registry_reports_not_raises(self, _hermetic_system_registry: Path) -> None:
        path = registry_path()
        path.parent.mkdir(parents=True)
        path.write_text("{ not json", encoding="utf-8")
        problem = forget_home_rows(home="/h1")
        assert problem is not None and "unreadable" in problem

    def test_unparsable_neighbor_row_is_kept_verbatim(
        self, _hermetic_system_registry: Path
    ) -> None:
        path = registry_path()
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps({"version": 1, "instances": [], CLAIMS_KEY: [{"nope": 1}]}),
            encoding="utf-8",
        )
        claim(_claim(scope="user", home="/gone/home", instance_id="oldone1"))
        assert forget_home_rows(home="/gone/home") is None
        rows = json.loads(path.read_text(encoding="utf-8"))[CLAIMS_KEY]
        assert rows == [{"nope": 1}]

    def test_rewrite_preserves_the_file_owner(
        self,
        _hermetic_system_registry: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The ownership-preservation pin (wiring level): when the writer's
        effective uid DIFFERS from the registry file's owner, the rewrite
        must hand the file back (os.chown with the pre-replace owner) —
        a root-run advisory writer must never silently take the owner's
        file away."""
        import os

        import vesma.service.instance_registry as reg

        claim(_claim(scope="user", home="/gone/home", instance_id="oldone1"))
        path = registry_path()
        owner = path.stat()
        real_uid, real_gid = owner.st_uid, owner.st_gid
        chown_calls: list[tuple[str, int, int]] = []
        monkeypatch.setattr(os, "geteuid", lambda: 0)
        monkeypatch.setattr(
            reg.os, "chown", lambda p, uid, gid: chown_calls.append((str(p), uid, gid))
        )
        assert forget_home_rows(home="/gone/home") is None
        assert [(uid, gid) for _p, uid, gid in chown_calls] == [(real_uid, real_gid)]


# ── ADR-0058 fix-13: the QA pins (busy fixture + mirror privilege) ────


class TestQaPins:
    @pytest.fixture
    def busy_instance(self):
        """A REAL loopback HTTP server answering /health with the
        instance header — the judge's identity probe must attribute it
        end-to-end (no fake seams on this path)."""
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        holder_id = "realsrv1"

        class _Health(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path != "/health":
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header(INSTANCE_HEADER_LAZY, holder_id)
                self.end_headers()
                self.wfile.write(b'{"status": "ok"}')

            def log_message(self, *args: Any) -> None:  # silence the test log
                return

        server = HTTPServer(("127.0.0.1", 0), _Health)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        yield int(server.server_address[1]), holder_id
        server.shutdown()
        server.server_close()

    def test_busy_holder_is_named_by_the_real_probe(
        self,
        _hermetic_system_registry: Path,
        busy_instance: tuple[int, str],
        no_claim_judge_probes: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """QA P3 pin: a busy fixture answering /health with the
        instance-id header is attributed by name through the REAL
        identify_http_holder + REAL TCP connect (no seams)."""
        from vesma.service import instance as instance_mod
        from vesma.service import instance_registry as reg

        port, holder_id = busy_instance
        claim(_claim(instance_id="victim1", ports=(port,)))
        conflicts = find_conflicts([port], scope="user")
        assert len(conflicts) == 1
        assert conflicts[0].live_holder_id == holder_id  # the holder is NAMED
        assert conflicts[0].listening_ports == (port,)
        # the same attribution the installer refusal surfaces — the
        # judge calls find_conflicts through the module globals, so the
        # suite-wide stub is re-armed with the REAL one here
        monkeypatch.setattr(reg, "find_conflicts", no_claim_judge_probes)
        refusals, _problems = judge_install_ports([port], scope="user", own_instance_id=None)
        assert any(holder_id in line for line in refusals)
        assert instance_mod.identify_http_holder("127.0.0.1", port) == holder_id

    def test_mirror_privilege_system_judge_never_touches_user_bytes(
        self,
        _hermetic_system_registry: Path,
        no_claim_judge_probes: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """QA mirror-privilege pin: a SYSTEM-scope judge running against
        a silent USER claim sanitizes NOTHING — the user registry's
        bytes stay byte-identical across the privilege boundary."""
        from vesma.service import instance_registry as reg

        monkeypatch.setattr(reg, "find_conflicts", no_claim_judge_probes)
        claim(_claim(instance_id="userrow1", ports=(8787,)))
        user_file = registry_path()
        before = user_file.read_bytes()
        _listen(monkeypatch, set())
        conflicts = reg.find_conflicts([8787], scope="system")
        assert len(conflicts) == 1
        assert conflicts[0].live_holder_id is None
        assert user_file.read_bytes() == before  # byte-identical
        state = load_claims()
        assert [row.instance_id for row in state.claims] == ["userrow1"]  # not stale-marked


INSTANCE_HEADER_LAZY = "X-Vesma-Instance-Id"


# ── ADR-0058 fix round 2 (Quality F-2): the public cross-module mint ──


class TestPublicSystemMint:
    """``mint_system_instance_id`` is the PUBLIC cross-module mint (the
    ``identify_http_holder`` discipline from fix wave 1: a private name
    is never called across modules). The private spelling stays as the
    intra-module delegate — and never leaves the owning module."""

    def test_public_name_is_exported(self) -> None:
        from vesma.service import instance_registry as reg

        assert "mint_system_instance_id" in reg.__all__
        assert callable(reg.mint_system_instance_id)
        # the private name remains the intra-module delegate
        assert callable(reg._mint_system_instance_id)

    def test_private_name_is_never_used_cross_module(self) -> None:
        """The grep pin: no module OUTSIDE instance_registry.py touches
        the private spelling; the system installer calls the public one."""
        src_root = Path(__file__).resolve().parents[1] / "src" / "vesma"
        offenders: list[Path] = []
        for path in sorted(src_root.rglob("*.py")):
            if path.name == "instance_registry.py":
                continue
            if "_mint_system_instance_id" in path.read_text(encoding="utf-8"):
                offenders.append(path)
        assert offenders == []
        installer = src_root / "service" / "system_install.py"
        assert "instance_registry.mint_system_instance_id(" in installer.read_text(encoding="utf-8")

    def test_private_name_delegates_to_the_public_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import grp
        import os
        import pwd

        from vesma.service import instance_registry as reg
        from vesma.service import unitgen

        monkeypatch.setattr(unitgen, "SYSTEM_USER", pwd.getpwuid(os.geteuid()).pw_name)
        monkeypatch.setattr(unitgen, "SYSTEM_GROUP", grp.getgrgid(os.getgid()).gr_name)
        home = tmp_path / "sysroot"
        private_id, private_note = reg._mint_system_instance_id(home)
        public_id, public_note = reg.mint_system_instance_id(home)
        assert (private_id, private_note) == (public_id, public_note)  # same home, id stable
        assert private_id is not None and private_note is None


# ── ADR-0058 fix round 2 (Design): the ClaimProbe overlap invariant ───


class TestClaimProbeOverlap:
    def test_a_port_may_sit_in_both_listening_and_unprobed(
        self, _hermetic_system_registry: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A budget-starved identity probe leaves a KNOWN listener in
        ``unprobed_ports`` too: the fields answer different questions
        (acceptance vs identity) and are NOT disjoint — renderers of the
        union deduplicate (the status --all side owns that half)."""
        from vesma.service.instance_registry import ProbeBudget, probe_claim

        row = _claim(instance_id="overlap1", ports=(8787, 8790))
        _listen(monkeypatch, {8787, 8790})
        probe = probe_claim(row, budget=ProbeBudget(max_probes=1))
        assert probe.listening_ports == (8787,)  # TCP evidence collected
        # order = collection order (the TCP loop starves first); the
        # identity-starved listener rides alongside the never-dialed port
        assert sorted(probe.unprobed_ports) == [8787, 8790]
        assert set(probe.listening_ports) & set(probe.unprobed_ports) == {8787}


class TestForgetHomeRowsSystemScope:
    """Design (cascade round 9): the SYSTEM-scope entries side of
    ``forget_home_rows`` was never exercised — a refactor breaking the
    entries filter for the system document would leave false wave-0 rows
    behind after a move (the recurring «foreign instance-id» class)."""

    def test_system_profile_row_is_retired_by_home(self, _hermetic_system_registry: Path) -> None:
        assert record_instance(_entry(profile="system", home="/srv/system-store")) is None
        assert forget_home_rows(home="/srv/system-store") is None
        # read through the fixture's own path (the by-value import would
        # bypass the hermetic monkeypatch)
        doc = json.loads(_hermetic_system_registry.read_text(encoding="utf-8"))
        assert doc.get("instances") == []


class TestClaimProfileScopeDistinctFields:
    """Security/Quality (cascade round 11): ``profile`` and ``scope`` are
    distinct fields ON PURPOSE (src:513-515 — they coincide for vesma's
    own flows). The survivor pins above cannot see a profile↔scope
    TRANSPOSITION (the fixtures always build profile=scope), so the
    parser contract is pinned directly on ``_claim_from_json``."""

    def test_parser_keeps_profile_and_scope_distinct(self) -> None:
        raw = {
            "instance_id": "dstn111",
            "profile": "user",
            "home": "/srv/store",
            "ports": [8787],
            "unit": "vesma.service",
            "scope": "system",
            "updated_at": "2026-12-18T00:00:00+00:00",
        }
        parsed = _claim_from_json(raw)
        assert parsed is not None
        assert (parsed.profile, parsed.scope) == ("user", "system")
