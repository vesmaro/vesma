"""Service install/uninstall flow (SL v1 §3.6; layout v1 §3.5/§3.8, v2 §3.1-3.3).

Since the layout v2 resolver wave (ADR-0045) every path comes from
:mod:`vesma.service.layout` generation-dispatched: a NEW installation is
stamped and created in the self-contained v2 form; an existing v1.5
install keeps the v1 tables (the stamp is written ONCE, from detection,
and never rewritten by install).

The single writer of the installation (layout §3.5): bundled pack
manifests into ``components.d/<name>.yaml`` (atomic tmp + rename),
per-component data dirs, one venv per python child component, and the
generated systemd user unit. Idempotent: re-running install regenerates
every artifact (the threat model's answer to hand-edited units).

venv discipline (layout §3.8): EXACT ``==`` pins against an
install-generated lock, PyPI-only sources, drift check after install —
and BEFORE reuse: an existing venv whose freeze no longer matches its
lock is rebuilt from scratch (a hand ``pip install`` into the venv is
never laundered into the lock by a reinstall).
Requirements come FROM THE MANIFEST (CM §3.5.1, ``launch.python.requirements``):
exact pins only, PyPI-only sources; a python child without requirements
is a loud install error (there is no silent empty venv). The bundled
``metrics`` component pins ``vesma=={engine_version}`` — the
``{engine_version}`` placeholder is allowed ONLY inside requirements and
expands to the running engine's version at install time (a static pin in
a pack manifest would drift with every release). ``board`` is in-process
and has NO component venv by design (it lives on the engine venv, layout
§3.8b).

``pip --require-hashes`` is a SHOULD (layout §3.8) — deliberately skipped
for v1, see ``_install_component_venv`` for the TODO.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess  # nosec B404 - subprocess needed for venv/pip/systemctl with fixed argv
import sys
import tempfile
from pathlib import Path
from typing import Any, Final

from vesma.service import fhs, instance_registry, layout, port_inventory, unitgen
from vesma.service.errors import ManifestError
from vesma.service.manifest import (
    ComponentManifest,
    bundled_manifest_path,
    load_installation,
    load_manifest,
)

logger = logging.getLogger("vesma.service.install")

#: Components shipped inside the engine package (the W1 pack).
BUNDLED_COMPONENTS: tuple[str, ...] = ("board", "metrics")


def _engine_version() -> str:
    from vesma import __version__

    return __version__


#: The placeholder allowed ONLY inside ``launch.python.requirements`` (CM
#: §3.5.1): it expands to the running engine's version at install time so
#: a bundled manifest's engine pin tracks the release train. Anywhere else
#: (argv, version fields) it is an unknown placeholder and stays rejected.
#: NOTE: ``{engine_version}`` is deliberately NOT in the argv placeholder
#: allowlist of :mod:`vesma.service.placeholders` — the supervisor must
#: never see it (requirements are consumed by THIS module only).
REQUIREMENTS_PLACEHOLDER: Final[str] = "engine_version"


def _effective_requirements(manifest: ComponentManifest) -> tuple[str, ...]:
    """The manifest's requirements with placeholders expanded (install time).

    The source of truth is the manifest itself (CM §3.5.1) — bundled and
    hand-authored python children take the same path. A venv-referencing
    component with NO requirements section is refused loudly: an empty
    venv is always a configuration mistake (fail-closed, LY-08).
    """

    raw_requirements = manifest.launch_python_requirements()
    if not raw_requirements:
        raise InstallError(
            f"component {manifest.name!r} references {{venv_bin}} but declares no "
            "launch.python.requirements — CM §3.5.1: a python child MUST pin "
            "its dependencies with exact 'name==version' requirements"
        )
    engine_version = _engine_version()
    expanded: list[str] = []
    for line in raw_requirements:
        expanded.append(line.replace("{" + REQUIREMENTS_PLACEHOLDER + "}", engine_version))
    return tuple(expanded)


#: LY-08: a lock/input line MUST be an exact ``name==version`` pin; URL /
#: ``file:`` / range / wildcard specs are rejected (a wildcard pin is NOT
#: an exact pin).
_PIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*==[A-Za-z0-9][A-Za-z0-9.+!-]*$")


class InstallError(Exception):
    """Install/uninstall refused — the message is operator-facing."""


@dataclasses.dataclass(frozen=True)
class InstallResult:
    """Outcome of one install run (for the CLI report and tests)."""

    lines: tuple[str, ...]
    manifests: tuple[Path, ...]
    venvs: tuple[Path, ...]
    unit_path: Path
    downgraded: tuple[str, ...]
    daemon_reload: str  # "ok" or "skipped: <reason>"
    binaries: tuple[Path, ...] = ()  # materialized binary child slots (wave Q)
    ports: tuple[int, ...] = ()  # the stamped external-port inventory (ADR-0058 Now-P0a)


@dataclasses.dataclass(frozen=True)
class UninstallResult:
    lines: tuple[str, ...]


# ── Atomic file primitives (LY-02 drop-in discipline) ─────────────────


def _atomic_write(path: Path, data: str, mode: int) -> None:
    """Write via a same-directory tmp file + ``os.replace`` (atomic).

    The tmp file is created with ``tempfile.mkstemp`` in the TARGET
    directory: ``O_CREAT|O_EXCL`` semantics mean a pre-placed symlink
    can never be followed (same-uid hardening), and same-directory
    creation keeps the rename atomic on one filesystem.
    """
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.tmp-")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def _atomic_write_bytes(path: Path, data: bytes, mode: int) -> None:
    """Byte-content twin of :func:`_atomic_write` (binary artifacts).

    Same mkstemp-in-target-dir + ``os.replace`` discipline: ``O_CREAT|
    O_EXCL`` can never follow a pre-placed symlink, and the rename is
    atomic on one filesystem — a torn binary slot is impossible.
    """
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.tmp-")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def _unit_path() -> Path:
    """Where systemd reads the unit (both generations — the OS mandate)."""
    return layout.installed_unit_path()


def _validate_tree_name(name: str) -> None:
    """Refuse component names colliding with the tree-root registry.

    Layout v2 §3.2-e (the v1 §3.8 mechanism, extended additively): a
    reserved name would collide with the tree structure itself — first at
    consolidation (v1.5), immediately in the v2 tree. Enforced at install
    time, generation-independently.
    """
    if layout.is_reserved_tree_name(name):
        raise InstallError(
            f"component name {name!r} is in the reserved-name registry of the "
            "vesma tree (specs/layout/v2 §3.2-e) — rename the component"
        )


def _write_unit(unit_text: str, report: list[str], *, unit_name: str = "vesma.service") -> Path:
    """Write the generated unit; v2 keeps canonical storage in sync.

    v1.5 (unchanged behavior): the unit file IS the only copy at the
    systemd user dir. v2 (§3.2-a.1): the canonical copy lives at
    ``~/.vesma/systemd/user/<unit_name>`` and the systemd location gets
    an atomic symlink — single source, no canonical↔installed drift.
    ``unit_name`` parameterized for the ADR-0049 wave-1 instance
    TEMPLATE unit (``vesma@.service``); the default stays ``vesma.service``.
    """
    installed = layout.installed_unit_path(unit_name)
    if layout.detect_generation() is layout.LayoutGeneration.V2:
        canonical = layout.unit_canonical_path(unit_name)
        layout.ensure_dir(canonical.parent, layout.MODE_DIR_DEFAULT)
        _atomic_write(canonical, unit_text, 0o644)
        layout.ensure_dir(installed.parent, layout.MODE_DIR_DEFAULT)
        _atomic_symlink(canonical, installed)
        report.append(f"unit canonical storage: {canonical} (0644)")
        return installed
    layout.ensure_dir(installed.parent, layout.MODE_DIR_DEFAULT)
    _atomic_write(installed, unit_text, 0o644)
    return installed


def _atomic_symlink(target: Path, link_path: Path) -> None:
    """Atomically point ``link_path`` at ``target`` (tmp link + rename).

    ``os.replace`` swaps the final directory entry atomically — a partial
    or missing unit can never be observed by ``daemon-reload``. Works over
    an existing regular file (v1.5-shaped leftover) and over an older
    symlink alike.
    """
    tmp = link_path.parent / f".{link_path.name}.tmp-link-{os.getpid()}"
    with contextlib.suppress(FileNotFoundError):
        tmp.unlink()
    os.symlink(target, tmp)
    os.replace(tmp, link_path)


# ── Generation stamping (layout v2 §3.1/§3.3) ─────────────────────────


def _ensure_generation_stamp(report: list[str] | None = None) -> layout.LayoutGeneration:
    """Stamp the layout generation when absent; never rewrite a stamp.

    The generation is FIXED at install time (§3.1): an existing stamp is
    trusted untouched — a re-install on a v1.5 machine must keep the v1.5
    resolution (zero-regression). Without a stamp the detected generation
    is written: v1.5 when legacy service artifacts exist, else v2 (new
    installations are always created in the v2 form, §3.3).
    """
    stamped = layout.read_generation_stamp()
    if stamped is not None:
        return stamped
    generation = layout.detect_generation()
    layout.write_generation_stamp(generation)
    if report is not None:
        report.append(
            f"layout generation: {generation.value} stamped at {layout.install_state_path()}"
        )
    logger.info("layout generation stamped: %s", generation.value)
    return generation


# ── Install ───────────────────────────────────────────────────────────


def _persisted_home_id(settings: Any) -> str | None:
    """The target home's persisted instance id (its id file), or ``None``
    when the home is not yet identified.

    The idempotent re-install gate (ADR-0058 §3, fix wave) compares this
    value against a live port holder: a holder answering with THIS id is
    the profile itself, not a foreign collision. A DAMAGED id file
    degrades to ``None`` here — conservative: the gate then treats every
    holder as foreign (loud refusal); the damaged-file loud refusal
    belongs to the boot path, this read only informs a skip decision.
    """
    from vesma.service.instance import InstanceIdError, read_persisted_instance_id

    try:
        return read_persisted_instance_id(Path(str(settings.vesma.data_dir)).expanduser())
    except InstanceIdError:
        return None


def _claim_installed_profile(
    *,
    profile: str,
    scope: str,
    home: Path,
    ports: tuple[int, ...],
    unit: str,
    instance_id: str,
    report: list[str],
) -> None:
    """Record the install's claim (ADR-0058 §3, fix wave): ports of the
    full inventory, the profile's own privilege scope, the resolved home
    and the target home's instance id. Fail-LOUD: a claim that silently
    vanished would silently disable every collision check built on it
    (:class:`instance_registry.RegistryClaimError` re-raised as the
    installer's typed refusal — the CLI surfaces it exit-1; the tree is
    already materialized at this point, so the operator sees the claim
    failure AND the completed artifacts in one honest report).

    An unmintable identity degrades to ``instance_id=""`` (an unminted
    claim still guards the ports); the mint failure rides as a WARN line.
    """
    try:
        instance_registry.claim(
            instance_registry.InstanceClaim(
                instance_id=instance_id,
                profile=profile,
                home=str(home),
                ports=tuple(sorted(set(ports))),
                unit=unit,
                scope=scope,
                updated_at="",
            )
        )
    except instance_registry.RegistryClaimError as exc:
        raise InstallError(
            f"recording the instance claim failed — refusing to finish "
            f"silently (ADR-0058 §3): {exc}"
        ) from exc
    report.append(
        f"claim: recorded in the {scope} registry "
        f"(home: {home}, ports: {', '.join(str(p) for p in sorted(set(ports))) or '-'})"
    )
    logger.info(
        "instance claim recorded: profile=%s scope=%s home=%s ports=%s",
        profile,
        scope,
        home,
        sorted(set(ports)),
    )


def _ensure_canonical_dirs() -> None:
    """Every canonical root the install flow owns, explicit modes (LY-01).

    Generation-aware (layout v2 §3.2): the v2 tree adds the logs root and
    the systemd canonical storage; the state plane of v1.5 resolves as
    one root. The resolver owns the table — no path math here.

    System FHS slots are NOT ours to mode here: on a system profile
    ``components_dir()``/``env_dir()`` dispatch to ``/etc/vesma/…`` — the
    system installer's zone, 0750 ``root:vesma`` per the FHS manifest
    (group r-x is how the vesma service account reads manifests; the same
    zone rule doctor DR-01 applies since cards a7830757 + 055a4c58). The
    user-plane 0700 bar used to clamp them: incident 9e468b43 (2026-12-27)
    — ``/etc/vesma/components.d`` went 0750→0700 and the supervisor lost
    manifest read access.
    """
    system_slots: set[Path] = set()
    if layout.system_profile_active():
        system_slots = {fhs.system_components_dir(), fhs.system_env_dir()}
    for path, mode in layout.canonical_dir_specs():
        if path in system_slots:
            continue  # system FHS slot — the system installer owns the modes
        layout.ensure_dir(path, mode)


def _write_bundled_manifests(components_dir: Path) -> list[Path]:
    """Copy the pack manifests into components.d (atomic, LY-02).

    An existing manifest that DIFFERS from this engine's bundle may be
    carrying operator edits: it is preserved as a one-time 0600
    ``.pre-regen.bak`` backup next to components.d BEFORE the overwrite
    — the SAME single-writer discipline as ``install_component`` and the
    update reconciliation. The old no-backup asymmetry was a cascade
    finding: `vesma install --all` must not be the one verb that can
    destroy operator edits silently.
    """
    written: list[Path] = []
    for name in BUNDLED_COMPONENTS:
        bundle_text = bundled_manifest_path(name).read_text(encoding="utf-8")
        target = components_dir / f"{name}.yaml"
        if target.exists():
            installed_text = target.read_text(encoding="utf-8")
            if installed_text != bundle_text:
                backup = components_dir.parent / f"{target.name}.pre-regen.bak"
                if not backup.exists():
                    # One-time: never clobber the FIRST divergence record
                    # (the same rule as every other backup site).
                    _atomic_write(backup, installed_text, 0o600)
        _atomic_write(target, bundle_text, 0o644)
        written.append(target)
    return written


def _write_component_schemas(manifest: ComponentManifest) -> Path | None:
    """Materialize ``config.schema.json`` in the component data dir.

    ``schema_inline`` is written out verbatim; ``schema_file`` is copied
    from its manifest-relative location — so the future ``schema_file``
    resolver can work from the data dir (layout §3.2).
    """
    config = manifest.config
    if config is None:
        return None
    schema_text: str | None = None
    if config.schema_inline is not None:
        schema_text = json.dumps(config.schema_inline, indent=2, ensure_ascii=False) + "\n"
    elif config.schema_file is not None:
        raw = Path(os.path.expanduser(config.schema_file))
        source = raw if raw.is_absolute() else manifest.path.parent / raw
        schema_text = source.read_text(encoding="utf-8")
    if schema_text is None:
        return None
    data_dir = layout.ensure_dir(layout.data_dir(manifest.name), layout.MODE_DIR_DEFAULT)
    schema_path = data_dir / "config.schema.json"
    _atomic_write(schema_path, schema_text, 0o644)
    return schema_path


def _has_venv(manifest: ComponentManifest) -> bool:
    """A python child: its launch argv references ``{venv_bin}``."""
    return manifest.launch is not None and any("{venv_bin}" in arg for arg in manifest.launch.argv)


# ── Binary child materialization (component-platform wave Q, ArchCom
#    2026-10-29) ─────────────────────────────────────────────────────────


#: The one-time divergence record for a REPLACED binary slot (the same
#: discipline as the manifests' ``.pre-regen.bak``: the FIRST previous
#: artifact is preserved, never clobbered by later replacements).
BINARY_BACKUP_SUFFIX: Final[str] = ".pre-regen.bak"


def sha256_of(path: Path) -> str:
    """The hex sha256 of a file's bytes (1 MiB chunks — binaries are big)."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def is_binary_child(manifest: ComponentManifest) -> bool:
    """A binary child: ``kind: child-process`` whose argv does NOT
    reference ``{venv_bin}`` — the artifact is a pinned executable, not a
    python venv. In-process components are never binary children."""
    return manifest.kind == "child-process" and not _has_venv(manifest)


