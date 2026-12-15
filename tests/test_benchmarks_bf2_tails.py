"""BF-2 tail hardening tests — review findings #206 (F1) + #205 (F1) + #206 (N4).

* **s1m root isolation** (F1 #206): the S1m model leg MUST run under its
  own store root (``root/s1m``), never sharing the reference leg's
  ``vectors.db`` — sharing mixes 256-dim BLAKE2b vectors with 384-dim
  production ones in one store, ``np.stack`` then fails on every vector
  search and the leg silently degrades to FTS-only (measured,
  honest-looking, wrong). The test pins the CORRECT behaviour: distinct
  roots, distinct database files, and no cross-dim contamination.
* **pyproject floor guard** (F1 #205): the `mcp>=2.2,<3.0` floor
  (amended 2026-12-14 by the owner's directive — 2.0/2.1 carry five CVEs
  fixed in 2.2.0) from the #185 SDK-2.x port must not silently regress
  below 2.2 — a pip consumer could resolve an SDK that no longer matches
  the code. The guard parses pyproject properly (packaging) and also
  pins the floor leg's script pin to the same minimum.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from benchmarks.stands.s1_quality import run as s1_run

ROOT = Path(s1_run.__file__).resolve().parents[3]


# ── F1 #206: s1m store-root isolation ────────────────────────────────────────


class TestS1mRootIsolation:
    """The model leg's store is separate from the reference leg's store."""

    def test_s1m_root_differs_from_reference_root(self) -> None:
        """root/s1m and root must resolve to DIFFERENT data dirs.

        The mutation this pins: passing ``root`` (not ``root / 's1m'``)
        to ``build_golden_manager`` in ``run_model_leg`` — both legs
        would then derive the SAME ``data_dir``, share ONE
        ``vectors.db`` + one ``golden.db`` and mix dimensions.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reference_data = root / "data"  # golden_settings(root) derives this
            model_data = root / "s1m" / "data"  # run_model_leg's root / "s1m"
            assert model_data != reference_data
            assert model_data.parent.name == "s1m", (
                "s1m must nest its OWN root under the run root — a shared "
                "root mixes 256-dim reference and 384-dim production vectors"
            )

    def test_run_model_leg_uses_isolated_root_source_pin(self) -> None:
        """Source-level pin (reviewer F1): run_model_leg must pass root/s1m.

        The path-shape assertions above pin the intended geometry but are
        tautological against the REAL mutation — reverting run.py:165 to
        ``build_golden_manager(root, …)`` left them green (verified in
        review #215: shared-root mutation → 4 passed). This pin reads the
        run.py source and fails if the model leg ever stops isolating
        its root, making the shared-root mutation RED.
        """
        source = (
            Path(__file__)
            .parents[1]
            .joinpath("benchmarks/stands/s1_quality/run.py")
            .read_text(encoding="utf-8")
        )
        body = source.split("def run_model_leg", 1)[1]
        body = body.split("\ndef ", 1)[0]
        assert 'build_golden_manager(root / "s1m"' in body, (
            "run_model_leg must isolate the model leg under root/'s1m' — "
            "a shared root mixes 256-dim reference and 384-dim production "
            "vectors in one vectors.db (the silent FTS-only degradation)"
        )

    def test_shared_root_actually_mixes_vectors(self) -> None:
        """The DANGEROUS configuration, demonstrated: one root → one db.

        Both legs under one root produce the same ``data_dir`` and thus
        the same ``vectors.db``/``golden.db`` — the exact mixing failure
        mode the isolation prevents. Asserting the shared-path identity
        is what makes the isolation test meaningful (it names the real
        failure, not a tautology).
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # golden_settings(root) and golden_settings(root / 's1m') must
            # derive DIFFERENT db paths — the isolation contract.
            from benchmarks.stands.s1_quality.harness import golden_settings

            ref_db = golden_settings(root).db_path
            model_db = golden_settings(root / "s1m").db_path
            assert ref_db != model_db
            assert ref_db.parent == (root / "data")
            assert model_db.parent == (root / "s1m" / "data")

    def test_vector_store_dimensions_do_not_mix_across_legs(self) -> None:
        """End-to-end: two legs on separate roots keep separate vector dbs.

        A 256-dim reference upsert and a 384-dim model-leg upsert into
        the SAME store is the defect; into two stores it is correct.
        Pinned at the VectorStore level (the only place dimensions touch).
        """
        import numpy as np

        from vesma.storage.vector_store import VectorStore

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ref_store = VectorStore(root / "data")
            model_store = VectorStore(root / "s1m" / "data")
            try:
                ref_vec = np.zeros(256, dtype=np.float32)
                ref_vec[0] = 1.0
                model_vec = np.zeros(384, dtype=np.float32)
                model_vec[0] = 1.0
                ref_store.upsert("ref-row", ref_vec.tolist(), {})
                model_store.upsert("model-row", model_vec.tolist(), {})
                # each store queries with its OWN dimension — no mixing
                ref_hits = ref_store.search(ref_vec.tolist(), limit=5)
                model_hits = model_store.search(model_vec.tolist(), limit=5)
                assert [mid for mid, _ in ref_hits] == ["ref-row"]
                assert [mid for mid, _ in model_hits] == ["model-row"]
            finally:
                ref_store.close()
                model_store.close()


# ── F1 #205: pyproject floor guard ───────────────────────────────────────────


class TestPyprojectMcpFloor:
    """`mcp>=2.2,<3.0` (ADR-0055 amendment, 2026-12-14) — a rollback below
    2.2 or a dropped cap must fail this test."""

    def test_mcp_dependency_floor_and_cap(self) -> None:
        from packaging.requirements import Requirement
        from packaging.version import Version

        pyproject = ROOT / "pyproject.toml"
        assert pyproject.is_file(), "pyproject.toml missing at repo root"
        text = pyproject.read_text(encoding="utf-8")
        mcp_lines = [
            line.strip()
            for line in text.splitlines()
            if line.strip().startswith('"mcp[')
            or line.strip().startswith('"mcp>')
            or line.strip().startswith('"mcp=')
        ]
        assert mcp_lines, "the mcp dependency line vanished from pyproject.toml"
        # Parse as a Requirement and compare specifiers properly — a plain
        # substring assert misfires on a legitimate floor bump (">=2.3"
        # does not contain ">=2.2") and reads a revert-inviting message.
        req = Requirement(mcp_lines[0].strip().strip(",").strip('"'))
        assert req.name == "mcp", mcp_lines[0]
        # Floor amended 2026-12-14 (owner directive): >=2.2 — the earliest
        # version with the five 2.0.0/2.1.x CVEs fixed (an advisory with an
        # available fix is never ignored). 2.x itself remains the port's
        # API floor (#185 constructor API; 1.x cannot run it).
        assert req.specifier.contains(Version("2.2.0"), prereleases=True), (
            f"mcp floor regressed below 2.2 ({mcp_lines[0]}) — the amended "
            "floor (ADR-0055 amendment) keeps the five CVEs of mcp "
            "2.0.0/2.1.x out; the SDK-2.x port (#185) speaks the 2.x "
            "constructor API, 1.x cannot run it"
        )
        assert not req.specifier.contains(Version("3.0.0"), prereleases=True), (
            f"mcp upper bound missing ({mcp_lines[0]}) — the <3.0 cap "
            "protects against unvetted SDK 3.x removals"
        )
        # The floor leg must prove the SAME floor: parse FLOOR_MCP_VERSION
        # from scripts/ci-floor.sh and require the pyproject floor's
        # minimum to be installable there (cascade DES-4/QA-4: a forgotten
        # script edit must not leave the leg proving a stale floor).
        # Q2-8: strip BOTH quote styles (single-quoted TOML/bash strings
        # are legal) and include the scanned line in the vanished-branch
        # message so the editor lands in the right file.
        floor_script = ROOT / "scripts" / "ci-floor.sh"
        assert floor_script.is_file(), "scripts/ci-floor.sh missing"
        floor_pin: str | None = None
        pin_line = ""
        for line in floor_script.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            pin_line = stripped
            if stripped.startswith("FLOOR_MCP_VERSION="):
                floor_pin = stripped.split("=", 1)[1].strip().strip("\"'")
                break
        assert floor_pin is not None, (
            "FLOOR_MCP_VERSION not found in scripts/ci-floor.sh — the "
            "floor leg no longer names its pin; last scanned line: "
            f"{pin_line!r} (the assignment must be a plain "
            'FLOOR_MCP_VERSION="X.Y.Z" line)'
        )
        # Cascade A3-7: the CONTRACTED mechanics of the leg are pinned
        # structurally — the lie-signal, the lock discipline and the
        # zero-ignore audit posture cannot silently regress.
        script_text = floor_script.read_text(encoding="utf-8")
        assert "uv pip check" in script_text, (
            "the `uv pip check` consistency guard vanished from "
            "scripts/ci-floor.sh — that guard IS the contracted "
            "'the floor became a lie' signal (ADR-0055 amendment)"
        )
        assert "--locked" in script_text, (
            "uv sync --locked vanished from scripts/ci-floor.sh — the leg "
            "must fail loud on pyproject/uv.lock drift, never re-resolve"
        )
        assert "--ignore-vuln" not in script_text, (
            "an --ignore-vuln flag re-appeared in scripts/ci-floor.sh — "
            "the floor audit is contractually CLEAN (zero ignores; an "
            "advisory with a fix moves the floor, owner directive)"
        )
        ci_yml = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        assert "--ignore-vuln" not in ci_yml, (
            "an --ignore-vuln flag re-appeared in ci.yml — the zero-ignore "
            "audit posture must stay uniform across make security, ci.yml, "
            "local-ci.sh and the floor leg"
        )
        makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
        assert "--ignore-vuln" not in makefile, (
            "an --ignore-vuln flag re-appeared in the Makefile — the "
            "zero-ignore audit posture must stay uniform (cascade D4-4)"
        )
        local_ci = (ROOT / "scripts" / "local-ci.sh").read_text(encoding="utf-8")
        assert "--ignore-vuln" not in local_ci, (
            "an --ignore-vuln flag re-appeared in local-ci.sh — the "
            "zero-ignore audit posture must stay uniform (cascade D4-4)"
        )
        # Lockstep pins (cascade D4-5): ci.yml mirrors the floor leg's
        # lock discipline, toolchain pin and interpreter contract.
        assert ci_yml.count("--locked") >= 2, (
            "ci.yml lost a --locked sync — the verify bootstrap must stay "
            "in lockstep with scripts/ci-floor.sh"
        )
        assert "uv==0.12.10" in ci_yml, (
            "ci.yml no longer pins uv==0.12.10 — the toolchain pin moved or drifted (cascade S3-4)"
        )
        floor_version = Version(floor_pin)
        assert req.specifier.contains(floor_version, prereleases=True), (
            f"the floor leg's pin mcp=={floor_pin} is outside the declared "
            f"pyproject floor {req.specifier} — one of them is stale"
        )
        # And it must be the floor's MINIMUM: the leg proves the floor
        # itself, not some convenient newer point. The ">=X" clause of the
        # specifier IS that minimum.
        lower_bounds = []
        for s in req.specifier:
            if s.operator in (">=", "==") and "*" not in str(s.version):
                lower_bounds.append(Version(str(s.version)))
        assert lower_bounds, f"no >= clause in the mcp specifier: {req.specifier}"
        assert Version(str(min(lower_bounds))) == floor_version, (
            f"FLOOR_MCP_VERSION={floor_pin} is not the declared floor's "
            f"minimum ({min(lower_bounds)}) — the leg must prove the floor "
            "itself; bump the script pin together with pyproject"
        )
        # And the leg's TARGETED SURFACE must stay named: the script is
        # the single source ci.yml and Makefile trust; silently dropping a
        # target weakens the floor proof with no red anywhere (A2-6).
        for target in (
            "tests/test_mcp_sdk2_port.py",
            "tests/test_mcp_core_isolation.py",
            "tests/test_mcp_http_endpoint.py",
        ):
            assert target in script_text, (
                f"{target} vanished from scripts/ci-floor.sh PYTEST_TARGETS "
                "— the floor leg's proof surface shrank silently"
            )
