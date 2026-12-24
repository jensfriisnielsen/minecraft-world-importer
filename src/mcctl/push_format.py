"""The `mcctl push` format, v1: what a player uploads and what the server accepts.

Pure (no network, no cluster) and shared by both sides, so the client packs
exactly what the importer verifies.

An upload is two objects under incoming/ in the bucket:

  incoming/<id>.tar.gz  one top-level `world/` directory: the save folder
                        (level.dat and the overworld's region/ folder: at the
                        top before 26.x, under dimensions/minecraft/overworld/
                        since), regular files and dirs only
  incoming/<id>.json    the manifest below; uploaded last, so its presence
                        means the archive is complete
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
import tarfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from mcctl import nbt
from mcctl.settings import SettingsError, validate_world_name

FORMAT = "mcctl-push/1"
ROOT = "world"
INCOMING = "incoming/"

MAX_UNPACKED = 8 << 30  # bytes, summed over all files
MAX_FILES = 200_000
MAX_LEVEL_DAT = 16 << 20
MAX_MANIFEST = 64 << 10
MAX_AGE = timedelta(days=7)
CLOCK_SKEW = timedelta(days=1)

# Where a save keeps the overworld's chunks: the 26.x layout, then the classic one.
REGION_DIRS = (PurePosixPath("dimensions/minecraft/overworld/region"), PurePosixPath("region"))
# Since 26.x the seed lives here instead of in level.dat's WorldGenSettings.
WORLD_GEN = PurePosixPath("data/minecraft/world_gen_settings.dat")

# Minecraft's lock file: held while the world is open, meaningless elsewhere.
SKIP = frozenset({"session.lock"})

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,99}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")

_FIELDS: dict[str, type | tuple[type, ...]] = {
    "format": str,
    "id": str,
    "name": str,
    "level_name": str,
    "mc_version": str,
    "data_version": int,
    "modded": bool,
    "size": int,
    "sha256": str,
    "files": int,
    "created": str,
    "client": str,
}


class FormatError(SettingsError):
    """The upload is not a valid `mcctl push` world; the message says why."""


@dataclass(frozen=True)
class SaveInfo:
    level_name: str
    mc_version: str
    data_version: int
    modded: bool
    seed: str | None = None


# --- level.dat ---------------------------------------------------------------


def parse_world_gen_seed(raw: bytes | None) -> str | None:
    """The seed from a 26.x data/minecraft/world_gen_settings.dat, if readable."""
    if raw is None:
        return None
    try:
        data = nbt.load_gzip(raw).get("data")
    except nbt.NBTError:
        return None
    seed = data.get("seed") if isinstance(data, dict) else None
    return str(seed) if isinstance(seed, int) else None


def parse_level_dat(raw: bytes, world_gen: bytes | None = None) -> SaveInfo:
    try:
        root = nbt.load_gzip(raw)
    except nbt.NBTError as exc:
        raise FormatError(f"level.dat is not valid: {exc}") from exc
    data = root.get("Data")
    if not isinstance(data, dict):
        raise FormatError("level.dat has no Data compound")
    version = data.get("Version")
    if not isinstance(version, dict) or not isinstance(version.get("Name"), str):
        raise FormatError("level.dat has no Version (worlds older than 1.9 are not supported)")
    data_version = data.get("DataVersion")
    if not isinstance(data_version, int):
        raise FormatError("level.dat has no DataVersion")
    gen = data.get("WorldGenSettings")
    seed = gen.get("seed") if isinstance(gen, dict) else data.get("RandomSeed")
    return SaveInfo(
        level_name=str(data.get("LevelName") or ""),
        mc_version=version["Name"],
        data_version=data_version,
        modded=bool(data.get("WasModded", 0)),
        seed=str(seed) if isinstance(seed, int) else parse_world_gen_seed(world_gen),
    )


def _small_file(path: Path) -> bytes | None:
    if not path.is_file():
        return None
    if path.stat().st_size > MAX_LEVEL_DAT:
        raise FormatError(f"{path.name} is unreasonably large")
    return path.read_bytes()


# --- client side -------------------------------------------------------------


def inspect_save(save: Path) -> SaveInfo:
    """Check a local save folder and read its level.dat."""
    if not save.is_dir():
        raise FormatError(f"{save} is not a directory")
    level = save / "level.dat"
    if not level.is_file():
        raise FormatError(f"{save} has no level.dat: is it a Minecraft save folder?")
    if not any((save / r).is_dir() for r in REGION_DIRS):
        raise FormatError(f"{save} has no region/ folder: open the world once in Minecraft first")
    return parse_level_dat(_small_file(level), _small_file(save / WORLD_GEN))


def session_locked(save: Path) -> bool:
    """True if Minecraft (or anything) holds the world's session.lock."""
    try:
        import fcntl
    except ImportError:  # Windows: no POSIX locks to probe
        return False
    lock = save / "session.lock"
    if not lock.is_file():
        return False
    try:
        with open(lock, "rb+") as fh:
            fcntl.lockf(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.lockf(fh, fcntl.LOCK_UN)
    except OSError:
        return True
    return False


def slug(name: str) -> str:
    """A save folder's name -> a valid world name ("My World!" -> "my-world")."""
    out = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:50].strip("-")
    return out or "world"


