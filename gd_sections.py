"""Grim Dawn player.gdc section layouts supported by 1.2.1.6 and 1.3.0.x."""

from gd_crypto import CryptoReader, GDC_MAGIC, ParseError, UnsupportedVersion


EQUIP_SLOT_NAMES = [
    "Head", "Neck", "Chest", "Legs", "Feet", "Hands", "Right Ring",
    "Left Ring", "Waist", "Shoulders", "Medal", "Relic",
]


def _version(reader, section, expected):
    version = reader.u32()
    if version != expected:
        raise UnsupportedVersion(section, version, expected)
    return version


def read_item(reader, version=1):
    item = {
        "base": reader.string(),
        "prefix": reader.string(),
        "suffix": reader.string(),
        "modifier": reader.string(),
        "transmute": reader.string(),
        "seed": reader.u32(),
        "component": reader.string(),
        "relicBonus": reader.string(),
        "componentSeed": reader.u32(),
        "augment": reader.string(),
        "unknown": reader.u32(),
        "augmentSeed": reader.u32(),
    }
    if version == 2:
        item["ascended"] = reader.string()
        item["unknownRecord"] = reader.string()
    item["var1"] = reader.u32()
    item["stackCount"] = reader.u32()
    if version == 2:
        item["seedRerolls"] = reader.u32()
        item["affixRerolls"] = reader.u32()
    return item


def parse_info(reader, _end, _warnings):
    _version(reader, "character_info", 5)
    result = {
        "isInMainQuest": reader.u8(),
        "hasBeenInGame": reader.u8(),
        "difficulty": reader.u8(),
        "greatestDifficulty": reader.u8(),
        "money": reader.u32(),
        "greatestSurvivalDifficulty": reader.u8(),
        "currentTribute": reader.u32(),
        "compassState": reader.u8(),
        "skillWindowShowHelp": reader.u8(),
        "weaponSwapActive": reader.u8(),
        "weaponSwapEnabled": reader.u8(),
        "texture": reader.string(),
    }
    count = reader.u32()
    if count > 256:
        raise ParseError(f"implausible loot filter count {count}")
    result["lootFilter"] = [reader.u8() for _ in range(count)]
    return result


def parse_bio(reader, _end, _warnings):
    _version(reader, "character_bio", 8)
    return {
        "level": reader.u32(),
        "experience": reader.u32(),
        "attributePointsUnspent": reader.u32(),
        "skillPointsUnspent": reader.u32(),
        "devotionPointsUnspent": reader.u32(),
        "totalDevotionUnlocked": reader.u32(),
        "physique": reader.f32(),
        "cunning": reader.f32(),
        "spirit": reader.f32(),
        "health": reader.f32(),
        "energy": reader.f32(),
    }


def parse_inventory(reader, _end, warnings, include_sacks=True):
    block_version = reader.u32()
    if block_version not in (4, 11):
        raise UnsupportedVersion("inventory", block_version, "4 or 11")
    item_version = 2 if block_version == 11 else 1
    result = {"sacks": [], "equipment": [], "weapon1": [], "weapon2": []}
    if not reader.u8():
        return result
    bag_count = reader.u32()
    if bag_count > 64:
        raise ParseError(f"implausible bag count {bag_count}")
    result["focused"] = reader.u32()
    result["selected"] = reader.u32()
    for _ in range(bag_count):
        block_id, end = reader.block_start()
        if block_id != 0:
            warnings.append(f"inventory sack: unexpected block id {block_id}")
        reader.u8()
        count = reader.u32()
        if count > 10000:
            raise ParseError(f"implausible sack item count {count}")
        items = []
        for _ in range(count):
            item = read_item(reader, item_version)
            item["x"] = reader.u32()
            item["y"] = reader.u32()
            items.append(item)
        reader.block_end(end, "inventory sack", warnings)
        if include_sacks:
            result["sacks"].append(items)
        else:
            result.setdefault("sackItemCounts", []).append(len(items))
    result["useAlternate"] = reader.u8()
    for slot in EQUIP_SLOT_NAMES:
        item = read_item(reader, item_version)
        item["attached"] = reader.u8()
        item["slot"] = slot
        if item["base"]:
            result["equipment"].append(item)
    result["alternate1"] = reader.u8()
    for _ in range(2):
        item = read_item(reader, item_version)
        item["attached"] = reader.u8()
        if item["base"]:
            result["weapon1"].append(item)
    result["alternate2"] = reader.u8()
    for _ in range(2):
        item = read_item(reader, item_version)
        item["attached"] = reader.u8()
        if item["base"]:
            result["weapon2"].append(item)
    return result


