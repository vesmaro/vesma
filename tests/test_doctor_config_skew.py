"""Config version-skew probe (doctor; owner word 2026-12-24, kgate incident).

The incident class this pins: the 6.24.0 daemon wrote its new
``session_ledger`` section into the shared ``config.yaml``; a 6.23.5 CLI
on the same file died at Settings construction (pydantic
``extra_forbidden``) and the plugin connector died with it — the session
only recovered through a CLI self-update. The doctor probe reads the raw
yaml the profile paths report and compares the key SET against THIS
CLI's Settings schema:

* a foreign top-level key → WARN with the key list and the self-update
  prescription (Settings is ``extra="forbid"`` — the crash class);
* an unknown knob inside a ``extra="forbid"`` SECTION → the same skew
  (a newer daemon appending knobs crashes the older CLI identically);
* unknown sub-keys inside extras-ignoring sections → NOT skew (they are
  forward-compatible by design);
* a clean config → PASS (the compatibility line names the CLI version
  and the config schema version); no config file at all → SKIP.

No test touches the machine's real config: the search path is isolated
(VESMA_CONFIG env + fake home) per test.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from vesma.cli.doctor import _check_config_skew, _config_skew_keys


@pytest.fixture(autouse=True)
def _isolate_config_search(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The config search must never see the machine's real file: no
    VESMA_CONFIG, no cwd candidate noise, a fake HOME."""
    monkeypatch.delenv("VESMA_CONFIG", raising=False)
    home = tmp_path / "fake-home"
    home.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: home)
    return home


def _fake_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> Path:
    path = tmp_path / "config" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    monkeypatch.setenv("VESMA_CONFIG", str(path))
    return path


class TestConfigSkewVerdicts:
    def test_foreign_top_level_key_warns_with_update_recipe(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The kgate shape: a section a NEWER CLI introduced sits in the
        shared config — this schema does not know it, an older CLI on the
        same file refuses to start."""
        _fake_config(
            tmp_path,
            monkeypatch,
            "vesma:\n  data_dir: /tmp/x\nholodeck:\n  deck_one: true\n",
        )
        result = _check_config_skew()
        assert result.status.value == "warn"
        assert "holodeck" in result.detail
        assert "extra_forbidden" in result.detail
        assert "vesma self-update --scope user --yes" in result.detail

    def test_unknown_knob_inside_forbid_section_is_skew_too(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A newer daemon appending a knob into an existing ``extra=
        'forbid'`` SECTION (``mcp`` is one) crashes the older CLI
        identically — the dotted key is reported. Sections that ignore
        extras (``vesma`` among most) stay clean on purpose."""
        _fake_config(
            tmp_path,
            monkeypatch,
            "mcp:\n  future_transport: wsx\n",
        )
        result = _check_config_skew()
        assert result.status.value == "warn"
        assert "mcp.future_transport" in result.detail

    def test_unknown_knob_inside_extras_ignoring_section_is_not_skew(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The honest asymmetry end-to-end: a knob a NEWER CLI minted in
        an extras-ignoring section is forward-compatible — no WARN."""
        _fake_config(
            tmp_path,
            monkeypatch,
            "vesma:\n  data_dir: /tmp/x\n  future_knob: true\n",
        )
        result = _check_config_skew()
        assert result.status.value == "pass"

    def test_clean_config_passes_with_compatibility_line(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _fake_config(
            tmp_path,
            monkeypatch,
            "vesma:\n  data_dir: /tmp/x\nlogging:\n  level: DEBUG\n",
        )
        result = _check_config_skew()
        assert result.status.value == "pass"
        assert "matches this CLI's schema" in result.detail
        # The CLI-vs-config compatibility line rides the same section:
        # CLI version (importlib.metadata) + the schema-version verdict.
        assert "CLI v" in result.detail
        assert "config schema version" in result.detail

    def test_missing_config_skips(self, tmp_path: Path) -> None:
        """No config file anywhere on the search path — built-in defaults,
        the skew class is not applicable."""
        result = _check_config_skew()
        assert result.status.value == "skip"
        assert "no config file" in result.detail

    def test_unreadable_config_skips(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A corrupt file is the Config check's verdict to report — this
        probe degrades honestly instead of guessing."""
        path = tmp_path / "config" / "config.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\xff\xfe\x00broken")
        monkeypatch.setenv("VESMA_CONFIG", str(path))
        result = _check_config_skew()
        assert result.status.value == "skip"

    def test_non_mapping_config_skips(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _fake_config(tmp_path, monkeypatch, "- just\n- a\n- list\n")
        result = _check_config_skew()
        assert result.status.value == "skip"
        assert "not a mapping" in result.detail


class TestSkewKeyWalk:
    def test_known_section_with_known_keys_is_clean(self) -> None:
        assert _config_skew_keys({"session_ledger": {"enabled": True}}) == []

    def test_unknown_sub_key_of_extras_ignoring_section_is_not_skew(self) -> None:
        """The forward-compatibility asymmetry: ``session_ledger`` ignores
        extras, so an unknown knob there is by design — never reported."""
        assert _config_skew_keys({"session_ledger": {"future_knob": 1}}) == []

    def test_unknown_top_level_key_is_skew(self) -> None:
        assert _config_skew_keys({"holodeck": {"deck_one": 1}}) == ["holodeck"]
        assert _config_skew_keys({"bare_scalar_key": 1}) == ["bare_scalar_key"]

    def test_unknown_sub_key_of_forbid_section_is_skew(self) -> None:
        assert _config_skew_keys({"mcp": {"future_transport": 1}}) == ["mcp.future_transport"]

    def test_unknown_sub_key_of_extras_ignoring_known_section_is_not_skew(
        self,
    ) -> None:
        assert _config_skew_keys({"vesma": {"future_knob": 1}}) == []

    def test_empty_config_is_clean(self) -> None:
        assert _config_skew_keys({}) == []

    def test_arbitrary_dict_sections_are_never_skew(self) -> None:
        """``policies``/``components`` are dict-typed — any keys are their
        point, and the walk must not mistake them for version skew."""
        assert _config_skew_keys({"policies": {"anything": {"goes": 1}}}) == []
        assert _config_skew_keys({"components": {"custom-comp": {"x": 1}}}) == []
