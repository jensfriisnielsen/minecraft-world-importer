"""A small reader for Minecraft's NBT format (enough for level.dat).

Pure and bounded: it reads untrusted uploads on the server, so every length is
checked against the remaining input and nesting is limited.
"""

from __future__ import annotations

import gzip
import io
import struct
from typing import Any

MAX_DEPTH = 64
MAX_UNCOMPRESSED = 32 << 20  # level.dat is a few KiB; refuse anything absurd

END, BYTE, SHORT, INT, LONG, FLOAT, DOUBLE, BYTE_ARRAY, STRING, LIST, COMPOUND, INT_ARRAY, LONG_ARRAY = range(13)

_SCALARS = {
    BYTE: struct.Struct(">b"),
    SHORT: struct.Struct(">h"),
    INT: struct.Struct(">i"),
    LONG: struct.Struct(">q"),
    FLOAT: struct.Struct(">f"),
    DOUBLE: struct.Struct(">d"),
}
_ARRAYS = {BYTE_ARRAY: 1, INT_ARRAY: 4, LONG_ARRAY: 8}


class NBTError(ValueError):
    """The input is not valid NBT."""


class _Reader:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0

    def take(self, n: int) -> bytes:
        if n < 0 or self.pos + n > len(self.data):
            raise NBTError("truncated NBT data")
        out = self.data[self.pos : self.pos + n]
        self.pos += n
        return out

    def unpack(self, fmt: struct.Struct) -> Any:
        return fmt.unpack(self.take(fmt.size))[0]

    def string(self) -> str:
        length = self.unpack(struct.Struct(">H"))
        # Java's "modified UTF-8" is plain UTF-8 for everything level.dat holds.
        return self.take(length).decode("utf-8", errors="replace")

    def payload(self, tag: int, depth: int) -> Any:
        if depth > MAX_DEPTH:
            raise NBTError("NBT nested too deeply")
        if tag in _SCALARS:
            return self.unpack(_SCALARS[tag])
        if tag == STRING:
            return self.string()
        if tag in _ARRAYS:
            count = self.unpack(_SCALARS[INT])
            width = _ARRAYS[tag]
            raw = self.take(count * width)
            if tag == BYTE_ARRAY:
                return raw
            return list(struct.unpack(f">{count}{'i' if width == 4 else 'q'}", raw))
        if tag == LIST:
            item = self.unpack(_SCALARS[BYTE])
            count = self.unpack(_SCALARS[INT])
            if count <= 0:
                return []
            if item == END or item not in range(1, 13):
                raise NBTError(f"bad list element tag {item}")
            # Every element takes at least one byte, so this bounds the loop.
            if count > len(self.data) - self.pos:
                raise NBTError("truncated NBT list")
            return [self.payload(item, depth + 1) for _ in range(count)]
        if tag == COMPOUND:
            out: dict[str, Any] = {}
            while True:
                child = self.unpack(_SCALARS[BYTE])
                if child == END:
                    return out
                if child not in range(1, 13):
                    raise NBTError(f"bad tag {child}")
                name = self.string()
                out[name] = self.payload(child, depth + 1)
        raise NBTError(f"bad tag {tag}")


def loads(data: bytes) -> dict[str, Any]:
    """Uncompressed NBT whose root is a compound -> that compound."""
    reader = _Reader(data)
    tag = reader.unpack(_SCALARS[BYTE])
    if tag != COMPOUND:
        raise NBTError("NBT root is not a compound")
    reader.string()  # root name, usually empty
    return reader.payload(COMPOUND, 0)


def load_gzip(data: bytes) -> dict[str, Any]:
    """gzip-compressed NBT (level.dat) -> root compound."""
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as fh:
            raw = fh.read(MAX_UNCOMPRESSED + 1)
    except (OSError, EOFError) as exc:
        raise NBTError(f"not gzip-compressed NBT: {exc}") from exc
    if len(raw) > MAX_UNCOMPRESSED:
        raise NBTError("NBT data too large")
    return loads(raw)
