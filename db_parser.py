#!/usr/bin/env python3
"""Build and query a compact Grim Dawn record-name database.

The parser reads Crate's ARZ database and ARC localization formats directly.
It never invokes Grim Dawn tools and never writes into the game directory.
"""

from __future__ import annotations

import argparse
import ctypes
import glob
import json
import os
import sqlite3
import struct
import sys
import tempfile


DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "gd_records.sqlite")
DEFAULT_ITEM_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "gd_items.sqlite")
GAME_GLOBS = (
    "~/.local/share/Steam/steamapps/common/Grim Dawn",
    "~/.steam/steam/steamapps/common/Grim Dawn",
    "~/Games/Grim Dawn",
)

# The first populated field wins. These are database field names, not tags.
NAME_FIELDS = (
    "itemNameTag", "lootRandomizerName", "skillDisplayName",
    "petDisplayName", "displayName", "description", "characterName",
    "racialBonusName", "constellationDisplayName", "actorName",
)
DESCRIPTION_FIELDS = (
    "itemText", "itemDescriptionTag", "skillBaseDescription",
    "skillUpDescription", "descriptionTag", "racialBonusDescription",
)
NAME_REF_FIELDS = (
    "buffSkillName", "petSkillName",
)
METADATA_FIELDS = {
    "templateName", "Class", "itemClassification", "itemLevel",
    "levelRequirement", "skillMaxLevel", "skillUltimateLevel",
    "skillMasteryLevelRequired", "skillTier", "itemSkillName",
    "petSkillName", "buffSkillName", "bitmap", "bitmapName", "itemCost",
}

# References that can make an item pet-relevant through an intermediate skill.
# Numbered fields such as augmentSkillName1 and modifierSkillName2 are handled
# separately by _is_gear_reference().
PET_CHAIN_FIELDS = frozenset((
    "itemSkillName", "buffSkillName", "petSkillName", "spawnObjects",
))


class DatabaseError(Exception):
    pass


def find_game_dir(explicit=None):
    if explicit:
        path = os.path.abspath(os.path.expanduser(explicit))
        if not os.path.isfile(os.path.join(path, "database", "database.arz")):
            raise DatabaseError(f"no database/database.arz under {path}")
        return path
    for candidate in GAME_GLOBS:
        path = os.path.expanduser(candidate)
        if os.path.isfile(os.path.join(path, "database", "database.arz")):
            return path
    raise DatabaseError("could not find the Grim Dawn installation")


class LZ4:
    """Tiny ctypes wrapper around the system liblz4 (no Python dependency)."""

    def __init__(self):
        try:
            self.lib = ctypes.CDLL("liblz4.so.1")
        except OSError as exc:
            raise DatabaseError("liblz4.so.1 is required to read game data") from exc
        self.lib.LZ4_decompress_safe.argtypes = (
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int)
        self.lib.LZ4_decompress_safe.restype = ctypes.c_int

    def decompress(self, data, size):
        out = ctypes.create_string_buffer(size)
        got = self.lib.LZ4_decompress_safe(data, out, len(data), size)
        if got != size:
            raise DatabaseError(f"LZ4 decompression returned {got}, expected {size}")
        return out.raw[:got]


def _read_u32(fh):
    raw = fh.read(4)
    if len(raw) != 4:
        raise DatabaseError("unexpected end of game database")
    return struct.unpack("<I", raw)[0]


def _read_string(fh):
    size = _read_u32(fh)
    if size > 1 << 20:
        raise DatabaseError(f"implausible database string length {size}")
    raw = fh.read(size)
    if len(raw) != size:
        raise DatabaseError("truncated database string")
    return raw.decode("latin-1")


def _load_arz_strings(fh, start, size):
    fh.seek(start)
    end = start + size
    strings = []
    while fh.tell() < end:
        count = _read_u32(fh)
        for _ in range(count):
            strings.append(_read_string(fh))
    if fh.tell() != end:
        raise DatabaseError("ARZ string table has an invalid size")
    return strings


def read_arz(path, lz4):
    """Yield (record path, type, field dict) entries from an ARZ file."""
    with open(path, "rb") as fh:
        raw = fh.read(24)
        if len(raw) != 24:
            raise DatabaseError(f"truncated ARZ header: {path}")
        unknown, version, record_start, _, count, string_start, string_size = \
            struct.unpack("<HHIIIII", raw)
        if (unknown, version) != (2, 3):
            raise DatabaseError(
                f"unsupported ARZ header {unknown}/{version}: {path}")
        strings = _load_arz_strings(fh, string_start, string_size)
        fh.seek(record_start)
        records = []
        for _ in range(count):
            string_index = _read_u32(fh)
            record_type = _read_string(fh)
            offset = _read_u32(fh)
            compressed_size = _read_u32(fh)
            size = _read_u32(fh)
            if len(fh.read(8)) != 8:
                raise DatabaseError("truncated ARZ record table")
            records.append((string_index, record_type, offset,
                            compressed_size, size))

        for string_index, record_type, offset, compressed_size, size in records:
            if string_index >= len(strings):
                raise DatabaseError("ARZ record has an invalid string index")
            fh.seek(offset + 24)
            compressed = fh.read(compressed_size)
            if len(compressed) != compressed_size:
                raise DatabaseError("truncated ARZ record payload")
            data = lz4.decompress(compressed, size)
            fields = {}
            pos = 0
            while pos < len(data):
                if pos + 8 > len(data):
                    raise DatabaseError("truncated ARZ field header")
                value_type, value_count, field_index = struct.unpack_from(
                    "<HHI", data, pos)
                pos += 8
                if field_index >= len(strings) or pos + 4 * value_count > len(data):
                    raise DatabaseError("invalid ARZ field")
                values = []
                for _ in range(value_count):
                    raw_value = struct.unpack_from("<I", data, pos)[0]
                    pos += 4
                    if value_type == 1:
                        value = struct.unpack("<f", struct.pack("<I", raw_value))[0]
                    elif value_type == 2:
                        if raw_value >= len(strings):
                            raise DatabaseError("invalid ARZ field string index")
                        value = strings[raw_value]
                    else:
                        value = raw_value
                    values.append(value)
                fields[strings[field_index]] = values
            yield strings[string_index].replace("\\", "/"), record_type, fields


def _arc_payload(fh, parts, toc, lz4):
    data = bytearray()
    part_count, first_part = toc[6], toc[7]
    for i in range(part_count):
        offset, compressed_size, size = parts[first_part + i]
        fh.seek(offset)
        raw = fh.read(compressed_size)
        if len(raw) != compressed_size:
            raise DatabaseError("truncated ARC payload")
        data.extend(raw if compressed_size == size else lz4.decompress(raw, size))
    if len(data) != toc[3]:
        raise DatabaseError("ARC file has an invalid decompressed size")
    return bytes(data)


def read_arc_tags(path, lz4):
    """Return localization tag -> English text from a Text_EN.arc file."""
    tags = {}
    with open(path, "rb") as fh:
        raw = fh.read(28)
        if len(raw) != 28:
            raise DatabaseError(f"truncated ARC header: {path}")
        _, version, file_count, part_count, part_size, strings_size, part_offset = \
            struct.unpack("<7i", raw)
        if version != 3 or part_size != part_count * 12:
            raise DatabaseError(f"unsupported ARC format: {path}")
        fh.seek(part_offset)
        parts = [struct.unpack("<3i", fh.read(12)) for _ in range(part_count)]
        names_blob = fh.read(strings_size)
        names = names_blob.split(b"\0")[:file_count]
        tocs = [struct.unpack("<5iq4i", fh.read(44)) for _ in range(file_count)]
        for name_raw, toc in zip(names, tocs):
            name = name_raw.decode("latin-1")
            if not name.lower().endswith(".txt") or toc[3] <= 0:
                continue
            text = _arc_payload(fh, parts, toc, lz4).decode("utf-8-sig", "replace")
            for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
                if not line.lower().startswith("tag") or "=" not in line:
                    continue
                tag, value = line.split("=", 1)
                # Grim Dawn color codes are a caret plus one control letter.
                cleaned = []
                skip = False
                for ch in value:
                    if skip:
                        skip = False
                    elif ch == "^":
                        skip = True
                    else:
                        cleaned.append(ch)
                tags[tag] = "".join(cleaned).strip()
    return tags


