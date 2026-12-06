#!/usr/bin/env python3
"""Read-only Grim Dawn 1.3 character inspector.

Examples:
  gd_parser.py --char lEV
  gd_parser.py --char lEV --json
  gd_parser.py --char lEV --watch 2 --diff
  gd_parser.py A/player.gdc --diff B/player.gdc
  gd_parser.py --list
"""

import argparse
import glob
import json
import os
import sys
import time

from gd_crypto import ParseError
from gd_sections import (EQUIP_SLOT_NAMES, parse_formulas, parse_gdc,
                         parse_transfer_stash)
from gd_stats import (compare_items, derive_build_facts, gear_holes,
                      item_records, item_stat_records)

try:
    from db_parser import (DEFAULT_DB, DEFAULT_ITEM_DB, DatabaseError,
                           ItemDatabase, load_name_map, suggest_socket_fixes)
except ImportError:
    DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "gd_records.sqlite")
    DEFAULT_ITEM_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   "gd_items.sqlite")
    DatabaseError = RuntimeError
    ItemDatabase = None
    load_name_map = None
    suggest_socket_fixes = None


MASTERY_NAMES = {
    "class01": "Soldier", "class02": "Demolitionist", "class03": "Occultist",
    "class04": "Nightblade", "class05": "Arcanist", "class06": "Shaman",
    "class07": "Inquisitor", "class08": "Necromancer", "class09": "Oathkeeper",
    "class10": "Berserker",
}
DIFFICULTY_NAMES = {0: "Normal", 1: "Elite", 2: "Ultimate"}
FACTION_NAMES = {
    1: "Devil's Crossing", 2: "Aetherials", 3: "Chthonians",
    4: "Cronley's Gang", 5: "Beasts", 6: "Rovers", 8: "Homestead",
    10: "The Outcast", 11: "Order of Death's Vigil", 12: "Arkovian Undead",
    13: "The Black Legion", 14: "Kymon's Chosen", 15: "Coven of Ugdenbog",
    16: "Barrowholm", 17: "Malmouth Resistance", 18: "Aetherial Vanguard",
    19: "Cult of Bysmiel", 20: "Cult of Dreeg", 21: "Cult of Solael",
    22: "Eldritch Horrors", 23: "Kurn", 24: "Bloodbound", 25: "Traps",
    26: "Dread", 27: "Noktukari", 28: "Asterkarn Dead",
}
ITEM_RECORD_KEYS = (
    "base", "prefix", "suffix", "modifier", "transmute", "component",
    "relicBonus", "augment", "ascended",
)
# GDC `transmute` is an illusion/skin. It never contributes stats or +skills.
STAT_RECORD_KEYS = tuple(key for key in ITEM_RECORD_KEYS if key != "transmute")
NAME_FOLLOW_FIELDS = ("buffSkillName", "petSkillName")
FACTION_FRIENDLY_TIERS = (
    (25000, "Revered"), (10000, "Honored"), (5000, "Respected"),
    (1500, "Friendly"), (0, "Tolerated"),
)
FACTION_HOSTILE_TIERS = (
    (20000, "Nemesis"), (8000, "Hated"), (1500, "Despised"), (1, "Hostile"),
)


def record_basename(record):
    base = record.rsplit("/", 1)[-1]
    return base[:-4] if base.endswith(".dbr") else base


def humanize(record):
    return record_basename(record).replace("_", " ") if record else ""


def mastery_name(record):
    lowered = record.lower()
    base = record_basename(lowered)
    for class_id, name in MASTERY_NAMES.items():
        if (f"/{class_id}/" in lowered or f"/player{class_id}/" in lowered
                or lowered.endswith(f"/{class_id}.dbr") or class_id in base):
            return name
    return None


def is_mastery_bar(record):
    base = record_basename(record).lower()
    return ("mastery" in base or base.startswith("_classtraining_")
            or base in MASTERY_NAMES)


def classify_skills(skill_block):
    masteries, skills, devotions, other = [], [], [], []
    for skill in skill_block.get("skills", []):
        record = skill["name"]
        lowered = record.lower()
        if is_mastery_bar(record) and mastery_name(record):
            masteries.append(skill)
        elif "/devotion/" in lowered:
            devotions.append(skill)
        elif "/playerclass" in lowered or "/class" in lowered:
            skills.append(skill)
        else:
            other.append(skill)
    return masteries, skills, devotions, other


def resolve_record(record, names=None):
    if names and record.lower() in names:
        return names[record.lower()]
    mastery = mastery_name(record)
    if mastery and is_mastery_bar(record):
        return mastery
    return humanize(record)


def _item_source(item):
    """Accept a raw save item or a build_view() item with a records dict."""
    if item.get("records") and not item.get("base"):
        return item["records"]
    return item


def item_records(item):
    source = _item_source(item)
    return {key: source[key] for key in ITEM_RECORD_KEYS if source.get(key)}


def item_stat_records(item):
    """Record ids that contribute mechanics. Illusions are excluded."""
    source = _item_source(item)
    return {key: source[key] for key in STAT_RECORD_KEYS if source.get(key)}


def faction_tier(value):
    """Map a stored reputation value to the in-game tier name."""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    if value >= 0:
        for threshold, label in FACTION_FRIENDLY_TIERS:
            if value >= threshold:
                return label
        return "Tolerated"
    magnitude = abs(value)
    for threshold, label in FACTION_HOSTILE_TIERS:
        if magnitude >= threshold:
            return label
    return "Hostile"


def item_display(item, names=None):
    def resolve(record):
        return resolve_record(record, names) if record else ""

    parts = [resolve(item.get(key)) for key in ("prefix", "base", "suffix")]
    label = " ".join(part for part in parts if part) or "(empty)"
    extras = []
    for key, prefix in (("component", "+"), ("relicBonus", "bonus:"),
                        ("augment", "aug:"), ("transmute", "trans:"),
                        ("ascended", "asc:")):
        if item.get(key):
            extras.append(prefix + resolve(item[key]))
    if item.get("stackCount", 0) > 1:
        extras.append(f"x{item['stackCount']}")
    return label + (" [" + ", ".join(extras) + "]" if extras else "")


def item_view(item, names=None, slot=None):
    result = {
        "label": item_display(item, names),
        "records": item_records(item),
        "seed": item.get("seed"),
        "attached": bool(item.get("attached")),
    }
    if slot:
        result["slot"] = slot
    return result


GEAR_CLASSES = (
    "armor", "weapon", "itemartifact", "itemrelic", "itemenchantment",
)
EFFECT_PREFIXES = (
    "character", "defensive", "offensive", "retaliation", "conversion",
    "augment", "modifiedskill", "modifierskill", "itemskill", "pet",
    "skill", "spawn", "racial", "damageabsorption", "lifemonitor",
    "energymonitor",
)
RECORD_REF_FIELDS = {
    "petbonusname", "itemskillname", "buffskillname", "petskillname",
    "spawnobjects",
}


