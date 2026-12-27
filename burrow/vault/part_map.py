"""Where the parts of one file lie, compact enough for a film with tens of thousands of parts."""

import bisect
import itertools
import struct
from array import array
from collections.abc import Mapping, Sequence
from typing import NamedTuple, Self

from ..messages import DamagedError

_SHA256_SIZE = 32


class Place(NamedTuple):
    """One part inside a pack of the repository."""

    pack: str
    offset: int
    length: int
    plain_length: int


class PartMap:
    def __init__(
        self,
        packs: list[str],
        pack_index: array,
        offset: array,
        length: array,
        plain_length: array,
        hashes: bytes,
    ) -> None:
        self.packs = packs
        self.pack_index = pack_index
        self.offset = offset
        self.length = length
        self.plain_length = plain_length
        self.hashes = hashes
        # Where each part begins in the file, and in a buffer that holds the locked parts in order.
        self.start = array("Q", itertools.accumulate(plain_length, initial=0))
        self.buffer_offset = array("Q", itertools.accumulate(length, initial=0))

    def __len__(self) -> int:
        return len(self.pack_index)

    @property
    def size(self) -> int:
        return self.start[-1]

    def part_at(self, position: int) -> int:
        return min(len(self) - 1, bisect.bisect_right(self.start, position) - 1)

    def hash_of(self, part: int) -> bytes:
        return self.hashes[_SHA256_SIZE * part : _SHA256_SIZE * (part + 1)]

    @classmethod
    def from_places(cls, part_ids: Sequence[str], places: Mapping[str, Place]) -> Self:
        packs: dict[str, int] = {}
        columns = [array("I") for _ in range(4)]
        for part_id in part_ids:
            pack, *numbers = places[part_id]
            row = (packs.setdefault(pack, len(packs)), *numbers)
            for column, value in zip(columns, row, strict=True):
                column.append(value)
        pack_index, offset, length, plain_length = columns
        hashes = bytes.fromhex("".join(part_ids))
        return cls(list(packs), pack_index, offset, length, plain_length, hashes)

    def to_bytes(self) -> bytes:
        columns = (self.pack_index, self.offset, self.length, self.plain_length)
        return b"".join(
            (
                struct.pack("<II", len(self.packs), len(self)),
                *map(bytes.fromhex, self.packs),
                *(column.tobytes() for column in columns),
                self.hashes,
            )
        )

    @classmethod
    def from_bytes(cls, data: bytes) -> Self:
        try:
            pack_count, part_count = struct.unpack_from("<II", data)
            position = 8
            packs = []
            for _ in range(pack_count):
                packs.append(data[position : position + _SHA256_SIZE].hex())
                position += _SHA256_SIZE
            columns = []
            for _ in range(4):
                column = array("I")
                column.frombytes(data[position : position + column.itemsize * part_count])
                position += column.itemsize * part_count
                columns.append(column)
            pack_index, offset, length, plain_length = columns
            return cls(packs, pack_index, offset, length, plain_length, data[position:])
        except (struct.error, ValueError) as error:
            raise DamagedError("map of parts") from error