def game_sources(game_dir):
    arz = [("base", os.path.join(game_dir, "database", "database.arz"))]
    arcs = [("base", os.path.join(game_dir, "resources", "Text_EN.arc"))]
    for expansion in ("gdx1", "gdx2", "gdx3"):
        arz.extend((expansion, p) for p in sorted(glob.glob(
            os.path.join(game_dir, expansion, "database", "*.arz"))))
        arcs.extend((expansion, p) for p in sorted(glob.glob(
            os.path.join(game_dir, expansion, "resources", "Text_EN.arc"))))
    return arz, arcs


def _first_field(fields, choices):
    for name in choices:
        for value in fields.get(name, ()): 
            if isinstance(value, str) and value:
                return value
    return None


def build_database(game_dir=None, db_path=DEFAULT_DB, quiet=False):
    game_dir = find_game_dir(game_dir)
    db_path = os.path.abspath(os.path.expanduser(db_path))
    lz4 = LZ4()
    arz_sources, arc_sources = game_sources(game_dir)
    tags = {}
    tag_source = {}
    for source, path in arc_sources:
        if not quiet:
            print(f"localization: {source} ({os.path.basename(path)})", file=sys.stderr)
        for tag, value in read_arc_tags(path, lz4).items():
            if value or not tags.get(tag):
                tags[tag] = value
                tag_source[tag] = source

    parent = os.path.dirname(db_path) or "."
    os.makedirs(parent, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=".gd_records.", suffix=".sqlite",
                                     dir=parent)
    os.close(fd)
    try:
        con = sqlite3.connect(temp_path)
        con.executescript("""
            PRAGMA journal_mode=OFF;
            PRAGMA synchronous=OFF;
            CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE tags (
                tag TEXT PRIMARY KEY, text TEXT NOT NULL, source TEXT NOT NULL
            ) WITHOUT ROWID;
            CREATE TABLE records (
                record TEXT PRIMARY KEY, source TEXT NOT NULL, type TEXT NOT NULL,
                display_name TEXT, description TEXT, name_tag TEXT,
                description_tag TEXT, name_ref TEXT, metadata_json TEXT
            ) WITHOUT ROWID;
            CREATE INDEX records_display_name ON records(display_name COLLATE NOCASE);
        """)
        con.executemany("INSERT INTO tags VALUES (?, ?, ?)",
                        ((tag, text, tag_source[tag]) for tag, text in tags.items()))
        insert = """INSERT INTO records
            (record, source, type, display_name, description, name_tag,
             description_tag, name_ref, metadata_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(record) DO UPDATE SET
                source=excluded.source, type=excluded.type,
                display_name=coalesce(excluded.display_name, records.display_name),
                description=coalesce(excluded.description, records.description),
                name_tag=coalesce(excluded.name_tag, records.name_tag),
                description_tag=coalesce(excluded.description_tag,
                                         records.description_tag),
                name_ref=coalesce(excluded.name_ref, records.name_ref),
                metadata_json=excluded.metadata_json"""
        total = 0
        for source, path in arz_sources:
            if not quiet:
                print(f"records: {source} ({os.path.basename(path)})", file=sys.stderr)
            batch = []
            for record, record_type, fields in read_arz(path, lz4):
                name_tag = _first_field(fields, NAME_FIELDS)
                description_tag = _first_field(fields, DESCRIPTION_FIELDS)
                name_ref = _first_field(fields, NAME_REF_FIELDS)
                display_name = tags.get(name_tag) if name_tag else None
                description = tags.get(description_tag) if description_tag else None
                metadata = {key: values if len(values) != 1 else values[0]
                            for key, values in fields.items()
                            if key in METADATA_FIELDS and values}
                batch.append((record.lower(), source, record_type, display_name,
                              description, name_tag, description_tag,
                              name_ref.lower() if name_ref else None,
                              json.dumps(metadata, ensure_ascii=False,
                                         separators=(",", ":")) if metadata else None))
                if len(batch) >= 2000:
                    con.executemany(insert, batch)
                    total += len(batch)
                    batch.clear()
            con.executemany(insert, batch)
            total += len(batch)
            con.commit()
        # Some active skills are controller records whose user-facing name is
        # on their buff/pet record. Resolve a short chain after all archives
        # and expansion overrides have been loaded.
        for _ in range(4):
            con.execute("""UPDATE records AS target SET
                    display_name=coalesce(target.display_name,
                        (SELECT ref.display_name FROM records AS ref
                         WHERE ref.record=target.name_ref)),
                    description=coalesce(target.description,
                        (SELECT ref.description FROM records AS ref
                         WHERE ref.record=target.name_ref))
                WHERE target.name_ref IS NOT NULL
                  AND (target.display_name IS NULL OR target.description IS NULL)""")
        con.execute("INSERT INTO metadata VALUES ('game_dir', ?)", (game_dir,))
        con.execute("INSERT INTO metadata VALUES ('record_count', ?)", (str(total),))
        con.execute("INSERT INTO metadata VALUES ('format', '1')")
        con.commit()
        con.execute("VACUUM")
        con.close()
        os.chmod(temp_path, 0o644)
        os.replace(temp_path, db_path)
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise
    if not quiet:
        print(f"built {db_path} ({total} source records, {len(tags)} tags)",
              file=sys.stderr)
    return db_path


def _meaningful_fields(fields):
    """Return only the fields that actually do something (non-zero / non-empty).

    The ARZ stores a full stat table (hundreds of fields, mostly zero) for every
    item and affix. For parsing item builds we only care about values that carry
    a real modifier, a reference, or a flag, so we drop the noise.
    """
    out = {}
    for key, values in fields.items():
        # ARZ arrays are indexed by skill/item level. Removing only their zero
        # entries shifts every later value to the wrong level, so discard an
        # array only when the *whole* field is empty and otherwise preserve its
        # original positions.
        meaningful = any(
            bool(value.strip()) if isinstance(value, str) else value != 0
            for value in values
        )
        if not meaningful:
            continue
        normalized = [value.replace("\\", "/") if isinstance(value, str)
                      else value for value in values]
        out[key] = normalized[0] if len(normalized) == 1 else normalized
    return out


def _pet_refs(fields):
    """Collect non-empty petBonusName references that mark a record as pet-governing."""
    refs = []
    for value in fields.get("petBonusName", ()):
        if isinstance(value, str) and value.strip():
            refs.append(value.replace("\\", "/"))
    return refs


def _record_refs(fields):
    """Yield (field, ordinal, target) for DBR references in final fields."""
    for field, value in fields.items():
        values = value if isinstance(value, list) else [value]
        for ordinal, target in enumerate(values):
            if (isinstance(target, str)
                    and target.lower().startswith("records/")
                    and target.lower().endswith(".dbr")):
                yield field, ordinal, target.lower()


def _is_gear_reference(field):
    """Whether a reference describes a granted/modified skill or pet."""
    lowered = field.lower()
    return (field in PET_CHAIN_FIELDS or field == "petBonusName"
            or ("skillname" in lowered and not lowered.startswith("skill")))


def _is_mechanic_chain(field):
    """Whether a gear reference's target can add another item mechanic.

    Skill bonuses (augmentSkillName*) and modified player-skill identities are
    useful resolved leaves. Traversing their complete skill graphs would pull
    hundreds of unrelated class records into a single item report.
    """
    lowered = field.lower()
    return (field in ("itemSkillName", "buffSkillName", "petSkillName")
            or lowered.startswith("modifierskillname"))