def iter_character_items(save, include_stash=False):
    """Yield item locations and raw save items in stable UI order."""
    inventory = save.get("inventory", {})
    for index, item in enumerate(inventory.get("equipment", []), 1):
        yield ({"kind": "equipment",
                "slot": item.get("slot", f"slot{index}")}, item)
    active = 2 if inventory.get("useAlternate") else 1
    for set_number, key in ((1, "weapon1"), (2, "weapon2")):
        for position, item in enumerate(inventory.get(key, []), 1):
            yield ({"kind": "weapon", "set": set_number,
                    "position": position, "active": set_number == active}, item)
    for bag, sack in enumerate(inventory.get("sacks", []), 1):
        for position, item in enumerate(sack, 1):
            yield ({"kind": "bag", "bag": bag, "position": position}, item)
    if include_stash:
        stash = save.get("character_stash", {})
        for tab, items in enumerate(stash.get("tabs", []), 1):
            for position, item in enumerate(items.get("items", []), 1):
                yield ({"kind": "stash", "tab": tab,
                        "position": position}, item)


def _effect_fields(fields):
    """Keep gameplay mechanics while dropping meshes, sounds and UI data."""
    effects = {}
    for key, value in fields.items():
        lowered = key.lower()
        if lowered == "characterbaseattackspeedtag":
            continue
        if (lowered in RECORD_REF_FIELDS
                or ("skillname" in lowered and lowered != "itemskillautocontroller")
                or any(noise in lowered for noise in
                       ("bitmap", "sound", "description", "displayname",
                        "fxpak"))):
            continue
        if lowered.startswith(EFFECT_PREFIXES):
            effects[key] = value
    return effects


def _first_ref(value):
    if isinstance(value, (list, tuple)):
        return next((entry for entry in value if entry), None)
    return value


def _chained_display_name(record, row, rows, names, depth=4):
    """Resolve controller/buff wrappers to the name the player sees."""
    if depth <= 0:
        return None
    if row and row.get("display_name"):
        return row["display_name"]
    lowered = (row or {}).get("record", record) or record
    lowered = lowered.lower()
    if names and names.get(lowered):
        return names[lowered]
    fields = (row or {}).get("fields") or {}
    for key in NAME_FOLLOW_FIELDS:
        ref = _first_ref(fields.get(key))
        if not ref:
            continue
        ref = str(ref).lower()
        if names and names.get(ref):
            return names[ref]
        found = _chained_display_name(ref, rows.get(ref), rows, names, depth - 1)
        if found:
            return found
    return None


def _iter_conversions(effects):
    """Yield (in_type, out_type, percent) for conversion* field groups."""
    groups = {}
    for key, value in (effects or {}).items():
        lowered = key.lower()
        if lowered.startswith("conversionintype"):
            groups.setdefault(key[len("conversionInType"):], {})["in"] = value
        elif lowered.startswith("conversionouttype"):
            groups.setdefault(key[len("conversionOutType"):], {})["out"] = value
        elif lowered.startswith("conversionpercentage"):
            groups.setdefault(key[len("conversionPercentage"):], {})["percent"] = value
    for conv in groups.values():
        if "in" in conv and "out" in conv and conv.get("percent") not in (None, ""):
            try:
                percent = float(conv["percent"])
            except (TypeError, ValueError):
                continue
            yield conv["in"], conv["out"], percent


def _paired_skill_modifiers(fields):
    """Pair modifierSkillNameN with modifiedSkillNameN on an item/affix."""
    modified, modifiers = {}, {}
    for key, value in (fields or {}).items():
        lowered = key.lower()
        ref = _first_ref(value)
        if not ref:
            continue
        if lowered.startswith("modifiedskillname"):
            modified[key[len("modifiedSkillName"):]] = str(ref).lower()
        elif lowered.startswith("modifierskillname"):
            modifiers[key[len("modifierSkillName"):]] = str(ref).lower()
    return [(mod_rec, modified[suffix])
            for suffix, mod_rec in modifiers.items() if suffix in modified]


def _skill_caps(record, rows, names=None, depth=4):
    row = rows.get((record or "").lower())
    fields = (row or {}).get("fields") or {}
    max_level = fields.get("skillMaxLevel")
    ultimate = fields.get("skillUltimateLevel")
    if max_level is not None:
        return max_level, ultimate
    if depth <= 0:
        return None, None
    for key in NAME_FOLLOW_FIELDS:
        ref = _first_ref(fields.get(key))
        if ref:
            return _skill_caps(str(ref), rows, names, depth - 1)
    return None, None


def _record_summary(record, role, rows, outgoing, names=None):
    row = rows.get(record.lower())
    if not row:
        return {"role": role, "record": record, "missing": True,
                "name": (names or {}).get(record.lower()) or humanize(record)}
    fields = row["fields"]
    result = {
        "role": role,
        "record": row["record"],
        "name": (_chained_display_name(record, row, rows, names)
                 or humanize(row["record"])),
        "class": fields.get("Class"),
        "classification": fields.get("itemClassification"),
        "itemLevel": fields.get("itemLevel"),
        "requiredLevel": fields.get("levelRequirement"),
        "petRelated": row["is_pet"],
    }
    effects = _effect_fields(fields)
    if effects:
        result["effects"] = effects
    refs = []
    for edge in outgoing.get(row["record"], []):
        target = rows.get(edge["target_record"])
        reference = {
            "field": edge["field"],
            "record": edge["target_record"],
            "name": (_chained_display_name(
                         edge["target_record"], target, rows, names)
                     or humanize(edge["target_record"])),
            "petRelated": bool((target or {}).get("is_pet")),
        }
        level_field = edge["field"].replace("Name", "Level")
        level = fields.get(level_field)
        if level is None and edge["field"] == "itemSkillName":
            level = fields.get("itemSkillLevelEq", fields.get("itemSkillLevel"))
        if level is not None:
            reference["level"] = level
        refs.append(reference)
    if refs:
        result["references"] = refs
    return {key: value for key, value in result.items() if value is not None}


def _reachable_records(roots, outgoing, max_depth=4):
    seen = set(record.lower() for record in roots)
    frontier = set(seen)
    for _ in range(max_depth):
        following = {edge["target_record"] for source in frontier
                     for edge in outgoing.get(source, [])}
        following -= seen
        if not following:
            break
        seen.update(following)
        frontier = following
    return seen


def _is_mechanic_edge(field):
    lowered = field.lower()
    return (field in ("itemSkillName", "buffSkillName", "petSkillName",
                      "petBonusName", "spawnObjects")
            or lowered.startswith("modifierskillname"))


def _comparison_slot(item_class):
    lowered = item_class.lower()
    suffix_slots = {
        "head": "head", "chest": "chest", "legs": "legs",
        "feet": "feet", "hands": "hands", "waist": "waist",
        "shoulders": "shoulders", "ring": "ring", "amulet": "neck",
        "medal": "medal", "shield": "offhand", "offhand": "offhand",
    }
    for suffix, slot in suffix_slots.items():
        if lowered.endswith("_" + suffix):
            return slot
    if lowered.startswith("weapon"):
        return "weapon"
    if lowered == "itemartifact":
        return "relic"
    if lowered == "itemrelic":
        return "component"
    if lowered == "itemenchantment":
        return "augment"
    return None


