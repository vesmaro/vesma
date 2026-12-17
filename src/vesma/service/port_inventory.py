"""The installer's external-port inventory (ADR-0058 Now-P0a, §1).

``vesma service install`` / ``vesma system install`` stamp ALL externally
occupiable ports of the target profile — ``api.port``, ``mesh.tcp.port``,
``mcp.front.port`` — into the profile's config, with a live-occupancy
probe of every port BEFORE any mutation. A confirmed-busy port refuses
the whole install LOUDLY (holder named when it identifies itself via the
instance header), never a silent overwrite of someone else's endpoint:
the 2026-12-17 port-war class («любой некоординированный порт») must be
impossible to repeat silently.

Scope decisions pinned here (ADR-0058 §1 + archcom contract 611476b9):

- ``api.port`` — a listening surface of every profile: probed + stamped
  always;
- ``mesh.tcp.port`` — the in-core TCP gRPC leg binds ONLY when
  ``mesh.enabled && mesh.tcp.enabled`` (MeshTCPConfig contract), so it
  is probed only then; the VALUE is stamped regardless (an explicit
  inventory line for the day the leg is enabled — the serve-time
  preflight is the second gate behind it);
- ``mcp.front.port`` — the front is the profile's declared MCP entry
  plane (its config section ships with every profile), probed + stamped
  always. A legal coexistence («front on 8790 while mesh.tcp is off»)
  stays legal: the check fires only when something actually ANSWERS the
  probe at install time, and that something is named in the refusal;
- ``tls-front`` (``vesmaro-tls-front``) is a foreign product's surface —
  its config does not live in this repo and is not stamped.

The stamp is conservative about the operator's file: values that ALREADY
match are not rewritten (a byte-identical install leaves the config
untouched — no comment loss, no backup churn); a real change lands
atomically with a timestamped ``.bak-ports-<ts>`` backup of the previous
bytes (the conffile ``.bak-<ts>`` discipline).
"""

from __future__ import annotations

import dataclasses
import os
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from vesma.service.instance import EndpointBusyError, preflight_api_port

#: The canon port the installer stamps/verifies per surface — the ROLES
#: are the ADR-0058 §1 inventory; ``config_keys`` is the YAML path in the
#: profile config the value lands under.
_API_ROLE = "api"
_MESH_TCP_ROLE = "mesh.tcp"
_MCP_FRONT_ROLE = "mcp.front"


#: The provenance marker written as the FIRST line of a port stamp the
#: installer authored FRESH (a merge into an operator-provisioned config
#: never carries it — mixed authorship must never look installer-owned).
#: The exact-inverse uninstall (SY-09) removes the conffile only when
#: this marker AND the exact default inventory shape hold; any operator
#: edit keeps the file under the loud foreign-content refusal.
PORT_STAMP_MARKER = (
    "# vesma:port-stamp v1 (ADR-0058) — installer-authored port inventory; "
    "operator edits make uninstall keep this file"
)


class PortInventoryError(Exception):
    """The installer's port inventory refused (fail-loud, ADR-0058 §1).

    Raised on a confirmed-busy port (holder named) and on a config file
    the stamp cannot safely merge into (non-mapping document, scalar
    collision on an inventory path). The installer surfaces it as its own
    typed error — the install NEVER proceeds silently past this.
    """


@dataclasses.dataclass(frozen=True)
class PortSurface:
    """One externally occupiable port the installer manages."""

    role: str  # "api" | "mesh.tcp" | "mcp.front"
    config_keys: tuple[str, ...]  # the YAML path, e.g. ("mcp", "front", "port")
    port: int
    host: str  # the configured bind host (probed via :attr:`probe_host`)
    probe: bool  # False = the surface binds nothing in THIS configuration

    @property
    def probe_host(self) -> str:
        """The host a TCP probe actually reaches: wildcard binds are
        answered on loopback (the canonical deployment — both profiles
        bind loopback by default)."""
        host = self.host.strip()
        if host in ("", "0.0.0.0", "::", "*"):  # nosec B104 - sentinel comparison for the occupancy probe, never a bind
            return "127.0.0.1"
        return host

    @property
    def config_key(self) -> str:
        """Dotted config spelling for messages (``mcp.front.port``)."""
        return ".".join(self.config_keys)


