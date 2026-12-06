"""Validated Grim Dawn XOR stream reader and defensive block traversal."""

import struct


MASK = 0xFFFFFFFF
XOR_KEY = 0x55555555
TABLE_PRIME = 39916801
GDC_MAGIC = 0x58434447  # "GDCX"


class ParseError(Exception):
    pass


class UnsupportedVersion(ParseError):
    def __init__(self, section, got, expected):
        super().__init__(f"{section}: unsupported block version {got} "
                         f"(expected {expected}); section skipped")
        self.section = section


class CryptoReader:
    """Sequential reader over an encrypted Grim Dawn byte stream.

    Every raw byte consumed affects the state. Block sizes are read without
    transforming it, and each block ends with an unencrypted replacement
    state. Those two exceptions are why a conventional decrypt-then-parse
    approach is unsafe.
    """

    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0
        self.key = 0
        self.table = [0] * 256

    def read_key(self):
        seed = struct.unpack("<I", self._take(4))[0]
        key = seed ^ XOR_KEY
        self.key = key
        for i in range(256):
            key = ((key >> 1) | (key << 31)) & MASK
            key = (key * TABLE_PRIME) & MASK
            self.table[i] = key

    def _update_key(self, raw: bytes):
        for byte in raw:
            self.key ^= self.table[byte]

    def _take(self, size: int) -> bytes:
        if size < 0:
            raise ParseError("negative read")
        if self.pos + size > len(self.data):
            raise ParseError(f"unexpected end of file at offset {self.pos}")
        raw = self.data[self.pos:self.pos + size]
        self.pos += size
        return raw

    def u32(self, update=True) -> int:
        raw = self._take(4)
        value = struct.unpack("<I", raw)[0] ^ self.key
        if update:
            self._update_key(raw)
        return value

    def next_u32(self) -> int:
        """Read an encrypted word without transforming state (block size)."""
        return self.u32(update=False)

    def read_state(self) -> int:
        """Consume an unencrypted state word and install it as the key."""
        state = struct.unpack("<I", self._take(4))[0]
        self.key = state
        return state

    def i32(self) -> int:
        value = self.u32()
        return value - 0x100000000 if value & 0x80000000 else value

    def u16(self) -> int:
        raw = self._take(2)
        value = struct.unpack("<H", raw)[0] ^ (self.key & 0xFFFF)
        self._update_key(raw)
        return value

    def u8(self) -> int:
        raw = self._take(1)
        value = raw[0] ^ (self.key & 0xFF)
        self._update_key(raw)
        return value

    def f32(self) -> float:
        return struct.unpack("<f", struct.pack("<I", self.u32()))[0]

    def decrypt_bytes(self, size: int) -> bytes:
        raw = self._take(size)
        out = bytearray(size)
        key = self.key
        for i, byte in enumerate(raw):
            out[i] = byte ^ (key & 0xFF)
            key ^= self.table[byte]
        self.key = key
        return bytes(out)

    def skip(self, size: int):
        self._update_key(self._take(size))

    def string(self) -> str:
        size = self.u32()
        if size > 1 << 20:
            raise ParseError(f"implausible string length {size} at {self.pos}")
        return self.decrypt_bytes(size).decode("latin-1") if size else ""

    def wstring(self) -> str:
        size = self.u32()
        if size > 1 << 20:
            raise ParseError(f"implausible wstring length {size} at {self.pos}")
        return (self.decrypt_bytes(size * 2).decode("utf-16-le", "replace")
                if size else "")

    def block_start(self):
        block_id = self.u32()
        length = self.next_u32()
        end = self.pos + length
        if end > len(self.data):
            raise ParseError(f"block {block_id} declares {length} bytes, "
                             f"overruns file at {self.pos}")
        return block_id, end

    def block_end(self, end: int, name: str, warnings: list):
        if self.pos < end:
            warnings.append(
                f"{name}: {end - self.pos} trailing byte(s) skipped "
                f"(block layout newer than parser)")
            self.skip(end - self.pos)
        elif self.pos > end:
            warnings.append(
                f"{name}: overran declared block by {self.pos - end} byte(s); "
                f"later sections may be misaligned")
        if self.pos + 4 <= len(self.data):
            calculated = self.key
            stored = self.read_state()
            if stored != calculated:
                warnings.append(
                    f"{name}: encryption state mismatch "
                    f"(calculated 0x{calculated:08x}, stored 0x{stored:08x})")