def build_gear_report(save, names, item_db_path=DEFAULT_ITEM_DB,
                      item_filter="gear", include_stash=False):
    """Build a universal, DB-backed equipment/inventory mechanics report."""
    if ItemDatabase is None:
        raise DatabaseError("db_parser item support is unavailable")
    located = list(iter_character_items(save, include_stash))
    roots = {record.lower() for _location, item in located
             for record in item_stat_records(item).values()}
    with ItemDatabase(item_db_path) as database:
        metadata = database.metadata()
        graph = database.graph(roots, max_depth=4, gear_only=True)
    rows = graph["records"]
    outgoing = {}
    for edge in graph["references"]:
        outgoing.setdefault(edge["source_record"], []).append(edge)
    mechanic_outgoing = {
        source: [edge for edge in edges if _is_mechanic_edge(edge["field"])]
        for source, edges in outgoing.items()
    }

    report_items = []
    for location, item in located:
        records = item_records(item)
        stat_records = item_stat_records(item)
        base = rows.get(stat_records.get("base", "").lower())
        item_class = str((base or {}).get("fields", {}).get("Class", "")).lower()
        reachable = _reachable_records(stat_records.values(), mechanic_outgoing)
        pet_related = any(rows.get(record, {}).get("is_pet")
                          for record in reachable)
        always_include = location["kind"] in ("equipment", "weapon")
        if item_filter == "pet" and not pet_related and not always_include:
            continue
        if (item_filter == "gear" and not always_include
                and not item_class.startswith(GEAR_CLASSES)):
            continue

        mechanics = []
        root_ids = {record.lower() for record in stat_records.values()}
        for record in sorted(reachable - root_ids):
            mechanics.append(_record_summary(
                record, "referenced", rows, outgoing, names))
        parts = []
        for role, record in records.items():
            if role == "transmute":
                parts.append({
                    "role": "illusion",
                    "record": record,
                    "name": resolve_record(record, names),
                    "cosmetic": True,
                })
            else:
                parts.append(_record_summary(
                    record, role, rows, outgoing, names))
        facets = set()
        for record in reachable:
            row = rows.get(record, {})
            effects = _effect_fields(row.get("fields", {}))
            if row.get("is_pet"):
                facets.add("pet")
            if any(key.lower().startswith("retaliation") for key in effects):
                facets.add("retaliation")
            if any(key.lower().startswith("conversion") for key in effects):
                facets.add("conversion")
            if outgoing.get(record):
                facets.add("skills")
        entry = {
            "location": location,
            "label": item_display(item, names),
            "seed": item.get("seed"),
            "candidateFor": _comparison_slot(item_class),
            "facets": sorted(facets),
            "parts": parts,
        }
        if mechanics:
            entry["referencedMechanics"] = mechanics
        report_items.append(entry)

    return {
        "character": save.get("header", {}).get("name"),
        "level": save.get("character_bio", {}).get(
            "level", save.get("header", {}).get("level")),
        "filter": item_filter,
        "itemDatabaseFormat": metadata.get("format"),
        "items": report_items,
        "notes": [
            "Raw field names are preserved so no build type or damage type is guessed.",
            "Random-affix values may be level-scaled or seed-rolled in game; compare the tooltip for exact rolled values.",
            "GDC transmute records are illusions/skins (role=illusion) and do not contribute stats or +skills.",
        ],
    }


def _autocast_bindings(skill_block, names):
    """Collect devotion autocasts from class skills, item skills and subskills.

    Grim Dawn stores a proc's host on the host skill as autoCastSkill, not on
    the devotion node. Item-granted skills (relics, granted abilities) live in
    itemSkills, not the mastery skill list.
    """
    bindings = []
    binding_by_proc = {}

    def add(host_record, proc, controller, via, item_name=None, item_slot=None):
        if not proc:
            return
        host_label = item_name or host_record
        binding = {
            "devotion": resolve_record(proc, names),
            "devotionRecord": proc,
            "boundTo": resolve_record(host_label, names),
            "boundToRecord": host_record,
            "boundVia": via,
            "autoCastController": controller or "",
        }
        if item_slot is not None:
            binding["itemSlot"] = item_slot
        bindings.append(binding)
        binding_by_proc.setdefault(proc.lower(), []).append(binding)

    for skill in skill_block.get("skills", []):
        add(skill.get("name"), skill.get("autoCastSkill"),
            skill.get("autoCastController"), "skill")
    for skill in skill_block.get("itemSkills") or []:
        add(skill.get("name"), skill.get("autoCastSkill"),
            skill.get("autoCastController"), "itemSkill",
            item_name=skill.get("itemName") or skill.get("name"),
            item_slot=skill.get("itemSlot"))
    for skill in skill_block.get("subSkills") or []:
        add(skill.get("parent") or skill.get("name"), skill.get("autoCastSkill"),
            skill.get("autoCastController"), "subSkill")
    return bindings, binding_by_proc


def _devotion_view(devotions, skill_block, names):
    bindings, binding_by_proc = _autocast_bindings(skill_block, names)

    groups = {}
    for devotion in devotions:
        base = record_basename(devotion["name"]).lower()
        key = base.split("_skill", 1)[0]
        if key[-1:].isalpha():
            key = key[:-1]
        group = groups.setdefault(key, {
            "name": None, "starsAllocated": 0, "trackedNodes": 0,
            "residualNodes": 0, "procs": [], "records": [],
        })
        group["trackedNodes"] += 1
        allocated = devotion["level"] > 0
        display = resolve_record(devotion["name"], names)
        if not allocated:
            group["residualNodes"] += 1
            continue
        group["starsAllocated"] += 1
        group["records"].append(devotion["name"])
        if "_skill" in base:
            proc = {
                "name": display,
                "rank": devotion["devotionLevel"],
                "experience": devotion["experience"],
                "record": devotion["name"],
            }
            bound = binding_by_proc.get(devotion["name"].lower()) or []
            if bound:
                primary = bound[0]
                proc.update(boundTo=primary["boundTo"],
                            boundToRecord=primary["boundToRecord"],
                            boundVia=primary["boundVia"])
                if len(bound) > 1:
                    proc["boundToAll"] = [
                        {"boundTo": entry["boundTo"],
                         "boundToRecord": entry["boundToRecord"],
                         "boundVia": entry["boundVia"]}
                        for entry in bound]
            group["procs"].append(proc)
        elif not group["name"]:
            group["name"] = display
    constellations = []
    for key, group in groups.items():
        if group["starsAllocated"]:
            group["name"] = group["name"] or key
            if not group["residualNodes"]:
                group.pop("residualNodes", None)
            constellations.append(group)
    return constellations, bindings


