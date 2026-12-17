"""Doctor check ``_check_store_db_files`` — DB-filename split-brain guard.

Incident 2026-12-17: a legacy ``mnemos.db`` and a 6.x ``vesma.db`` in the
same data dir made ``serve`` open one file while CLI tools created and
answered from the other - each face reported healthy stats while writes
landed in one file and reads answered from the other. The check stays
loud (WARN) while the condition holds, and keeps a rename hint when a
legacy-named DB sits alone in the data dir.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from vesma.cli.doctor import CheckStatus, _check_store_db_files
from vesma.config import Settings


def _settings(tmp: Path) -> Settings:
    settings = Settings(
        vesma={
            "vault_path": str(tmp / "vault"),
            "data_dir": str(tmp / "data"),
            "db_name": "vesma.db",
        }
    )
    settings.resolve_paths()
    return settings


def _mk_db(path: Path, rows: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT)")
    con.executemany("INSERT INTO memories VALUES (?, ?)", [(f"id{i}", "c") for i in range(rows)])
    con.commit()
    con.close()


def test_both_files_warn_split_brain(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    _mk_db(settings.vesma.data_dir / "vesma.db", 10)
    _mk_db(settings.vesma.data_dir / "mnemos.db", 3)
    result = _check_store_db_files(settings)
    assert result.status is CheckStatus.WARN
    assert "split-brain" in result.detail


def test_legacy_only_warns_rename_hint(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    _mk_db(settings.vesma.data_dir / "mnemos.db", 7)
    result = _check_store_db_files(settings)
    assert result.status is CheckStatus.WARN
    assert "rename" in result.detail


def test_current_only_passes(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    _mk_db(settings.vesma.data_dir / "vesma.db", 4)
    result = _check_store_db_files(settings)
    assert result.status is CheckStatus.PASS


def test_no_db_warns(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    result = _check_store_db_files(settings)
    assert result.status is CheckStatus.WARN
    assert "no memories DB" in result.detail