def build_item_database(game_dir=None, db_path=DEFAULT_ITEM_DB, quiet=False):
    """Build a focused SQLite database with full item and skill field data.

    Unlike `records` (names + limited metadata), this table keeps every
    meaningful field of every item, affix, component, enchant, augment and skill
    record, so builds can be parsed for arbitrary stats and mechanics without
    guessing their damage type or intended archetype.
    """
    game_dir = find_game_dir(game_dir)
    db_path = os.path.abspath(os.path.expanduser(db_path))
    lz4 = LZ4()
    arz_sources, arc_sources = game_sources(game_dir)
    tags = {}
    for source, path in arc_sources:
        if not quiet:
            print(f"localization: {source} ({os.path.basename(path)})",
                  file=sys.stderr)
        for tag, value in read_arc_tags(path, lz4).items():
            if value or not tags.get(tag):
                tags[tag] = value

    parent = os.path.dirname(db_path) or "."
    os.makedirs(parent, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=".gd_items.", suffix=".sqlite",
                                     dir=parent)
    os.close(fd)
    try:
        con = sqlite3.connect(temp_path)
        con.executescript("""
            PRAGMA journal_mode=OFF;
            PRAGMA synchronous=OFF;
            CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE records (
                record TEXT PRIMARY KEY, source TEXT NOT NULL, type TEXT NOT NULL,
                display_name TEXT, description TEXT,
                pet_bonus_ref TEXT, is_pet_direct INTEGER NOT NULL DEFAULT 0,
                is_pet INTEGER NOT NULL DEFAULT 0,
                fields_json TEXT NOT NULL
            ) WITHOUT ROWID;
            CREATE TABLE record_refs (
                source_record TEXT NOT NULL, field TEXT NOT NULL,
                ordinal INTEGER NOT NULL, target_record TEXT NOT NULL,
                PRIMARY KEY (source_record, field, ordinal)
            ) WITHOUT ROWID;
            CREATE INDEX records_display_name ON records(display_name COLLATE NOCASE);
            CREATE INDEX records_pet ON records(is_pet);
            CREATE INDEX record_refs_target ON record_refs(target_record);
            CREATE INDEX record_refs_source ON record_refs(source_record);
        """)
        insert = """INSERT INTO records
            (record, source, type, display_name, description,
             pet_bonus_ref, is_pet_direct, is_pet, fields_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(record) DO UPDATE SET
                source=excluded.source, type=excluded.type,
                display_name=coalesce(excluded.display_name, records.display_name),
                description=coalesce(excluded.description, records.description),
                pet_bonus_ref=excluded.pet_bonus_ref,
                is_pet_direct=excluded.is_pet_direct,
                is_pet=excluded.is_pet,
                fields_json=excluded.fields_json"""
        total = 0
        for source, path in arz_sources:
            if not quiet:
                print(f"records: {source} ({os.path.basename(path)})",
                      file=sys.stderr)
            batch = []
            for record, record_type, fields in read_arz(path, lz4):
                lowered = record.lower()
                if not (lowered.startswith("records/items/")
                        or lowered.startswith("records/skills/")
                        or "/pets/" in lowered):
                    continue
                name_tag = _first_field(fields, NAME_FIELDS)
                description_tag = _first_field(fields, DESCRIPTION_FIELDS)
                pet_refs = _pet_refs(fields)
                batch.append((
                    record.lower(), source, record_type,
                    tags.get(name_tag) if name_tag else None,
                    tags.get(description_tag) if description_tag else None,
                    pet_refs[0] if pet_refs else None,
                    1 if pet_refs else 0,
                    1 if pet_refs else 0,
                    json.dumps(_meaningful_fields(fields), ensure_ascii=False,
                               separators=(",", ":")),
                ))
                if len(batch) >= 2000:
                    con.executemany(insert, batch)
                    total += len(batch)
                    batch.clear()
            con.executemany(insert, batch)
            total += len(batch)
            con.commit()
        # Build the edge table from the final, expansion-overridden rows rather
        # than retaining references from records an expansion replaced.
        ref_batch = []
        direct_pet = []
        for record, fields_json in con.execute(
                "SELECT record, fields_json FROM records"):
            fields = json.loads(fields_json)
            ref_batch.extend((record, field, ordinal, target)
                             for field, ordinal, target in _record_refs(fields))
            template = str(fields.get("templateName", "")).lower()
            if (fields.get("isPetBonusScaling")
                    or "petbonus.tpl" in template
                    or fields.get("petSkillName")):
                direct_pet.append((record,))
            if len(ref_batch) >= 10000:
                con.executemany("INSERT INTO record_refs VALUES (?, ?, ?, ?)",
                                ref_batch)
                ref_batch.clear()
        con.executemany("INSERT INTO record_refs VALUES (?, ?, ?, ?)", ref_batch)
        con.executemany(
            "UPDATE records SET is_pet_direct=1, is_pet=1 WHERE record=?",
            direct_pet)

        # Propagate pet relevance backwards through granted skills, buffs and
        # spawned pets. A bounded fixed point avoids recursive-CTE portability
        # issues and the real chains are only a few edges deep.
        for _ in range(12):
            changed = con.execute("""UPDATE records AS source SET is_pet=1
                WHERE source.is_pet=0 AND EXISTS (
                    SELECT 1 FROM record_refs AS edge
                    JOIN records AS target ON target.record=edge.target_record
                    WHERE edge.source_record=source.record
                      AND (edge.field IN ('itemSkillName', 'buffSkillName',
                                          'petSkillName', 'spawnObjects')
                           OR edge.field LIKE 'augmentSkillName%'
                           OR edge.field LIKE 'modifiedSkillName%'
                           OR edge.field LIKE 'modifierSkillName%')
                      AND target.is_pet=1)""").rowcount
            if not changed:
                break
        # Controller/buff wrappers store the player-facing name on the
        # buffSkillName / petSkillName target, not on the skill record itself.
        for _ in range(4):
            pending = list(con.execute(
                """SELECT source.record, ref.display_name
                   FROM records AS source
                   JOIN record_refs AS edge
                     ON edge.source_record=source.record
                   JOIN records AS ref ON ref.record=edge.target_record
                   WHERE source.display_name IS NULL
                     AND edge.field IN ('buffSkillName', 'petSkillName')
                     AND ref.display_name IS NOT NULL
                     AND ref.display_name <> ''
                   ORDER BY CASE edge.field WHEN 'buffSkillName' THEN 0 ELSE 1 END"""))
            if not pending:
                break
            resolved = {}
            for record, display_name in pending:
                resolved.setdefault(record, display_name)
            con.executemany(
                "UPDATE records SET display_name=? WHERE record=? "
                "AND display_name IS NULL",
                [(name, record) for record, name in resolved.items()])

        unique_count = con.execute("SELECT count(*) FROM records").fetchone()[0]
        con.execute("INSERT INTO metadata VALUES ('game_dir', ?)", (game_dir,))
        con.execute("INSERT INTO metadata VALUES ('record_count', ?)",
                    (str(unique_count),))
        con.execute("INSERT INTO metadata VALUES ('source_record_count', ?)",
                    (str(total),))
        con.execute("INSERT INTO metadata VALUES ('format', 'item-2')")
        con.commit()
        con.execute("VACUUM")
        con.close()
        os.chmod(temp_path, 0o644)
        os.replace(temp_path, db_path)
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise
    if not quiet:
        print(f"built {db_path} ({unique_count} unique records, "
              f"{total} source records)", file=sys.stderr)
    return db_path


class ItemDatabase:
    """Targeted, read-only access to item fields and their record graph."""

    def __init__(self, db_path=DEFAULT_ITEM_DB):
        path = os.path.abspath(os.path.expanduser(db_path))
        if not os.path.isfile(path):
            raise DatabaseError(
                f"item database not found: {path}; run db_parser.py --build-items")
        self.con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        self.con.row_factory = sqlite3.Row

    def close(self):
        self.con.close()

    def __enter__(self):
        return self

    def __exit__(self, _exc_type, _exc, _traceback):
        self.close()

    def metadata(self):
        return dict(self.con.execute("SELECT key, value FROM metadata"))

    @staticmethod
    def _ids(records):
        return sorted({record.lower() for record in records if record})

    def records(self, records):
        """Return only requested rows, keyed by normalized record id."""
        ids = self._ids(records)
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        rows = self.con.execute(
            f"""SELECT record, display_name, description, type, source,
                       is_pet, is_pet_direct, pet_bonus_ref, fields_json
                FROM records WHERE record IN ({placeholders})""", ids)
        result = {}
        for raw in rows:
            row = dict(raw)
            row["fields"] = json.loads(row.pop("fields_json"))
            row["is_pet"] = bool(row["is_pet"])
            row["is_pet_direct"] = bool(row["is_pet_direct"])
            result[row["record"]] = row
        return result

    def references(self, records):
        """Return indexed DBR edges whose source is one of records."""
        ids = self._ids(records)
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        return [dict(row) for row in self.con.execute(
            f"""SELECT source_record, field, ordinal, target_record
                 FROM record_refs WHERE source_record IN ({placeholders})
                 ORDER BY source_record, field, ordinal""", ids)]

    def graph(self, roots, max_depth=4, gear_only=False):
        """Load a small reference graph without materializing the whole DB."""
        pending = set(self._ids(roots))
        expanded = set()
        records = {}
        edges = []
        for _ in range(max_depth + 1):
            frontier = pending - expanded
            if not frontier:
                break
            expanded.update(frontier)
            records.update(self.records(frontier))
            batch = self.references(frontier)
            if gear_only:
                batch = [edge for edge in batch
                         if _is_gear_reference(edge["field"])]
            edges.extend(batch)
            # Always load leaf targets so their names and effects resolve, but
            # recurse only through fields that can add item mechanics.
            targets = {edge["target_record"] for edge in batch}
            records.update(self.records(targets))
            pending.update(edge["target_record"] for edge in batch
                           if not gear_only
                           or _is_mechanic_chain(edge["field"]))
        return {"records": records, "references": edges}