def binary_pin(manifest: ComponentManifest) -> str:
    """The manifest's artifact pin — REFUSAL without it (fail-closed).

    A binary child without ``provenance.artifact_sha256`` cannot be
    verified against its source NOR against the slot on re-install: the
    installer would have to trust whatever bytes it finds. Refused with
    the operator-facing fix.
    """
    pin = manifest.metadata.provenance.artifact_sha256
    if not pin:
        raise InstallError(
            f"component {manifest.name!r} is a binary child-process component "
            "without provenance.artifact_sha256 — install refused (fail-closed): "
            "binary components pin their artifact — add artifact_sha256 to provenance"
        )
    return pin


def resolve_binary_source(manifest: ComponentManifest, binary_source: Path | None) -> Path:
    """The binary artifact source: the operator's ``--binary`` path, else
    ``launch.binary.path`` resolved RELATIVE TO THE MANIFEST (an absolute
    path wins verbatim). Refusal when neither yields a regular file."""
    name = manifest.name
    if binary_source is not None:
        if not binary_source.is_file():
            raise InstallError(
                f"binary source {binary_source} not found (or not a regular "
                f"file) — component {name!r} is not materialized"
            )
        return binary_source
    raw = manifest.launch_binary_path()
    if raw:
        source = Path(raw).expanduser()
        if not source.is_absolute():
            source = manifest.path.parent / source
        if source.is_file():
            return source
        raise InstallError(
            f"launch.binary.path {raw!r} of component {name!r} resolves to "
            f"{source}, which is not a regular file — put the pinned artifact "
            f"there or pass `vesma install {name} --binary <path>`"
        )
    raise InstallError(
        f"binary component {name!r} has no materializable source — pass a "
        f"local artifact path: `vesma install {name} --binary <path>`, or "
        "declare launch.binary.path (resolved relative to the manifest) "
        "and re-run"
    )