def build_view(save, names=None):
    """Turn a fully parsed save into a compact, stable, AI-readable snapshot."""
    header = save.get("header", {})
    info = save.get("character_info", {})
    bio = save.get("character_bio", {})
    difficulty_code = info.get("difficulty")
    base_difficulty = (difficulty_code & 0x0F
                       if isinstance(difficulty_code, int) else difficulty_code)
    view = {
        "file": save["file"],
        "gdcVersion": save.get("gdcVersion"),
        "name": header.get("name"),
        "classTag": header.get("tag"),
        "className": resolve_record(header["tag"], names) if header.get("tag") else None,
        "expansionMask": header.get("expansionMask"),
        "level": bio.get("level", header.get("level")),
        "experience": bio.get("experience"),
        "hardcore": bool(header.get("hardcore")),
        "difficulty": DIFFICULTY_NAMES.get(
            base_difficulty, f"unknown({difficulty_code})"),
        "difficultyCode": difficulty_code,
        "greatestDifficulty": DIFFICULTY_NAMES.get(
            info.get("greatestDifficulty"),
            f"unknown({info.get('greatestDifficulty')})"),
        "money": info.get("money"),
        "baseAttributes": {
            key: round(bio.get(key, 0), 1)
            for key in ("physique", "cunning", "spirit", "health", "energy")
        },
        "derivedSheetStats": {
            "available": False,
            "reason": ("player.gdc stores unmodified bio values, not the live "
                       "character-sheet totals after gear, skills and devotions"),
        },
        "unspent": {
            "attribute": bio.get("attributePointsUnspent"),
            "skill": bio.get("skillPointsUnspent"),
            "devotion": bio.get("devotionPointsUnspent"),
            "devotionTotalUnlocked": bio.get("totalDevotionUnlocked"),
        },
        "warnings": save["warnings"],
        "skippedSections": save["skippedSections"],
    }
    if isinstance(difficulty_code, int):
        view["challenge"] = {0: None, 1: "Veteran", 3: "Ascendant"}.get(
            (difficulty_code >> 4) & 3,
            f"unknown({(difficulty_code >> 4) & 3})")
        view["gameMode"] = {0: "Campaign", 1: "Crucible"}.get(
            (difficulty_code >> 6) & 3, "Custom")

    skill_block = save.get("character_skills", {})
    masteries, skills, devotions, other = classify_skills(skill_block)
    view["masteries"] = [{
        "name": mastery_name(entry["name"]) or humanize(entry["name"]),
        "level": entry["level"], "record": entry["name"],
    } for entry in masteries]
    view["skills"] = [{
        "name": resolve_record(entry["name"], names),
        "level": entry["level"], "enabled": bool(entry["enabled"]),
        "record": entry["name"],
    } for entry in skills]
    view["devotions"], view["devotionBindings"] = _devotion_view(
        devotions, skill_block, names)
    if other:
        view["otherSkillRecords"] = [
            {"record": entry["name"], "level": entry["level"]} for entry in other]
    view["skillMeta"] = {
        "masteriesAllowed": skill_block.get("masteriesAllowed"),
        "skillReclamationPointsUsed": skill_block.get("skillReclamationPointsUsed"),
        "devotionReclamationPointsUsed": skill_block.get(
            "devotionReclamationPointsUsed"),
        "itemSkills": skill_block.get("itemSkills", []),
        "subSkills": skill_block.get("subSkills", []),
    }

    view["factions"] = [{
        "index": index,
        "name": FACTION_NAMES.get(index),
        "nameVerified": index in FACTION_NAMES,
        "value": round(faction["value"], 1),
        "unlocked": bool(faction["unlocked"]),
        "modified": bool(faction["modified"]),
    } for index, faction in enumerate(save.get("faction_pack", {}).get("list", []))]

    inventory = save.get("inventory", {})
    view["equipment"] = [
        item_view(item, names, item.get("slot", f"slot{index}"))
        for index, item in enumerate(inventory.get("equipment", []))]
    view["weapons"] = {
        "set1": [item_view(item, names) for item in inventory.get("weapon1", [])],
        "set2": [item_view(item, names) for item in inventory.get("weapon2", [])],
        "usingAlternate": bool(inventory.get("useAlternate")),
    }
    if inventory.get("sacks"):
        view["inventoryItems"] = sum(len(sack) for sack in inventory["sacks"])
        view["sacks"] = [[item_view(item, names) for item in sack]
                         for sack in inventory["sacks"]]
    elif inventory.get("sackItemCounts"):
        view["inventoryItems"] = sum(inventory["sackItemCounts"])

    stash = save.get("character_stash", {})
    if stash:
        view["stash"] = {
            "tabs": stash.get("tabsPurchased"),
            "itemCount": sum(tab["itemCount"] for tab in stash.get("tabs", [])),
        }
        if any("items" in tab for tab in stash.get("tabs", [])):
            view["stash"]["items"] = [
                [item_view(item, names) for item in tab.get("items", [])]
                for tab in stash["tabs"]]

    stats = save.get("play_stats", {})
    if stats:
        seconds = stats.get("playTime", 0)
        view["playStats"] = {
            "playTimeSeconds": seconds,
            "playTime": f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m",
            "deaths": stats.get("deaths"), "kills": stats.get("kills"),
            "heroKills": stats.get("heroKills"),
            "championKills": stats.get("championKills"),
            "bossKills": stats.get("bossKills"),
            "shrinesRestored": stats.get("shrinesRestored"),
            "shatteredRealmSouls": stats.get("shatteredRealmSouls"),
            "shatteredRealmEssence": stats.get("shatteredRealmEssence"),
            "crucibleBestWave": stats.get("survivalWaveTier"),
            "crucibleBestScore": stats.get("greatestSurvivalScore"),
        }
    return view


def render_text(view, facts=None):
    lines = []
    masteries = "/".join(
        f"{m['name']} {m['level']}" for m in view["masteries"]) or "none"
    hardcore = ", hardcore" if view["hardcore"] else ""
    class_name = view.get("className")
    class_note = f" {class_name}" if class_name and not class_name.startswith("tag") else ""
    lines.append(f"{view['name']} - level {view['level']}{class_note} "
                 f"({view['difficulty']}{hardcore})")
    lines.append(f"  masteries: {masteries}")
    lines.append(f"  xp: {view['experience']}  money: {view['money']}")
    attr, unspent = view["baseAttributes"], view["unspent"]
    lines.append(f"  unmodified bio: physique {attr['physique']}  "
                 f"cunning {attr['cunning']}  spirit {attr['spirit']}  |  "
                 f"base health {attr['health']}  base energy {attr['energy']}")
    if facts and facts.get("estimatedStats"):
        est = facts["estimatedStats"]
        res_bits = []
        for rname, rinfo in (est.get("resistances") or {}).items():
            mark = "!" if rinfo["estimated"] < rinfo["cap"] else ""
            res_bits.append(f"{rname} {rinfo['estimated']:g}%{mark}")
        lines.append("  est. resists (" + est.get("difficulty", "") + "): " + "  ".join(res_bits))
    else:
        lines.append("  sheet totals/resistances: not serialized in player.gdc")
    lines.append(f"  unspent: {unspent['attribute']} attr, {unspent['skill']} skill, "
                 f"{unspent['devotion']} devotion "
                 f"(of {unspent['devotionTotalUnlocked']} unlocked)")
    if view["skills"]:
        lines.append(f"  skills ({len(view['skills'])}):")
        for skill in view["skills"]:
            lines.append(f"    {skill['level']:>3}  {skill['name']}"
                         + ("" if skill["enabled"] else "  (disabled)"))
    if view["devotions"]:
        lines.append(f"  devotions ({len(view['devotions'])} constellations):")
        for devotion in view["devotions"]:
            proc = ", ".join(
                f"{entry['name']} rank {entry['rank']}"
                + (f" -> {entry['boundTo']}" if entry.get("boundTo")
                   else " -> (unbound)")
                for entry in devotion["procs"])
            lines.append(f"    {devotion['starsAllocated']:>2} star(s)  "
                         f"{devotion['name']}" + (f"  [{proc}]" if proc else ""))
    if view["factions"]:
        lines.append("  factions:")
        for faction in view["factions"]:
            if faction["value"] or faction["unlocked"]:
                name = faction["name"] or f"faction#{faction['index']}"
                lines.append(f"    {name:<24} {faction['value']:>9}")
    if view["equipment"]:
        lines.append("  equipment:")
        for item in view["equipment"]:
            lines.append(f"    {item['slot']:<10} {item['label']}")
    weapons = view["weapons"]
    if weapons["set1"] or weapons["set2"]:
        set1 = [item["label"] for item in weapons["set1"]]
        set2 = [item["label"] for item in weapons["set2"]]
        lines.append(f"  weapons: set1={set1} set2={set2} "
                     f"(alt={'on' if weapons['usingAlternate'] else 'off'})")
    if view.get("inventoryItems") is not None:
        lines.append(f"  inventory: {view['inventoryItems']} item(s) in "
                     f"{len(view.get('sacks', []))} bag(s)")
    if view.get("stash"):
        lines.append(f"  personal stash: {view['stash']['tabs']} tab(s), "
                     f"{view['stash']['itemCount']} item(s)")
    if view.get("playStats"):
        stats = view["playStats"]
        lines.append(f"  playtime {stats['playTime']}  deaths {stats['deaths']}  "
                     f"kills {stats['kills']}  shrines {stats['shrinesRestored']}")
    if facts and facts.get("activeSets"):
        sets_str = ", ".join(f"{s['name']} ({s['equipped']}/{s['total']})"
                             for s in facts["activeSets"])
        lines.append(f"  item sets: {sets_str}")
    if view["warnings"]:
        lines.append("  WARNINGS:")
        lines.extend(f"    - {warning}" for warning in view["warnings"])
    return "\n".join(lines)