def parse_stash(reader, _end, warnings, include_items=False):
    block_version = reader.u32()
    if block_version not in (6, 11):
        raise UnsupportedVersion("character_stash", block_version, "6 or 11")
    item_version = 2 if block_version == 11 else 1
    count = reader.u32()
    if count > 100:
        raise ParseError(f"implausible stash tab count {count}")
    result = {"tabsPurchased": count, "tabs": []}
    for _ in range(count):
        block_id, end = reader.block_start()
        if block_id != 0:
            warnings.append(f"stash tab: unexpected block id {block_id}")
        tab = {"width": reader.u32(), "height": reader.u32()}
        item_count = reader.u32()
        if item_count > 10000:
            raise ParseError(f"implausible stash item count {item_count}")
        items = []
        for _ in range(item_count):
            item = read_item(reader, item_version)
            item["x"] = reader.f32()
            item["y"] = reader.f32()
            items.append(item)
        tab["itemCount"] = len(items)
        if block_version == 11:
            tab.update({
                "iconBorder": reader.u32(),
                "iconBackgroundColor": reader.u32(),
                "icon": reader.u32(),
                "iconForegroundColor": reader.u32(),
                "title": reader.wstring(),
            })
        reader.block_end(end, "stash tab", warnings)
        if include_items:
            tab["items"] = items
        result["tabs"].append(tab)
    return result


def parse_skills(reader, _end, _warnings):
    version = reader.u32()
    if version not in (5, 6, 8):
        raise UnsupportedVersion("character_skills", version, "5, 6, or 8")
    count = reader.u32()
    if count > 10000:
        raise ParseError(f"implausible skill count {count}")
    skills = []
    for _ in range(count):
        skill = {"name": reader.string(), "level": reader.u32(),
                 "enabled": reader.u8()}
        if version == 8:
            skill["locked"] = reader.u8()
        skill.update({
            "devotionLevel": reader.u32(),
            "experience": reader.u32(),
            "active": reader.u32(),
            "unknown1": reader.u8(),
            "unknown2": reader.u8(),
            "autoCastSkill": reader.string(),
            "autoCastController": reader.string(),
        })
        skills.append(skill)
    result = {
        "skills": skills,
        "masteriesAllowed": reader.u32(),
        "skillReclamationPointsUsed": reader.u32(),
        "devotionReclamationPointsUsed": reader.u32(),
        "itemSkills": [],
    }
    count = reader.u32()
    if count > 10000:
        raise ParseError(f"implausible item skill count {count}")
    for _ in range(count):
        result["itemSkills"].append({
            "name": reader.string(),
            "autoCastSkill": reader.string(),
            "autoCastController": reader.string(),
            "itemSlot": reader.u32(),
            "itemName": reader.string(),
        })
    if version in (6, 8):
        result["subSkills"] = []
        count = reader.u32()
        if count > 10000:
            raise ParseError(f"implausible subskill count {count}")
        for _ in range(count):
            result["subSkills"].append({
                "name": reader.string(),
                "autoCastSkill": reader.string(),
                "autoCastController": reader.string(),
                "parent": reader.string(),
            })
    return result


def parse_factions(reader, _end, _warnings):
    _version(reader, "faction_pack", 5)
    result = {"faction": reader.u32(), "list": []}
    count = reader.u32()
    if count > 256:
        raise ParseError(f"implausible faction count {count}")
    for _ in range(count):
        result["list"].append({
            "modified": reader.u8(),
            "unlocked": reader.u8(),
            "value": reader.f32(),
            "positiveBoost": reader.f32(),
            "negativeBoost": reader.f32(),
        })
    return result