def new_id(name: str, now: datetime) -> str:
    return f"{name}-{now.strftime('%Y%m%dt%H%M%Sz')}-{secrets.token_hex(3)}"


def keys(upload_id: str) -> tuple[str, str]:
    """(archive key, manifest key) of an upload."""
    return f"{INCOMING}{upload_id}.tar.gz", f"{INCOMING}{upload_id}.json"


def _tarinfo(tar: tarfile.TarFile, path: Path, arcname: str) -> tarfile.TarInfo:
    ti = tar.gettarinfo(str(path), arcname)
    ti.uid = ti.gid = 0
    ti.uname = ti.gname = ""
    ti.mode = 0o755 if ti.isdir() else 0o644
    return ti


def pack(save: Path, out: Path, name: str, info: SaveInfo, client: str, now: datetime | None = None) -> dict[str, Any]:
    """Write the archive to `out` and return its manifest."""
    validate_world_name(name)
    now = now or datetime.now(timezone.utc)
    files = unpacked = 0
    with tarfile.open(out, "w:gz", format=tarfile.PAX_FORMAT) as tar:
        tar.addfile(_tarinfo(tar, save, ROOT))
        for dirpath, dirnames, filenames in os.walk(save):
            dirnames.sort()
            base = Path(dirpath)
            rel_dir = base.relative_to(save)
            for entry in sorted(dirnames) + sorted(filenames):
                path = base / entry
                if rel_dir == Path(".") and entry in SKIP:
                    continue
                st = path.lstat()
                if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
                    continue  # symlinks, sockets, ...: never part of a world
                arcname = str(PurePosixPath(ROOT, *rel_dir.parts, entry))
                ti = _tarinfo(tar, path, arcname)
                if ti.isfile():
                    files += 1
                    unpacked += ti.size
                    with open(path, "rb") as fh:
                        tar.addfile(ti, fh)
                else:
                    tar.addfile(ti)
    if files > MAX_FILES or unpacked > MAX_UNPACKED:
        raise FormatError(
            f"the world is too large ({files} files, {unpacked >> 20} MiB); "
            f"the limit is {MAX_FILES} files and {MAX_UNPACKED >> 30} GiB"
        )
    return {
        "format": FORMAT,
        "id": new_id(name, now),
        "name": name,
        "level_name": info.level_name,
        "mc_version": info.mc_version,
        "data_version": info.data_version,
        "modded": info.modded,
        "size": out.stat().st_size,
        "sha256": sha256_file(out),
        "files": files,
        "created": now.isoformat(timespec="seconds"),
        "client": client,
    }


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def manifest_bytes(manifest: dict[str, Any]) -> bytes:
    return (json.dumps(manifest, sort_keys=True, indent=2) + "\n").encode()


# --- server side -------------------------------------------------------------