SAVE_GLOBS = (
    "~/.local/share/Steam/userdata/*/219990/remote/save/*/*/player.gdc",
    "~/.steam/steam/userdata/*/219990/remote/save/*/*/player.gdc",
    "~/.steam/steam/steamapps/compatdata/219990/pfx/drive_c/users/steamuser/"
    "Documents/My Games/Grim Dawn/Save/*/*/player.gdc",
    "~/.local/share/Steam/steamapps/compatdata/219990/pfx/drive_c/users/steamuser/"
    "Documents/My Games/Grim Dawn/Save/*/*/player.gdc",
    "~/Documents/My Games/Grim Dawn/Save/*/*/player.gdc",
)


SAVE_ROOT_GLOBS = (
    "~/.local/share/Steam/userdata/*/219990/remote/save",
    "~/.steam/steam/userdata/*/219990/remote/save",
    "~/.steam/steam/steamapps/compatdata/219990/pfx/drive_c/users/steamuser/"
    "Documents/My Games/Grim Dawn/Save",
    "~/.local/share/Steam/steamapps/compatdata/219990/pfx/drive_c/users/steamuser/"
    "Documents/My Games/Grim Dawn/Save",
    "~/Documents/My Games/Grim Dawn/Save",
)


def find_saves():
    found = []
    for pattern in SAVE_GLOBS:
        found.extend((os.path.getmtime(path), path)
                     for path in glob.glob(os.path.expanduser(pattern)))
    seen, result = set(), []
    for modified, path in sorted(found, reverse=True):
        real = os.path.realpath(path)
        if real not in seen:
            seen.add(real)
            result.append((modified, path))
    return result


def find_shared_files(kind="transfer", hardcore=False):
    """Discover shared transfer.gst/.gsh or formulas.gst/.gsh files."""
    ext = "gsh" if hardcore else "gst"
    filename = f"{kind}.{ext}"
    found = []
    for root_glob in SAVE_ROOT_GLOBS:
        for root in glob.glob(os.path.expanduser(root_glob)):
            candidate = os.path.join(root, filename)
            if os.path.isfile(candidate):
                found.append((os.path.getmtime(candidate), candidate))
    seen, result = set(), []
    for modified, path in sorted(found, reverse=True):
        real = os.path.realpath(path)
        if real not in seen:
            seen.add(real)
            result.append((modified, path))
    return result


def build_transfer_stash_view(parsed, names=None, filter_text=None):
    """Turn a parsed transfer.gst into an AI-readable shared stash summary."""
    q = filter_text.lower().strip() if filter_text else None
    tabs_out = []
    total_items = 0
    matched_items = 0
    for idx, tab in enumerate(parsed.get("tabs") or [], 1):
        items_out = []
        for item in tab.get("items") or []:
            total_items += 1
            iv = item_view(item, names)
            if q and q not in iv["label"].lower() and not any(
                    q in r.lower() for r in iv["records"].values()):
                continue
            matched_items += 1
            items_out.append(iv)
        tab_entry = {
            "tab": idx,
            "title": tab.get("title") or f"Tab {idx}",
            "itemCount": tab.get("itemCount", len(tab.get("items") or [])),
            "items": items_out,
        }
        if not q or items_out:
            tabs_out.append(tab_entry)
    return {
        "file": parsed.get("file"),
        "version": parsed.get("version"),
        "mod": parsed.get("mod") or "",
        "tabsPurchased": parsed.get("tabsPurchased"),
        "totalItems": total_items,
        "matchedItems": matched_items if q else total_items,
        "filter": filter_text,
        "tabs": tabs_out,
        "warnings": parsed.get("warnings") or [],
    }


def build_formulas_view(parsed, names=None, filter_text=None):
    """Turn a parsed formulas.gst into a readable list of learned blueprints."""
    q = filter_text.lower().strip() if filter_text else None
    out = []
    for entry in parsed.get("formulas") or []:
        rec = entry["record"]
        label = resolve_record(rec, names)
        if q and q not in label.lower() and q not in rec.lower():
            continue
        out.append({"name": label, "record": rec})
    return {
        "file": parsed.get("file"),
        "version": parsed.get("version"),
        "totalKnown": parsed.get("count", len(parsed.get("formulas") or [])),
        "matched": len(out),
        "filter": filter_text,
        "blueprints": out,
        "warnings": parsed.get("warnings") or [],
    }


def compare_bag_candidates(save, names=None, item_db_path=DEFAULT_ITEM_DB,
                           include_stash=False, include_sockets=False):
    """Compare equippable items in bags (and optional stash) against equipped slots."""
    view = build_view(save, names)
    equipped_by_slot = {}
    for item in view.get("equipment") or []:
        slot = (item.get("slot") or "").lower()
        if "ring" in slot:
            equipped_by_slot.setdefault("ring", []).append(item)
        else:
            equipped_by_slot[slot] = [item]
    weapons = view.get("weapons") or {}
    active_key = "set2" if weapons.get("usingAlternate") else "set1"
    active_weps = weapons.get(active_key) or []
    if active_weps:
        equipped_by_slot["weapon"] = active_weps
        if len(active_weps) > 1:
            equipped_by_slot["offhand"] = [active_weps[1]]

    located = [
        (loc, item) for loc, item in iter_character_items(save, include_stash)
        if loc["kind"] in ("bag", "stash")
    ]
    roots = {r.lower() for _loc, item in located for r in item_stat_records(item).values()}
    with ItemDatabase(item_db_path) as database:
        base_rows = database.records(roots)

    comparisons = []
    for loc, item in located:
        base_rec = item_stat_records(item).get("base", "").lower()
        item_class = str((base_rows.get(base_rec) or {}).get("fields", {}).get("Class", ""))
        cslot = _comparison_slot(item_class)
        if not cslot or cslot in ("component", "augment"):
            continue
        targets = equipped_by_slot.get(cslot) or []
        cand_view = item_view(item, names)
        if not targets:
            comparisons.append({
                "location": loc,
                "slot": cslot,
                "candidate": cand_view["label"],
                "equipped": None,
                "comparison": compare_items(
                    None, item, names=names, item_db_path=item_db_path,
                    include_sockets=include_sockets),
            })
            continue
        for eq in targets:
            comparisons.append({
                "location": loc,
                "slot": eq.get("slot") or cslot,
                "candidate": cand_view["label"],
                "equipped": eq.get("label"),
                "comparison": compare_items(
                    eq, item, names=names, item_db_path=item_db_path,
                    include_sockets=include_sockets),
            })
    return {
        "character": view.get("name"),
        "level": view.get("level"),
        "includeSockets": include_sockets,
        "candidateCount": len(comparisons),
        "comparisons": comparisons,
    }