def parse_play_stats(reader, _end, _warnings):
    version = reader.u32()
    if version not in (11, 12):
        raise UnsupportedVersion("play_stats", version, "11 or 12")
    names = (
        "playTime", "deaths", "kills", "experienceFromKills",
        "healthPotionsUsed", "manaPotionsUsed", "maxLevel", "hitsReceived",
        "hitsInflicted", "criticalHitsInflicted", "criticalHitsReceived",
    )
    result = {name: reader.u32() for name in names}
    result["greatestDamageInflicted"] = reader.f32()
    result["monsters"] = [{
        "greatestKilled": reader.string(),
        "greatestKilledLevel": reader.u32(),
        "greatestKilledLifeAndMana": reader.u32(),
        "lastHit": reader.string(),
        "lastHitBy": reader.string(),
    } for _ in range(3)]
    result["championKills"] = reader.u32()
    result["lastHit"] = reader.f32()
    result["lastHitBy"] = reader.f32()
    result["greatestDamageReceived"] = reader.f32()
    for name in (
            "heroKills", "itemsCrafted", "relicsCrafted",
            "transcendentRelicsCrafted", "mythicalRelicsCrafted",
            "shrinesRestored", "oneShotChestsOpened", "loreNotesCollected"):
        result[name] = reader.u32()
    result["bossKills"] = [reader.u32() for _ in range(3)]
    result["survivalWaveTier"] = reader.u32()
    result["greatestSurvivalScore"] = reader.u32()
    result["survivalDefenseBuilt"] = reader.u32()
    result["survivalPowerupsActivated"] = reader.u32()
    count = reader.u32()
    if count > 100000:
        raise ParseError(f"implausible play_stats vector {count}")
    result["unknownVector"] = [
        {"str": reader.string(), "num": reader.u32()} for _ in range(count)]
    result["shatteredRealmSouls"] = reader.u32()
    result["shatteredRealmEssence"] = reader.u32()
    result["difficultySkip"] = reader.u8()
    if version == 12:
        result["ascendantChampionKills"] = reader.u32()
        result["hiddenChestsOpened"] = reader.u32()
    result["unknown1"] = reader.u32()
    result["unknown2"] = reader.u32()
    return result


SECTIONS = [
    (1, "character_info", parse_info, True),
    (2, "character_bio", parse_bio, True),
    (3, "inventory", parse_inventory, True),
    (4, "character_stash", parse_stash, True),
    (5, "respawn_list", None, False),
    (6, "teleport_list", None, False),
    (7, "marker_list", None, False),
    (17, "shrine_list", None, False),
    (8, "character_skills", parse_skills, True),
    (12, "lore_notes", None, False),
    (13, "faction_pack", parse_factions, True),
    (14, "ui_settings", None, False),
    (15, "tutorial_pages", None, False),
    (16, "play_stats", parse_play_stats, True),
    (10, "trigger_tokens", None, False),
]


def parse_gdc(path, include_stash_items=False, include_sacks=True):
    with open(path, "rb") as fh:
        data = fh.read()
    reader = CryptoReader(data)
    warnings = []
    result = {"file": path, "warnings": warnings, "skippedSections": []}
    reader.read_key()
    if reader.u32() != GDC_MAGIC:
        raise ParseError("bad magic: not a player.gdc file")
    header_version = reader.u32()
    if header_version not in (1, 2):
        raise UnsupportedVersion("header", header_version, "1 or 2")
    result["header"] = {
        "name": reader.wstring(), "sex": reader.u8(), "tag": reader.string(),
        "level": reader.u32(), "hardcore": reader.u8(),
    }
    if header_version >= 2:
        result["header"]["expansionMask"] = reader.u8()
    reader.read_state()
    archive_version = reader.u32()
    result["gdcVersion"] = archive_version
    if archive_version != 8:
        warnings.append(f"gdc file version {archive_version} (expected 8)")
    result["uid"] = reader.decrypt_bytes(16).hex()

    for expected_id, name, parser, wanted in SECTIONS:
        if reader.pos >= len(data):
            warnings.append(f"file ended before section {name}")
            break
        try:
            block_id, end = reader.block_start()
        except ParseError as exc:
            warnings.append(f"cannot resync at section {name}: {exc}; stopping")
            break
        if block_id != expected_id:
            warnings.append(f"section {name}: expected block id {expected_id}, "
                            f"got {block_id}; skipped by length")
            reader.block_end(end, name, warnings)
            result["skippedSections"].append(name)
            continue
        if not wanted:
            reader.skip(end - reader.pos)
            reader.block_end(end, name, warnings)
            result["skippedSections"].append(name)
            continue
        try:
            if name == "character_stash":
                value = parser(reader, end, warnings,
                               include_items=include_stash_items)
            elif name == "inventory":
                value = parser(reader, end, warnings, include_sacks=include_sacks)
            else:
                value = parser(reader, end, warnings)
            result[name] = value
        except (UnsupportedVersion, ParseError) as exc:
            warnings.append(f"{name}: {exc}; resynced to block end")
            if reader.pos < end:
                reader.skip(end - reader.pos)
            result["skippedSections"].append(name)
        reader.block_end(end, name, warnings)
    trailing = len(data) - reader.pos
    if trailing:
        warnings.append(f"{trailing} unparsed byte(s) at end of file")
    return result


