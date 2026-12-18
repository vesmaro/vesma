"""HIM reader unit tests — vendored pin-copy loader, guard, path safety.

Covers the three load-time invariants of the archcom HIM contract
(decision 585541ec + amendment v1.1): no runtime fetch (the vendored
copy is the only source), light validation (corrupt copies fail loud,
unknown tokens default fail-safe), and the schema_version guard
(unsupported version = every HIM feature refuses, fail-closed).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from vesma.him.reader import (
    ARTIFACT_SURFACE,
    KNOWN_SCHEMA_MAJOR,
    VENDOR_STATE,
    HimMatrix,
    HIMSchemaGuardError,
    HIMUnavailableError,
    load_him_matrix,
)


def _write(pack_root: Path, payload: dict) -> None:
    """Write the matrix into ``pack_root`` (the ``integrations/`` pack dir)."""
    pack_root.mkdir(parents=True, exist_ok=True)
    (pack_root / "him.json").write_text(json.dumps(payload), encoding="utf-8")


def _surface(**overrides: object) -> dict:
    base: dict = {
        "kind": "skills",
        "path": "~/.zcode/skills",
        "scope": "user",
        "state_class": "artifact_surface",
        "mutability": "writable",
        "ownership": {"managed_by": "integration", "note": "CLI deploys"},
        "discovery": [
            {"reader_face": "zcode-cli", "owner_face": "vesma-integration", "precedence": 10}
        ],
        "version_source": "stamp",
    }
    base.update(overrides)
    return base


def _matrix_payload(harnesses: object) -> dict:
    return {
        "schema_version": 2,
        "revision": "2026-12-18",
        "harnesses": harnesses,
    }


class TestLoad:
    def test_valid_matrix_dict_form_loads(self, tmp_path: Path) -> None:
        _write(
            tmp_path,
            _matrix_payload(
                {
                    "zcode-cli": {"revision": "2026-12-18", "surfaces": [_surface()]},
                }
            ),
        )
        matrix = load_him_matrix(pack_root=tmp_path)
        assert isinstance(matrix, HimMatrix)
        assert matrix.schema_version == KNOWN_SCHEMA_MAJOR
        assert matrix.harnesses[0].name == "zcode-cli"
        s = matrix.harnesses[0].surfaces[0]
        assert s.kind == "skills"
        assert s.state_class == ARTIFACT_SURFACE
        assert s.effective_state_class == ARTIFACT_SURFACE
        assert s.managed_by == "integration"
        assert s.faces == ("zcode-cli",)
        assert s.is_dual_face is False

    def test_list_form_harnesses_accepted(self, tmp_path: Path) -> None:
        _write(
            tmp_path,
            _matrix_payload(
                [
                    {"name": "zcode-cli", "revision": "2026-12-18", "surfaces": [_surface()]},
                ]
            ),
        )
        matrix = load_him_matrix(pack_root=tmp_path)
        assert matrix.harnesses[0].name == "zcode-cli"

    def test_unknown_fields_ignored(self, tmp_path: Path) -> None:
        payload = _matrix_payload(
            {
                "zcode-cli": {"surfaces": [dict(_surface(), future_field={"x": 1})]},
            }
        )
        payload["future_top"] = 42
        _write(tmp_path, payload)
        matrix = load_him_matrix(pack_root=tmp_path)
        assert matrix.warnings == ()
        assert matrix.harnesses[0].surfaces[0].kind == "skills"

    def test_absent_matrix_raises_unavailable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("vesma.him.reader.resolve_him_matrix", lambda pack_root=None: None)
        with pytest.raises(HIMUnavailableError, match=r"not vendored"):
            load_him_matrix(pack_root=tmp_path)

    def test_invalid_json_raises_unavailable(self, tmp_path: Path) -> None:
        (tmp_path / "him.json").write_text("{not json", encoding="utf-8")
        with pytest.raises(HIMUnavailableError, match=r"not valid JSON"):
            load_him_matrix(pack_root=tmp_path)

    def test_absolute_path_rejected(self, tmp_path: Path) -> None:
        _write(
            tmp_path,
            _matrix_payload(
                {
                    "zcode-cli": {"surfaces": [_surface(path="/etc/passwd")]},
                }
            ),
        )
        with pytest.raises(HIMUnavailableError, match=r"must be relative"):
            load_him_matrix(pack_root=tmp_path)

    def test_dotdot_path_rejected(self, tmp_path: Path) -> None:
        _write(
            tmp_path,
            _matrix_payload(
                {
                    "zcode-cli": {"surfaces": [_surface(path="~/.zcode/../escape")]},
                }
            ),
        )
        with pytest.raises(HIMUnavailableError, match=r"must not contain"):
            load_him_matrix(pack_root=tmp_path)


class TestGuard:
    def test_newer_schema_refuses_fail_closed(self, tmp_path: Path) -> None:
        payload = _matrix_payload({})
        payload["schema_version"] = KNOWN_SCHEMA_MAJOR + 1
        _write(tmp_path, payload)
        with pytest.raises(HIMSchemaGuardError, match=r"newer|unsupported"):
            load_him_matrix(pack_root=tmp_path)

    def test_missing_schema_version_refuses(self, tmp_path: Path) -> None:
        payload = _matrix_payload({})
        del payload["schema_version"]
        _write(tmp_path, payload)
        with pytest.raises(HIMSchemaGuardError, match=r"schema_version"):
            load_him_matrix(pack_root=tmp_path)

    def test_non_int_schema_version_refuses(self, tmp_path: Path) -> None:
        payload = _matrix_payload({})
        payload["schema_version"] = "1"
        _write(tmp_path, payload)
        with pytest.raises(HIMSchemaGuardError, match=r"not an integer"):
            load_him_matrix(pack_root=tmp_path)

    def test_bool_schema_version_refuses(self, tmp_path: Path) -> None:
        payload = _matrix_payload({})
        payload["schema_version"] = True
        _write(tmp_path, payload)
        with pytest.raises(HIMSchemaGuardError):
            load_him_matrix(pack_root=tmp_path)

    def test_older_schema_refuses(self, tmp_path: Path) -> None:
        payload = _matrix_payload({})
        payload["schema_version"] = 0
        _write(tmp_path, payload)
        with pytest.raises(HIMSchemaGuardError, match="unsupported"):
            load_him_matrix(pack_root=tmp_path)


class TestDefaults:
    def test_unknown_state_class_defaults_vendor_state_with_warning(self, tmp_path: Path) -> None:
        _write(
            tmp_path,
            _matrix_payload(
                {
                    "zcode-cli": {"surfaces": [_surface(state_class="mystery")]},
                }
            ),
        )
        matrix = load_him_matrix(pack_root=tmp_path)
        s = matrix.harnesses[0].surfaces[0]
        assert s.state_class == "mystery"
        assert s.effective_state_class == VENDOR_STATE
        assert any("unknown state_class" in w for w in matrix.warnings)

    def test_unknown_managed_by_warns_verbatim(self, tmp_path: Path) -> None:
        _write(
            tmp_path,
            _matrix_payload(
                {
                    "zcode-cli": {"surfaces": [_surface(ownership={"managed_by": "who-knows"})]},
                }
            ),
        )
        matrix = load_him_matrix(pack_root=tmp_path)
        s = matrix.harnesses[0].surfaces[0]
        assert s.managed_by == "who-knows"
        assert any("unknown managed_by" in w for w in matrix.warnings)

    def test_missing_required_fields_raise(self, tmp_path: Path) -> None:
        for drop in ("kind", "path"):
            surface = dict(_surface())
            del surface[drop]
            payload = _matrix_payload({"zcode-cli": {"surfaces": [surface]}})
            pack = tmp_path / f"pack-{drop}"
            pack.mkdir()
            (pack / "him.json").write_text(json.dumps(payload), encoding="utf-8")
            with pytest.raises(HIMUnavailableError, match=drop):
                load_him_matrix(pack_root=pack)
        no_face = _surface(discovery=[{"owner_face": "user"}])
        pack = tmp_path / "pack-noreader"
        pack.mkdir()
        (pack / "him.json").write_text(
            json.dumps(_matrix_payload({"zcode-cli": {"surfaces": [no_face]}})),
            encoding="utf-8",
        )
        with pytest.raises(HIMUnavailableError, match="reader_face"):
            load_him_matrix(pack_root=pack)