def inventory_ports(settings: Any) -> tuple[PortSurface, ...]:
    """The port surfaces of ONE profile from its resolved settings.

    ``settings`` is duck-typed (``settings.api`` / ``settings.mesh`` /
    ``settings.mcp.front`` — the :class:`vesma.config.Settings` shape) to
    keep this module import-light, same discipline as
    :func:`vesma.service.instance.effective_mesh_socket_path`.
    """
    surfaces = [
        PortSurface(
            role=_API_ROLE,
            config_keys=("api", "port"),
            port=int(settings.api.port),
            host=str(settings.api.host),
            probe=True,
        ),
        PortSurface(
            role=_MCP_FRONT_ROLE,
            config_keys=("mcp", "front", "port"),
            port=int(settings.mcp.front.port),
            host="127.0.0.1",  # the front target is loopback-enforced (C2)
            probe=True,
        ),
    ]
    mesh: Any = settings.mesh
    tcp: Any = mesh.tcp
    # The TCP leg binds ONLY when both switches are on (MeshTCPConfig:
    # "with enabled: false no TCP port is opened at all") — probing a
    # disabled leg would false-refuse the documented coexistence
    # («front on 8790, mesh.tcp off»).
    surfaces.append(
        PortSurface(
            role=_MESH_TCP_ROLE,
            config_keys=("mesh", "tcp", "port"),
            port=int(tcp.port),
            host=str(tcp.bind),
            probe=bool(mesh.enabled) and bool(tcp.enabled),
        )
    )
    return tuple(surfaces)


def preflight_inventory(
    surfaces: tuple[PortSurface, ...],
    *,
    timeout_s: float = 1.0,
    own_instance_id: str | None = None,
    confirm_scope: str | None = None,
) -> list[str]:
    """Live-occupancy probe of every listening surface; loud refusal on a
    confirmed-busy port.

    Reuses :func:`vesma.service.instance.preflight_api_port` (the pinned
    typed gate: TCP connect → ``/health`` identity probe via the instance
    header) and wraps the refusal with the SURFACE role — the operator
    must learn WHICH inventory port collided, not just that «a port» did.

    Idempotent re-install (ADR-0058 §3, fix wave): a holder that answers
    the identity probe with ``own_instance_id`` — the target profile's
    own persisted id — is NOT a collision but the profile itself; that
    surface's gate PASSES (the install continues regenerating over the
    live instance) and a loud report line rides back in the returned
    list. Any other holder — foreign id or unidentified — refuses as
    before.

    ``confirm_scope="system"`` (fix round 2, Security F-2) hardens the
    self-skip for the SYSTEM leg: it fires only when the root-written
    system registry corroborates the id
    (:func:`vesma.service.instance_registry.system_registry_confirms`) —
    a same-uid squatter can mint a matching id file (0644 by design: an
    identifier, never a secret) but cannot plant a row in the 0750
    registry; an uncorroborated self-answer refuses through the normal
    busy-port path with the missing-confirmation fact named. The USER
    scope passes no ``confirm_scope``: its registry is same-uid
    writable, so a row there proves nothing extra (documented
    difference, ADR-0058 §3 threat model).

    Returns the self-skip report lines (empty on a quiet world);
    callers treat a ``None`` return from test seams as no lines.

    The pinned corroboration gate accepts only ``confirm_scope="system"``
    — any other non-None value raises ``ValueError`` before any probe
    runs (cascade round 3, Quality QF-2): a typo'd scope must not
    silently drop the corroboration gate.
    """
    from vesma.service.instance import identify_http_holder, is_self_holder

    if confirm_scope not in (None, "system"):
        # Cascade round 3 (Quality QF-2): a typo'd scope must not silently
        # drop the corroboration gate — fail loud before any probe runs.
        raise ValueError(f"unknown confirm_scope {confirm_scope!r} — expected None or 'system'")
    skipped: list[str] = []
    for surface in surfaces:
        if not surface.probe or surface.port <= 0:  # port 0 = ephemeral (tests only)
            continue
        try:
            preflight_api_port(surface.probe_host, surface.port, timeout_s=timeout_s)
        except EndpointBusyError as exc:
            if own_instance_id is not None:
                holder = identify_http_holder(surface.probe_host, surface.port)
                # the ONE self-holder rule (fix round 2, Quality F-5) —
                # the decision primitive is shared with the claim judge
                if is_self_holder(holder, own_instance_id):
                    if confirm_scope == "system":
                        from vesma.service.instance_registry import system_registry_confirms

                        if not system_registry_confirms(own_instance_id):
                            raise PortInventoryError(
                                f"{surface.role} port {surface.port} on {surface.probe_host} "
                                f"answers with this profile's id ({own_instance_id}) but the "
                                "system registry records no claim row for it — refusing "
                                "(ADR-0058 §3 Security F-2): a matching id file can be "
                                "planted by any same-uid process; the root-written system "
                                "registry is the confirmation. If this is genuinely this "
                                "profile's live service, stop it and re-install to "
                                "re-record the claim."
                            ) from exc
                    skipped.append(
                        f"ports: {surface.role} {surface.port} answers as THIS "
                        f"profile's instance ({holder}) — self re-install, "
                        "gate passed"
                    )
                    continue
            raise PortInventoryError(
                f"{surface.role} port {surface.port} on {surface.probe_host} is already "
                f"occupied — {exc} The installer refuses a colliding port (ADR-0058 §1): "
                f"give this profile its own {surface.config_key}, or stop the holder — "
                "`vesma service status --all` diagnoses who holds what."
            ) from exc
    return skipped


