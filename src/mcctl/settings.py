"""Pure rules for worlds and settings: no cluster access, unit-tested."""

from __future__ import annotations

import random
import re
from collections.abc import Iterable, Mapping

WORLD_PREFIX = "mc-world-"
# The active world's name in the ConfigMaps / container env. Not `WORLD`:
# itzg uses that to copy or download a world and aborts if the source is missing.
WORLD_KEY = "MC_WORLD"
TYPES = ("VANILLA", "PAPER", "FABRIC")

# Java major versions itzg publishes as `itzg/minecraft-server:javaN`.
JAVA_TAGS = (8, 11, 16, 17, 21, 25)
# Per-world override of the automatically chosen Java (see mcctl.java).
JAVA_KEY = "MC_JAVA"

# Fixed by the manifests or the secret, or derived from the world name.
RESERVED_KEYS = frozenset(
    {WORLD_KEY, "WORLD", "LEVEL", "EULA", "ENABLE_RCON", "RCON_PASSWORD"}
)
# Pinned per world so a change of the Nix defaults never moves an existing world.
PINNED_KEYS = frozenset({"TYPE", "VERSION"})

_WORLD_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_VERSION_RE = re.compile(r"^\d+(\.\d+)+$")


class SettingsError(Exception):
    """A request that violates the rules; the message is shown to the user."""


def world_cm(world: str) -> str:
    return WORLD_PREFIX + world


def validate_world_name(name: str) -> str:
    # Names a ConfigMap and a directory on the PVC, so keep it a DNS label.
    if len(name) > 50 or not _WORLD_RE.match(name):
        raise SettingsError(
            f"invalid world name {name!r}: lowercase letters, digits and '-' (max 50)"
        )
    return name


def validate_key(key: str) -> str:
    if not _KEY_RE.match(key):
        raise SettingsError(f"{key!r} is not an itzg setting (UPPER_SNAKE expected)")
    if key in RESERVED_KEYS:
        raise SettingsError(
            f"{key} cannot be set per world "
            "(it is fixed by the manifests or derived from the world name)"
        )
    return key


def normalize_type(value: str) -> str:
    upper = value.upper()
    if upper not in TYPES:
        raise SettingsError(f"TYPE must be one of: {', '.join(TYPES)}")
    return upper


def parse_assignments(items: Iterable[str]) -> dict[str, str]:
    """KEY=VALUE arguments -> dict (values may contain '=' and spaces)."""
    out: dict[str, str] = {}
    for item in items:
        key, sep, value = item.partition("=")
        if not sep:
            raise SettingsError(f"{item!r} is not KEY=VALUE")
        validate_key(key)
        if key == "TYPE":
            value = normalize_type(value)
        elif key == JAVA_KEY and (not value.isdigit() or int(value) not in JAVA_TAGS):
            raise SettingsError(
                f"{JAVA_KEY} must be one of {', '.join(map(str, JAVA_TAGS))}"
            )
        out[key] = value
    return out


def parse_version(value: str | None) -> tuple[int, ...] | None:
    if not value or not _VERSION_RE.match(value):
        return None
    return tuple(int(part) for part in value.split("."))


def is_downgrade(old: str | None, new: str | None) -> bool:
    old_v, new_v = parse_version(old), parse_version(new)
    return old_v is not None and new_v is not None and new_v < old_v


def effective(
    defaults: Mapping[str, str], overrides: Mapping[str, str], world: str
) -> dict[str, str]:
    """What the server container sees: defaults, then the world, then its name."""
    merged = {**defaults, **overrides, WORLD_KEY: world}
    # A legacy WORLD key (pre-MC_WORLD ConfigMaps) is pinned empty by the
    # manifests, so it never reaches the server.
    merged.pop("WORLD", None)
    return dict(sorted(merged.items()))


def check_change(
    world: str, current: Mapping[str, str], changes: Mapping[str, str], force: bool
) -> list[str]:
    """Validate changes against a world's effective settings.

    Returns warnings; raises SettingsError for changes that need --force.
    """
    warnings: list[str] = []
    old_type, new_type = current.get("TYPE"), changes.get("TYPE")
    if new_type and old_type and new_type != old_type:
        warnings.append(
            f"changing TYPE {old_type} -> {new_type} for {world!r}; "
            "mods/plugins are not converted"
        )

    old_version, new_version = current.get("VERSION"), changes.get("VERSION")
    if new_version and is_downgrade(old_version, new_version):
        if not force:
            raise SettingsError(
                f"VERSION {old_version} -> {new_version} is a downgrade, which can "
                f"corrupt {world!r}. Re-run with --force if you really mean it."
            )
        warnings.append(f"downgrading {world!r} from {old_version} to {new_version}")
    if new_version in ("LATEST", "SNAPSHOT"):
        warnings.append(
            f"VERSION={new_version} upgrades {world!r} on every restart "
            "and cannot be undone"
        )
    return warnings


def check_unset(world: str, keys: Iterable[str], force: bool) -> None:
    for key in keys:
        validate_key(key)
        if key in PINNED_KEYS and not force:
            raise SettingsError(
                f"unsetting {key} would let a Nix change upgrade {world!r}; "
                "use 'mcctl set' or --force"
            )


def new_world_settings(
    defaults: Mapping[str, str],
    type_: str | None,
    version: str | None,
    seed: str | None,
    extra: Mapping[str, str],
) -> dict[str, str]:
    """Overrides for a new world, with TYPE, VERSION and SEED pinned.

    The seed is pinned too: the defaults carry the original world's seed.
    """
    pinned = {
        "TYPE": normalize_type(type_ or defaults.get("TYPE") or "VANILLA"),
        "VERSION": version or defaults.get("VERSION") or "",
        "SEED": seed or str(random.randrange(1, 2**45)),
    }
    if not pinned["VERSION"]:
        raise SettingsError("no VERSION given and none in minecraft-defaults")
    return dict(sorted({**pinned, **extra}.items()))