def parse_transfer_stash(path, include_items=True):
    """Parse a Grim Dawn shared transfer stash (transfer.gst / transfer.gsh)."""
    with open(path, "rb") as fh:
        data = fh.read()
    reader = CryptoReader(data)
    warnings = []
    result = {
        "file": path,
        "kind": "transfer_stash",
        "warnings": warnings,
        "tabs": [],
    }
    reader.read_key()
    marker = reader.u32()
    if marker != 2:
        raise ParseError(f"bad transfer stash marker {marker} (expected 2)")
    block_id, block_end = reader.block_start()
    if block_id != 18:
        warnings.append(f"transfer_stash: unexpected block id {block_id} (expected 18)")
    version = reader.u32()
    result["version"] = version
    if version not in (4, 5, 11):
        raise UnsupportedVersion("transfer_stash", version, "4, 5, or 11")
    item_version = 2 if version >= 11 else 1
    unknown = reader.u32()
    if unknown != 0:
        warnings.append(f"transfer_stash: unexpected header field {unknown}")
    result["mod"] = reader.string()
    if version >= 5:
        result["expansionMask"] = reader.u8()
    tab_count = reader.u32()
    if tab_count > 100:
        raise ParseError(f"implausible transfer stash tab count {tab_count}")
    result["tabsPurchased"] = tab_count
    for _ in range(tab_count):
        tab_block_id, tab_end = reader.block_start()
        if tab_block_id != 0:
            warnings.append(f"transfer stash tab: unexpected block id {tab_block_id}")
        tab = {"width": reader.u32(), "height": reader.u32()}
        item_count = reader.u32()
        if item_count > 10000:
            raise ParseError(f"implausible transfer stash item count {item_count}")
        items = []
        for _ in range(item_count):
            item = read_item(reader, item_version)
            item["x"] = reader.f32()
            item["y"] = reader.f32()
            items.append(item)
        tab["itemCount"] = len(items)
        if version >= 11 and reader.pos < tab_end:
            tab.update({
                "iconBorder": reader.u32(),
                "iconBackgroundColor": reader.u32(),
                "icon": reader.u32(),
                "iconForegroundColor": reader.u32(),
                "title": reader.wstring(),
            })
        reader.block_end(tab_end, "transfer stash tab", warnings)
        if include_items:
            tab["items"] = items
        result["tabs"].append(tab)
    reader.block_end(block_end, "transfer_stash", warnings)
    trailing = len(data) - reader.pos
    if trailing:
        warnings.append(f"{trailing} unparsed byte(s) at end of file")
    return result


def parse_formulas(path):
    """Parse Grim Dawn learned blueprints (formulas.gst / formulas.gsh)."""
    with open(path, "rb") as fh:
        data = fh.read()
    reader = CryptoReader(data)
    warnings = []
    result = {
        "file": path,
        "kind": "formulas",
        "warnings": warnings,
        "formulas": [],
    }
    reader.read_key()
    block_id, block_end = reader.block_start()
    if block_id not in (2, 3):
        warnings.append(f"formulas: unexpected block id {block_id}")
    version = reader.u32()
    result["version"] = version
    if version not in (3, 4):
        raise UnsupportedVersion("formulas", version, "3 or 4")
    count = reader.u32()
    if count > 50000:
        raise ParseError(f"implausible formula count {count}")
    formulas = []
    for _ in range(count):
        record = reader.string()
        flag = reader.u8()
        formulas.append({"record": record, "flag": flag})
    if version >= 4 and reader.pos < block_end:
        result["expansionMask"] = reader.u8()
    reader.block_end(block_end, "formulas", warnings)
    result["count"] = len(formulas)
    result["formulas"] = formulas
    trailing = len(data) - reader.pos
    if trailing:
        warnings.append(f"{trailing} unparsed byte(s) at end of file")
    return result
