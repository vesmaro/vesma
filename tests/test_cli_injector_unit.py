"""ADR-0058 §5 fix wave (cascade P1): ``vesma service injector-unit``
births a PINNED unit by default.

The command reads the store home's current instance id
(``vesma.data_dir``, via the public ``read_persisted_instance_id`` —
read-only, never mints) and stamps it into the unit argv. Pins: the
happy path carries the pin, an id-less home refuses the generation
loud (the opt-out must stay a deliberate flag, never an implicit
default), ``--no-instance-pin`` generates an un-pinned unit, and a
damaged id file fails loud instead of pinning garbage. Hermetic: the
store home is redirected through ``VESMA_DATA_DIR``; no core, no
systemd, no operator home is touched.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from vesma.cli.service import service_app

STORE_ID = "storehome01"

runner = CliRunner()


@pytest.fixture(autouse=True)
def _hermetic_store_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    monkeypatch.setenv("VESMA_DATA_DIR", str(data_dir))
    monkeypatch.delenv("VESMA_INSTANCE_ID", raising=False)
    monkeypatch.delenv("VESMA_CONFIG", raising=False)
    # The refusal diagnosis must not crop or wrap its load-bearing phrases
    # at the CliRunner's default 80 columns (rich reads COLUMNS per render).
    monkeypatch.setenv("COLUMNS", "250")
    return data_dir


def _run() -> str:
    result = runner.invoke(
        service_app,
        [
            "injector-unit",
            "--token-file",
            "/home/h/token",
            "--secret-file",
            "/home/h/secret",
        ],
        catch_exceptions=False,
    )
    return f"exit={result.exit_code}\n{result.output}"


def test_unit_is_born_pinned_to_the_store_home_id(_hermetic_store_home: Path) -> None:
    (_hermetic_store_home / "instance-id").write_text(STORE_ID + "\n", encoding="utf-8")
    out = _run()
    assert "exit=0" in out
    assert f"--expected-instance-id {STORE_ID}" in out


def test_id_less_home_refuses_the_generation_loud(_hermetic_store_home: Path) -> None:
    out = _run()
    assert "exit=1" in out
    assert "carries no instance id yet" in out
    assert str(_hermetic_store_home) in out  # the home is named
    assert "--no-instance-pin" in out  # the deliberate way out is offered
    assert "ADR-0058" in out
    assert "--expected-instance-id" not in out  # nothing was generated


def test_no_instance_pin_generates_an_unpinned_unit(
    _hermetic_store_home: Path,
) -> None:
    # the id-less home is FINE under the explicit opt-out — that is the
    # point: the opt-out is a decision, not an accident
    result = runner.invoke(
        service_app,
        [
            "injector-unit",
            "--token-file",
            "/home/h/token",
            "--secret-file",
            "/home/h/secret",
            "--no-instance-pin",
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    assert "--expected-instance-id" not in result.output
    assert "ExecStart=" in result.output  # a real unit was rendered


def test_damaged_id_file_fails_loud_never_pins_garbage(
    _hermetic_store_home: Path,
) -> None:
    (_hermetic_store_home / "instance-id").write_text("BAD ID!\n", encoding="utf-8")
    out = _run()
    assert "exit=1" in out
    assert "is invalid" in out  # the InstanceIdError diagnosis
    assert "--expected-instance-id" not in out
