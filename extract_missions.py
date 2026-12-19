"""Extract camp dispatch missions from Crimson Desert's game archives.

Copy these folders from the game install into ``game_data/`` (or pass ``--game-dir``):

- ``0008`` - static game tables: dispatches, items, rewards, map entries
- ``0020`` - English text

Then run:

    uv run extract_missions.py

This replaces the ``missions:`` section of ``missions.yaml`` with every dispatch that has a
guaranteed camp-resource reward. Everything above that section, including rules and comments,
is kept exactly as it is. Each mission keeps its ``available`` flag from the existing file,
matched by name; missions new to the file start unavailable.

How the data fits together:

    factionnode (one row per map location)
      -> knowledge key   -> knowledgeinfo row name -> English place name
      -> dispatch records: operation group, comrades, costs, drop sets, category
           -> localstringinfo -> English subtitle, such as "Apple Harvesting"
           -> dropsetinfo -> items and quantities
                 -> iteminfo (Money_Camp_* items are the camp resources)

The archive formats follow these open-source tools:

- https://github.com/bbfox0703/crimson-rs (archives, encryption, text, table indexes)
- https://github.com/lazorr410/crimson-desert-unpacker
- https://github.com/MrIkso/CrimsonDesertTools

Every structure is validated as it is read. When a game update changes a format, the script
stops with a message naming what changed instead of exporting wrong numbers.
"""

import argparse
import json
import re
import struct
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

import lz4.block
import yaml
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms

ROOT = Path(__file__).resolve().parent

GAME_TABLES_GROUP = "0008"
ENGLISH_TEXT_GROUP = "0020"
GAME_TABLES_DIRECTORY = "gamedata/binarystaticinfo__/bin"
ENGLISH_TEXT_DIRECTORY = "gamedata/stringtable/binary__/eng"

# Camp resources are items and operation groups named with these suffixes,
# e.g. item Money_Camp_Food and operation group FactionOperationGroup_Camp_Food.
CAMP_RESOURCES = {
    "Money": "funds",
    "Food": "provisions",
    "Wood": "timber",
    "Stone": "stone",
    "Weapon": "weapons",
}

# A drop with this weight is guaranteed; lower weights are chances out of one million.
GUARANTEED = 1_000_000

# Text keys are a 64-bit number written in decimal: a row identifier in the high 32 bits and
# a namespace for the kind of text in the low 32 bits. Places are identified by the hash of
# their map entry's name; items by their item key.
PLACE_NAME_NAMESPACE = 0x490
ITEM_NAME_NAMESPACE = 0x70


