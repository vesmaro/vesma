"""Dependency pin guards — the tokenizers 1.0 API break (incident 85832c2f).

tokenizers 1.0.0 (2026-12-15) removed ``Tokenizer.enable_truncation`` /
``enable_padding``, which ``NanoProvider`` calls unconditionally at init —
pip-resolved 1.0.x production venvs lost the embedding leg entirely (the
system service crash-looped every ~2 minutes, journal-storm 844+/day). The
pyproject range cap keeps installs on the 0.x line until the 1.0-API
adaptation lands (roadmap R16.1) — these pins guard both halves of that
contract: the cap itself, and the API the product actually needs in the
environment that ships.
"""

import tomllib
from pathlib import Path

PYPROJECT = Path(__file__).parents[1] / "pyproject.toml"


def _tokenizers_dep_raw() -> str:
    data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    deps = data["project"]["dependencies"]
    return str(next(dep for dep in deps if dep.startswith("tokenizers")))


def test_tokenizers_range_is_capped_below_the_one_dot_zero_line() -> None:
    raw = _tokenizers_dep_raw()
    assert raw.startswith("tokenizers>="), f"unexpected dep spec: {raw!r}"
    assert ",<1.0" in raw, (
        "tokenizers range lost the <1.0 cap — the 1.0 API rewrite breaks "
        "NanoProvider (enable_truncation removed); lift the cap only as part "
        "of the R16.1 API adaptation"
    )


def test_shipped_tokenizers_still_carries_the_enable_truncation_api() -> None:
    from tokenizers import Tokenizer

    assert hasattr(Tokenizer, "enable_truncation"), (
        "the resolved tokenizers dropped enable_truncation — NanoProvider "
        "init would crash-loop; the range cap must cover this version"
    )
    assert hasattr(Tokenizer, "enable_padding")