def _prevalidate_binary_child(manifest: ComponentManifest, binary_source: Path | None) -> None:
    """Read-only validation gate for a binary child (incident 9e468b43).

    The pin, the source resolution and the source hash are checked BEFORE
    the caller's first filesystem mutation, so a refusing install leaves
    the tree in its pre-state — no chmod, no rename, no write (the
    ``components install`` flow used to harden canonical dirs first and
    validate last). The materializers keep their own verify-then-write
    discipline unchanged; this gate is the fail-early pass.
    """
    pin = binary_pin(manifest)
    slot = layout.binary_artifact_dir(manifest.name)
    if slot.is_file() and not slot.is_symlink() and sha256_of(slot) == pin:
        return  # current slot — an idempotent re-install needs no source
    source = resolve_binary_source(manifest, binary_source)
    actual = hashlib.sha256(source.read_bytes()).hexdigest()
    if actual != pin:
        raise InstallError(
            f"binary artifact hash mismatch for {manifest.name!r}: {source} hashes "
            f"{actual}, provenance.artifact_sha256 pins {pin} — install "
            "refused (fail-closed); rebuild or re-export the artifact, "
            "then update the pin"
        )


def _binary_slot_mode() -> int:
    """The slot file mode per plane: the FHS manifest's 0755 (system —
    the service account executes it) / 0700 (user plane, owner-private,
    the v2 tree discipline)."""
    if layout.system_profile_active():
        return fhs.load_fhs_manifest().entry("binary_artifact").mode
    return 0o700


def _install_component_binary(
    manifest: ComponentManifest, report: list[str], *, binary_source: Path | None = None
) -> Path:
    """Materialize one binary child's pinned artifact into its slot.

    The ratified invariant (component-platform wave Q): EVERY artifact
    lands in its slot at install time — a launch.argv pointing at a
    hand-placed binary is the desync class this leg closes.

    Discipline:

    * the pin is MANDATORY (:func:`binary_pin`, fail-closed);
    * the slot is profile-dispatched (:func:`layout.binary_artifact_dir`
      — FHS slot on a system profile, ``~/.vesma/bin`` otherwise) and the
      mode per plane (:func:`_binary_slot_mode`);
    * idempotent: a slot whose sha256 still matches the pin is CURRENT —
      no source needed (a re-install never re-asks for the artifact);
    * a different-slot sha means replacement BEHIND the one-time
      ``<slot>.pre-regen.bak`` backup (the manifests' pre-regen
      discipline: the first divergence record is never clobbered);
    * the source is verified BEFORE any mutation — a mismatched artifact
      refuses with the tree untouched;
    * bytes land atomically (:func:`_atomic_write_bytes`).

    The SYSTEM profile's state-recording leg lives in
    :mod:`vesma.service.system_install` (:func:`system_install.
    install_system_binary` — the per-component verb dispatches there);
    this leg is the stateless user-plane materializer used by the whole-
    installation flow.
    """
    name = manifest.name
    pin = binary_pin(manifest)
    slot = layout.binary_artifact_dir(name)
    mode = _binary_slot_mode()
    if slot.is_file() and not slot.is_symlink() and sha256_of(slot) == pin:
        report.append(f"binary: {slot} (current — sha256 verified)")
        return slot
    source = resolve_binary_source(manifest, binary_source)
    # Read ONCE, verify THESE bytes, write THESE bytes (supply-chain
    # discipline): a source swapped between verify and copy could
    # otherwise land unverified bytes in the slot.
    data = source.read_bytes()
    actual = hashlib.sha256(data).hexdigest()
    if actual != pin:
        raise InstallError(
            f"binary artifact hash mismatch for {name!r}: {source} hashes "
            f"{actual}, provenance.artifact_sha256 pins {pin} — install "
            "refused (fail-closed); rebuild or re-export the artifact, "
            "then update the pin"
        )
    layout.ensure_dir(slot.parent, layout.MODE_DIR_DEFAULT)
    if slot.exists() or slot.is_symlink():
        backup = slot.with_name(slot.name + BINARY_BACKUP_SUFFIX)
        if backup.exists():
            report.append(
                f"note: backup {backup} already exists — the current slot is "
                "replaced without a new backup"
            )
        else:
            _atomic_write_bytes(backup, slot.read_bytes(), 0o600)
            report.append(f"backup: {backup} (previous binary preserved)")
    _atomic_write_bytes(slot, data, mode)
    report.append(
        f"binary: {slot} (materialized from {source}, mode {format(mode, '04o')}, sha256 verified)"
    )
    logger.info("binary artifact materialized: name=%s slot=%s source=%s", name, slot, source)
    return slot


def _remove_binary_slot(name: str) -> list[str]:
    """Remove one component's binary slot (+ its one-time backup).

    User-plane uninstall discipline: only what the install flow owns —
    the slot file and its ``.pre-regen.bak`` divergence record; the bin
    root itself stays (the tree structure is not a per-component
    artifact). Absent slots report honestly, never fail.
    """
    slot = layout.binary_artifact_dir(name)
    lines: list[str] = []
    if slot.is_symlink() or slot.exists():
        slot.unlink()
        lines.append(f"binary slot removed: {slot}")
    else:
        lines.append(f"binary slot absent (nothing to remove): {slot}")
    backup = slot.with_name(slot.name + BINARY_BACKUP_SUFFIX)
    if backup.exists():
        backup.unlink()
        lines.append(f"binary backup removed: {backup}")
    return lines


def _validate_pin(line: str) -> None:
    if _PIN_RE.match(line) is None:
        raise InstallError(
            f"requirement {line!r} is not an exact 'name==version' pin — "
            "layout §3.8: dependencies are pinned with '==' and sourced from "
            "PyPI only (URLs, file: and range specs are rejected)"
        )