def char_name_of(path):
    return os.path.basename(os.path.dirname(path)).lstrip("_")


def pick_save(args):
    if args.path:
        return os.path.expanduser(args.path)
    saves = find_saves()
    if not saves:
        sys.exit("no player.gdc found under known Grim Dawn save locations")
    if args.char:
        fragment = args.char.lower()
        matches = [path for _, path in saves
                   if fragment in char_name_of(path).lower()]
        if not matches:
            sys.exit(f"no character matching '{args.char}'; "
                     f"known: {[char_name_of(path) for _, path in saves]}")
        return matches[0]
    return saves[0][1]


def flatten(value, prefix=""):
    result = {}
    if isinstance(value, dict):
        for key, child in value.items():
            result.update(flatten(child, f"{prefix}.{key}" if prefix else str(key)))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            result.update(flatten(child, f"{prefix}[{index}]"))
    else:
        result[prefix] = value
    return result


def diff_views(old, new):
    """Exhaustive flat key diff. Useful when nothing should be hidden."""
    before, after = flatten(old), flatten(new)
    lines = []
    for key in sorted(set(before) | set(after)):
        if key == "file":
            continue
        if key not in before:
            lines.append(f"+ {key} = {after[key]!r}")
        elif key not in after:
            lines.append(f"- {key} (was {before[key]!r})")
        elif before[key] != after[key]:
            lines.append(f"~ {key}: {before[key]!r} -> {after[key]!r}")
    return lines


