"""Shared test doubles (tests/ is on sys.path under pytest's prepend mode)."""

import gzip
import struct

from mcctl import java as J

# What Mojang's metadata says (checked against piston-meta, Dec 2026).
MOJANG = {"26.4.1": 25, "1.21.11": 21, "1.21.4": 21, "1.20.4": 17, "1.17.1": 16, "1.16.5": 8}


def fake_fetch(calls=None):
    def fetch(url):
        if calls is not None:
            calls.append(url)
        if url == J.MANIFEST_URL:
            return {
                "latest": {"release": "26.4.1", "snapshot": "26.4.1"},
                "versions": [{"id": v, "url": f"https://meta/{v}.json"} for v in MOJANG],
            }
        vid = url.rsplit("/", 1)[1].removesuffix(".json")
        return {"javaVersion": {"majorVersion": MOJANG[vid]}}

    return fetch


def offline(url):
    raise OSError("no network")


# --- push / import doubles ----------------------------------------------------



def _nbt_payload(value):
    """Python value -> (tag, payload bytes). Ints are INT unless wrapped."""
    if isinstance(value, Byte):
        return 1, struct.pack(">b", value.v)
    if isinstance(value, Long):
        return 4, struct.pack(">q", value.v)
    if isinstance(value, bool):
        return 1, struct.pack(">b", int(value))
    if isinstance(value, int):
        return 3, struct.pack(">i", value)
    if isinstance(value, str):
        raw = value.encode()
        return 8, struct.pack(">H", len(raw)) + raw
    if isinstance(value, list):
        if not value:
            return 9, struct.pack(">bi", 0, 0)
        tags, payloads = zip(*(_nbt_payload(v) for v in value))
        return 9, struct.pack(">bi", tags[0], len(value)) + b"".join(payloads)
    if isinstance(value, dict):
        out = b""
        for name, v in value.items():
            tag, payload = _nbt_payload(v)
            raw = name.encode()
            out += struct.pack(">bH", tag, len(raw)) + raw + payload
        return 10, out + b"\x00"
    raise TypeError(value)


class Byte:
    def __init__(self, v):
        self.v = v


class Long:
    def __init__(self, v):
        self.v = v


def nbt_bytes(root: dict) -> bytes:
    _, payload = _nbt_payload(root)
    return b"\x0a\x00\x00" + payload


def level_dat(
    version="1.21.11",
    data_version=4671,
    name="My World",
    modded=False,
    seed=12345,
    last_played=None,
    layout="classic",
) -> bytes:
    data = {
        "LevelName": name,
        "DataVersion": data_version,
        "Version": {"Name": version, "Id": data_version, "Snapshot": Byte(0)},
        "WasModded": Byte(int(modded)),
        "ServerBrands": ["vanilla"],
    }
    if layout == "classic":  # 26.x moved it to data/minecraft/world_gen_settings.dat
        data["WorldGenSettings"] = {"seed": Long(seed), "dimensions": {}}
    if last_played is not None:
        data["LastPlayed"] = Long(last_played)
    return gzip.compress(nbt_bytes({"Data": data}))


def world_gen_settings(seed=12345, data_version=5141) -> bytes:
    """data/minecraft/world_gen_settings.dat of a 26.x save."""
    data = {"bonus_chest": Byte(0), "generate_structures": Byte(1), "seed": Long(seed), "dimensions": {}}
    return gzip.compress(nbt_bytes({"DataVersion": data_version, "data": data}))


def make_save(root, layout="classic", **kwargs):
    """A minimal save folder with level.dat, the overworld's region files,
    player data and session.lock. layout="26" is the 26.x layout: regions under
    dimensions/minecraft/overworld/, the seed in data/minecraft/world_gen_settings.dat."""
    root.mkdir(parents=True)
    (root / "level.dat").write_bytes(level_dat(layout=layout, **kwargs))
    if layout == "26":
        region = root / "dimensions" / "minecraft" / "overworld" / "region"
        gen = root / "data" / "minecraft"
        gen.mkdir(parents=True)
        (gen / "world_gen_settings.dat").write_bytes(world_gen_settings(kwargs.get("seed", 12345)))
        players = root / "players" / "data"
    else:
        region = root / "region"
        players = root / "playerdata"
    region.mkdir(parents=True)
    (region / "r.0.0.mca").write_bytes(b"\0" * 8192)
    players.mkdir(parents=True)
    (players / "uuid.dat").write_bytes(b"player")
    (root / "session.lock").write_bytes(b"\xe2\x98\x83")
    return root


class FakeStore:
    """In-memory S3 bucket."""

    def __init__(self, objects=None):
        self.objects = {} if objects is None else objects
        self.deleted = []

    @classmethod
    def shared(cls, objects):
        return lambda token: cls(objects)

    def put_file(self, key, path):
        self.objects[key] = path.read_bytes()

    def put_bytes(self, key, data):
        self.objects[key] = data

    def get_bytes(self, key, max_bytes):
        from mcctl.store import StoreError

        if key not in self.objects:
            raise StoreError(f"read {key}: NoSuchKey", "NoSuchKey")
        return self.objects[key]

    def download(self, key, path, max_bytes):
        path.write_bytes(self.get_bytes(key, max_bytes))

    def list(self, prefix):
        return sorted(k for k in self.objects if k.startswith(prefix))

    def delete(self, key):
        self.deleted.append(key)
        self.objects.pop(key, None)

    def presign_get(self, key, expires):
        return f"https://s3.example/{key}?sig=x"