def load_item_fields(db_path=DEFAULT_ITEM_DB):
    """Return {record: (display_name, fields dict, pet_ref)} for item records."""
    if not os.path.isfile(db_path):
        return None
    con = sqlite3.connect(f"file:{os.path.abspath(db_path)}?mode=ro", uri=True)
    try:
        result = {}
        for record, display, fields_json, pet_ref in con.execute(
                "SELECT record, display_name, fields_json, pet_bonus_ref "
                "FROM records"):
            result[record] = (display, json.loads(fields_json), pet_ref)
        return result
    finally:
        con.close()


def item_query(db_path, term, limit=50):
    con = sqlite3.connect(f"file:{os.path.abspath(db_path)}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        pattern = f"%{term}%"
        return [dict(row) for row in con.execute(
            """SELECT record, display_name, type, source, is_pet,
                      pet_bonus_ref, description, fields_json
               FROM records
               WHERE record LIKE ? OR display_name LIKE ? COLLATE NOCASE
                  OR fields_json LIKE ? COLLATE NOCASE
               ORDER BY CASE WHEN display_name = ? COLLATE NOCASE THEN 0 ELSE 1 END,
                        display_name, record LIMIT ?""",
            (pattern.lower(), pattern, pattern, term, limit)).fetchall()]
    finally:
        con.close()


def pet_gear_query(db_path=DEFAULT_ITEM_DB, limit=200):
    """List records with direct or skill-chain pet relevance."""
    con = sqlite3.connect(f"file:{os.path.abspath(db_path)}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in con.execute(
            """SELECT record, display_name, type, source, pet_bonus_ref
               FROM records WHERE is_pet = 1
               ORDER BY display_name, record LIMIT ?""", (limit,)).fetchall()]
    finally:
        con.close()


def load_name_map(db_path=DEFAULT_DB):
    if not os.path.isfile(db_path):
        return None
    con = sqlite3.connect(f"file:{os.path.abspath(db_path)}?mode=ro", uri=True)
    try:
        names = {record: name for record, name in con.execute(
            "SELECT record, display_name FROM records WHERE display_name <> ''")}
        try:
            for tag, text in con.execute(
                    "SELECT tag, text FROM tags WHERE text <> ''"):
                names.setdefault(tag.lower(), text)
        except sqlite3.OperationalError:
            pass
        return names
    finally:
        con.close()