def _floor(value, grain):
    """Quantize a numeric value so small churn stays silent for a live feed."""
    if not isinstance(value, (int, float)):
        return value
    return int(value // grain) * grain


#: numeric churn below these grains is treated as noise for realtime assessment
XP_GRAIN, MONEY_GRAIN, KILL_GRAIN, FACTION_GRAIN = 20000, 2000, 1000, 1000


def semantic_diff(old, new):
    """Gameplay-meaningful change feed for realtime agent assessment.

    Compares two build_view() snapshots and reports only what an agent should
    care about: identity/level/points, mastery and skill changes, devotion
    star/proc changes, gear and weapon swaps, inventory/stash counts, faction
    tier movements and play-stat milestones. Pure volatility (item seeds,
    attached flags, record ids, devotion creature XP, per-tick money/XP/kills,
    playtime seconds) is suppressed so the feed stays low-noise.
    """
    if old is None or new is None:
        return ["(no prior snapshot to compare)"]
    lines = []

    # Identity / mode.
    for key in ("name", "difficulty", "gameMode", "hardcore",
                "expansionMask", "classTag"):
        if old.get(key) != new.get(key):
            lines.append(f"identity.{key}: {old.get(key)!r} -> {new.get(key)!r}")

    # Experience / money only when they cross a meaningful grain.
    if old.get("level") != new.get("level"):
        lines.append(f"level: {old.get('level')} -> {new.get('level')}")
    ox, nx = old.get("experience"), new.get("experience")
    if ox != nx and _floor(ox, XP_GRAIN) != _floor(nx, XP_GRAIN):
        lines.append(f"experience: {ox} -> {nx} (+{nx - ox})")
    om, nm = old.get("money"), new.get("money")
    if om != nm and _floor(om, MONEY_GRAIN) != _floor(nm, MONEY_GRAIN):
        lines.append(f"money: {om} -> {nm}")

    # Unspent points.
    ou, nu = old.get("unspent", {}), new.get("unspent", {})
    for key in ("attribute", "skill", "devotion", "devotionTotalUnlocked"):
        if ou.get(key) != nu.get(key):
            lines.append(f"unspent.{key}: {ou.get(key)!r} -> {nu.get(key)!r}")

    # Masteries.
    oldm = {m["name"]: m["level"] for m in old.get("masteries", [])}
    newm = {m["name"]: m["level"] for m in new.get("masteries", [])}
    if oldm != newm:
        lines.append("masteries: " + "; ".join(f"{k}={v}" for k, v in newm.items())
                     + f"  (was {oldm or 'none'})")

    # Skills: only the records whose level/enabled state actually changed.
    oldskills = {s["name"]: (s["level"], s["enabled"])
                 for s in old.get("skills", [])}
    newskills = {s["name"]: (s["level"], s["enabled"])
                 for s in new.get("skills", [])}
    changed = []
    for name, (level, enabled) in newskills.items():
        if oldskills.get(name) != (level, enabled):
            changed.append(f"{name}:{level}" + ("" if enabled else "/off"))
    if changed:
        lines.append("skills changed: " + ", ".join(changed))

    # Devotions: star movements, additions, and proc rank changes (no XP).
    olddev = {d["name"]: (d["starsAllocated"], d.get("procs"))
              for d in old.get("devotions", [])}
    newdev = {d["name"]: (d["starsAllocated"], d.get("procs"))
              for d in new.get("devotions", [])}
    dev_lines = []
    for name, (stars, procs) in newdev.items():
        old_entry = olddev.get(name)
        if old_entry is None:
            dev_lines.append(f"+{name} ({stars} stars)")
        elif old_entry[0] != stars:
            dev_lines.append(f"{name} stars {old_entry[0]}->{stars}")
        elif procs:
            old_procs = {(p["name"], p["rank"], p.get("boundTo"))
                         for p in old_entry[1] or []}
            new_procs = {(p["name"], p["rank"], p.get("boundTo"))
                         for p in procs}
            if old_procs != new_procs:
                for p in procs:
                    key = (p["name"], p["rank"], p.get("boundTo"))
                    if key not in old_procs:
                        binding = (f" -> {p['boundTo']}" if p.get("boundTo")
                                   else " -> (unbound)")
                        dev_lines.append(
                            f"{name}/{p['name']} rank {p['rank']}{binding}")
    if dev_lines:
        lines.append("devotions: " + "; ".join(dev_lines))

    # Equipment slots (label change == gear change).
    oldeq = {i["slot"]: i["label"] for i in old.get("equipment", [])}
    neweq = {i["slot"]: i["label"] for i in new.get("equipment", [])}
    for slot in sorted(set(oldeq) | set(neweq)):
        if oldeq.get(slot) != neweq.get(slot):
            lines.append(f"gear {slot}: {oldeq.get(slot)!r} -> {neweq.get(slot)!r}")

    # Weapon sets / active set toggle.
    ow, nw = old.get("weapons", {}), new.get("weapons", {})
    owl = tuple(i["label"] for i in ow.get("set1", []))
    ow2 = tuple(i["label"] for i in ow.get("set2", []))
    nwl = tuple(i["label"] for i in nw.get("set1", []))
    nw2 = tuple(i["label"] for i in nw.get("set2", []))
    oalt, nalt = ow.get("usingAlternate"), nw.get("usingAlternate")
    if (owl, ow2, oalt) != (nwl, nw2, nalt):
        alt = ", alt=" + {True: "set2", False: "set1"}.get(nalt)
        lines.append(f"weapons: set1={list(nwl)} set2={list(nw2)} ({alt})")

    # Inventory / stash counts.
    if old.get("inventoryItems") != new.get("inventoryItems"):
        lines.append(f"inventory items: {old.get('inventoryItems')} "
                     f"-> {new.get('inventoryItems')}")
    if (old.get("stash") or {}).get("itemCount") != (new.get("stash") or {}).get("itemCount"):
        lines.append(f"stash items: {(old.get('stash') or {}).get('itemCount')} "
                     f"-> {(new.get('stash') or {}).get('itemCount')}")

    # Factions: report on tier movements and unlock state, not per-tick rep.
    of = {f["name"] or f"faction#{f['index']}": (f["value"], f["unlocked"])
          for f in old.get("factions", [])}
    nf = {f["name"] or f"faction#{f['index']}": (f["value"], f["unlocked"])
          for f in new.get("factions", [])}
    fac_lines = []
    for name, (value, unlocked) in nf.items():
        oldf = of.get(name)
        if oldf is None:
            fac_lines.append(f"+{name} ({unlocked and 'unlocked' or 'closed'})")
        elif oldf[1] != unlocked:
            fac_lines.append(f"{name} unlock {unlocked}")
        elif _floor(oldf[0], FACTION_GRAIN) != _floor(value, FACTION_GRAIN):
            fac_lines.append(f"{name} {_floor(value, FACTION_GRAIN):+}")
    if fac_lines:
        lines.append("factions: " + ", ".join(fac_lines))

    # Play-stat milestones.
    os_stats, ns_stats = old.get("playStats", {}), new.get("playStats", {})
    for key, label in (("deaths", "deaths"), ("shrinesRestored", "shrines")):
        if os_stats.get(key) != ns_stats.get(key):
            lines.append(f"{label}: {os_stats.get(key)} -> {ns_stats.get(key)}")
    ok, nk = os_stats.get("kills") or 0, ns_stats.get("kills") or 0
    if ok != nk and _floor(ok, KILL_GRAIN) != _floor(nk, KILL_GRAIN):
        lines.append(f"kills: {ok} -> {nk}")

    if old.get("warnings") != new.get("warnings"):
        lines.append(f"warnings: {new.get('warnings')}")
    return lines


def compact_assessment(view, include_gear_records=False, names=None,
                       item_db_path=DEFAULT_ITEM_DB):
    """A tight, token-budgeted JSON snapshot built for an AI agent.

    Reuses build_view() (no re-parsing) and enriches it with derived build facts:
    effective skill levels (including +class, +all, and active set bonuses),
    skill modifiers, conversions, resistance reduction, estimated resistances &
    core stats, active item sets, granted skills, and empty sockets.
    """
    derived = derive_build_facts(view, names, item_db_path)

    def _clean_equip_label(item):
        label = item["label"]
        if item.get("slot") == "Relic" and derived.get("relicBonusSummary") and "bonus:" in label:
            prefix, rest = label.split("bonus:", 1)
            if "," in rest:
                _old, tail = rest.split(",", 1)
                return f"{prefix}bonus:{derived['relicBonusSummary']},{tail}"
            if "]" in rest:
                _old, tail = rest.split("]", 1)
                return f"{prefix}bonus:{derived['relicBonusSummary']}]{tail}"
        return label

    equipment = {i["slot"]: _clean_equip_label(i) for i in view.get("equipment", [])}
    if include_gear_records:
        equipment = {i["slot"]: {"label": _clean_equip_label(i), "records": i["records"]}
                     for i in view.get("equipment", [])}
    weapons = {
        "set1": [i["label"] for i in view.get("weapons", {}).get("set1", [])],
        "set2": [i["label"] for i in view.get("weapons", {}).get("set2", [])],
        "usingAlternate": view.get("weapons", {}).get("usingAlternate", False),
    }
    factions = []
    for faction in view.get("factions", []):
        if not faction.get("name"):
            continue
        if not (faction["value"] or faction["unlocked"]):
            continue
        factions.append({
            "name": faction["name"],
            "value": faction["value"],
            "tier": faction_tier(faction["value"]),
            "unlocked": faction["unlocked"],
        })
    skills = [{"name": s["name"], "level": s["level"],
               "enabled": s["enabled"]}
              for s in view.get("skills", [])]
    if derived.get("skillLevels"):
        skills = [{
            "name": entry["name"],
            "level": entry["level"],
            "itemBonus": entry["itemBonus"],
            "effective": entry["effective"],
            "enabled": entry["enabled"],
            **({k: entry[k] for k in ("max", "ultimate", "overcapWasted", "bonusSources")
                if k in entry}),
        } for entry in derived["skillLevels"]]
    devotions = []
    for devotion in view.get("devotions", []):
        entry = {
            "name": devotion["name"],
            "starsAllocated": devotion["starsAllocated"],
            "procs": [],
        }
        if devotion.get("residualNodes"):
            entry["residualNodes"] = devotion["residualNodes"]
        for proc in devotion.get("procs", []):
            proc_out = {
                "name": proc["name"],
                "rank": proc["rank"],
                "boundTo": proc.get("boundTo"),
            }
            if proc.get("boundVia") and proc["boundVia"] != "skill":
                proc_out["boundVia"] = proc["boundVia"]
            entry["procs"].append(proc_out)
        devotions.append(entry)
    assessment = {
        "kind": "gd_assessment",
        "name": view["name"],
        "level": view["level"],
        "classTag": view.get("classTag"),
        "className": view.get("className"),
        "difficulty": view["difficulty"],
        "gameMode": view.get("gameMode"),
        "hardcore": view["hardcore"],
        "expansionMask": view.get("expansionMask"),
        "experience": view.get("experience"),
        "money": view.get("money"),
        "masteries": [{"name": m["name"], "level": m["level"]}
                       for m in view.get("masteries", [])],
        "baseAttributes": view.get("baseAttributes"),
        "derivedSheetStats": view.get("derivedSheetStats"),
        "unspent": view.get("unspent"),
        "skills": skills,
        "devotions": devotions,
        "equipment": equipment,
        "weapons": weapons,
        "inventoryItems": view.get("inventoryItems"),
        "stash": view.get("stash") or {"tabs": 0, "itemCount": 0},
        "factions": factions,
        "playStats": {k: v for k, v in view.get("playStats", {}).items()
                       if k not in ("playTimeSeconds", "bossKills")},
        "warnings": view.get("warnings"),
    }
    for key in ("activeSets", "conversions", "skillModifiers",
                "resistanceReduction", "grantedSkills",
                "estimatedStats", "gearHoles"):
        if derived.get(key):
            assessment[key] = derived[key]
    return assessment


def _assessment(view, args, names):
    return compact_assessment(
        view, include_gear_records=args.agent_gear, names=names,
        item_db_path=os.path.expanduser(args.item_db))


def load_view(path, args, names):
    return build_view(parse_gdc(path, include_stash_items=args.stash), names)


def watch(path, args, names):
    print(f"watching {path} (poll {args.watch}s, Ctrl-C to stop)")
    modified, previous = None, None
    while True:
        try:
            current = os.path.getmtime(path)
            if current != modified:
                modified = current
                view = load_view(path, args, names)
                stamp = time.strftime("%H:%M:%S")
                print(f"\n===== {stamp} =====")
                if previous is not None:
                    changes = (diff_views(previous, view) if args.raw_diff
                               else semantic_diff(previous, view))
                    if changes:
                        print("\n".join(changes))
                    elif not args.diff:
                        # No meaningful change and we were not asked to diff:
                        # still emit the fresh state so the loop is observable.
                        if args.agent:
                            print(json.dumps(_assessment(view, args, names),
                                             indent=1))
                        else:
                            print(render_text(view))
                else:
                    # First read: give the agent its baseline assessment.
                    if args.agent:
                        print(json.dumps(_assessment(view, args, names),
                                         indent=1))
                    else:
                        print(render_text(view))
                previous = view
        except (OSError, ParseError) as exc:
            print(f"[{time.strftime('%H:%M:%S')}] read failed: {exc}")
        time.sleep(args.watch)


def main():
    parser = argparse.ArgumentParser(
        description="Read-only Grim Dawn player.gdc inspector")
    parser.add_argument("path", nargs="?", help="player.gdc (auto-detect if omitted)")
    parser.add_argument("--json", action="store_true", help="emit compact JSON snapshot")
    parser.add_argument("--agent", action="store_true",
                        help="emit a tight, token-budgeted JSON assessment for an AI agent")
    parser.add_argument("--agent-gear", action="store_true",
                        help="with --agent, also include equipped item record ids")
    parser.add_argument("--raw-diff", action="store_true",
                        help="use the exhaustive flat diff instead of the semantic feed")
    parser.add_argument("--raw", action="store_true", help="emit parsed save structure")
    parser.add_argument("--watch", type=float, metavar="SECS", help="watch for save changes")
    parser.add_argument("--diff", nargs="?", const=True, metavar="OTHER",
                        help="diff OTHER save, or changes while watching")
    parser.add_argument("--stash", action="store_true", help="include stash item details")
    parser.add_argument("--gear-report", action="store_true",
                        help="emit DB-backed JSON for equipment and gear candidates")
    parser.add_argument("--gear-filter", choices=("gear", "all", "pet"),
                        default="gear",
                        help="inventory scope for --gear-report (default: gear)")
    parser.add_argument("--suggest-fixes", action="store_true",
                        help="recommend augments/components for uncapped resists and empty sockets")
    parser.add_argument("--compare-bag", action="store_true",
                        help="compare equippable bag (and optional --stash) items vs equipped gear")
    parser.add_argument("--shared-stash", nargs="?", const=True, metavar="PATH",
                        help="inspect shared transfer.gst/.gsh (auto-detect if path omitted)")
    parser.add_argument("--blueprints", nargs="?", const=True, metavar="PATH",
                        help="inspect learned formulas.gst/.gsh (auto-detect if path omitted)")
    parser.add_argument("--hardcore", action="store_true",
                        help="select .gsh instead of .gst when auto-detecting shared files")
    parser.add_argument("--filter", metavar="TEXT",
                        help="filter text for --shared-stash or --blueprints")
    parser.add_argument("--list", action="store_true", help="list discovered characters")
    parser.add_argument("--char", help="character name/folder fragment")
    parser.add_argument("--names", help="JSON record-to-name map")
    parser.add_argument("--db", default=DEFAULT_DB, help="record-name SQLite database")
    parser.add_argument("--item-db", default=DEFAULT_ITEM_DB,
                        help="full-field item/skill SQLite database")
    parser.add_argument("--no-db", action="store_true", help="disable record resolution")
    args = parser.parse_args()

    names = None
    if args.names:
        with open(os.path.expanduser(args.names), encoding="utf-8") as fh:
            names = {key.lower(): value for key, value in json.load(fh).items()}
    elif not args.no_db and load_name_map:
        names = load_name_map(os.path.expanduser(args.db))

    if args.shared_stash:
        if args.shared_stash is True:
            found = find_shared_files("transfer", hardcore=args.hardcore)
            if not found:
                sys.exit("no shared transfer stash (.gst/.gsh) found")
            stash_path = found[0][1]
        else:
            stash_path = os.path.expanduser(args.shared_stash)
        parsed = parse_transfer_stash(stash_path)
        print(json.dumps(build_transfer_stash_view(parsed, names, args.filter), indent=1))
        return

    if args.blueprints:
        if args.blueprints is True:
            found = find_shared_files("formulas", hardcore=args.hardcore)
            if not found:
                sys.exit("no formulas (.gst/.gsh) file found")
            form_path = found[0][1]
        else:
            form_path = os.path.expanduser(args.blueprints)
        parsed = parse_formulas(form_path)
        print(json.dumps(build_formulas_view(parsed, names, args.filter), indent=1))
        return

    if args.list:
        for modified, path in find_saves():
            try:
                view = build_view(parse_gdc(path, include_sacks=False), names)
                mastery = "/".join(m["name"] for m in view["masteries"]) or "-"
                print(f"{char_name_of(path):<20} lvl {view['level']:<3} "
                      f"{mastery:<28} {view['difficulty']:<10} "
                      f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(modified))}"
                      + (f"  [{len(view['warnings'])} warn]" if view["warnings"] else ""))
            except ParseError as exc:
                print(f"{char_name_of(path):<20} PARSE FAILED: {exc}")
        return

    if args.diff and args.diff is not True:
        left = load_view(pick_save(args), args, names)
        right = load_view(os.path.expanduser(args.diff), args, names)
        changes = (diff_views(left, right) if args.raw_diff
                   else semantic_diff(left, right))
        print("\n".join(changes) if changes else "no differences")
        return

    path = pick_save(args)
    if args.watch:
        watch(path, args, names)
        return
    save = parse_gdc(path, include_stash_items=args.stash)
    if args.gear_report:
        try:
            report = build_gear_report(
                save, names, os.path.expanduser(args.item_db),
                args.gear_filter, args.stash)
        except (DatabaseError, OSError) as exc:
            sys.exit(f"gear report error: {exc}")
        print(json.dumps(report, indent=1))
        return
    if args.compare_bag:
        try:
            report = compare_bag_candidates(
                save, names, os.path.expanduser(args.item_db),
                include_stash=args.stash)
        except (DatabaseError, OSError) as exc:
            sys.exit(f"compare error: {exc}")
        print(json.dumps(report, indent=1))
        return
    if args.suggest_fixes:
        if suggest_socket_fixes is None:
            sys.exit("db_parser socket recommendations unavailable")
        view = build_view(save, names)
        facts = derive_build_facts(view, names, os.path.expanduser(args.item_db))
        print(json.dumps(suggest_socket_fixes(
            view, facts, db_path=os.path.expanduser(args.item_db)), indent=1))
        return
    if args.raw:
        print(json.dumps(save, indent=1))
        return
    view = build_view(save, names)
    if args.agent:
        print(json.dumps(_assessment(view, args, names), indent=1))
    elif args.json:
        print(json.dumps(view, indent=1))
    else:
        facts = (None if args.no_db else derive_build_facts(
            view, names, os.path.expanduser(args.item_db)))
        print(render_text(view, facts=facts))


if __name__ == "__main__":
    main()
