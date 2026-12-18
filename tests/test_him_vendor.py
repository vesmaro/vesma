"""Vendor pin integrity — the vendored him.json matches its provenance.

The vendored matrix is a byte-identical snapshot of the agent-plugins
hub source of record. The pin sidecar (``integrations/him-pin.yaml``)
carries the hub merge SHA, snapshot date and SHA-256; this test enforces
file-vs-pin integrity whenever the copy is vendored. While the hub has
not published the matrix yet (no runtime fetch, by design) the test
SKIPS honestly.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
import yaml

from vesma.him import reader as him_reader

_REPO_INTEGRATIONS = Path(__file__).resolve().parent.parent / "integrations"


def test_vendored_matrix_matches_pin() -> None:
    matrix_path = _REPO_INTEGRATIONS / "him.json"
    if not matrix_path.is_file():
        pytest.skip("him matrix not vendored yet — hub pin pending (store coordination)")
    pin = yaml.safe_load((_REPO_INTEGRATIONS / "him-pin.yaml").read_text(encoding="utf-8"))
    assert isinstance(pin, dict)
    digest = hashlib.sha256(matrix_path.read_bytes()).hexdigest()
    assert digest == pin["sha256"], "vendored him.json drifted from its pin"
    assert pin["hub_merge_sha"], "pin must name the hub merge commit"
    matrix = him_reader.load_him_matrix()
    assert matrix.schema_version == pin["schema_version"]
