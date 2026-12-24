"""Find single-player saves on a player's machine, for `mcctl saves`.

Looks where the common launchers keep worlds on macOS, Windows and Linux,
reads each save's level.dat and says whether `mcctl push` would take it.
Pure filesystem: no network, no cluster.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from mcctl import nbt
from mcctl import push_format as PF

# Launchers that keep one game directory per instance: <root>/<instance>/<game dir>/saves.
# Prism/MultiMC: .minecraft or minecraft; GDLauncher (Carbon): instance; others: the instance itself.
_INSTANCE_GAME_DIRS = (".minecraft", "minecraft", "instance", "")

# Launchers with one folder per instance: (name, folder under the per-user data
# dir, instances folder inside it). The data dir is ~/Library/Application Support
# on macOS, %APPDATA% on Windows and $XDG_DATA_HOME on Linux.
_INSTANCE_LAUNCHERS = (
    ("Prism Launcher", "PrismLauncher", "instances"),
    ("Modrinth App", "ModrinthApp", "profiles"),
    ("Modrinth App", "com.modrinth.theseus", "profiles"),  # before 0.8
    ("ATLauncher", "ATLauncher", "instances"),
    ("GDLauncher", "gdlauncher_carbon/data", "instances"),
    ("GDLauncher (legacy)", "gdlauncher_next", "instances"),
    ("MultiMC", "multimc", "instances"),  # Linux packages; elsewhere it is portable
    ("PolyMC", "PolyMC", "instances"),
)


@dataclass(frozen=True)
class Location:
    """Where a launcher keeps saves. `instances` means `path` holds one
    instance per subfolder, each with its own saves/."""

    launcher: str
    path: Path
    instances: bool = False


@dataclass(frozen=True)
class Save:
    path: Path
    launcher: str
    level_name: str = ""
    mc_version: str = ""
    last_played: datetime | None = None
    size: int = 0
    files: int = 0
    problem: str | None = None  # why `mcctl push` would refuse it; None = pushable
    suggested_name: str = ""


def default_locations(
    platform: str | None = None, home: Path | None = None, env: Mapping[str, str] | None = None
) -> list[Location]:
    """Where the official launcher and the popular custom launchers keep saves."""
    platform = platform or sys.platform
    home = home or Path.home()
    env = os.environ if env is None else env

    if platform == "darwin":
        data = home / "Library" / "Application Support"
        official = [Location("Minecraft", data / "minecraft" / "saves")]
        curseforge = home / "Documents" / "curseforge"
        flatpaks: list[Location] = []
    elif platform.startswith(("win", "cygwin", "msys")):
        data = Path(env["APPDATA"]) if env.get("APPDATA") else home / "AppData" / "Roaming"
        official = [Location("Minecraft", data / ".minecraft" / "saves")]
        curseforge = home / "curseforge"
        flatpaks = []
    else:
        data = Path(env["XDG_DATA_HOME"]) if env.get("XDG_DATA_HOME") else home / ".local" / "share"
        app = home / ".var" / "app"
        official = [
            Location("Minecraft", home / ".minecraft" / "saves"),
            Location("Minecraft (Flatpak)", app / "com.mojang.Minecraft" / ".minecraft" / "saves"),
        ]
        curseforge = None
        flatpaks = [
            Location(
                "Prism Launcher (Flatpak)",
                app / "org.prismlauncher.PrismLauncher" / "data" / "PrismLauncher" / "instances",
                True,
            ),
            Location("ATLauncher (Flatpak)", app / "com.atlauncher.ATLauncher" / "data" / "instances", True),
        ]

    locations = official + [
        Location(name, data / folder / instances, True) for name, folder, instances in _INSTANCE_LAUNCHERS
    ]
    if curseforge:
        locations.append(Location("CurseForge", curseforge / "minecraft" / "Instances", True))
    return locations + flatpaks


def user_location(path: Path) -> Location:
    """A folder given on the command line: a save, a saves/ folder, a game
    directory, or a launcher's instances folder."""
    if (path / "saves").is_dir():
        path = path / "saves"
    flat = (path / "level.dat").is_file() or any((d / "level.dat").is_file() for d in _subdirs(path))
    return Location(str(path), path, instances=not flat)