class FormatError(Exception):
    """The game data does not match the format this script understands."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise FormatError(message)


# Binary reading ---------------------------------------------------------------


class Reader:
    """Reads little-endian values from a byte string, failing on truncation."""

    def __init__(self, data: bytes, label: str, offset: int = 0):
        self.data = data
        self.label = label
        self.offset = offset

    def take(self, size: int) -> bytes:
        end = self.offset + size
        require(end <= len(self.data), f"{self.label}: unexpected end of data at {self.offset}")
        value = self.data[self.offset : end]
        self.offset = end
        return value

    def unpack(self, layout: str) -> tuple:
        return struct.unpack("<" + layout, self.take(struct.calcsize("<" + layout)))

    def u8(self) -> int:
        return self.unpack("B")[0]

    def u16(self) -> int:
        return self.unpack("H")[0]

    def u32(self) -> int:
        return self.unpack("I")[0]

    def u64(self) -> int:
        return self.unpack("Q")[0]

    def varint(self) -> int:
        value = shift = 0
        while True:
            byte = self.u8()
            value |= (byte & 0x7F) << shift
            shift += 7
            if byte < 0x80:
                return value

    def text(self, size: int) -> str:
        try:
            return self.take(size).decode()
        except UnicodeDecodeError as error:
            raise FormatError(f"{self.label}: invalid UTF-8 at {self.offset - size}") from error

    def at_end(self) -> bool:
        return self.offset == len(self.data)


def hashlittle(data: bytes) -> int:
    """Bob Jenkins' lookup3 hashlittle with the game's seed, 0xDEBA1DCD.

    The game uses it to derive encryption nonces from file names and text keys from row names.
    """
    mask = 0xFFFFFFFF

    def rotate(value: int, bits: int) -> int:
        return ((value << bits) | (value >> (32 - bits))) & mask

    a = b = c = (len(data) + 0xDEBA1DCD) & mask
    offset = 0
    while len(data) - offset > 12:
        x, y, z = struct.unpack_from("<3I", data, offset)
        a, b, c = (a + x) & mask, (b + y) & mask, (c + z) & mask
        a = ((a - c) & mask) ^ rotate(c, 4)
        c = (c + b) & mask
        b = ((b - a) & mask) ^ rotate(a, 6)
        a = (a + c) & mask
        c = ((c - b) & mask) ^ rotate(b, 8)
        b = (b + a) & mask
        a = ((a - c) & mask) ^ rotate(c, 16)
        c = (c + b) & mask
        b = ((b - a) & mask) ^ rotate(a, 19)
        a = (a + c) & mask
        c = ((c - b) & mask) ^ rotate(b, 4)
        b = (b + a) & mask
        offset += 12

    tail = data[offset:]
    if not tail:
        return c
    x, y, z = struct.unpack("<3I", tail.ljust(12, b"\0"))
    a, b, c = (a + x) & mask, (b + y) & mask, (c + z) & mask
    c = ((c ^ b) - rotate(b, 14)) & mask
    a = ((a ^ c) - rotate(c, 11)) & mask
    b = ((b ^ a) - rotate(a, 25)) & mask
    c = ((c ^ b) - rotate(b, 16)) & mask
    a = ((a ^ c) - rotate(c, 4)) & mask
    b = ((b ^ a) - rotate(a, 14)) & mask
    return ((c ^ b) - rotate(b, 24)) & mask


# Archives ---------------------------------------------------------------------

# The key every encrypted archive file starts from, before per-file derivation.
BASE_KEY = bytes.fromhex("0e0f0c0d040506070203000108090a0b000102030405060708090a0b0c0d0e0f")


def decrypt(data: bytes, archive_key: bytes, file_name: str) -> bytes:
    """ChaCha20 decryption keyed by the archive's 3-byte key and the file name.

    The 16-byte nonce is the file name's hash repeated four times; its first word is also the
    starting block counter. The key is the base key mixed with that nonce and the archive key.
    """
    counter = hashlittle(file_name.encode())
    nonce = counter.to_bytes(4, "little") * 4
    archive_byte = archive_key[0] ^ archive_key[1] ^ archive_key[2]
    key = bytes(byte ^ nonce[i % 16] ^ archive_byte for i, byte in enumerate(BASE_KEY))
    blocks = (len(data) + 63) // 64
    require(counter + blocks <= 2**32, f"{file_name}: ChaCha20 block counter would overflow")
    return Cipher(algorithms.ChaCha20(key, nonce), mode=None).decryptor().update(data)


def decompress(data: bytes, size: int, label: str) -> bytes:
    try:
        result = lz4.block.decompress(data, uncompressed_size=size)
    except lz4.block.LZ4BlockError as error:
        raise FormatError(f"{label}: invalid LZ4 data") from error
    require(len(result) == size, f"{label}: LZ4 data decompressed to the wrong size")
    return result


@dataclass(frozen=True)
class ArchiveFile:
    path: str
    paz: int
    offset: int
    stored_size: int
    size: int
    compression: int
    encryption: int


class Archive:
    """One numbered archive group: an index (0.pamt) and data files (0.paz, 1.paz, ...)."""

    def __init__(self, directory: Path):
        self.directory = directory
        index = directory / "0.pamt"
        require(index.is_file(), f"{index} not found; copy that folder from the game install")
        reader = Reader(index.read_bytes(), str(index))

        _checksum, paz_count, _unknown, _key_flag = reader.unpack("IHHB")
        self.key = reader.take(3)
        reader.take(12 * paz_count)  # Per-.paz checksums and sizes.

        directories = self._read_names(reader)
        names = self._read_names(reader)
        folders = [reader.unpack("4I") for _ in range(reader.u32())]
        records = [reader.unpack("4IHBB") for _ in range(reader.u32())]
        extensions = reader.text(reader.u32()).split("\0")
        require(reader.at_end(), f"{index}: unexpected data after the extension table")

        self.files: dict[str, ArchiveFile] = {}
        for _hash, folder_name, first, count in folders:
            folder = directories[folder_name]
            for record in records[first : first + count]:
                name, offset, stored_size, size, paz, flags, extension = record
                path = f"{folder}/{names[name]}{extensions[extension]}"
                self.files[path] = ArchiveFile(
                    path, paz, offset, stored_size, size, flags & 0x0F, flags >> 4
                )

    @staticmethod
    def _read_names(reader: Reader) -> dict[int, str]:
        """Read a name table. Each entry extends an earlier entry to share common prefixes.

        An entry is: varint distance back to its prefix entry (0 for none), u8 length, text.
        Names are referenced by the entry's offset within the table.
        """
        table = Reader(reader.take(reader.u32()), f"{reader.label} name table")
        names: dict[int, str] = {}
        while not table.at_end():
            start = table.offset
            back = table.varint()
            require(back == 0 or start - back in names, f"{table.label}: broken prefix link")
            prefix = names[start - back] if back else ""
            names[start] = prefix + table.text(table.u8())
        return names

    def read(self, path: str) -> bytes:
        file = self.files.get(path)
        if file is None:
            raise FormatError(f"{self.directory}: {path} not found")
        with (self.directory / f"{file.paz}.paz").open("rb") as stream:
            stream.seek(file.offset)
            data = stream.read(file.stored_size)
        require(len(data) == file.stored_size, f"{path}: archive is truncated")

        if file.encryption == 3:
            data = decrypt(data, self.key, path.rsplit("/", 1)[-1])
        else:
            require(file.encryption == 0, f"{path}: unsupported encryption {file.encryption}")

        if file.compression == 2:
            return decompress(data, file.size, path)
        require(file.compression == 0, f"{path}: unsupported compression {file.compression}")
        require(len(data) == file.size, f"{path}: stored and original sizes differ")
        return data

    def list(self, directory: str, extension: str) -> list[str]:
        prefix = directory + "/"
        return sorted(
            path
            for path in self.files
            if path.startswith(prefix) and "/" not in path[len(prefix) :]
            if path.endswith(extension)
        )


# Game tables -------------------------------------------------------------------


@dataclass(frozen=True)
class Row:
    name: str
    key: int
    body: bytes


# Each table chooses its own width for the row count (1, 2 or 4 bytes) and for row keys
# (1, 2, 4, 8 or 12 bytes); the index does not record which. Common combinations first.
TABLE_WIDTHS = [
    (2, 4),
    (2, 2),
    (4, 4),
    (2, 1),
    (4, 8),
    (2, 12),
    (1, 1),
    (4, 2),
    (1, 2),
    (1, 4),
    (4, 1),
    (2, 8),
    (1, 8),
    (1, 12),
    (4, 12),
]


def read_table(archive: Archive, table: str) -> list[Row]:
    """Read a static table: a ``.staticinfoheader`` index and a ``.staticinfobody``.

    The index is a row count, then for each row: key, u32 name length, name, u32 body offset,
    u32 body size. Each body row starts with the same key and a u32 row number. Rows are packed
    back to back. The widths that make the index cover the body exactly, with matching keys,
    are the right ones.
    """
    body = archive.read(f"{GAME_TABLES_DIRECTORY}/{table}.staticinfobody")
    index = archive.read(f"{GAME_TABLES_DIRECTORY}/{table}.staticinfoheader")
    for count_width, key_width in TABLE_WIDTHS:
        try:
            return read_table_with_widths(table, index, body, count_width, key_width)
        except FormatError:
            continue
    raise FormatError(f"{table}: index does not match any known layout")


def read_table_with_widths(
    table: str, index: bytes, body: bytes, count_width: int, key_width: int
) -> list[Row]:
    reader = Reader(index, table)
    count = int.from_bytes(reader.take(count_width), "little")
    require(count <= len(index) // (key_width + 12), f"{table}: implausible row count")
    rows = []
    expected_offset = 0
    for _ in range(count):
        key = reader.take(key_width)
        name = reader.text(reader.u32())
        offset, size = reader.unpack("II")
        start = offset + key_width + 4
        require(offset == expected_offset and start <= offset + size <= len(body), "not packed")
        require(body[offset : offset + key_width] == key, f"{table}.{name}: body key mismatch")
        rows.append(Row(name, int.from_bytes(key, "little"), body[start : offset + size]))
        expected_offset = offset + size
    require(reader.at_end() and expected_offset == len(body), f"{table}: index and body differ")
    return rows


def read_english_text(archive: Archive) -> dict[str, str]:
    """Read every English ``.paloc`` text file into a single key -> text mapping.

    A file is a 512-byte header ("paloc", u32 0, u32 compressed size, u32 size, zero padding)
    and an LZ4 block. Inside: entries of u64 id, u32 length + key, u32 length + text, followed
    by a u32 entry count.
    """
    paths = archive.list(ENGLISH_TEXT_DIRECTORY, ".paloc")
    require(bool(paths), f"{archive.directory}: no English text files found")
    text = {}
    for path in paths:
        data = archive.read(path)
        if data.startswith(b"paloc"):
            reserved, stored, size = struct.unpack_from("<3I", data, 5)
            require(reserved == 0 and stored == len(data) - 0x200, f"{path}: unknown header")
            data = decompress(data[0x200:], size, path)
        reader = Reader(data[:-4], path)
        (count,) = struct.unpack("<I", data[-4:])
        for _ in range(count):
            reader.u64()
            key = reader.text(reader.u32())
            text[key] = reader.text(reader.u32())
        require(reader.at_end(), f"{path}: entry count does not match its contents")
    return text


def text_key(identifier: str | int, namespace: int) -> str:
    """The text key for a row name (hashed) or a numeric key, in the given namespace."""
    if isinstance(identifier, str):
        identifier = hashlittle(identifier.encode())
    return str(identifier << 32 | namespace)


# Dispatch missions --------------------------------------------------------------


@dataclass(frozen=True)
class Drop:
    item: str
    item_id: str
    resource: str | None
    minimum: int
    maximum: int
    chance: float


@dataclass(frozen=True)
class Dispatch:
    location: str
    subtitle: str
    location_id: str
    operation: str
    category: str
    resource: str
    comrades: str | int
    costs: dict[str, int]
    reward: dict[str, int]
    drops: list[Drop]


def read_drop_sets(
    archive: Archive, resources: dict[int, str], text: dict[str, str]
) -> dict[int, list[Drop]]:
    """Read every drop set as a list of drops.

    A drop set row has 13 bytes of settings, a u32 drop count and 55-byte drops:
    u8 1, u32 item, 12 bytes, u32 weight, 12 bytes, u64 minimum, u64 maximum, 0xFFFF, u32 item.
    """
    items = {row.key: row.name for row in read_table(archive, "iteminfo")}
    drop_sets = {}
    for row in read_table(archive, "dropsetinfo"):
        reader = Reader(row.body, f"dropsetinfo.{row.name}", offset=13)
        drops = []
        for _ in range(reader.u32()):
            kind, item = reader.unpack("BI")
            reader.take(12)
            weight = reader.u32()
            reader.take(12)
            minimum, maximum, marker, repeated = reader.unpack("QQHI")
            if kind != 1 or marker != 0xFFFF or item != repeated or item not in items:
                break  # Not a plain item list, so it cannot be a dispatch reward.
            drops.append(
                Drop(
                    text.get(text_key(item, ITEM_NAME_NAMESPACE), items[item]),
                    items[item],
                    resources.get(item),
                    minimum,
                    maximum,
                    weight / GUARANTEED,
                )
            )
        else:
            drop_sets[row.key] = drops
    return drop_sets


def read_local_strings(archive: Archive, text: dict[str, str]) -> dict[int, str]:
    """Map each ``localstringinfo`` row key to its English text.

    A row ends with its text key as decimal digits, preceded by their u32 length.
    """
    strings = {}
    for row in read_table(archive, "localstringinfo"):
        digits = re.search(rb"\d+$", row.body)
        if digits is None or digits.start() < 4:
            continue
        (length,) = struct.unpack_from("<I", row.body, digits.start() - 4)
        value = text.get(digits.group().decode())
        if length == len(digits.group()) and value is not None:
            strings[row.key] = value
    return strings


def find_dispatch_records(body: bytes, operation_groups: set[int]) -> list[int]:
    """Find the offsets of dispatch records within a location's row.

    Location rows contain variable-length data before their dispatches that is not decoded
    here, so this searches for each record's opening (u16 operation group, u32 cost count)
    and relies on ``read_dispatch`` to validate every field after it.
    """
    openings = b"|".join(re.escape(struct.pack("<H", group)) for group in operation_groups)
    pattern = re.compile(b"(?=(?:" + openings + b")[\x00-\x08]\x00\x00\x00)")
    return [match.start() for match in pattern.finditer(body)]


@dataclass(frozen=True)
class DispatchRecord:
    operation_group: int
    costs: list[tuple[str, int]]
    drop_sets: list[int]
    minimum_comrades: int
    maximum_comrades: int
    category: str


def read_dispatch(
    body: bytes, offset: int, label: str, resources: dict[int, str]
) -> DispatchRecord | None:
    """Read one dispatch record, or return None if the bytes at ``offset`` are not one.

    Layout: u16 operation group, u32 cost count, then 30-byte costs (u32 item, 8 zero bytes,
    u64 amount, 10 zero bytes), then u32 drop set, u32 second drop set (0 if none),
    u32 unknown, u32 0, u32 1, u32 minimum comrades, u32 maximum comrades, u32 unknown,
    u32 length + ASCII category.
    """
    reader = Reader(body, label, offset)
    try:
        group, cost_count = reader.unpack("HI")
        costs = []
        for _ in range(cost_count):
            item, zero1, zero2, amount, zero3, zero4, zero5 = reader.unpack("IIIQIIH")
            if item not in resources or any((zero1, zero2, zero3, zero4, zero5)):
                return None
            costs.append((resources[item], amount))
        drop_set, second_drop_set, _, zero, one, minimum, maximum, _ = reader.unpack("8I")
        category = reader.take(reader.u32())
    except FormatError:
        return None
    if zero != 0 or one != 1 or not 0 < minimum <= maximum <= 100:
        return None
    if not re.fullmatch(rb"[A-Za-z]+", category):
        return None
    # Fishing dispatches use the second drop set for their guaranteed provisions.
    drop_sets = [drop_set] + ([second_drop_set] if second_drop_set else [])
    return DispatchRecord(group, costs, drop_sets, minimum, maximum, category.decode())


def extract_dispatches(tables: Archive, text: dict[str, str]) -> list[Dispatch]:
    camp_items = {
        row.key: CAMP_RESOURCES[row.name.removeprefix("Money_Camp_")]
        for row in read_table(tables, "iteminfo")
        if row.name.startswith("Money_Camp_")
        and row.name.removeprefix("Money_Camp_") in CAMP_RESOURCES
    }
    require(
        sorted(camp_items.values()) == sorted(CAMP_RESOURCES.values()),
        "iteminfo: expected one Money_Camp_* item per camp resource",
    )

    operation_groups = {}
    for row in read_table(tables, "factionoperationgroupinfo"):
        prefix = "FactionOperationGroup_Camp_"
        suffix = row.name.removeprefix(prefix)
        if row.name.startswith(prefix) and suffix in CAMP_RESOURCES:
            # The row embeds its English name's text key as decimal digits.
            name_keys = re.findall(rb"\d{10,}", row.body)
            require(len(name_keys) == 1, f"factionoperationgroupinfo.{row.name}: no name key")
            name = text.get(name_keys[0].decode())
            if name is None:
                raise FormatError(f"factionoperationgroupinfo.{row.name}: no English name")
            operation_groups[row.key] = (CAMP_RESOURCES[suffix], name)
    require(
        len(operation_groups) == len(CAMP_RESOURCES),
        "factionoperationgroupinfo: expected one FactionOperationGroup_Camp_* per camp resource",
    )

    drop_sets = read_drop_sets(tables, camp_items, text)
    knowledge = {row.key: row.name for row in read_table(tables, "knowledgeinfo")}
    local_strings = read_local_strings(tables, text)

    dispatches = []
    for location in read_table(tables, "factionnode"):
        # Bytes 8-11 of a location row link to its map entry, which names the place.
        (knowledge_key,) = struct.unpack_from("<I", location.body, 8)
        place = knowledge.get(knowledge_key)
        place_name = text.get(text_key(place, PLACE_NAME_NAMESPACE)) if place else None
        label = f"factionnode.{location.name}"

        for offset in find_dispatch_records(location.body, set(operation_groups)):
            record = read_dispatch(location.body, offset, label, camp_items)
            if record is None:
                continue
            # The u32 just before a dispatch record is the localstringinfo key of the
            # subtitle the game shows under the place name.
            (subtitle_key,) = struct.unpack_from("<I", location.body, offset - 4)
            subtitle = local_strings.get(subtitle_key)
            if subtitle is None:
                raise FormatError(f"{label}: no English subtitle for the dispatch at {offset}")
            require(all(key in drop_sets for key in record.drop_sets), f"{label}: unknown drop set")
            if place_name is None:
                raise FormatError(f"{label}: no English place name")
            resource, operation = operation_groups[record.operation_group]

            costs: dict[str, int] = {}
            for cost_resource, amount in record.costs:
                costs[cost_resource] = costs.get(cost_resource, 0) + amount
            drops = [drop for key in record.drop_sets for drop in drop_sets[key]]
            reward: dict[str, int] = {}
            for drop in drops:
                if drop.resource and drop.chance == 1 and drop.minimum == drop.maximum:
                    reward[drop.resource] = reward.get(drop.resource, 0) + drop.minimum

            low, high = record.minimum_comrades, record.maximum_comrades
            dispatches.append(
                Dispatch(
                    location=place_name,
                    subtitle=subtitle,
                    location_id=location.name,
                    operation=operation,
                    category=record.category,
                    resource=resource,
                    comrades=low if low == high else f"{low}-{high}",
                    costs=costs,
                    reward=reward,
                    drops=drops,
                )
            )
    require(bool(dispatches), "factionnode: no dispatch records found")
    return dispatches


# Output -------------------------------------------------------------------------


def mission_names(dispatches: list[Dispatch]) -> list[str]:
    """Name each dispatch as the game shows it: place name, then subtitle in brackets."""
    names = [f"{dispatch.location} ({dispatch.subtitle})" for dispatch in dispatches]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    require(not duplicates, f"Several dispatches share a name: {', '.join(duplicates)}")
    return names


def yaml_scalar(value: str | int) -> str:
    """Write a value unquoted where YAML reads it back unchanged, otherwise quoted."""
    plain = str(value)
    return plain if yaml.safe_load(plain) == value else json.dumps(value)


def yaml_amounts(amounts: dict[str, int], resources: list[str]) -> str:
    ordered = sorted(amounts.items(), key=lambda item: resources.index(item[0]))
    return "{ " + ", ".join(f"{resource}: {amount}" for resource, amount in ordered) + " }"


def missions_yaml(dispatches: list[Dispatch], resources: list[str], available: set[str]) -> str:
    """The ``missions:`` section, in the same layout as the hand-written catalogue.

    Only dispatches with a guaranteed camp-resource reward are included; the optimiser has no
    way to value random or non-resource rewards such as fish or gold bars.

    Missions are ordered by reward resource, in the catalogue's resource order, then by name.
    """
    usable = [dispatch for dispatch in dispatches if dispatch.reward]

    def order(mission: tuple[str, Dispatch]) -> tuple[int, str]:
        name, dispatch = mission
        reward = min(resources.index(resource) for resource in dispatch.reward)
        return reward, name.casefold()

    lines = ["missions:"]
    for name, dispatch in sorted(zip(mission_names(usable), usable), key=order):
        lines += [
            f"  - name: {yaml_scalar(name)}",
            f"    available: {'true' if name in available else 'false'}",
            f"    comrades: {yaml_scalar(dispatch.comrades)}",
            f"    costs: {yaml_amounts(dispatch.costs, resources)}",
            f"    reward: {yaml_amounts(dispatch.reward, resources)}",
        ]
    return "\n".join(lines) + "\n"


def update_catalogue(path: Path, dispatches: list[Dispatch]) -> list[str]:
    """Replace the ``missions:`` section of a catalogue, keeping everything before it as is.

    Returns the names of available missions that are no longer in the game data, so they can
    be checked: a game update may have renamed them or changed what makes them distinct.
    """
    original = path.read_text()
    match = re.search(r"^missions:", original, re.MULTILINE)
    if match is None:
        raise FormatError(f"{path}: no top-level 'missions:' section")
    data = yaml.safe_load(original)
    available = {mission["name"] for mission in data["missions"] if mission.get("available")}
    updated = original[: match.start()] + missions_yaml(dispatches, data["resources"], available)
    require(
        set(yaml.safe_load(updated)) == set(data),
        f"{path}: 'missions:' must be the last top-level section",
    )
    path.write_text(updated)
    return sorted(available - {mission["name"] for mission in yaml.safe_load(updated)["missions"]})


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--game-dir",
        type=Path,
        default=ROOT / "game_data",
        help="folder containing the 0008 and 0020 folders copied from the game install",
    )
    parser.add_argument(
        "--missions",
        type=Path,
        default=ROOT / "missions.yaml",
        help="catalogue whose missions section is replaced",
    )
    parser.add_argument(
        "--details",
        type=Path,
        help="also write every dispatch, including all drops, as JSON to this file",
    )
    args = parser.parse_args()

    try:
        text = read_english_text(Archive(args.game_dir / ENGLISH_TEXT_GROUP))
        dispatches = extract_dispatches(Archive(args.game_dir / GAME_TABLES_GROUP), text)
        missing = update_catalogue(args.missions, dispatches)
    except FormatError as error:
        sys.exit(f"error: {error}")

    if args.details:
        details = [asdict(dispatch) for dispatch in dispatches]
        args.details.write_text(json.dumps(details, indent=2, ensure_ascii=False) + "\n")

    usable = sum(1 for dispatch in dispatches if dispatch.reward)
    print(
        f"Found {len(dispatches)} dispatches; wrote {usable} with guaranteed camp-resource "
        f"rewards to {args.missions}."
    )
    if missing:
        print("These available missions are no longer in the game data; mark their")
        print("replacements available if they were renamed:")
        for name in missing:
            print(f"  {name}")


if __name__ == "__main__":
    main()