def _create_component_venv(name: str, *, force: bool = False) -> Path:
    """``python -m venv`` for one python child (0700).

    ``force=True`` removes an existing venv first — the reinstall answer
    to freeze drift: a venv that no longer matches its lock is rebuilt
    from scratch instead of being silently kept (a hand ``pip install``
    into the venv must never become canon).
    """
    venv_dir = layout.component_venv_dir(name)
    if force and venv_dir.exists():
        shutil.rmtree(venv_dir)
    if (venv_dir / "bin" / "python").exists():
        return venv_dir  # idempotent re-install: keep the existing venv
    result = subprocess.run(  # nosec B603 - fixed argv, no shell
        [sys.executable, "-m", "venv", str(venv_dir)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
    )
    if result.returncode != 0:
        raise InstallError(
            f"venv creation failed for {name!r} ({venv_dir}): {result.stderr.strip()}"
        )
    os.chmod(venv_dir, layout.MODE_DIR_DEFAULT)
    return venv_dir


def _run_pip(venv_dir: Path, args: list[str]) -> str:
    python = venv_dir / "bin" / "python"
    result = subprocess.run(  # nosec B603 - fixed argv, no shell
        [str(python), "-m", "pip", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=1800,
        check=False,
    )
    if result.returncode != 0:
        raise InstallError(
            f"pip {' '.join(args[:2])} failed in {venv_dir}: {result.stderr.strip()[-500:]}"
        )
    return result.stdout


def parse_pin_line(line: str) -> tuple[str, str] | None:
    """``name==version`` from one freeze/lock line; None for non-pin lines.

    Partition on ``==`` (not ``=``): PEP 503 names cannot contain ``=``,
    so the FIRST ``==`` separator splits name and version exactly.
    Non-pin freeze shapes (direct-url ``pkg @ file://…``, editable
    ``-e …``, bare names) return None — they are not exact pins and are
    never lock material (LY-08). The dist name is PEP 503-normalized so
    freeze and lock compare identically regardless of spelling.

    Shared by the doctor (DR-02) — import this, do not duplicate.
    """
    line = line.strip()
    if "==" not in line:
        return None
    dist, _, version = line.partition("==")
    dist = dist.strip()
    if not dist:
        return None
    return re.sub(r"[-_.]+", "-", dist).lower(), version.strip()


def read_lock(path: Path) -> dict[str, str] | None:
    """Normalized ``name -> version`` map of one lock file; None if unreadable."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    lock: dict[str, str] = {}
    for line in lines:
        parsed = parse_pin_line(line)
        if parsed is not None:
            lock[parsed[0]] = parsed[1]
    return lock


def _pip_freeze(venv_dir: Path) -> dict[str, str]:
    """Normalized ``name -> version`` map of one venv."""
    out = _run_pip(venv_dir, ["freeze", "--disable-pip-version-check"])
    frozen: dict[str, str] = {}
    for line in out.splitlines():
        parsed = parse_pin_line(line)
        if parsed is not None:
            frozen[parsed[0]] = parsed[1]
    return frozen


def _venv_matches_lock(venv_dir: Path, lock_path: Path) -> bool:
    """True when the EXISTING venv's freeze equals its EXISTING lock.

    Any inability to verify — venv python missing, lock absent, pip
    failing, freeze drifting — answers False: the caller rebuilds the
    venv from scratch (fail-closed against laundering hand edits).
    """
    if not (venv_dir / "bin" / "python").exists() or not lock_path.exists():
        return False
    try:
        frozen = _pip_freeze(venv_dir)
    except InstallError:
        return False  # broken venv / pip failure == drift: rebuild
    lock = read_lock(lock_path)
    return lock is not None and frozen == lock


def _install_component_venv(manifest: ComponentManifest, report: list[str]) -> Path:
    """Create the venv, install exact pins, write + verify the lock.

    TODO(v2, layout §3.8 SHOULD): hash-pinning with ``pip --require-hashes``
    — needs a lock tooling pass (hashes for the full transitive tree);
    skipped deliberately in v1, do not re-add silently as "done".
    """
    name = manifest.name
    requirements = _effective_requirements(manifest)
    for line in requirements:
        _validate_pin(line)
    venv_dir = layout.component_venv_dir(name)
    lock_path = layout.data_dir(name) / "requirements-lock.txt"
    if (venv_dir / "bin" / "python").exists():
        # Reuse only a venv that still matches its OWN lock: the freeze is
        # taken first and compared against the EXISTING lock. Anything else
        # (drift, missing lock, broken pip) rebuilds from scratch — the fix
        # command doctor prescribes must not launder a hand-installed
        # package into the new lock.
        if _venv_matches_lock(venv_dir, lock_path):
            venv_dir = _create_component_venv(name)  # keep, idempotent
        else:
            report.append(
                f"venv: {name} — freeze drift vs lock; rebuilding "
                f"{venv_dir} from scratch (a hand-installed package is "
                "not canon)"
            )
            logger.info("venv %s drifted from its lock — rebuilding from scratch", name)
            venv_dir = _create_component_venv(name, force=True)
    else:
        venv_dir = _create_component_venv(name)
    if requirements:
        _run_pip(
            venv_dir,
            ["install", "--disable-pip-version-check", "--no-input", *requirements],
        )
    # The lock is the FULL freeze of the freshly installed venv (every
    # line an exact '==' pin) — drift detection in doctor DR-02 compares
    # freeze against this file exactly.
    frozen = _pip_freeze(venv_dir)
    for line in requirements:
        dist, _, expected = line.partition("==")
        actual = frozen.get(re.sub(r"[-_.]+", "-", dist).lower())
        if actual != expected:
            raise InstallError(
                f"venv drift right after install for {name!r}: "
                f"{dist}=={expected} expected, freeze reports {actual!r} — "
                "fix: re-run 'vesma service install' (rebuilds the venv "
                "from scratch)"
            )
    lock_text = "".join(f"{dist}=={version}\n" for dist, version in sorted(frozen.items()))
    lock_path = layout.data_dir(name) / "requirements-lock.txt"
    _atomic_write(lock_path, lock_text, 0o644)
    report.append(f"venv: {name} -> {venv_dir} (lock: {lock_path})")
    return venv_dir


def _systemctl_path() -> str | None:
    """Resolved ``systemctl`` executable, or None when absent (no systemd)."""
    return shutil.which("systemctl")


def _daemon_reload() -> str:
    """Best-effort ``systemctl --user daemon-reload`` (never fatal)."""
    systemctl = _systemctl_path()
    if systemctl is None:
        return "skipped: systemctl not found (no systemd on this machine)"
    try:
        result = subprocess.run(  # nosec B603 - fixed argv, no shell
            [systemctl, "--user", "daemon-reload"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return "skipped: systemctl timed out"
    if result.returncode != 0:
        return f"skipped: systemctl --user daemon-reload failed: {result.stderr.strip()[:200]}"
    return "ok"


def _resolve_port_surfaces() -> tuple[
    tuple[port_inventory.PortSurface, ...], Any, list[str], str | None
]:
    """The profile's port inventory, live-checked (ADR-0058 Now-P0a §1).

    Loads the profile settings the way ``serve`` would, inventories the
    externally occupiable ports and probes each listening surface. Any
    refusal or unusable config becomes :class:`InstallError` — the
    installer never guesses ports and never proceeds past a confirmed
    collision. Returns ``(surfaces, settings, gate_lines, own_instance_id)``
    — the settings ride along because the claim judge (§3) and the stamp
    target need the SAME resolution the probe just verified;
    ``gate_lines`` carry the preflight's self-re-install skips (the
    idempotent re-install gate, §3); ``own_instance_id`` is the target
    home's persisted id read EXACTLY ONCE here (fix round 2, Quality
    F-5) — the caller passes the same value to the claim judge instead
    of re-reading the id file.
    """
    try:
        from vesma.config import load_settings

        settings = load_settings()
        surfaces = port_inventory.inventory_ports(settings)
        own_instance_id = _persisted_home_id(settings)
        gate_lines = port_inventory.preflight_inventory(surfaces, own_instance_id=own_instance_id)
        return surfaces, settings, list(gate_lines or ()), own_instance_id
    except port_inventory.PortInventoryError as exc:
        raise InstallError(str(exc)) from exc
    except Exception as exc:
        raise InstallError(
            "port inventory: the profile config is unreadable "
            f"({type(exc).__name__}: {exc}) — refusing to install with guessed "
            "ports (ADR-0058 §1 fail-loud)"
        ) from exc


def _file_uid(path: Path) -> int | None:
    """The file owner's uid, or ``None`` when the stat fails (absent
    target — the seam the uid-refusal pin patches)."""
    try:
        return path.stat().st_uid
    except OSError:
        return None


def _ensure_user_stamp_target(path: Path) -> None:
    """The user installer refuses to stamp a NON-USER conffile (ADR-0058
    fix-5, the mirror of the system leg's install-state gate).

    The stamp target is the config the settings resolution just read —
    which follows ``VESMA_CONFIG``: a shell that leaks a SYSTEM path
    into the env (the harness shells export it; incident 2026-12-17)
    would otherwise have a user-context installer merge its inventory
    into the root-owned ``/etc/vesma`` conffile. Two refusal facts, both
    loud, BEFORE any mutation: the path lives in the system conffile
    zone (fhs-derived, no literals), or an EXISTING target file is
    root-owned while this installer runs unprivileged. An absent file
    (the canonical fallback path, not yet on disk) has nothing to
    protect — no refusal."""
    try:
        resolved = path.expanduser().resolve(strict=False)
    except OSError:
        resolved = path
    zone = fhs.system_config_root()
    if resolved == zone or zone in resolved.parents:
        raise InstallError(
            f"refusing to stamp a non-user conffile: {resolved} lives in the "
            "system config zone — the user installer only stamps the USER "
            "profile's config (check VESMA_CONFIG and the profile you mean "
            "to install; the system profile installs via `vesma system install`)"
        )
    uid = _file_uid(path)
    if uid is None:
        return  # nothing on disk yet — the canonical fallback, user-owned to be
    if uid == 0 and os.geteuid() != 0:
        raise InstallError(
            f"refusing to stamp a non-user conffile: {resolved} is root-owned "
            "but this install runs unprivileged — a user-context installer "
            "never mutates root-owned files (check VESMA_CONFIG)"
        )


def install() -> InstallResult:
    """Install the service: manifests, data dirs, venvs, unit. Idempotent.

    The external-port inventory (ADR-0058 §1) is live-checked BEFORE any
    mutation and stamped into the profile config: a confirmed-busy port
    refuses the whole install loudly.
    """
    report: list[str] = []

    # 0. Generation stamp (layout v2 §3.1/§3.3) — FIRST, before any dir is
    # created: every resolver below dispatches on it, and the stamp fixes
    # the plane for this and every future run (never rewritten here).
    _ensure_generation_stamp(report)

    downgraded: tuple[str, ...] = ()
    if unitgen.container_detect():
        downgraded = tuple(sorted(unitgen.DOWNGRADE_ALLOWED))
        report.append(
            "CONTAINER DOWNGRADE (loud, documented — specs/service-lifecycle/v1 "
            "§3.6): filesystem hardening directives commented out in the unit: "
            + ", ".join(downgraded)
        )

    # 0b. The external-port inventory (ADR-0058 Now-P0a, §1): every port
    #     this profile may occupy is live-checked BEFORE any mutation — a
    #     confirmed-busy port refuses the whole install loudly (the
    #     port-war class never repeats silently). The inventory is then
    #     stamped into the profile config right after the canonical dirs
    #     exist (step 1).
    surfaces, settings, gate_lines, own_instance_id = _resolve_port_surfaces()
    report.extend(gate_lines)

    # 0c. The claim-registry judge (ADR-0058 §3, fix wave): the recorded
    #     claims whose ports intersect this inventory are probed LIVE —
    #     a confirmed live holder refuses the install loudly (holder
    #     named); registry read problems ride the refusal/report (a
    #     half-read registry is never silently judged). Runs before the
    #     first install mutation — but the judge itself may sanitize its
    #     OWN stale claims while judging (advisory registry hygiene,
    #     never an install mutation, never the other scope's file;
    #     Quality F-6, documented honestly). The persisted id arrives
    #     from the single read above (F-5).
    ports = tuple(sorted({surface.port for surface in surfaces}))
    refusals, registry_problems = instance_registry.judge_install_ports(
        ports, scope="user", own_instance_id=own_instance_id
    )
    if refusals:
        raise InstallError("; ".join((*refusals, *registry_problems)).rstrip("; "))
    report.extend(f"WARN: {line}" for line in registry_problems)

    # 1. Canonical dirs, explicit modes.
    _ensure_canonical_dirs()

    # 1b. Stamp the verified port inventory into the profile config (the
    #     file the settings resolution just read — value-consistent by
    #     construction; idempotent: matching values never rewrite).
    from vesma.config import find_config_file

    resolved_config = find_config_file()
    config_for_stamp = (
        resolved_config if resolved_config is not None else layout.canonical_config_path()
    )
    _ensure_user_stamp_target(config_for_stamp)
    report.extend(port_inventory.stamp_ports(surfaces, config_for_stamp))

    # 1c. The claim (ADR-0058 §3, fix wave) — the full inventory ports,
    #     the user scope, the resolved home and its instance id (minted
    #     here when the home is fresh — the boot path reuses the same
    #     file, the identity stays stable).
    claim_home = Path(str(settings.vesma.data_dir)).expanduser().resolve()
    try:
        from vesma.service.instance import (
            InstanceError,
            ensure_instance_id,
            resolve_requested_instance_id,
        )

        claim_id = ensure_instance_id(claim_home, env_value=resolve_requested_instance_id())
    except (InstanceError, OSError) as exc:
        claim_id = ""
        report.append(f"WARN: instance id unavailable for the claim ({type(exc).__name__}: {exc})")
    _claim_installed_profile(
        profile="user",
        scope="user",
        home=claim_home,
        ports=ports,
        unit="vesma.service",
        instance_id=claim_id,
        report=report,
    )

    # 2. Bundled manifests -> components.d (atomic, LY-02: only OUR files).
    components_dir = layout.components_dir()
    manifests = _write_bundled_manifests(components_dir)
    for path in manifests:
        report.append(f"manifest: {path}")

    # 3. Fail-closed validation of the WHOLE installation dir (every file
    # must be a valid manifest — a stray file surfaces here, LY-02).
    installation: dict[str, ComponentManifest] = load_installation(components_dir)
    report.append(
        f"validation: components.d loaded fail-closed — "
        f"{len(installation)} component(s): {', '.join(sorted(installation))}"
    )

    # 4. Per-component data dirs + config schemas.
    for manifest in sorted(installation.values(), key=lambda m: m.name):
        _validate_tree_name(manifest.name)
        layout.ensure_dir(layout.data_dir(manifest.name), layout.MODE_DIR_DEFAULT)
        schema_path = _write_component_schemas(manifest)
        if schema_path is not None:
            report.append(f"schema: {schema_path}")

    # 5. One venv per python child (LY-05); in-process board has none.
    #    Binary children (non-python child-process) materialize their
    #    pinned artifact into the slot instead (wave Q) — the refusal
    #    discipline lives in _install_component_binary (no pin, no source,
    #    hash mismatch = the whole install refuses fail-closed).
    venvs: list[Path] = []
    binaries: list[Path] = []
    for manifest in sorted(installation.values(), key=lambda m: m.name):
        if is_binary_child(manifest):
            binaries.append(_install_component_binary(manifest, report))
            continue
        if not _has_venv(manifest):
            report.append(
                f"venv: {manifest.name} — no component venv "
                f"(in-process or non-python child lives on the engine venv, "
                f"layout §3.8b)"
            )
            continue
        venvs.append(_install_component_venv(manifest, report))

    # 6. Generate + write the unit (SL-17/SL-18), then daemon-reload.
    unit_text = unitgen.generate(
        home=layout.home(),
        engine_venv=engine_venv(),
        read_write_paths=layout.unit_rw_paths(),
        read_only_paths=layout.unit_ro_paths(),
        downgraded=downgraded,
    )
    unit_path = _write_unit(unit_text, report)
    report.append(f"unit: {unit_path} (0644, generated — do not edit)")

    # 6b. The instance TEMPLATE unit (ADR-0049 wave 1): instantiates as
    # vesma@<id>.service; the DEFAULT unit above stays byte-identical to
    # its previous generation (backward compatibility, contract §3).
    template_text = unitgen.generate_template_unit(
        home=layout.home(),
        engine_venv=engine_venv(),
        read_write_paths=layout.unit_rw_paths(),
        read_only_paths=layout.unit_ro_paths(),
        downgraded=downgraded,
    )
    template_path = _write_unit(template_text, report, unit_name=unitgen.TEMPLATE_UNIT_NAME)
    report.append(f"instance template unit: {template_path} (vesma@<id> instantiates it)")

    reload_status = _daemon_reload()
    report.append(f"systemctl --user daemon-reload: {reload_status}")

    logger.info(
        "service installed: components=%s venvs=%s unit=%s downgraded=%s",
        sorted(installation),
        [v.name for v in venvs],
        unit_path,
        list(downgraded),
    )
    return InstallResult(
        lines=tuple(report),
        manifests=tuple(manifests),
        venvs=tuple(venvs),
        unit_path=unit_path,
        downgraded=downgraded,
        daemon_reload=reload_status,
        binaries=tuple(binaries),
        ports=tuple(sorted({surface.port for surface in surfaces})),
    )


def engine_venv() -> Path:
    """The venv the running engine lives in (``ExecStart`` target)."""
    return Path(sys.executable).absolute().parent.parent


# ── Per-component manifest install (component UX, wave 61) ────────────


@dataclasses.dataclass(frozen=True)
class InstallComponentResult:
    """Outcome of one per-component install (for the CLI report)."""

    lines: tuple[str, ...]
    manifest_path: Path
    origin: str  # "bundled" | "operator"
    written: bool  # bundle bytes were (re)written from this engine's bundle


def install_component(name: str, *, binary: Path | None = None) -> InstallComponentResult:
    """Install ONE component's manifest — the per-component slice of
    :func:`install`, idempotent.

    Scope (deliberate, documented): this is a MANIFEST-level install —
    the manifest is (re)written from the bundle for bundled components
    (same single-writer + ``.pre-regen.bak`` backup discipline as the
    update reconciliation) or fail-closed validated for an
    operator-authored one, then the component data dir and config schema
    are materialized. Component VENVS and the systemd unit are
    installation-wide artifacts and stay owned by :func:`install`
    (``vesma install --all`` / ``vesma service install``); a python child
    gets a loud pointer instead of a silent half-install.

    BINARY children (wave Q) are the per-component exception: their
    pinned artifact slot is a per-component artifact, so the
    materialization runs HERE — ``binary`` is the operator's local
    artifact path (``vesma install <name> --binary <path>``); without it
    the manifest's ``launch.binary.path`` or an already-current slot
    answers. On a system profile the leg dispatches to
    :func:`vesma.service.system_install.install_system_binary` (root
    gate + install-state recording); ``--binary`` on a python/in-process
    component is an addressed refusal.

    Ordering (incident 9e468b43, 2026-12-27): every gate — unknown-name,
    name-match, binary-shape, binary pin/source/hash — runs BEFORE the
    first mutation, and canonical-dir hardening is the atomic tail. A
    refusing install leaves the filesystem in its pre-state: no chmod,
    no rename, no write (the old harden-first order clamped the system
    ``components.d`` to 0700 even when the hash check refused, locking
    the vesma-group service account out of the manifests).

    Spelling (``.yaml`` vs ``.yml``): the canonical install target is
    ``.yaml``. A bundled manifest parked under ``.yml`` is MOVED to the
    canonical name first (a rename preserves operator edits for the
    backup discipline); an operator-authored ``.yml`` is validated in
    place (the installation loader accepts both spellings); both
    spellings at once is an addressed refusal — never a
    NAME_DUPLICATED from the fail-closed load.

    Raises :class:`InstallError` for an unknown name (neither bundled nor
    present in components.d) and :class:`ManifestError` when the
    installation fails fail-closed validation (same final pass as
    :func:`install`).
    """
    components_dir = layout.components_dir()
    _validate_tree_name(name)
    report: list[str] = []
    _ensure_generation_stamp(report)
    target = components_dir / f"{name}.yaml"
    alt = components_dir / f"{name}.yml"
    written = False

    if target.exists() and alt.exists():
        # Both spellings of one component: the fail-closed installation
        # load below would die on NAME_DUPLICATED with a generic message.
        # Refuse HERE, before any write, with the addressed fix.
        raise InstallError(
            f"component {name!r} has both spellings in components.d: "
            f"{target.name} and {alt.name} — together they duplicate one "
            "component name; the canonical spelling is .yaml — remove or "
            f"rename {alt.name}"
        )

    # ── Phase 1 — resolve and validate (pure reads; incident 9e468b43):
    # every gate — unknown-name, name-match, binary-shape, binary
    # pin/source/hash — runs BEFORE the first mutation, so a refusal
    # leaves the tree in its pre-state and the hardening tail below never
    # runs (the old order hardened canonical dirs first and validated
    # last: a hash-refused `components install` still clamped
    # /etc/vesma/components.d to 0700 and the vesma-group service account
    # lost manifest read access).
    bundle_text: str | None = None
    if name in BUNDLED_COMPONENTS:
        # The bundle bytes govern what this verb writes, so validating
        # them pre-write equals the old post-write load (the written
        # target is the bundle verbatim).
        bundle_text = bundled_manifest_path(name).read_text(encoding="utf-8")
        manifest = load_manifest(bundled_manifest_path(name))
        origin = "bundled"
    elif target.exists():
        manifest = load_manifest(target)
        origin = "operator"
    elif alt.exists():
        # Operator-authored under the .yml spelling: the installation
        # loader accepts both spellings (layout §3.5), so validate in
        # place — never rewrite an operator file, never force a rename.
        manifest = load_manifest(alt)
        origin = "operator"
    else:
        installed = sorted(load_installation(components_dir)) if components_dir.is_dir() else []
        raise InstallError(
            f"component {name!r} is not installed and is not a bundled component "
            f"(bundled: {list(BUNDLED_COMPONENTS)}; installed: {installed or 'nothing'}) — "
            "external components install by dropping a valid manifest into "
            f"{components_dir}, then re-running this command"
        )

    if manifest.name != name:
        raise InstallError(
            f"manifest {target.name} declares component {manifest.name!r}, not {name!r} — "
            "the file name must match metadata.name"
        )

    if binary is not None and not is_binary_child(manifest):
        shape = "python child" if _has_venv(manifest) else (manifest.kind or "unknown kind")
        raise InstallError(
            f"--binary applies to binary child-process components, and "
            f"{name!r} is not one ({shape}) — nothing was materialized"
        )
    if is_binary_child(manifest):
        _prevalidate_binary_child(manifest, binary)

    # ── Phase 2 — mutate (validation is done; the materializers keep
    # their own verify-then-write re-checks for TOCTOU honesty) ──────────
    if name in BUNDLED_COMPONENTS:
        # The atomic tmp-write needs its target directory to EXIST: the
        # bundled write lands in components.d (and the divergence backup
        # in its parent, the config root) — create the chain here,
        # mkdir-only. NO chmod: the canonical modes stay owned by the
        # hardening tail below, and a refusing install leaves no mode
        # change behind (incident 9e468b43 discipline; the mkdir itself
        # is a creation, not a re-tightening of existing dirs).
        components_dir.mkdir(parents=True, exist_ok=True)
        if alt.exists() and not target.exists():
            # A bundled manifest parked under the non-canonical .yml
            # spelling: MOVE it to the canonical name first — a rename
            # preserves the file (and any operator edits on it fall into
            # the usual divergence → .pre-regen.bak discipline below),
            # writing .yaml next to it would NAME_DUPLICATE instead.
            try:
                alt.replace(target)
            except OSError as exc:
                raise InstallError(
                    f"cannot move {alt.name} to the canonical spelling "
                    f"{target.name}: {exc} — rename it manually, then re-run "
                    f"`vesma install {name}`"
                ) from exc
            report.append(f"moved: {alt.name} → {target.name} (canonical .yaml spelling)")
        assert bundle_text is not None  # nosec B101 - phase 1 read it for this branch (invariant guard, feeds mypy narrowing)
        if target.exists() and target.read_text(encoding="utf-8") == bundle_text:
            report.append(f"manifest: {target} (current — matches the engine bundle)")
        else:
            if target.exists():
                # Same backup discipline as the update reconciliation: a
                # divergence may be operator edits sitting on the bundle.
                backup = components_dir.parent / f"{target.name}.pre-regen.bak"
                if not backup.exists():
                    _atomic_write(backup, target.read_text(encoding="utf-8"), 0o600)
                    report.append(f"backup: {backup} (previous manifest preserved)")
                else:
                    report.append(
                        f"note: backup {backup} already exists — overwritten without a new backup"
                    )
                report.append(
                    f"regenerated: {target} (bundled manifest reinstalled for "
                    f"engine {_engine_version()})"
                )
            else:
                report.append(f"installed: {target} (from the engine bundle)")
            _atomic_write(target, bundle_text, 0o644)
            written = True
    elif target.exists():
        report.append(f"manifest: {target} (operator-authored — validated, left untouched)")
    else:
        target = alt
        report.append(
            f"manifest: {alt} (operator-authored, .yml spelling — validated, left untouched)"
        )

    if is_binary_child(manifest):
        if layout.system_profile_active():
            # The system profile's slot is install-state recorded
            # (exact-inverse uninstall, SY-09) and root-gated — the
            # system installer owns that plane. Lazy import: this module
            # is system_install's dependency, never the reverse.
            from vesma.service import system_install

            _, bin_lines = system_install.install_system_binary(name, binary, manifest=manifest)
            report.extend(bin_lines)
        else:
            _install_component_binary(manifest, report, binary_source=binary)

    layout.ensure_dir(layout.data_dir(name), layout.MODE_DIR_DEFAULT)
    schema_path = _write_component_schemas(manifest)
    if schema_path is not None:
        report.append(f"schema: {schema_path}")
    if _has_venv(manifest):
        report.append(
            f"venv: {name} needs a component venv — manifests only here; "
            "(re)build venvs and the unit with `vesma service install`"
        )

    # ── Hardening tail (LY-01; incident 9e468b43): canonical dirs are
    # created and mode-set only AFTER the materialization succeeded — a
    # refusing install never leaves a chmod behind. System FHS slots are
    # skipped (the system installer's zone — see the helper).
    _ensure_canonical_dirs()

    # Same final fail-closed pass as install(): the whole components.d
    # must load (stray file, duplicate, dependency cycle surface HERE).
    installation = load_installation(components_dir)
    report.append(
        f"validation: components.d loads fail-closed — "
        f"{len(installation)} component(s): {', '.join(sorted(installation))}"
    )
    logger.info("component installed: name=%s origin=%s written=%s", name, origin, written)
    return InstallComponentResult(
        lines=tuple(report), manifest_path=target, origin=origin, written=written
    )


# ── Post-upgrade manifest reconciliation (P0, cli-audit 2026-10-08) ────


def _reconcile_bundled_manifest(components_dir: Path, name: str) -> list[str]:
    """Reconcile ONE installed bundled manifest with THIS engine's bundle.

    The per-name body of :func:`regenerate_stale_manifests` (shared with
    the per-component ``vesma update NAME`` verb): bytes-diff = stale, a
    one-time 0600 ``.pre-regen.bak`` backup preserves operator edits
    before the overwrite, and the backup lives in the config root (next
    to components.d, NOT inside it: layout §3.5 fail-closed refuses any
    non-manifest file in the manifests directory, so a .bak there would
    brick `vesma service run`). An absent manifest is NOT resurrected —
    the operator removed it deliberately.

    Returns the report lines (empty when the manifest is current).
    """
    lines: list[str] = []
    target = components_dir / f"{name}.yaml"
    if not target.exists():
        return lines  # operator removed it deliberately — do not resurrect
    bundle_text = bundled_manifest_path(name).read_text(encoding="utf-8")
    try:
        installed_text = target.read_text(encoding="utf-8")
    except OSError as exc:
        return [f"WARN: cannot read {target}: {exc}"]
    if installed_text == bundle_text:
        return lines
    backup = components_dir.parent / f"{target.name}.pre-regen.bak"
    if backup.exists():
        # One-time: never clobber the FIRST divergence record.
        lines.append(
            f"note: backup {backup} already exists — the current "
            f"{target.name} is overwritten without a new backup"
        )
    else:
        try:
            _atomic_write(backup, installed_text, 0o600)
        except OSError as exc:
            lines.append(
                f"WARN: {target.name} DIFFERS from the bundle and the backup "
                f"failed ({exc}) — NOT overwriting: keep or move the operator "
                f"edits, then re-run `vesma update apply`"
            )
            return lines
    _atomic_write(target, bundle_text, 0o644)
    version = _engine_version()
    lines.append(f"regenerated: {target} (bundled manifest was stale for engine {version})")
    lines.append(
        f"WARN: installed manifest differed from the previous bundle — "
        f"operator edits discarded (backup: {backup})"
    )
    return lines


def regenerate_component_manifest(name: str) -> tuple[list[str], bool]:
    """Regenerate ONE component's manifest (``vesma update NAME`` core).

    The SINGLE SOURCE OF TRUTH for target resolution (P3-3, cascade fix):
    resolution goes by FILE STEM — never a fail-closed installation load —
    so a stale (schema-invalid) bundled manifest stays reachable: updating
    is how it gets healed.

    Bundled components (``board`` / ``metrics``): the same single-writer
    reconciliation as the post-upgrade pass — stale bytes are regenerated
    from THIS engine's bundle behind a one-time ``.pre-regen.bak`` backup.
    An operator-authored manifest (any non-bundled name) is REFUSED — it
    is owned by the operator, never rewritten by the engine:

    ``InstallError("... managed by operator — edit the manifest file")``.

    Returns ``(report_lines, regenerated)``. Raises :class:`InstallError`
    for unknown names (neither bundled nor installed).
    """
    components_dir = layout.components_dir()
    if name in BUNDLED_COMPONENTS:
        lines = _reconcile_bundled_manifest(components_dir, name)
        if not lines:
            target = components_dir / f"{name}.yaml"
            if not target.exists():
                raise InstallError(
                    f"component {name!r} is not installed ({target} does not exist) — "
                    f"install it first: `vesma install {name}`"
                )
            lines = [f"current: {target} (matches the engine bundle)"]
        return lines, any(line.startswith("regenerated:") for line in lines)
    # Operator-authored: report the refusal as data — the CLI renders it.
    target = components_dir / f"{name}.yaml"
    alt = components_dir / f"{name}.yml"
    if not target.exists() and not alt.exists():
        # Light stem listing — deliberately NO fail-closed load here (the
        # installation may be broken in exactly the way this verb heals).
        if components_dir.is_dir():
            known = sorted(
                {p.stem for p in [*components_dir.glob("*.yaml"), *components_dir.glob("*.yml")]}
            )
        else:
            known = list(BUNDLED_COMPONENTS)
        raise InstallError(
            f"component {name!r} is not installed (components: {', '.join(known) or 'nothing'})"
            " — if you meant the APPLICATION self-update: `vesma self-update"
            " check|apply|timer`"
        )
    raise InstallError(
        f"component {name!r} is operator-authored ({target}) — managed by operator — "
        "edit the manifest file; the engine never rewrites it"
    )


def regenerate_stale_manifests() -> tuple[list[str], int]:
    """Reconcile installed manifests with THIS engine after an upgrade.

    P0 (cli-audit 2026-10-08): ``vesma update apply`` upgraded the engine
    while the installed ``components.d`` manifests stayed on the old era —
    the next ``vesma service run`` died fail-closed with
    ``[REQUIREMENTS_INVALID] $.launch.python.requirements ...`` and ANY
    supervisor restart meant downtime. The updater owns the fix:

    1. bundled components (``board``/``metrics``): an installed manifest
       whose bytes differ from THIS engine's bundle is regenerated from
       the bundle (the same single-writer discipline as ``service
       install`` — installed pack manifests are owned artifacts);
    2. operator-authored manifests (anything else, e.g. ``mesh.yaml``):
       NEVER touched — structure-checked against THIS engine's validator,
       a violation is a loud WARN naming the code and path;
    3. a final fail-closed ``load_installation`` pass: any remaining
       installation-level problem (stray file, duplicate name, dependency
       cycle) is reported as a loud warning — the operator must fix it
       BEFORE restarting ``vesma.service``.

    Returns ``(report_lines, regenerated_count)``. Raises through
    unexpected errors; the caller (``vesma self-update apply``) turns a
    failure into exit 1 with the manual remediation.
    """
    report: list[str] = []
    components_dir = layout.components_dir()
    if not components_dir.is_dir():
        return report, 0  # nothing installed — nothing to reconcile

    version = _engine_version()

    # 1. Bundled manifests: regenerate the STALE ones from this engine's
    #    bundle (bytes-diff = stale, covering missing requirements
    #    sections, old-era version markers, schema drift — everything the
    #    validator of the new engine would refuse). The per-name body
    #    (backup discipline included) is shared with the per-component
    #    `vesma update NAME` verb — see _reconcile_bundled_manifest.
    for name in BUNDLED_COMPONENTS:
        report.extend(_reconcile_bundled_manifest(components_dir, name))

    # 2. Operator-authored manifests: validate structure only, never write.
    for path in sorted([*components_dir.glob("*.yaml"), *components_dir.glob("*.yml")]):
        if path.stem in BUNDLED_COMPONENTS:
            continue
        try:
            load_manifest(path)
        except ManifestError as exc:
            report.append(
                f"WARN: operator-authored manifest {path.name} fails THIS engine's "
                f"validator (left untouched): {exc}"
            )

    # 3. Fail-closed whole-installation check (same load `service run`
    #    performs): whatever still fails must be fixed before a restart.
    try:
        installation = load_installation(components_dir)
    except ManifestError as exc:
        report.append(
            f"WARN: the installation still fails fail-closed validation — "
            f"{exc} — fix or re-run `vesma service install` BEFORE restarting "
            f"vesma.service"
        )
    else:
        report.append(
            f"validation: components.d loads fail-closed on engine {version} — "
            f"{len(installation)} component(s): {', '.join(sorted(installation))}"
        )

    regenerated = sum(1 for line in report if line.startswith("regenerated:"))
    return report, regenerated


# ── Uninstall ─────────────────────────────────────────────────────────


def _systemctl_user(args: list[str]) -> str:
    """Best-effort ``systemctl --user <args>``; returns a status note."""
    systemctl = _systemctl_path()
    if systemctl is None:
        return "skipped: systemctl not found"
    try:
        result = subprocess.run(  # nosec B603 - fixed argv, no shell
            [systemctl, "--user", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return "skipped: systemctl timed out"
    if result.returncode != 0:
        return f"skipped: {result.stderr.strip()[:200]}"
    return "ok"


def _remove_venv_dir(venv_dir: Path) -> str:
    if venv_dir.is_symlink():
        venv_dir.unlink()
        return f"venv symlink removed: {venv_dir}"
    if venv_dir.is_dir():
        shutil.rmtree(venv_dir)
        return f"venv removed: {venv_dir}"
    return f"venv absent (nothing to remove): {venv_dir}"


def _remove_venv(name: str) -> str:
    return _remove_venv_dir(layout.component_venv_dir(name))


def uninstall(name: str | None = None, *, remove_all: bool = False) -> UninstallResult:
    """Uninstall one component, or the whole installation with ``--all``.

    Drop-in discipline (LY-02): only files the install flow owns are
    removed — the component manifest, its env file, its venv, its binary
    slot (wave Q). Component data dirs are operator data and are ALWAYS
    preserved.
    """
    if remove_all == (name is not None):
        raise InstallError("specify either a component name or --all, not both/neither")

    components_dir = layout.components_dir()
    if not components_dir.is_dir():
        raise InstallError(
            f"no installation found ({components_dir} does not exist) — nothing to uninstall"
        )
    try:
        installation = load_installation(components_dir)  # fail-closed on a broken dir
        load_error: str | None = None
    except ManifestError as exc:
        if name is not None:
            # Single-component uninstall needs the dependency map — keep
            # failing closed here.
            raise
        # --all is the operator's self-clean escape hatch: a broken
        # components.d must not make the installation unremovable.
        # Warn loudly and sweep the install-owned files without validation.
        installation = {}
        load_error = str(exc)

    lines: list[str] = []

    if name is not None:
        if name not in installation:
            raise InstallError(
                f"component {name!r} is not installed (installed: "
                f"{sorted(installation)}) — refusing to uninstall"
            )
        dependents = sorted(m.name for m in installation.values() if name in m.depends_on)
        if dependents:
            raise InstallError(
                f"component {name!r} is required by {dependents} — uninstall "
                "the dependent component(s) first"
            )
        manifest_path = components_dir / f"{name}.yaml"
        if manifest_path.exists():
            manifest_path.unlink()
            lines.append(f"manifest removed: {manifest_path}")
        env_path = layout.env_file_path(name)
        if env_path.exists():
            env_path.unlink()
            lines.append(f"env file removed: {env_path}")
        lines.append(_remove_venv(name))
        lines.extend(_remove_binary_slot(name))
        lines.append(f"data dir preserved (operator data): {layout.data_dir(name)}")
    else:
        # --all: stop/disable + remove the unit, then every component file.
        disable_status = _systemctl_user(["disable", "--now", "vesma.service"])
        lines.append(f"systemctl --user disable --now vesma.service: {disable_status}")
        unit_path = _unit_path()
        if unit_path.exists():
            unit_path.unlink()
            lines.append(f"unit removed: {unit_path}")
        else:
            lines.append(f"unit absent (nothing to remove): {unit_path}")
        lines.append(f"systemctl --user daemon-reload: {_daemon_reload()}")
        if load_error is not None:
            lines.append(
                "WARN: components.d failed to load fail-closed "
                f"({load_error}) — removing the install-owned files anyway "
                "(--all must let an operator self-clean a broken installation)"
            )
        for comp in sorted(installation):
            manifest_path = components_dir / f"{comp}.yaml"
            if manifest_path.exists():
                manifest_path.unlink()
                lines.append(f"manifest removed: {manifest_path}")
            env_path = layout.env_file_path(comp)
            if env_path.exists():
                env_path.unlink()
                lines.append(f"env file removed: {env_path}")
            lines.append(_remove_venv(comp))
            lines.extend(_remove_binary_slot(comp))
            lines.append(f"data dir preserved (operator data): {layout.data_dir(comp)}")
        if load_error is not None:
            # Sweep the install-owned files whose names the broken dir no
            # longer declares: every manifest candidate, every env file,
            # every venv dir under the install-owned venvs/ root.
            for manifest_path in sorted(components_dir.glob("*.yaml")):
                manifest_path.unlink()
                lines.append(f"manifest removed: {manifest_path}")
            env_dir = layout.env_dir()
            if env_dir.is_dir():
                for env_path in sorted(env_dir.glob("*.env")):
                    env_path.unlink()
                    lines.append(f"env file removed: {env_path}")
            venvs_root = layout.component_venvs_root()
            if venvs_root.is_dir():
                for venv_dir in sorted(venvs_root.iterdir()):
                    lines.append(_remove_venv_dir(venv_dir))
            # The binary slots of components the broken dir no longer
            # declares: every regular file under the install-owned bin
            # root (the slot of a broken-install component can no longer
            # be named from the manifests).
            bin_root = layout.binary_artifacts_root()
            if bin_root.is_dir():
                for slot in sorted(bin_root.iterdir()):
                    if slot.is_dir() and not slot.is_symlink():
                        continue  # never rmtree foreign dirs from the sweep
                    slot.unlink()
                    lines.append(f"binary slot removed: {slot}")

    logger.info("service uninstalled: name=%s all=%s", name, remove_all)
    return UninstallResult(lines=tuple(lines))


__all__ = [
    "BINARY_BACKUP_SUFFIX",
    "BUNDLED_COMPONENTS",
    "InstallComponentResult",
    "InstallError",
    "InstallResult",
    "UninstallResult",
    "binary_pin",
    "install",
    "install_component",
    "is_binary_child",
    "parse_pin_line",
    "read_lock",
    "regenerate_component_manifest",
    "resolve_binary_source",
    "sha256_of",
    "uninstall",
]