def save_dirs(loc: Location) -> Iterable[Path]:
    """Every folder under a location that looks like a save (has level.dat)."""
    if (loc.path / "level.dat").is_file():
        yield loc.path
        return
    if loc.instances:
        roots = []
        for inst in _subdirs(loc.path):
            for game in _INSTANCE_GAME_DIRS:
                if (inst / game / "saves").is_dir():
                    roots.append(inst / game / "saves")
                    break
    else:
        roots = [loc.path]
    for root in roots:
        for d in _subdirs(root):
            if (d / "level.dat").is_file():
                yield d


def _subdirs(path: Path) -> list[Path]:
    try:
        return sorted(p for p in path.iterdir() if p.is_dir() and not p.name.startswith("."))
    except OSError:
        return []


def _usage(save: Path) -> tuple[int, int]:
    size = files = 0
    for dirpath, _dirs, filenames in os.walk(save):
        for name in filenames:
            try:
                st = os.lstat(os.path.join(dirpath, name))
            except OSError:
                continue
            files += 1
            size += st.st_size
    return size, files


def _last_played(raw: bytes) -> datetime | None:
    try:
        data = nbt.load_gzip(raw).get("Data")
    except nbt.NBTError:
        return None
    ms = data.get("LastPlayed") if isinstance(data, dict) else None
    if not isinstance(ms, int) or ms <= 0:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def inspect(path: Path, launcher: str) -> Save:
    """Read a save and decide whether `mcctl push` would accept it."""
    size, files = _usage(path)
    try:
        info = PF.inspect_save(path)
    except PF.FormatError as exc:
        return Save(path, launcher, size=size, files=files, problem=str(exc))
    except OSError as exc:
        return Save(path, launcher, size=size, files=files, problem=f"unreadable: {exc}")
    try:
        mtime = datetime.fromtimestamp((path / "level.dat").stat().st_mtime, timezone.utc)
        last = _last_played((path / "level.dat").read_bytes()) or mtime
    except OSError:
        last = None

    problem = None
    if info.modded:
        problem = "played with mods (only vanilla worlds can be pushed)"
    elif files > PF.MAX_FILES or size > PF.MAX_UNPACKED:
        problem = f"too large ({files} files, {size >> 20} MiB)"
    elif PF.session_locked(path):
        problem = "open in Minecraft: quit to the title screen first"
    return Save(
        path,
        launcher,
        level_name=info.level_name,
        mc_version=info.mc_version,
        last_played=last,
        size=size,
        files=files,
        problem=problem,
    )


def scan(locations: Iterable[Location]) -> list[Save]:
    """Every save in the locations, most recently played first, each with a
    distinct suggested server name."""
    seen: set[Path] = set()
    found: list[Save] = []
    for loc in locations:
        for path in save_dirs(loc):
            key = path.resolve()
            if key in seen:
                continue
            seen.add(key)
            found.append(inspect(path, loc.launcher))
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    found.sort(key=lambda s: s.last_played or epoch, reverse=True)

    taken: set[str] = set()
    named = []
    for s in found:
        base = PF.slug(s.path.name)
        name, n = base, 2
        while name in taken:
            suffix = f"-{n}"
            name = base[: 50 - len(suffix)].rstrip("-") + suffix
            n += 1
        taken.add(name)
        named.append(Save(**{**s.__dict__, "suggested_name": name}))
    return named


def push_command(save: Save, platform: str | None = None) -> str:
    """The `mcctl push` line for a save, quoted for the player's shell."""
    args = ["mcctl", "push", str(save.path), "--name", save.suggested_name]
    if (platform or sys.platform).startswith("win"):
        return subprocess.list2cmdline(args)
    return shlex.join(args)