def verify_manifest(raw: bytes, now: datetime | None = None) -> dict[str, Any]:
    """Parse and check a manifest; raises FormatError."""
    now = now or datetime.now(timezone.utc)
    if len(raw) > MAX_MANIFEST:
        raise FormatError("manifest too large")
    try:
        manifest = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FormatError(f"manifest is not JSON: {exc}") from exc
    if not isinstance(manifest, dict):
        raise FormatError("manifest is not a JSON object")
    if manifest.get("format") != FORMAT:
        raise FormatError(f"unknown format {manifest.get('format')!r} (expected {FORMAT})")
    for key, typ in _FIELDS.items():
        value = manifest.get(key)
        # bool is an int in Python; keep the two apart.
        if not isinstance(value, typ) or (typ is int and isinstance(value, bool)):
            raise FormatError(f"manifest field {key!r} is missing or not a {typ.__name__}")
    try:
        validate_world_name(manifest["name"])
    except SettingsError as exc:
        raise FormatError(str(exc)) from None
    if not _ID_RE.match(manifest["id"]) or not manifest["id"].startswith(manifest["name"] + "-"):
        raise FormatError(f"bad upload id {manifest['id']!r}")
    if not _SHA_RE.match(manifest["sha256"]):
        raise FormatError("manifest sha256 is not a hex digest")
    if not 0 < manifest["size"] <= MAX_UNPACKED:
        raise FormatError("manifest size out of range")
    try:
        created = datetime.fromisoformat(manifest["created"])
    except ValueError as exc:
        raise FormatError("manifest 'created' is not an ISO timestamp") from exc
    if created.tzinfo is None:
        raise FormatError("manifest 'created' has no time zone")
    if created > now + CLOCK_SKEW:
        raise FormatError("manifest 'created' is in the future")
    if now - created > MAX_AGE:
        raise FormatError(f"upload is older than {MAX_AGE.days} days")
    return manifest


def _member_path(name: str) -> PurePosixPath:
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or "" in path.parts:
        raise FormatError(f"unsafe path in archive: {name!r}")
    if path.parts[0] != ROOT:
        raise FormatError(f"archive entry outside {ROOT}/: {name!r}")
    return path


def verify_archive(path: Path, manifest: dict[str, Any]) -> SaveInfo:
    """Check a downloaded archive against its manifest and the format rules."""
    if path.stat().st_size != manifest["size"]:
        raise FormatError("archive size does not match the manifest")
    if sha256_file(path) != manifest["sha256"]:
        raise FormatError("archive sha256 does not match the manifest")

    files = unpacked = 0
    level_raw: bytes | None = None
    world_gen_raw: bytes | None = None
    has_region = False
    regions = [PurePosixPath(ROOT, r).parts for r in REGION_DIRS]
    seen: set[str] = set()
    try:
        with tarfile.open(path, "r:gz") as tar:
            for member in tar:
                p = _member_path(member.name)
                key = str(p)
                if key in seen:
                    raise FormatError(f"duplicate archive entry {key!r}")
                seen.add(key)
                has_region |= any(p.parts[: len(r)] == r for r in regions)
                if member.isdir():
                    continue
                if not member.isfile():
                    raise FormatError(f"archive entry {key!r} is not a regular file or directory")
                files += 1
                unpacked += member.size
                if files > MAX_FILES or unpacked > MAX_UNPACKED:
                    raise FormatError("archive exceeds the size or file-count limit")
                if p in (PurePosixPath(ROOT, "level.dat"), PurePosixPath(ROOT, WORLD_GEN)):
                    if member.size > MAX_LEVEL_DAT:
                        raise FormatError(f"{p.name} is unreasonably large")
                    fh = tar.extractfile(member)
                    raw = fh.read() if fh else None
                    if p.name == "level.dat":
                        level_raw = raw
                    else:
                        world_gen_raw = raw
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise FormatError(f"archive is not a valid tar.gz: {exc}") from exc

    if level_raw is None:
        raise FormatError(f"archive has no {ROOT}/level.dat")
    if not has_region:
        raise FormatError(f"archive has no {ROOT}/region/")
    if files != manifest["files"]:
        raise FormatError("file count does not match the manifest")
    info = parse_level_dat(level_raw, world_gen_raw)
    if info.mc_version != manifest["mc_version"] or info.data_version != manifest["data_version"]:
        raise FormatError(
            f"level.dat says {info.mc_version} (data {info.data_version}), "
            f"the manifest says {manifest['mc_version']} (data {manifest['data_version']})"
        )
    if info.modded:
        raise FormatError("the world was played with mods; only vanilla worlds can be imported")
    return info
