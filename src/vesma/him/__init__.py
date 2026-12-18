"""HIM — Harness Integration Matrix (vendored pin-copy reader).

The matrix (``integrations/him.json``) is the release-pinned snapshot of
the agent-plugins hub's ``tools/him/him.json`` — the source of record for
canonical harness customisation surfaces (archcom contract 2026-12-18,
decision 585541ec, amendment v1.1 §8). This package owns the vesma side:
loading the vendored copy with light runtime validation, the
schema_version guard (fail-closed), and the doctor's read-only
«HIM surfaces» attribution section.

HIM features refuse, fail-closed, on any guard condition; installer
behavior never depends on the matrix and never degrades.

Phase 2 healer semantics build on this reader (mv-into-timestamped-
backup with a 14-day TTL, purged only by explicit healer/audit
commands — never in the background; amendment A4, 2026-12-18); Phase 0
ships read-only.
"""

from vesma.him.reader import (
    ARTIFACT_SURFACE,
    KNOWN_SCHEMA_MAJOR,
    MANAGED_BY,
    STATE_CLASSES,
    VENDOR_STATE,
    HimDiscovery,
    HIMError,
    HimHarness,
    HimMatrix,
    HIMSchemaGuardError,
    HimSource,
    HimSurface,
    HIMUnavailableError,
    load_him_matrix,
    resolve_him_matrix,
)

__all__ = [
    "ARTIFACT_SURFACE",
    "KNOWN_SCHEMA_MAJOR",
    "MANAGED_BY",
    "STATE_CLASSES",
    "VENDOR_STATE",
    "HIMError",
    "HIMSchemaGuardError",
    "HIMUnavailableError",
    "HimDiscovery",
    "HimHarness",
    "HimMatrix",
    "HimSource",
    "HimSurface",
    "load_him_matrix",
    "resolve_him_matrix",
]