def query_database(db_path, term, limit=30):
    con = sqlite3.connect(f"file:{os.path.abspath(db_path)}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        pattern = f"%{term}%"
        rows = con.execute("""SELECT record, display_name, type, source,
                                      description, metadata_json
            FROM records WHERE record LIKE ? OR display_name LIKE ? COLLATE NOCASE
            ORDER BY CASE WHEN display_name = ? COLLATE NOCASE THEN 0 ELSE 1 END,
                     display_name, record LIMIT ?""",
                           (pattern.lower(), pattern, term, limit)).fetchall()
        return [dict(row) for row in rows]
    finally:
        con.close()


# Internal ARZ `factionSource` -> human-readable faction name.
FACTION_SOURCE_NAMES = {
    "Survivors": "Devil's Crossing",
    "User0": "Rovers",
    "User2": "Homestead",
    "User4": "The Outcast",
    "User5": "Order of Death's Vigil",
    "User7": "The Black Legion",
    "User8": "Kymon's Chosen",
    "User9": "Coven of Ugdenbog",
    "User10": "Barrowholm",
    "User11": "Malmouth Resistance",
    "User13": "Cult of Bysmiel",
    "User14": "Cult of Dreeg",
    "User15": "Cult of Solael",
    "User17": "Kurn",
}

RESIST_ALIAS_FIELDS = {
    "fire": ("defensiveFire", "defensiveElementalResistance", "defensiveAllResistance"),
    "cold": ("defensiveCold", "defensiveElementalResistance", "defensiveAllResistance"),
    "lightning": ("defensiveLightning", "defensiveElementalResistance", "defensiveAllResistance"),
    "elemental": ("defensiveElementalResistance", "defensiveAllResistance"),
    "poison": ("defensivePoison", "defensiveAllResistance"),
    "acid": ("defensivePoison", "defensiveAllResistance"),
    "pierce": ("defensivePierce", "defensiveAllResistance"),
    "bleed": ("defensiveBleeding", "defensiveAllResistance"),
    "bleeding": ("defensiveBleeding", "defensiveAllResistance"),
    "vitality": ("defensiveLife", "defensiveAllResistance"),
    "life": ("defensiveLife", "defensiveAllResistance"),
    "aether": ("defensiveAether", "defensiveAllResistance"),
    "chaos": ("defensiveChaos", "defensiveAllResistance"),
    "physical": ("defensivePhysical",),
    "stun": ("defensiveStun",),
    "freeze": ("defensiveFreeze",),
    "petrify": ("defensivePetrify",),
    "trap": ("defensiveTrap",),
    "slow": ("defensiveTotalSpeedResistance",),
    "disruption": ("defensiveDisruption",),
}

# Maps user/character slot names to ARZ socket applicability flags on augments/components.
SOCKET_SLOT_FLAGS = {
    "head": ("head",),
    "helm": ("head",),
    "chest": ("chest",),
    "torso": ("chest",),
    "shoulders": ("shoulders",),
    "hands": ("hands",),
    "gloves": ("hands",),
    "legs": ("legs",),
    "pants": ("legs",),
    "feet": ("feet",),
    "boots": ("feet",),
    "waist": ("waist",),
    "belt": ("waist",),
    "armor": ("head", "chest", "shoulders", "hands", "legs", "feet"),
    "ring": ("ring",),
    "right ring": ("ring",),
    "left ring": ("ring",),
    "neck": ("amulet",),
    "amulet": ("amulet",),
    "medal": ("medal",),
    "jewelry": ("ring", "amulet", "medal"),
    "shield": ("shield",),
    "offhand": ("offhand",),
    "off-hand": ("offhand",),
    "weapon": ("sword", "axe", "mace", "dagger", "scepter", "ranged1h",
               "sword2h", "axe2h", "mace2h", "spear2h", "ranged2h"),
    "main hand": ("sword", "axe", "mace", "dagger", "scepter", "ranged1h",
                  "sword2h", "axe2h", "mace2h", "spear2h", "ranged2h"),
    "off hand": ("sword", "axe", "mace", "dagger", "scepter", "ranged1h",
                 "shield", "offhand"),
    "weapon1h": ("sword", "axe", "mace", "dagger", "scepter", "ranged1h"),
    "weapon2h": ("sword2h", "axe2h", "mace2h", "spear2h", "ranged2h"),
}

ITEM_SLOT_CLASS_MAP = {
    "head": ("ArmorProtective_Head",),
    "chest": ("ArmorProtective_Chest",),
    "shoulders": ("ArmorProtective_Shoulders",),
    "hands": ("ArmorProtective_Hands",),
    "legs": ("ArmorProtective_Legs",),
    "feet": ("ArmorProtective_Feet",),
    "waist": ("ArmorProtective_Waist",),
    "belt": ("ArmorProtective_Waist",),
    "ring": ("ArmorJewelry_Ring",),
    "neck": ("ArmorJewelry_Amulet",),
    "amulet": ("ArmorJewelry_Amulet",),
    "medal": ("ArmorJewelry_Medal",),
    "relic": ("ItemArtifact",),
    "shield": ("WeaponArmor_Shield",),
    "offhand": ("WeaponArmor_Offhand",),
    "weapon": ("WeaponMelee_", "WeaponHunting_"),
    "weapon1h": ("WeaponMelee_Sword", "WeaponMelee_Axe", "WeaponMelee_Mace",
                 "WeaponMelee_Dagger", "WeaponMelee_Scepter", "WeaponHunting_Ranged1h"),
    "weapon2h": ("WeaponMelee_Sword2h", "WeaponMelee_Axe2h", "WeaponMelee_Mace2h",
                 "WeaponHunting_Ranged2h", "WeaponHunting_Spear"),
}


def _socket_slots(fields):
    """Return human-readable list of slots a component or augment fits."""
    labels = []
    armor_flags = ("head", "chest", "shoulders", "hands", "legs", "feet")
    if all(fields.get(f) for f in armor_flags):
        labels.append("All Armor")
    else:
        for f in armor_flags:
            if fields.get(f):
                labels.append(f.capitalize())
    if fields.get("waist"):
        labels.append("Waist")
    jewelry = [f for f in ("ring", "amulet", "medal") if fields.get(f)]
    if len(jewelry) == 3:
        labels.append("All Jewelry")
    else:
        labels.extend(j.capitalize() for j in jewelry)
    w1h = ("sword", "axe", "mace", "dagger", "scepter", "ranged1h")
    w2h = ("sword2h", "axe2h", "mace2h", "spear2h", "ranged2h")
    has_1h = any(fields.get(f) for f in w1h)
    has_2h = any(fields.get(f) for f in w2h)
    if has_1h and has_2h:
        labels.append("All Weapons")
    elif has_2h:
        labels.append("2H Weapons")
    elif has_1h:
        labels.append("1H Weapons")
    if fields.get("shield"):
        labels.append("Shield")
    if fields.get("offhand"):
        labels.append("Off-hand")
    return labels


def _resist_score(fields, resist_name):
    """Return total numeric value for a requested resistance name on fields."""
    if not resist_name:
        return 0.0
    keys = RESIST_ALIAS_FIELDS.get(resist_name.lower().strip())
    if not keys:
        return 0.0
    total = 0.0
    for k in keys:
        v = fields.get(k)
        if isinstance(v, list):
            v = v[0] if v else 0
        if isinstance(v, (int, float)):
            total += float(v)
    return total


def _stat_matches(fields, stat_query):
    """Match a stat substring or friendly alias against a record's fields."""
    if not stat_query:
        return True
    q = stat_query.lower().strip()
    aliases = {
        "oa": ("characteroffensiveability",),
        "da": ("characterdefensiveability",),
        "health": ("characterlife",),
        "hp": ("characterlife",),
        "armor absorption": ("defensiveabsorptionmodifier",),
        "absorption": ("defensiveabsorptionmodifier",),
        "attack speed": ("characterattackspeedmodifier", "charactertotalspeedmodifier"),
        "cast speed": ("characterspellcastspeedmodifier", "charactertotalspeedmodifier"),
        "move speed": ("characterrunspeedmodifier",),
        "life steal": ("offensivelifeleechmin",),
        "adcth": ("offensivelifeleechmin",),
        "crit": ("offensivecritdamagemodifier",),
        "cdr": ("skillcooldownreduction",),
        "vitality": ("offensivelife", "defensivelife"),
        "aether": ("offensiveaether", "defensiveaether"),
        "chaos": ("offensivechaos", "defensivechaos"),
        "acid": ("offensivepoison", "defensivepoison"),
        "poison": ("offensivepoison", "defensivepoison"),
        "fire": ("offensivefire", "defensivefire"),
        "cold": ("offensivecold", "defensivecold"),
        "lightning": ("offensivelightning", "defensivelightning"),
        "bleed": ("offensiveslowbleeding", "defensivebleeding"),
        "bleeding": ("offensiveslowbleeding", "defensivebleeding"),
        "pierce": ("offensivepierce", "defensivepierce"),
        "physical": ("offensivephysical", "defensivephysical"),
        "pet": ("petbonusname",),
    }
    tokens = aliases.get(q, (q,))
    for k in fields:
        kl = k.lower()
        if any(t in kl for t in tokens):
            return True
    return False


def search_sockets(kind="all", slot=None, resist=None, stat=None,
                   max_level=None, faction=None, allowed_factions=None,
                   limit=25, db_path=DEFAULT_ITEM_DB):
    """Search Grim Dawn augments (ItemEnchantment) and/or components (ItemRelic)."""
    from gd_stats import summarize_fields_compact

    classes = []
    if kind in ("all", "augment", "augments"):
        classes.append("ItemEnchantment")
    if kind in ("all", "component", "components"):
        classes.append("ItemRelic")
    if not classes:
        return []

    slot_flags = SOCKET_SLOT_FLAGS.get(slot.lower().strip()) if slot else None
    faction_q = faction.lower().strip() if faction else None
    allowed_set = {f.lower() for f in allowed_factions} if allowed_factions is not None else None

    con = sqlite3.connect(f"file:{os.path.abspath(db_path)}?mode=ro", uri=True)
    try:
        where_cls = " OR ".join("fields_json LIKE ?" for _ in classes)
        params = [f'%"Class":"{c}"%' for c in classes]
        rows = con.execute(
            f"""SELECT record, display_name, is_pet, fields_json
                FROM records
                WHERE ({where_cls}) AND display_name IS NOT NULL AND display_name <> ''""",
            params).fetchall()
    finally:
        con.close()

    results = []
    for record, display_name, is_pet, fields_json in rows:
        if "_blank" in record or "test" in record:
            continue
        fields = json.loads(fields_json)
        cls = fields.get("Class")
        item_kind = "augment" if cls == "ItemEnchantment" else "component"
        req_lvl = int(fields.get("levelRequirement") or 0)
        if max_level is not None and req_lvl > max_level:
            continue
        if slot_flags and not any(fields.get(f) for f in slot_flags):
            continue
        raw_fac = fields.get("factionSource")
        fac_name = FACTION_SOURCE_NAMES.get(raw_fac, raw_fac) if raw_fac else None
        if faction_q and (not fac_name or faction_q not in fac_name.lower()):
            continue
        if allowed_set is not None and item_kind == "augment":
            if not fac_name or fac_name.lower() not in allowed_set:
                continue
        rscore = _resist_score(fields, resist) if resist else 0.0
        if resist and rscore <= 0:
            continue
        if stat and not _stat_matches(fields, stat):
            continue
        summary = summarize_fields_compact(fields)
        if not summary and not is_pet:
            continue
        entry = {
            "kind": item_kind,
            "name": display_name,
            "record": record,
            "requiredLevel": req_lvl or None,
            "slots": _socket_slots(fields),
            **summary,
        }
        if fac_name:
            entry["faction"] = fac_name
            # Standard GD faction tier requirement for augments:
            # lvl >= 70 armor/jewelry/weapon potent augments typically require Revered (25k),
            # lower-level augments require Honored (10k) or Respected (5k).
            entry["estimatedFactionTier"] = "Revered" if req_lvl >= 70 else ("Honored" if req_lvl >= 40 else "Respected")
        if is_pet:
            entry["petRelated"] = True
        results.append((rscore, req_lvl, entry))

    results.sort(key=lambda item: (-item[0], -item[1], item[2]["name"]))
    return [entry for _score, _lvl, entry in results[:limit]]


def _resolve_skill_records_by_name(con, skill_query):
    """Find skill record IDs matching a display name or record fragment."""
    q = f"%{skill_query}%"
    rows = con.execute(
        """SELECT record FROM records
           WHERE record LIKE 'records/skills/%'
             AND (display_name LIKE ? COLLATE NOCASE OR record LIKE ?)""",
        (q, q.lower())).fetchall()
    return {r[0] for r in rows}


def search_items(name=None, slot=None, rarity=None, resist=None, stat=None,
                 modifies_skill=None, bonus_skill=None, bonus_mastery=None,
                 min_level=None, max_level=None, pet_only=False, limit=25,
                 db_path=DEFAULT_ITEM_DB, names=None):
    """GrimTools-style search across equippable items in gd_items.sqlite."""
    from gd_stats import (
        _augment_all_bonus, _augment_mastery_bonuses, _augment_skill_bonuses,
        _chained_display_name, _paired_skill_modifiers, summarize_fields_compact,
    )

    con = sqlite3.connect(f"file:{os.path.abspath(db_path)}?mode=ro", uri=True)
    try:
        candidate_records = None
        if modifies_skill:
            targets = _resolve_skill_records_by_name(con, modifies_skill)
            if not targets:
                return []
            ph = ",".join("?" for _ in targets)
            hits = {r[0] for r in con.execute(
                f"""SELECT DISTINCT source_record FROM record_refs
                    WHERE target_record IN ({ph})
                      AND field LIKE 'modifiedSkillName%'""", list(targets))}
            candidate_records = hits if candidate_records is None else (candidate_records & hits)

        if bonus_skill:
            targets = _resolve_skill_records_by_name(con, bonus_skill)
            if not targets:
                return []
            ph = ",".join("?" for _ in targets)
            hits = {r[0] for r in con.execute(
                f"""SELECT DISTINCT source_record FROM record_refs
                    WHERE target_record IN ({ph})
                      AND field LIKE 'augmentSkillName%'""", list(targets))}
            candidate_records = hits if candidate_records is None else (candidate_records & hits)

        if bonus_mastery:
            m_q = bonus_mastery.lower().strip()
            mastery_map = {
                "soldier": "class01", "demolitionist": "class02", "occultist": "class03",
                "nightblade": "class04", "arcanist": "class05", "shaman": "class06",
                "inquisitor": "class07", "necromancer": "class08", "oathkeeper": "class09",
                "berserker": "class10",
            }
            cid = mastery_map.get(m_q, m_q)
            hits = {r[0] for r in con.execute(
                """SELECT DISTINCT source_record FROM record_refs
                   WHERE field LIKE 'augmentMasteryName%'
                     AND target_record LIKE ?""", (f"%{cid}%",))}
            candidate_records = hits if candidate_records is None else (candidate_records & hits)

        sql = """SELECT record, display_name, is_pet, fields_json FROM records
                 WHERE record LIKE 'records/items/%'
                   AND display_name IS NOT NULL AND display_name <> ''"""
        params = []
        if candidate_records is not None:
            if not candidate_records:
                return []
            ph = ",".join("?" for _ in candidate_records)
            sql += f" AND record IN ({ph})"
            params.extend(sorted(candidate_records))
        if name:
            sql += " AND (display_name LIKE ? COLLATE NOCASE OR record LIKE ?)"
            params.extend([f"%{name}%", f"%{name.lower()}%"])
        if pet_only:
            sql += " AND is_pet = 1"

        rows = con.execute(sql, params).fetchall()
    finally:
        con.close()

    slot_classes = ITEM_SLOT_CLASS_MAP.get(slot.lower().strip()) if slot else None
    rarity_q = rarity.lower().strip() if rarity else None

    results = []
    for record, display_name, is_pet, fields_json in rows:
        fields = json.loads(fields_json)
        cls = str(fields.get("Class") or "")
        if not (cls.startswith("Armor") or cls.startswith("Weapon") or cls == "ItemArtifact"):
            continue
        if slot_classes and not any(cls.startswith(sc) for sc in slot_classes):
            continue
        item_rarity = str(fields.get("itemClassification") or "")
        if rarity_q and rarity_q != item_rarity.lower():
            continue
        req_lvl = int(fields.get("levelRequirement") or 0)
        if min_level is not None and req_lvl < min_level:
            continue
        if max_level is not None and req_lvl > max_level:
            continue
        rscore = _resist_score(fields, resist) if resist else 0.0
        if resist and rscore <= 0:
            continue
        if stat and not _stat_matches(fields, stat):
            continue

        summary = summarize_fields_compact(fields)
        skill_bonuses = {}
        for sk_rec, lvl in _augment_skill_bonuses(fields):
            sname = (names or {}).get(sk_rec) or sk_rec.rsplit("/", 1)[-1].replace(".dbr", "")
            skill_bonuses[sname] = lvl
        mastery_bonuses = {}
        for m_rec, lvl in _augment_mastery_bonuses(fields):
            mname = (names or {}).get(m_rec) or m_rec.rsplit("/", 1)[-1].replace(".dbr", "")
            mastery_bonuses[mname] = lvl
        all_bonus = _augment_all_bonus(fields)
        entry = {
            "name": display_name,
            "record": record,
            "class": cls,
            "rarity": item_rarity or None,
            "requiredLevel": req_lvl or None,
            "itemLevel": fields.get("itemLevel"),
            **summary,
        }
        if skill_bonuses:
            entry["skillBonuses"] = skill_bonuses
        if mastery_bonuses:
            entry["masteryBonuses"] = mastery_bonuses
        if all_bonus:
            entry["allSkillsBonus"] = all_bonus
        if fields.get("itemSetName"):
            entry["setRecord"] = fields["itemSetName"]
        if is_pet:
            entry["petRelated"] = True
        exact = 0 if (name and display_name.lower() == name.lower()) else 1
        results.append((exact, -rscore, -(req_lvl or 0), entry))

    results.sort(key=lambda r: (r[0], r[1], r[2], r[3]["name"]))
    return [entry for *_sort_key, entry in results[:limit]]


def lookup_item_set(query, db_path=DEFAULT_ITEM_DB, names=None, limit=10):
    """Look up Grim Dawn item sets with member pieces and per-piece-count bonuses."""
    from gd_stats import (
        _augment_all_bonus, _augment_mastery_bonuses, _augment_skill_bonuses,
        summarize_fields_compact,
    )

    q = query.lower().strip()
    con = sqlite3.connect(f"file:{os.path.abspath(db_path)}?mode=ro", uri=True)
    try:
        set_rows = con.execute(
            """SELECT record, display_name, fields_json FROM records
               WHERE fields_json LIKE '%itemset.tpl%'""").fetchall()
        matches = []
        for rec, dn, fj in set_rows:
            if "_blank" in rec:
                continue
            fields = json.loads(fj)
            tag = fields.get("setName")
            set_name = ((names or {}).get(str(tag).lower()) if tag else None) \
                or dn or fields.get("FileDescription") or rec
            if q in set_name.lower() or q in rec.lower() or q in str(fields.get("FileDescription") or "").lower():
                matches.append((rec, set_name, fields))

        results = []
        with ItemDatabase(db_path) as idb:
            for rec, set_name, fields in matches[:limit]:
                members = fields.get("setMembers") or []
                if isinstance(members, str):
                    members = [members]
                member_rows = idb.records(members)
                member_list = []
                for m in members:
                    mrow = member_rows.get(m.lower())
                    mfields = (mrow or {}).get("fields") or {}
                    member_list.append({
                        "name": (mrow or {}).get("display_name") or m,
                        "record": m.lower(),
                        "class": mfields.get("Class"),
                        "requiredLevel": mfields.get("levelRequirement"),
                    })
                bonuses_by_count = {}
                for piece_count in range(2, len(members) + 1):
                    idx = piece_count - 1
                    b = summarize_fields_compact(fields, index=idx)
                    sb = {((names or {}).get(sr) or sr): lvl
                          for sr, lvl in _augment_skill_bonuses(fields, idx)}
                    mb = {((names or {}).get(mr) or mr): lvl
                          for mr, lvl in _augment_mastery_bonuses(fields, idx)}
                    ab = _augment_all_bonus(fields, idx)
                    if sb:
                        b["skillBonuses"] = sb
                    if mb:
                        b["masteryBonuses"] = mb
                    if ab:
                        b["allSkillsBonus"] = ab
                    if b:
                        bonuses_by_count[f"{piece_count}pc"] = b
                results.append({
                    "name": set_name,
                    "record": rec,
                    "itemLevel": fields.get("itemLevel"),
                    "pieceCount": len(members),
                    "members": member_list,
                    "bonuses": bonuses_by_count,
                })
        return results
    finally:
        con.close()


def lookup_skill(query, level=None, db_path=DEFAULT_ITEM_DB, names=None, limit=5):
    """Look up skill details, level scaling, and items/sets that modify or boost it."""
    from gd_stats import summarize_fields_compact

    q = query.strip()
    con = sqlite3.connect(f"file:{os.path.abspath(db_path)}?mode=ro", uri=True)
    try:
        rows = con.execute(
            """SELECT record, display_name, description, fields_json
               FROM records
               WHERE record LIKE 'records/skills/%'
                 AND (display_name LIKE ? COLLATE NOCASE OR record LIKE ?)
               ORDER BY CASE WHEN display_name = ? COLLATE NOCASE THEN 0 ELSE 1 END,
                        CASE WHEN record LIKE 'records/skills/playerclass%' THEN 0
                             WHEN record LIKE 'records/skills/devotion%' THEN 1
                             ELSE 2 END,
                        display_name, record
               LIMIT ?""",
            (f"%{q}%", f"%{q.lower()}%", q, limit)).fetchall()

        results = []
        with ItemDatabase(db_path) as idb:
            for rec, dn, desc, fj in rows:
                fields = json.loads(fj)
                buff_ref = fields.get("buffSkillName")
                if isinstance(buff_ref, list):
                    buff_ref = buff_ref[0] if buff_ref else None
                stat_fields = dict(fields)
                if buff_ref:
                    brow = idb.records([buff_ref]).get(str(buff_ref).lower())
                    if brow:
                        stat_fields.update(brow["fields"])
                max_lvl = int(stat_fields.get("skillMaxLevel") or fields.get("skillMaxLevel") or 1)
                ult_lvl = int(stat_fields.get("skillUltimateLevel") or fields.get("skillUltimateLevel") or max_lvl)

                scaling = {}
                if level is not None:
                    scaling[f"level_{level}"] = summarize_fields_compact(stat_fields, index=max(0, level - 1))
                else:
                    scaling["level_1"] = summarize_fields_compact(stat_fields, index=0)
                    if max_lvl > 1:
                        scaling[f"max_{max_lvl}"] = summarize_fields_compact(stat_fields, index=max_lvl - 1)
                    if ult_lvl > max_lvl:
                        scaling[f"ultimate_{ult_lvl}"] = summarize_fields_compact(stat_fields, index=ult_lvl - 1)

                # Find items/sets that modify or add +levels to this skill
                mod_items = con.execute(
                    """SELECT DISTINCT r.record, r.display_name, e.field
                       FROM record_refs e
                       JOIN records r ON r.record = e.source_record
                       WHERE e.target_record = ?
                         AND (e.field LIKE 'modifiedSkillName%' OR e.field LIKE 'augmentSkillName%')
                         AND r.record LIKE 'records/items/%'
                       LIMIT 40""", (rec,)).fetchall()
                modified_by = []
                boosted_by = []
                for irec, idn, efield in mod_items:
                    label = idn or (names or {}).get(irec) or irec
                    if efield.lower().startswith("modifiedskillname"):
                        if label not in modified_by:
                            modified_by.append(label)
                    elif label not in boosted_by:
                        boosted_by.append(label)

                results.append({
                    "name": dn or (names or {}).get(rec) or rec,
                    "record": rec,
                    "class": fields.get("Class"),
                    "description": desc,
                    "maxLevel": max_lvl,
                    "ultimateLevel": ult_lvl,
                    "scaling": scaling,
                    "modifiedByItems": sorted(modified_by)[:20],
                    "boostedByItems": sorted(boosted_by)[:20],
                })
        return results
    finally:
        con.close()


def search_devotions(query=None, resist=None, stat=None, limit=25,
                     db_path=DEFAULT_ITEM_DB):
    """Search devotion constellations, stars, and procs by name, resist, or stat."""
    from gd_stats import summarize_fields_compact

    con = sqlite3.connect(f"file:{os.path.abspath(db_path)}?mode=ro", uri=True)
    try:
        rows = con.execute(
            """SELECT record, display_name, description, fields_json
               FROM records
               WHERE record LIKE 'records/skills/devotion/%'
                 AND display_name IS NOT NULL AND display_name <> ''""").fetchall()
    finally:
        con.close()

    q = query.lower().strip() if query else None
    constellations = {}
    for rec, dn, desc, fj in rows:
        if "/pets/" in rec or "_blank" in rec:
            continue
        fields = json.loads(fj)
        base = rec.rsplit("/", 1)[-1][:-4].lower()
        is_proc = "_skill" in base
        ckey = base.split("_skill", 1)[0]
        if ckey[-1:].isalpha():
            ckey = ckey[:-1]
        group = constellations.setdefault(ckey, {
            "constellation": None, "stars": [], "procs": [], "score": 0.0, "matched": False,
        })
        if not is_proc and not group["constellation"]:
            group["constellation"] = dn
        rscore = _resist_score(fields, resist) if resist else 0.0
        stat_ok = _stat_matches(fields, stat) if stat else True
        name_ok = (q in dn.lower() or q in (desc or "").lower()) if q else True
        summary = summarize_fields_compact(fields)
        if is_proc:
            group["procs"].append({
                "name": dn, "record": rec, "description": desc, **summary,
            })
        elif summary:
            group["stars"].append({"record": rec, **summary})

        if name_ok and stat_ok and (not resist or rscore > 0):
            group["matched"] = True
            group["score"] += rscore + (1.0 if (q and q in dn.lower()) else 0.0)

    out = []
    for ckey, group in constellations.items():
        if not group["matched"]:
            continue
        out.append((
            -group["score"],
            group["constellation"] or ckey,
            {
                "name": group["constellation"] or ckey,
                "starCount": len(group["stars"]) + len(group["procs"]),
                "stars": group["stars"],
                "procs": group["procs"],
            },
        ))
    out.sort(key=lambda x: (x[0], x[1]))
    return [entry for _s, _n, entry in out[:limit]]


def lookup_blueprint(query, db_path=DEFAULT_ITEM_DB, names=None, limit=15):
    """Look up crafting blueprints (ItemArtifactFormula) and their reagents."""
    q = query.lower().strip()
    con = sqlite3.connect(f"file:{os.path.abspath(db_path)}?mode=ro", uri=True)
    try:
        rows = con.execute(
            """SELECT record, display_name, fields_json FROM records
               WHERE fields_json LIKE '%"Class":"ItemArtifactFormula"%'
                 AND (display_name LIKE ? COLLATE NOCASE OR record LIKE ?)
               LIMIT ?""",
            (f"%{q}%", f"%{q}%", limit)).fetchall()
        results = []
        for rec, dn, fj in rows:
            fields = json.loads(fj)
            reagents = []
            base_r = fields.get("reagentBaseBaseName")
            if base_r:
                reagents.append({
                    "item": (names or {}).get(base_r.lower()) or base_r.rsplit("/", 1)[-1],
                    "record": base_r.lower(),
                    "quantity": int(fields.get("reagentBaseQuantity") or 1),
                })
            for i in range(1, 9):
                rrec = fields.get(f"reagent{i}BaseName")
                if rrec:
                    reagents.append({
                        "item": (names or {}).get(rrec.lower()) or rrec.rsplit("/", 1)[-1],
                        "record": rrec.lower(),
                        "quantity": int(fields.get(f"reagent{i}Quantity") or 1),
                    })
            out_rec = fields.get("forcedRandomArtifactName") or fields.get("artifactName")
            results.append({
                "name": dn or rec,
                "record": rec,
                "rarity": fields.get("itemClassification"),
                "creationCost": fields.get("artifactCreationCost"),
                "outputRecord": out_rec.lower() if isinstance(out_rec, str) else None,
                "outputName": (names or {}).get(out_rec.lower()) if isinstance(out_rec, str) else None,
                "reagents": reagents,
            })
        return results
    finally:
        con.close()


def suggest_socket_fixes(view, facts, db_path=DEFAULT_ITEM_DB, per_slot=3):
    """Recommend concrete augments & components for a character's uncapped resists & empty sockets."""
    est = (facts or {}).get("estimatedStats") or {}
    uncapped = est.get("uncappedResistances") or []
    holes = [h for h in (facts or {}).get("gearHoles") or [] if not h.get("optional")]
    char_level = int(view.get("level") or 100)

    # Determine factions where character is at least Respected (>= 5000), Honored (>= 10000), Revered (>= 25000)
    faction_rep = {}
    for f in view.get("factions") or []:
        if f.get("name"):
            faction_rep[f["name"].lower()] = float(f.get("value") or 0)

    def _can_buy_augment(entry):
        fac = (entry.get("faction") or "").lower()
        if not fac:
            return True
        rep = faction_rep.get(fac, 0.0)
        tier = entry.get("estimatedFactionTier")
        if tier == "Revered":
            return rep >= 25000.0
        if tier == "Honored":
            return rep >= 10000.0
        return rep >= 5000.0

    # Target top uncapped resistances (or general defensive options if all capped)
    priority_resists = [u["resistance"] for u in uncapped[:4]]
    recommendations = []

    for hole in holes:
        slot = hole["slot"]
        missing = hole.get("missing") or []
        if "item" in missing:
            continue
        slot_rec = {"slot": slot, "missing": missing, "suggestions": {}}
        for sock_kind in ("component", "augment"):
            if sock_kind not in missing:
                continue
            candidates = []
            seen = set()
            for res in (priority_resists or [None]):
                hits = search_sockets(
                    kind=sock_kind, slot=slot, resist=res,
                    max_level=char_level, limit=15, db_path=db_path)
                for h in hits:
                    if sock_kind == "augment" and not _can_buy_augment(h):
                        continue
                    if h["record"] in seen:
                        continue
                    seen.add(h["record"])
                    # Score by how many uncapped resistances this socket addresses
                    rdict = h.get("resistances") or {}
                    help_score = 0.0
                    for u in uncapped:
                        rname = u["resistance"]
                        val = rdict.get(rname, 0.0)
                        if rname in ("Fire", "Cold", "Lightning"):
                            val += rdict.get("Elemental", 0.0)
                        val += rdict.get("All", 0.0)
                        if val > 0:
                            help_score += min(val, u["deficit"]) * 1.5 + val * 0.2
                    candidates.append((help_score, h))
            candidates.sort(key=lambda x: (-x[0], x[1]["name"]))
            if candidates:
                slot_rec["suggestions"][sock_kind] = [
                    {
                        "name": c["name"],
                        "requiredLevel": c.get("requiredLevel"),
                        "faction": c.get("faction"),
                        "resistances": c.get("resistances"),
                        "stats": c.get("stats"),
                    }
                    for _sc, c in candidates[:per_slot]
                ]
        if slot_rec["suggestions"]:
            recommendations.append(slot_rec)

    # Also highlight factions that are close to Revered (Honored: 10k..24,999)
    # whose Revered augments would directly patch the top uncapped resistances.
    nearby_unlocks = []
    if uncapped:
        top_res = [u["resistance"] for u in uncapped[:3]]
        honored_factions = {
            f["name"]: round(25000.0 - float(f["value"]), 0)
            for f in view.get("factions") or []
            if f.get("name") and 10000.0 <= float(f.get("value") or 0) < 25000.0
        }
        if honored_factions:
            seen_rev = set()
            for res in top_res:
                hits = search_sockets(
                    kind="augment", slot="armor", resist=res,
                    max_level=char_level, limit=20, db_path=db_path)
                for h in hits:
                    fac = h.get("faction")
                    if (fac in honored_factions
                            and h.get("estimatedFactionTier") == "Revered"
                            and h["record"] not in seen_rev):
                        seen_rev.add(h["record"])
                        nearby_unlocks.append({
                            "faction": fac,
                            "repNeededForRevered": int(honored_factions[fac]),
                            "augment": h["name"],
                            "requiredLevel": h.get("requiredLevel"),
                            "resistances": h.get("resistances"),
                        })
            nearby_unlocks.sort(key=lambda x: (x["repNeededForRevered"], x["augment"]))

    result = {
        "character": view.get("name"),
        "level": char_level,
        "difficulty": est.get("difficulty"),
        "uncappedResistances": uncapped,
        "slotRecommendations": recommendations,
        "note": "Augment suggestions are filtered to factions where this character currently has sufficient reputation.",
    }
    if nearby_unlocks:
        result["nearbyReveredUnlocks"] = nearby_unlocks[:6]
    return result


def main():
    ap = argparse.ArgumentParser(description="Grim Dawn ARZ/ARC record resolver")
    ap.add_argument("--build", action="store_true", help="build/update SQLite database")
    ap.add_argument("--build-items", action="store_true",
                    help="build full-field item/skill database (gd_items.sqlite)")
    ap.add_argument("--game-dir", help="Grim Dawn installation directory")
    ap.add_argument("--db", default=DEFAULT_DB, help="SQLite path")
    ap.add_argument("--item-db", default=DEFAULT_ITEM_DB,
                    help="full-field item/skill SQLite path")
    ap.add_argument("--items-search", metavar="TEXT",
                    help="search item/skill records by id, name, or stat field")
    ap.add_argument("--pet-gear", action="store_true",
                    help="list direct and skill-chain pet-related records")
    ap.add_argument("--lookup", metavar="RECORD", help="look up an exact record id")
    ap.add_argument("--search", metavar="TEXT", help="search record ids and names")
    ap.add_argument("--search-items", metavar="NAME_OR_EMPTY", nargs="?", const="",
                    help="GrimTools-style item search (combine with --slot/--rarity/--resist/--stat/--modifies/--bonus-skill/--mastery)")
    ap.add_argument("--search-augments", action="store_true",
                    help="search faction augments (combine with --slot/--resist/--stat/--max-level/--faction)")
    ap.add_argument("--search-components", action="store_true",
                    help="search components (combine with --slot/--resist/--stat/--max-level)")
    ap.add_argument("--lookup-set", metavar="NAME", help="look up an item set and its bonuses")
    ap.add_argument("--lookup-skill", metavar="NAME", help="look up a skill, scaling, and modifying items")
    ap.add_argument("--skill-level", type=int, help="evaluate --lookup-skill at a specific level")
    ap.add_argument("--search-devotions", nargs="?", const="", metavar="TEXT",
                    help="search devotion constellations/procs (combine with --resist/--stat)")
    ap.add_argument("--lookup-blueprint", metavar="NAME", help="look up crafting blueprints & reagents")
    ap.add_argument("--slot", help="slot filter (head, chest, ring, weapon, armor, jewelry, ...)")
    ap.add_argument("--rarity", help="rarity filter (Legendary, Epic, Rare, Magical)")
    ap.add_argument("--resist", help="resistance filter (aether, chaos, vitality, fire, ...)")
    ap.add_argument("--stat", help="stat filter (oa, da, health, attack speed, life steal, ...)")
    ap.add_argument("--modifies", help="items that modify this skill name")
    ap.add_argument("--bonus-skill", help="items that grant +levels to this skill name")
    ap.add_argument("--mastery", help="items that grant +levels to this mastery")
    ap.add_argument("--faction", help="faction filter for --search-augments")
    ap.add_argument("--min-level", type=int, help="minimum level requirement")
    ap.add_argument("--max-level", type=int, help="maximum level requirement")
    ap.add_argument("--limit", type=int, default=30)
    args = ap.parse_args()
    try:
        if args.build:
            build_database(args.game_dir, args.db)
        if args.build_items:
            build_item_database(args.game_dir, args.item_db)
        names = load_name_map(args.db)
        if args.search_items is not None:
            print(json.dumps(search_items(
                name=args.search_items or None, slot=args.slot, rarity=args.rarity,
                resist=args.resist, stat=args.stat, modifies_skill=args.modifies,
                bonus_skill=args.bonus_skill, bonus_mastery=args.mastery,
                min_level=args.min_level, max_level=args.max_level,
                limit=args.limit, db_path=args.item_db, names=names), indent=2))
        elif args.search_augments:
            print(json.dumps(search_sockets(
                kind="augment", slot=args.slot, resist=args.resist, stat=args.stat,
                max_level=args.max_level, faction=args.faction,
                limit=args.limit, db_path=args.item_db), indent=2))
        elif args.search_components:
            print(json.dumps(search_sockets(
                kind="component", slot=args.slot, resist=args.resist, stat=args.stat,
                max_level=args.max_level, limit=args.limit, db_path=args.item_db), indent=2))
        elif args.lookup_set:
            print(json.dumps(lookup_item_set(
                args.lookup_set, db_path=args.item_db, names=names, limit=args.limit), indent=2))
        elif args.lookup_skill:
            print(json.dumps(lookup_skill(
                args.lookup_skill, level=args.skill_level, db_path=args.item_db,
                names=names, limit=args.limit), indent=2))
        elif args.search_devotions is not None:
            print(json.dumps(search_devotions(
                query=args.search_devotions or None, resist=args.resist, stat=args.stat,
                limit=args.limit, db_path=args.item_db), indent=2))
        elif args.lookup_blueprint:
            print(json.dumps(lookup_blueprint(
                args.lookup_blueprint, db_path=args.item_db, names=names, limit=args.limit), indent=2))
        elif args.items_search:
            print(json.dumps(item_query(args.item_db, args.items_search, args.limit),
                             indent=2))
        elif args.pet_gear:
            print(json.dumps(pet_gear_query(args.item_db, args.limit), indent=2))
        elif args.lookup:
            rows = query_database(args.db, args.lookup, 1000)
            exact = [r for r in rows if r["record"] == args.lookup.lower()]
            print(json.dumps(exact[0] if exact else None, indent=2))
        elif args.search:
            print(json.dumps(query_database(args.db, args.search, args.limit), indent=2))
        elif not args.build and not args.build_items:
            ap.error("choose an action flag (see --help)")
    except (DatabaseError, OSError, sqlite3.Error) as exc:
        sys.exit(f"database error: {exc}")


if __name__ == "__main__":
    main()