def stamp_ports(
    surfaces: tuple[PortSurface, ...],
    config_path: Path,
    *,
    mode: int = 0o600,
    finalize: Callable[[Path], None] | None = None,
) -> list[str]:
    """Stamp every inventory port into the profile config (idempotent).

    Only REAL changes rewrite the file: a config already carrying the
    exact inventory stays byte-identical (no backup churn, no comment
    loss on re-install). A rewrite lands atomically with a timestamped
    backup of the previous bytes. ``finalize`` (ownership hook) runs on
    the written file and the backup — the SYSTEM profile applies the
    manifest's ``root:vesma`` there so the service account keeps read
    access. Report lines follow the installer report convention.
    """
    lines: list[str] = []
    existed = config_path.is_file()
    data: dict[str, Any] = {}
    old_mode = mode
    if existed:
        try:
            raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            raise PortInventoryError(
                f"cannot read the profile config for the port stamp ({config_path}): "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise PortInventoryError(
                f"the profile config ({config_path}) is not a mapping — refusing to "
                "merge the port inventory into a foreign document shape"
            )
        data = dict(raw)
        try:
            old_mode = os.stat(config_path).st_mode & 0o777
        except OSError:
            old_mode = mode

    changed: list[PortSurface] = []
    for surface in surfaces:
        if _set_nested(data, surface.config_keys, surface.port):
            changed.append(surface)
    summary = ", ".join(f"{s.role}={s.port}" for s in surfaces)

    if not changed:
        return [f"ports: inventory already stamped ({summary}) — {config_path}"]

    backup: Path | None = None
    if existed:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
        backup = config_path.with_name(f"{config_path.name}.bak-ports-{stamp}")
        _atomic_write(backup, config_path.read_bytes(), old_mode, finalize)

    # A FRESH stamp is installer-authored (the marker makes it provable
    # for the exact-inverse uninstall); a MERGE into an existing config
    # is mixed authorship — no marker, uninstall never auto-removes it.
    body = yaml.safe_dump(data, sort_keys=False, default_flow_style=False)
    payload = (f"{PORT_STAMP_MARKER}\n{body}" if not existed else body).encode("utf-8")
    _atomic_write(config_path, payload, mode, finalize)
    lines.append(
        f"ports: stamped {summary} -> {config_path} "
        f"({format(mode, '04o')}; changed: {', '.join(s.role for s in changed)})"
    )
    if backup is not None:
        lines.append(f"note: previous config preserved at {backup}")
    return lines


def _pure_stamp_anchor() -> tuple[PortSurface, ...]:
    """The deterministic reference inventory of a PURE stamp: the config
    SUB-MODELS' own field defaults (plain pydantic BaseModel
    constructions — code constants).

    Fix wave (ADR-0058 fix-11): the previous anchor constructed the full
    ``Settings()``, which OBSERVES the environment — ``VESMA_*`` env
    overrides and the CWD ``.env`` shaped the reference. Two uninstall
    runs from different shells could then disagree about the SAME file,
    and the validate↔mutate re-check (the TOCTOU gate) could flip on an
    env change alone. Code defaults cannot drift mid-run; a pure stamp
    is by definition what the installer writes on a DEFAULT config, so
    the defaults are exactly the right reference."""
    from vesma.config import ApiConfig, McpConfig, MeshConfig

    class _Defaults:
        """Duck-typed stand-in for ``Settings`` (the three sections the
        inventory reads), built from the sub-models' field defaults."""

        api = ApiConfig()
        mcp = McpConfig()
        mesh = MeshConfig()

    return inventory_ports(_Defaults())


def is_pure_port_stamp(path: Path) -> bool:
    """TRUE iff the config is provably installer-authored and untouched:
    the provenance marker as the first line AND the YAML body equal to
    the DEFAULT inventory shape (the deterministic code-defaults anchor —
    see :func:`_pure_stamp_anchor`), byte-for-byte semantics (any
    operator value, section or edit → False — the uninstall keeps the
    file under the loud foreign-content refusal).

    Fail-CLOSED (fix wave, ADR-0058 fix-11): an unreadable, unparsable
    or foreign-shaped file is never "pure"; and if building the
    reference shape itself raises (ValidationError/ValueError/
    PortInventoryError), the verdict is False — the conservative answer
    under the loud uninstall refusal, never a raw crash."""
    try:
        with path.open("r", encoding="utf-8") as handle:
            first_line = handle.readline()
        if first_line.rstrip("\n") != PORT_STAMP_MARKER:
            return False
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return False
    if not isinstance(data, dict):
        return False
    from pydantic import ValidationError

    try:
        return _stamp_shape(_pure_stamp_anchor()) == data
    except (ValidationError, ValueError, PortInventoryError):
        return False


def _stamp_shape(surfaces: tuple[PortSurface, ...]) -> dict[str, Any]:
    """The nested YAML mapping a stamp writes (used for the pure-stamp
    comparison and nothing else)."""
    shape: dict[str, Any] = {}
    for surface in surfaces:
        _set_nested(shape, surface.config_keys, surface.port)
    return shape


def _set_nested(data: dict[str, Any], keys: tuple[str, ...], value: int) -> bool:
    """Set one dotted config path; ``True`` when the value CHANGED.

    A non-mapping occupied by an intermediate key (``mesh: true`` under
    the ``mesh.tcp.port`` stamp) is a foreign document shape — refused,
    never silently replaced.
    """
    node = data
    for key in keys[:-1]:
        child = node.get(key)
        if child is None:
            child = {}
            node[key] = child
        elif not isinstance(child, dict):
            raise PortInventoryError(
                f"config path '{'.'.join(keys)}' crosses a non-mapping value at "
                f"'{key}' — refusing to merge the port inventory into a foreign "
                "document shape"
            )
        node = child
    last = keys[-1]
    if node.get(last) == value and isinstance(node.get(last), int):
        return False
    node[last] = value
    return True


def _atomic_write(
    target: Path, payload: bytes, mode: int, finalize: Callable[[Path], None] | None
) -> None:
    """mkstemp-same-dir → chmod → write → fsync → replace (the install.py
    atomic discipline); ``finalize`` rides AFTER the replace so ownership
    applies to the durable artifact."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp"
    )
    tmp = Path(tmp_name)
    try:
        os.chmod(tmp, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    if finalize is not None:
        finalize(target)


__all__ = [
    "PORT_STAMP_MARKER",
    "PortInventoryError",
    "PortSurface",
    "inventory_ports",
    "is_pure_port_stamp",
    "preflight_inventory",
    "stamp_ports",
]
