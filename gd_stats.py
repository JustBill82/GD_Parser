"""Grim Dawn build math, stat estimation, item sets, skill modifiers, and RR analysis.

All calculations are derived strictly from read-only ARZ records in `gd_items.sqlite`
combined with a parsed `player.gdc` snapshot. Because Grim Dawn applies per-seed
random-affix jitter and temporary combat buffs in-engine, sheet totals are explicitly
labeled as estimates (base DB values) rather than exact in-game sheet numbers.
"""

from __future__ import annotations

import os
import re

from gd_sections import EQUIP_SLOT_NAMES

try:
    from db_parser import DEFAULT_ITEM_DB, DatabaseError, ItemDatabase
except ImportError:
    DEFAULT_ITEM_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   "gd_items.sqlite")
    DatabaseError = RuntimeError
    ItemDatabase = None


ITEM_RECORD_KEYS = (
    "base", "prefix", "suffix", "modifier", "transmute", "component",
    "relicBonus", "augment", "ascended",
)
# GDC `transmute` is a cosmetic illusion/skin and never contributes stats or +skills.
STAT_RECORD_KEYS = tuple(key for key in ITEM_RECORD_KEYS if key != "transmute")
NAME_FOLLOW_FIELDS = ("buffSkillName", "petSkillName")

# Primary + secondary resistances tracked in Grim Dawn.
PRIMARY_RESISTS = (
    ("Fire", "defensiveFire", "defensiveFireMaxResist", "top"),
    ("Cold", "defensiveCold", "defensiveColdMaxResist", "top"),
    ("Lightning", "defensiveLightning", "defensiveLightningMaxResist", "top"),
    ("Poison", "defensivePoison", "defensivePoisonMaxResist", "top"),
    ("Pierce", "defensivePierce", "defensivePierceMaxResist", "top"),
    ("Bleeding", "defensiveBleeding", "defensiveBleedingMaxResist", "bottom"),
    ("Vitality", "defensiveLife", "defensiveLifeMaxResist", "bottom"),
    ("Aether", "defensiveAether", "defensiveAetherMaxResist", "bottom"),
    ("Chaos", "defensiveChaos", "defensiveChaosMaxResist", "bottom"),
)
SECONDARY_RESISTS = (
    ("Physical", "defensivePhysical"),
    ("Stun", "defensiveStun"),
    ("Freeze", "defensiveFreeze"),
    ("Petrify", "defensivePetrify"),
    ("Trap", "defensiveTrap"),
    ("Slow", "defensiveTotalSpeedResistance"),
    ("Disruption", "defensiveDisruption"),
    ("LifeLeech", "defensiveLifeLeech"),
    ("ReflectReduction", "defensivePercentReflectionResistance"),
)
ELEMENTAL_TYPES = ("Fire", "Cold", "Lightning")

# Difficulty resistance penalties applied by Grim Dawn.
DIFFICULTY_PENALTIES = {
    "Normal": {"top": 0.0, "bottom": 0.0},
    "Elite": {"top": -25.0, "bottom": 0.0},
    "Ultimate": {"top": -50.0, "bottom": -25.0},
}

# Field -> human label for readable stat/modifier formatting.
DAMAGE_MOD_LABELS = {
    "offensivePhysicalModifier": "Physical",
    "offensivePierceModifier": "Pierce",
    "offensiveFireModifier": "Fire",
    "offensiveColdModifier": "Cold",
    "offensiveLightningModifier": "Lightning",
    "offensiveElementalModifier": "Elemental",
    "offensivePoisonModifier": "Acid/Poison",
    "offensiveLifeModifier": "Vitality",
    "offensiveAetherModifier": "Aether",
    "offensiveChaosModifier": "Chaos",
    "offensiveSlowBleedingModifier": "Bleeding",
    "offensiveSlowPhysicalModifier": "Internal Trauma",
    "offensiveSlowFireModifier": "Burn",
    "offensiveSlowColdModifier": "Frostburn",
    "offensiveSlowLightningModifier": "Electrocute",
    "offensiveSlowLifeModifier": "Vitality Decay",
    "offensiveTotalDamageModifier": "All Damage",
}

DEBUFF_RESIST_LABELS = {
    "defensiveFire": "Fire",
    "defensiveCold": "Cold",
    "defensiveLightning": "Lightning",
    "defensiveElementalResistance": "Elemental",
    "defensivePoison": "Acid/Poison",
    "defensivePierce": "Pierce",
    "defensiveBleeding": "Bleeding",
    "defensiveLife": "Vitality",
    "defensiveAether": "Aether",
    "defensiveChaos": "Chaos",
    "defensivePhysical": "Physical",
    "defensiveAllResistance": "All",
}

PERMANENT_SKILL_CLASSES = frozenset((
    "Skill_Passive",
    "SkillBuff_Passive",
    "Skill_BuffSelfToggled",
    "Skill_BuffRadiusToggled",
))

EFFECT_PREFIXES = (
    "character", "defensive", "offensive", "retaliation", "conversion",
    "augment", "modifiedskill", "modifierskill", "itemskill", "pet",
    "skill", "spawn", "racial", "damageabsorption", "lifemonitor",
    "energymonitor",
)
RECORD_REF_FIELDS = frozenset((
    "petbonusname", "itemskillname", "buffskillname", "petskillname",
    "spawnobjects",
))


def _record_basename(record):
    base = (record or "").rsplit("/", 1)[-1]
    return base[:-4] if base.endswith(".dbr") else base


def _humanize(record):
    return _record_basename(record).replace("_", " ") if record else ""


def _first_ref(value):
    if isinstance(value, (list, tuple)):
        return next((entry for entry in value if entry), None)
    return value


def _num_at(value, index=0):
    """Read a numeric scalar or level-indexed array entry (0-based index)."""
    if value is None:
        return None
    if isinstance(value, list):
        if not value:
            return None
        idx = max(0, min(index, len(value) - 1))
        value = value[idx]
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _item_source(item):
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


def _effect_fields(fields):
    """Keep gameplay mechanics while dropping meshes, sounds and UI data."""
    effects = {}
    for key, value in (fields or {}).items():
        lowered = key.lower()
        if lowered == "characterbaseattackspeedtag":
            continue
        if (lowered in RECORD_REF_FIELDS
                or ("skillname" in lowered and lowered != "itemskillautocontroller")
                or any(noise in lowered for noise in
                       ("bitmap", "sound", "description", "displayname",
                        "fxpak", "connection", "icon", "mesh", "tex"))):
            continue
        if lowered.startswith(EFFECT_PREFIXES):
            effects[key] = value
    return effects


def _chained_display_name(record, row, rows, names, depth=4):
    if depth <= 0:
        return None
    if row and row.get("display_name"):
        return row["display_name"]
    lowered = ((row or {}).get("record") or record or "").lower()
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


def _iter_conversions(effects, index=0):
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
        in_val = conv.get("in")
        out_val = conv.get("out")
        if isinstance(in_val, list):
            in_val = in_val[0] if in_val else None
        if isinstance(out_val, list):
            out_val = out_val[0] if out_val else None
        pct = _num_at(conv.get("percent"), index)
        if in_val and out_val and pct:
            yield str(in_val), str(out_val), pct


def _paired_skill_modifiers(fields):
    """Pair modifierSkillNameN with modifiedSkillNameN on an item/affix/set."""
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


def _augment_skill_bonuses(fields, index=0):
    """Extract direct +N to specific skills (`augmentSkillName*`)."""
    bonuses = []
    for key, value in (fields or {}).items():
        lowered = key.lower()
        if not lowered.startswith("augmentskillname"):
            continue
        suffix = key[len("augmentSkillName"):]
        level = _num_at((fields or {}).get("augmentSkillLevel" + suffix), index)
        record = _first_ref(value)
        if record and level:
            bonuses.append((str(record).lower(), int(round(level))))
    return bonuses


def _augment_mastery_bonuses(fields, index=0):
    """Extract +N to all skills in a mastery (`augmentMasteryName*`)."""
    bonuses = []
    for key, value in (fields or {}).items():
        lowered = key.lower()
        if not lowered.startswith("augmentmasteryname"):
            continue
        suffix = key[len("augmentMasteryName"):]
        level = _num_at((fields or {}).get("augmentMasteryLevel" + suffix), index)
        record = _first_ref(value)
        if record and level:
            bonuses.append((str(record).lower(), int(round(level))))
    return bonuses


def _augment_all_bonus(fields, index=0):
    """Extract +N to ALL skills (`augmentAllLevel`)."""
    val = _num_at((fields or {}).get("augmentAllLevel"), index)
    return int(round(val)) if val else 0


def _mastery_class_id(record):
    """Extract 'class01'..'class10' from a mastery bar or class skill record."""
    match = re.search(r"class(\d{2})", (record or "").lower())
    return f"class{match.group(1)}" if match else None


def _skill_caps(record, rows, depth=4):
    row = rows.get((record or "").lower())
    fields = (row or {}).get("fields") or {}
    max_level = fields.get("skillMaxLevel")
    ultimate = fields.get("skillUltimateLevel")
    if max_level is not None:
        return int(max_level), (int(ultimate) if ultimate is not None else int(max_level))
    if depth <= 0:
        return None, None
    for key in NAME_FOLLOW_FIELDS:
        ref = _first_ref(fields.get(key))
        if ref:
            return _skill_caps(str(ref), rows, depth - 1)
    return None, None


def summarize_fields_compact(fields, index=0):
    """Turn a record's raw ARZ stat fields into a compact human/agent dict."""
    summary = {}
    if not fields:
        return summary

    # Resistances
    resists = {}
    elem = _num_at(fields.get("defensiveElementalResistance"), index)
    if elem:
        resists["Elemental"] = round(elem, 1)
    all_res = _num_at(fields.get("defensiveAllResistance"), index)
    if all_res:
        resists["All"] = round(all_res, 1)
    for label, field, max_field, _row in PRIMARY_RESISTS:
        val = _num_at(fields.get(field), index)
        if val:
            resists[label] = round(val, 1)
        mval = _num_at(fields.get(max_field), index)
        if mval:
            resists[f"Max {label}"] = round(mval, 1)
    all_max = _num_at(fields.get("defensiveAllMaxResist"), index)
    if all_max:
        resists["Max All"] = round(all_max, 1)
    for label, field in SECONDARY_RESISTS:
        val = _num_at(fields.get(field), index)
        if val:
            resists[label] = round(val, 1)
    if resists:
        summary["resistances"] = resists

    # Core defensive/offensive/character stats
    stat_pairs = (
        ("OA", "characterOffensiveAbility"),
        ("OA%", "characterOffensiveAbilityModifier"),
        ("DA", "characterDefensiveAbility"),
        ("DA%", "characterDefensiveAbilityModifier"),
        ("Health", "characterLife"),
        ("Health%", "characterLifeModifier"),
        ("HealthRegen", "characterLifeRegen"),
        ("Energy", "characterMana"),
        ("EnergyRegen", "characterManaRegen"),
        ("Physique", "characterStrength"),
        ("Cunning", "characterDexterity"),
        ("Spirit", "characterIntelligence"),
        ("Armor", "defensiveProtection"),
        ("Armor%", "defensiveProtectionModifier"),
        ("ArmorAbsorption%", "defensiveAbsorptionModifier"),
        ("AttackSpeed%", "characterAttackSpeedModifier"),
        ("CastSpeed%", "characterSpellCastSpeedModifier"),
        ("MoveSpeed%", "characterRunSpeedModifier"),
        ("TotalSpeed%", "characterTotalSpeedModifier"),
        ("LifeSteal%", "offensiveLifeLeechMin"),
        ("CritDamage%", "offensiveCritDamageModifier"),
        ("CooldownReduction%", "skillCooldownReduction"),
        ("CooldownDeltaSec", "skillCooldownTime"),
        ("DurationDeltaSec", "skillActiveDuration"),
        ("TargetRadiusDelta", "skillTargetRadius"),
        ("PetLimitDelta", "petLimit"),
        ("WeaponDamage%", "offensiveBaseDamageModifier"),
        ("DamageMult%", "offensiveDamageMultModifier"),
        ("Dodge%", "characterDodgePercent"),
        ("Deflect%", "characterDeflectProjectile"),
        ("BlockChance%", "defensiveBlockChance"),
        ("BlockAmount%", "defensiveBlockAmountModifier"),
    )
    stats = {}
    for label, field in stat_pairs:
        val = _num_at(fields.get(field), index)
        if val:
            stats[label] = round(val, 2)
    if stats:
        summary["stats"] = stats

    # Damage % modifiers
    dmg_mods = {}
    for field, label in DAMAGE_MOD_LABELS.items():
        val = _num_at(fields.get(field), index)
        if val:
            dmg_mods[label] = round(val, 1)
    if dmg_mods:
        summary["damageMods"] = dmg_mods

    # Flat damage ranges
    flat_dmg = {}
    flat_types = (
        ("Physical", "offensivePhysicalMin", "offensivePhysicalMax"),
        ("Pierce", "offensivePierceMin", "offensivePierceMax"),
        ("Fire", "offensiveFireMin", "offensiveFireMax"),
        ("Cold", "offensiveColdMin", "offensiveColdMax"),
        ("Lightning", "offensiveLightningMin", "offensiveLightningMax"),
        ("Acid", "offensivePoisonMin", "offensivePoisonMax"),
        ("Vitality", "offensiveLifeMin", "offensiveLifeMax"),
        ("Aether", "offensiveAetherMin", "offensiveAetherMax"),
        ("Chaos", "offensiveChaosMin", "offensiveChaosMax"),
        ("Bleeding/s", "offensiveSlowBleedingMin", "offensiveSlowBleedingMax"),
        ("Burn/s", "offensiveSlowFireMin", "offensiveSlowFireMax"),
        ("Frostburn/s", "offensiveSlowColdMin", "offensiveSlowColdMax"),
        ("Electrocute/s", "offensiveSlowLightningMin", "offensiveSlowLightningMax"),
        ("Poison/s", "offensiveSlowPoisonMin", "offensiveSlowPoisonMax"),
        ("VitalityDecay/s", "offensiveSlowLifeMin", "offensiveSlowLifeMax"),
        ("Trauma/s", "offensiveSlowPhysicalMin", "offensiveSlowPhysicalMax"),
    )
    for label, min_k, max_k in flat_types:
        lo = _num_at(fields.get(min_k), index)
        hi = _num_at(fields.get(max_k), index)
        if lo or hi:
            if hi and hi != lo:
                flat_dmg[label] = f"{round(lo or 0, 1)}-{round(hi, 1)}"
            else:
                flat_dmg[label] = round(lo or hi, 1)
    if flat_dmg:
        summary["flatDamage"] = flat_dmg

    # Conversions
    convs = [
        {"from": src, "to": dst, "percent": round(pct, 1)}
        for src, dst, pct in _iter_conversions(fields, index)
    ]
    if convs:
        summary["conversions"] = convs

    # Resistance reduction
    rr = extract_rr_from_fields(fields, index=index)
    if rr:
        summary["resistanceReduction"] = rr

    return summary


def format_relic_bonus_label(record, rows):
    """Produce a human-readable summary for a relic completion bonus record."""
    row = (rows or {}).get((record or "").lower())
    if not row:
        return None
    fields = row.get("fields") or {}
    parts = []
    compact = summarize_fields_compact(fields)
    for k, v in (compact.get("resistances") or {}).items():
        parts.append(f"+{v:g}% {k} Res")
    for k, v in (compact.get("stats") or {}).items():
        unit = "%" if k.endswith("%") else ""
        parts.append(f"+{v:g}{unit} {k.rstrip('%')}")
    for k, v in (compact.get("damageMods") or {}).items():
        parts.append(f"+{v:g}% {k} Dmg")
    for sk_rec, lvl in _augment_skill_bonuses(fields):
        sk_row = (rows or {}).get(sk_rec)
        sk_name = (sk_row or {}).get("display_name") or _humanize(sk_rec)
        parts.append(f"+{lvl} {sk_name}")
    return ", ".join(parts) if parts else None


def extract_rr_from_fields(fields, index=0, is_debuff=False):
    """Extract Resistance Reduction mechanics categorized by GD's 3 stacking buckets.

    - `-X% (stackable)`: negative `defensive*` on a debuff skill or a skill modifier
      targeting a debuff skill. Stacks with everything.
    - `X Reduced (non-stacking flat)`: `offensive*ResistanceReductionAbsoluteMin` or
      `offensivePhysicalReductionAbsoluteMin`. Only the highest source applies.
    - `X% Reduced (non-stacking %)`: `offensive*ResistanceReductionPercentMin` or
      `offensivePhysicalReductionPercentMin`. Only the highest source applies.
    """
    rr = []
    if not fields:
        return rr
    cls = str(fields.get("Class") or "")
    debuff = is_debuff or cls in ("SkillBuff_Debuf", "SkillSecondary_OnHitBuffRadius")

    # Type B: -X% (stackable) on debuffs
    if debuff:
        for field, label in DEBUFF_RESIST_LABELS.items():
            val = _num_at(fields.get(field), index)
            if val and val < 0:
                rr.append({
                    "bucket": "-X% (stackable)",
                    "type": label,
                    "value": round(val, 1),
                })

    # Type A & C: scan all offensive*Reduction*Min fields cleanly
    type_map = {
        "total": "All",
        "elemental": "Elemental",
        "physical": "Physical",
        "pierce": "Pierce",
        "fire": "Fire",
        "cold": "Cold",
        "lightning": "Lightning",
        "poison": "Acid/Poison",
        "life": "Vitality",
        "aether": "Aether",
        "chaos": "Chaos",
        "bleeding": "Bleeding",
    }
    for key, raw_val in fields.items():
        lowered = key.lower()
        if not (lowered.startswith("offensive") and lowered.endswith("min")
                and "duration" not in lowered and "chance" not in lowered):
            continue
        if "resistancereductionabsolute" in lowered or lowered == "offensivephysicalreductionabsolutemin":
            val = _num_at(raw_val, index)
            if val:
                dmg = "All"
                for token, label in type_map.items():
                    if lowered.startswith("offensive" + token):
                        dmg = label
                        break
                rr.append({
                    "bucket": "X Reduced (non-stacking flat)",
                    "type": dmg,
                    "value": round(val, 1),
                })
        elif "resistancereductionpercent" in lowered or lowered == "offensivephysicalreductionpercentmin":
            val = _num_at(raw_val, index)
            if val:
                dmg = "All"
                for token, label in type_map.items():
                    if lowered.startswith("offensive" + token):
                        dmg = label
                        break
                rr.append({
                    "bucket": "X% Reduced (non-stacking %)",
                    "type": dmg,
                    "value": round(val, 1),
                })

    return rr


def _active_gear(view):
    """Equipped armor/jewelry plus the currently drawn weapon set."""
    items = list(view.get("equipment") or [])
    weapons = view.get("weapons") or {}
    active = 2 if weapons.get("usingAlternate") else 1
    items.extend(weapons.get(f"set{active}") or [])
    return items


def gear_holes(view):
    """Empty component/augment sockets across armor, jewelry, and active weapons."""
    equipped = {item.get("slot"): item for item in view.get("equipment") or []}
    holes = []
    for slot in EQUIP_SLOT_NAMES:
        item = equipped.get(slot)
        records = item_records(item) if item else {}
        if not records.get("base"):
            holes.append({"slot": slot, "missing": ["item"]})
            continue
        missing = []
        if slot != "Relic":
            if not records.get("component"):
                missing.append("component")
            if not records.get("augment"):
                missing.append("augment")
        if missing:
            holes.append({"slot": slot, "missing": missing})

    weapons = view.get("weapons") or {}
    active_key = "set2" if weapons.get("usingAlternate") else "set1"
    active_weapons = weapons.get(active_key) or []
    if not active_weapons:
        holes.append({"slot": f"weapon ({active_key})", "missing": ["item"]})
    else:
        for idx, wep in enumerate(active_weapons, 1):
            records = item_records(wep)
            missing = []
            if not records.get("component"):
                missing.append("component")
            if not records.get("augment"):
                missing.append("augment")
            if missing:
                slot_label = ("Main Hand" if idx == 1 else "Off Hand")
                holes.append({"slot": slot_label, "missing": missing})
    if not weapons.get("set2"):
        holes.append({"slot": "weaponSet2", "missing": ["item"], "optional": True})
    return holes


def _add_conversion(bucket, in_type, out_type, percent, source, skill=None):
    key = (in_type, out_type, skill)
    entry = bucket.get(key)
    if entry is None:
        entry = {
            "from": in_type, "to": out_type, "percent": 0.0,
            "applied": 0.0, "sources": [],
        }
        if skill:
            entry["skill"] = skill
        bucket[key] = entry
    entry["percent"] += percent
    entry["applied"] = min(entry["percent"], 100.0)
    if source and source not in entry["sources"]:
        entry["sources"].append(source)


def _is_permanent_modifier_skill(record, fields, all_player_skills, rows):
    """Determine if a Skill_Modifier belongs to a permanent toggled/passive aura."""
    if not fields:
        return False
    cls = str(fields.get("Class") or "")
    if cls in PERMANENT_SKILL_CLASSES:
        return True
    if cls != "Skill_Modifier":
        return False
    # Modifiers of toggled auras reserve mana or share prefix with a toggled buff.
    if fields.get("characterManaLimitReserve"):
        return True
    # Check if sibling base skill (e.g. `foo1.dbr`) in player's skills is toggled/passive.
    rec_lower = (record or "").lower()
    m = re.match(r"(.+?)(\d+)[a-z]?\.dbr$", rec_lower)
    if m and m.group(2) != "1":
        base_prefix = m.group(1)
        for sk in all_player_skills:
            sk_rec = (sk.get("record") or "").lower()
            if sk_rec.startswith(base_prefix) and sk_rec != rec_lower and sk.get("level", 0) > 0:
                parent_row = rows.get(sk_rec)
                parent_cls = str((parent_row or {}).get("fields", {}).get("Class") or "")
                if parent_cls in PERMANENT_SKILL_CLASSES:
                    return True
    return False


def _add_stat_contribution(resists, max_resists, totals, fields, index, source_label,
                           source_resists):
    """Accumulate resistance and core stat contributions from one DB record."""
    if not fields:
        return
    cls = str(fields.get("Class") or "")
    # Never treat a debuff's negative resistance as a penalty to the player!
    is_debuff = cls in ("SkillBuff_Debuf", "SkillSecondary_OnHitBuffRadius")

    if not is_debuff:
        elem = _num_at(fields.get("defensiveElementalResistance"), index)
        if elem:
            for et in ELEMENTAL_TYPES:
                resists[et] += elem
                source_resists.setdefault(et, []).append((source_label, round(elem, 1)))
        all_res = _num_at(fields.get("defensiveAllResistance"), index)
        if all_res:
            for label, _f, _mf, _row in PRIMARY_RESISTS:
                resists[label] += all_res
                source_resists.setdefault(label, []).append((source_label, round(all_res, 1)))
        for label, field, max_field, _row in PRIMARY_RESISTS:
            val = _num_at(fields.get(field), index)
            if val:
                resists[label] += val
                source_resists.setdefault(label, []).append((source_label, round(val, 1)))
            mval = _num_at(fields.get(max_field), index)
            if mval:
                max_resists[label] += mval
        all_max = _num_at(fields.get("defensiveAllMaxResist"), index)
        if all_max:
            for label, _f, _mf, _row in PRIMARY_RESISTS:
                max_resists[label] += all_max
        for label, field in SECONDARY_RESISTS:
            val = _num_at(fields.get(field), index)
            if val:
                resists[label] = resists.get(label, 0.0) + val

    # Core offensive/defensive totals
    scalar_map = (
        ("flatOA", "characterOffensiveAbility"),
        ("pctOA", "characterOffensiveAbilityModifier"),
        ("flatDA", "characterDefensiveAbility"),
        ("pctDA", "characterDefensiveAbilityModifier"),
        ("flatHealth", "characterLife"),
        ("pctHealth", "characterLifeModifier"),
        ("flatEnergy", "characterMana"),
        ("pctEnergy", "characterManaModifier"),
        ("physiqueBonus", "characterStrength"),
        ("pctPhysique", "characterStrengthModifier"),
        ("cunningBonus", "characterDexterity"),
        ("pctCunning", "characterDexterityModifier"),
        ("spiritBonus", "characterIntelligence"),
        ("pctSpirit", "characterIntelligenceModifier"),
        ("armorAbsorptionBonus", "defensiveAbsorptionModifier"),
        ("armorPctBonus", "defensiveProtectionModifier"),
        ("attackSpeed", "characterAttackSpeedModifier"),
        ("castSpeed", "characterSpellCastSpeedModifier"),
        ("moveSpeed", "characterRunSpeedModifier"),
        ("totalSpeed", "characterTotalSpeedModifier"),
        ("lifeSteal", "offensiveLifeLeechMin"),
        ("critDamage", "offensiveCritDamageModifier"),
        ("cooldownReduction", "skillCooldownReduction"),
    )
    for key, field in scalar_map:
        val = _num_at(fields.get(field), index)
        if val:
            totals[key] = totals.get(key, 0.0) + val

    # Damage % modifiers
    dmg = totals.setdefault("damageMods", {})
    for field, label in DAMAGE_MOD_LABELS.items():
        val = _num_at(fields.get(field), index)
        if val:
            dmg[label] = dmg.get(label, 0.0) + val


def derive_build_facts(view, names=None, item_db_path=DEFAULT_ITEM_DB):
    """Compute rich build facts from a parsed character view + gd_items.sqlite.

    Returns:
      - gearHoles: missing components, augments, or items (including active weapons)
      - activeSets: equipped item sets, piece counts, missing pieces, and active bonuses
      - skillLevels: hard points, full itemBonus (+skill, +mastery, +all, +set),
        effective level (capped at ultimate), wasted overcap points, and bonusSources
      - skillModifiers: item/set skill modifiers (flat dmg, conversions, CDR, RR, etc.)
      - conversions: global & skill-specific damage conversions
      - estimatedStats: estimated resistances (with difficulty penalties & overcap/gap),
        core stat bonuses (OA/DA/HP/Armor/Speed/LifeSteal/Crit), top damage mods,
        and per-source disclaimers
      - resistanceReduction: categorized RR sources across skills, devotions, and gear
      - grantedSkills: skills granted by equipped gear, components, relics, and sets
      - relicBonusSummary: readable summary of the equipped relic completion bonus
    """
    facts = {"gearHoles": gear_holes(view)}
    if ItemDatabase is None or not os.path.isfile(item_db_path or ""):
        return facts

    equipped = _active_gear(view)
    roots = {record.lower() for item in equipped
             for record in item_stat_records(item).values()}
    skill_ids = [skill["record"].lower() for skill in view.get("skills") or []
                 if skill.get("record")]
    mastery_ids = [m["record"].lower() for m in view.get("masteries") or []
                   if m.get("record")]
    devotion_star_ids = []
    devotion_proc_ranks = {}
    for group in view.get("devotions") or []:
        for rec in group.get("records") or []:
            devotion_star_ids.append(rec.lower())
        for proc in group.get("procs") or []:
            if proc.get("record"):
                devotion_proc_ranks[proc["record"].lower()] = int(proc.get("rank") or 1)

    try:
        with ItemDatabase(item_db_path) as database:
            graph = database.graph(roots, max_depth=4, gear_only=True)
            rows = graph["records"]

            # Also pull item sets referenced by equipped base items, plus their members
            set_refs = set()
            for item in equipped:
                base_rec = item_stat_records(item).get("base", "").lower()
                base_row = rows.get(base_rec)
                if base_row:
                    sref = _first_ref((base_row.get("fields") or {}).get("itemSetName"))
                    if sref:
                        set_refs.add(str(sref).lower())
            if set_refs:
                set_graph = database.graph(set_refs, max_depth=3, gear_only=True)
                rows.update(set_graph["records"])
                # Load member names for any missing pieces
                member_ids = set()
                for sref in set_refs:
                    srow = rows.get(sref)
                    members = (srow or {}).get("fields", {}).get("setMembers") or []
                    if isinstance(members, str):
                        members = [members]
                    member_ids.update(m.lower() for m in members if m)
                missing_members = [m for m in member_ids if m not in rows]
                if missing_members:
                    rows.update(database.records(missing_members))

            # Load mastery bars, player skills, devotion stars, and buff/pet targets
            frontier = list(set(skill_ids + mastery_ids + devotion_star_ids))
            seen = set()
            for _ in range(4):
                missing = [record for record in frontier if record not in rows]
                if missing:
                    rows.update(database.records(missing))
                nxt = []
                for record in frontier:
                    if record in seen:
                        continue
                    seen.add(record)
                    fields = (rows.get(record) or {}).get("fields") or {}
                    for key in NAME_FOLLOW_FIELDS:
                        ref = _first_ref(fields.get(key))
                        if ref:
                            nxt.append(str(ref).lower())
                frontier = nxt
                if not frontier:
                    break
    except (DatabaseError, OSError):
        return facts

    # 1. Track active Item Sets
    equipped_bases = {item_stat_records(item).get("base", "").lower() for item in equipped}
    set_pieces = {}
    for item in equipped:
        base_rec = item_stat_records(item).get("base", "").lower()
        base_row = rows.get(base_rec)
        sref = _first_ref(((base_row or {}).get("fields") or {}).get("itemSetName"))
        if sref:
            set_pieces.setdefault(str(sref).lower(), []).append(base_rec)

    active_sets = []
    for set_rec, worn in sorted(set_pieces.items()):
        srow = rows.get(set_rec)
        if not srow:
            continue
        sfields = srow.get("fields") or {}
        set_tag = sfields.get("setName")
        set_name = ((names or {}).get(str(set_tag).lower()) if set_tag else None) \
            or srow.get("display_name") or sfields.get("FileDescription") or _humanize(set_rec)
        members = sfields.get("setMembers") or []
        if isinstance(members, str):
            members = [members]
        members_lower = [m.lower() for m in members]
        worn_unique = sorted(set(worn))
        count = len(worn_unique)
        missing_pieces = [
            (_chained_display_name(m, rows.get(m), rows, names) or _humanize(m))
            for m in members_lower if m not in equipped_bases
        ]
        set_entry = {
            "name": set_name,
            "record": set_rec,
            "equipped": count,
            "total": len(members_lower) or count,
            "missingPieces": missing_pieces,
        }
        if count >= 2:
            set_entry["activeBonuses"] = summarize_fields_compact(sfields, index=count - 1)
        active_sets.append(set_entry)

    # 2. Accumulate +skill, +mastery, +all, conversions, skill modifiers, granted skills, RR
    conversions = {}
    direct_bonuses = {}     # skill_rec -> {"itemBonus": int, "sources": []}
    mastery_bonuses = {}    # classXX -> {"itemBonus": int, "sources": []}
    all_skill_bonus = {"itemBonus": 0, "sources": []}
    skill_modifiers = []
    granted_skills = []
    rr_sources = []
    relic_bonus_summary = None

    def _record_skill_grants(fields, source, where, index=0):
        for skill_record, level in _augment_skill_bonuses(fields, index):
            bucket = direct_bonuses.setdefault(skill_record, {"itemBonus": 0, "sources": []})
            bucket["itemBonus"] += level
            bucket["sources"].append(f"{source} +{level} [{where}]")
        for m_record, level in _augment_mastery_bonuses(fields, index):
            cid = _mastery_class_id(m_record)
            if not cid:
                continue
            bucket = mastery_bonuses.setdefault(cid, {"itemBonus": 0, "sources": []})
            bucket["itemBonus"] += level
            bucket["sources"].append(f"{source} +{level} mastery [{where}]")
        all_lvl = _augment_all_bonus(fields, index)
        if all_lvl:
            all_skill_bonus["itemBonus"] += all_lvl
            all_skill_bonus["sources"].append(f"{source} +{all_lvl} all [{where}]")

    def _record_modifiers_and_grants(fields, source, where, index=0):
        for in_type, out_type, percent in _iter_conversions(_effect_fields(fields), index):
            _add_conversion(conversions, in_type, out_type, percent, source)

        for modifier_record, skill_record in _paired_skill_modifiers(fields):
            modifier = rows.get(modifier_record)
            if not modifier:
                continue
            mfields = modifier.get("fields") or {}
            target_row = rows.get(skill_record)
            target_cls = str((target_row or {}).get("fields", {}).get("Class") or "")
            target_buff = _first_ref(((target_row or {}).get("fields") or {}).get("buffSkillName"))
            target_buff_cls = str((rows.get(str(target_buff).lower()) or {}).get("fields", {}).get("Class") or "") if target_buff else ""
            is_debuff_target = (
                target_cls in ("SkillBuff_Debuf", "SkillSecondary_OnHitBuffRadius")
                or target_buff_cls == "SkillBuff_Debuf"
                or any((_num_at(mfields.get(df), 0) or 0) < 0 for df in DEBUFF_RESIST_LABELS)
            )
            skill_name = (_chained_display_name(
                skill_record, target_row, rows, names)
                or _humanize(skill_record))
            for in_type, out_type, percent in _iter_conversions(_effect_fields(mfields)):
                _add_conversion(conversions, in_type, out_type, percent, source, skill_name)
            mod_summary = summarize_fields_compact(mfields)
            if is_debuff_target:
                debuff_rr = extract_rr_from_fields(mfields, index=0, is_debuff=True)
                if debuff_rr:
                    existing_rr = mod_summary.setdefault("resistanceReduction", [])
                    for item_rr in debuff_rr:
                        if item_rr not in existing_rr:
                            existing_rr.append(item_rr)
                    # Remove negative debuff resistances from player-style resistances dict
                    if "resistances" in mod_summary:
                        mod_summary["resistances"] = {
                            k: v for k, v in mod_summary["resistances"].items() if v > 0
                        }
                        if not mod_summary["resistances"]:
                            del mod_summary["resistances"]
            if mod_summary:
                skill_modifiers.append({
                    "skill": skill_name,
                    "source": source,
                    "slot": where,
                    **mod_summary,
                })
                for rr_item in mod_summary.get("resistanceReduction") or []:
                    rr_sources.append({"source": f"{source} ({skill_name})", **rr_item})

        item_skill = _first_ref(fields.get("itemSkillName"))
        if item_skill:
            # On item sets, check if itemSkillLevel is active at this piece count
            sk_lvl_arr = fields.get("itemSkillLevel")
            if isinstance(sk_lvl_arr, list):
                lvl_val = _num_at(sk_lvl_arr, index)
                if not lvl_val:
                    item_skill = None
        if item_skill:
            sk_rec = str(item_skill).lower()
            sk_row = rows.get(sk_rec)
            sk_name = _chained_display_name(sk_rec, sk_row, rows, names) or _humanize(sk_rec)
            granted_skills.append({
                "name": sk_name,
                "record": sk_rec,
                "source": source,
                "slot": where,
            })
            # Check granted skill (and its buff target) for RR
            for check_rec in (sk_rec, _first_ref(((sk_row or {}).get("fields") or {}).get("buffSkillName"))):
                if not check_rec:
                    continue
                crow = rows.get(str(check_rec).lower())
                cfields = (crow or {}).get("fields") or {}
                for rr_item in extract_rr_from_fields(cfields, index=0):
                    rr_sources.append({"source": f"{sk_name} ({source})", **rr_item})

    # Resistances & core stat accumulators
    resists = {label: 0.0 for label, _f, _mf, _row in PRIMARY_RESISTS}
    max_resists = {label: 80.0 for label, _f, _mf, _row in PRIMARY_RESISTS}
    totals = {}
    source_resists = {}

    for item in equipped:
        where = item.get("slot") or "weapon"
        label = item.get("label") or _humanize(item_stat_records(item).get("base", ""))
        for role, record in item_stat_records(item).items():
            row = rows.get(record.lower())
            if not row:
                continue
            fields = row.get("fields") or {}
            source = _chained_display_name(record, row, rows, names) or label
            if role == "relicBonus":
                pretty = format_relic_bonus_label(record, rows)
                if pretty:
                    relic_bonus_summary = pretty
                    source = f"Relic Bonus ({pretty})"
            _record_skill_grants(fields, source, where)
            _record_modifiers_and_grants(fields, source, where)
            _add_stat_contribution(resists, max_resists, totals, fields, 0,
                                   f"{source} [{where}]", source_resists)
            # Direct item RR (e.g. weapon/ring procs or passive RR)
            for rr_item in extract_rr_from_fields(fields, index=0):
                rr_sources.append({"source": f"{source} [{where}]", **rr_item})

    # Apply active item set bonuses (>= 2 pieces)
    for set_entry in active_sets:
        count = set_entry["equipped"]
        if count < 2:
            continue
        srow = rows.get(set_entry["record"])
        sfields = (srow or {}).get("fields") or {}
        src = f"Set: {set_entry['name']} ({count}pc)"
        _record_skill_grants(sfields, src, "Set", index=count - 1)
        _record_modifiers_and_grants(sfields, src, "Set", index=count - 1)
        _add_stat_contribution(resists, max_resists, totals, sfields, count - 1,
                               src, source_resists)

    # 3. Compute effective skill levels (including +mastery and +all skills)
    skills_out = []
    skill_effective_by_rec = {}
    for skill in view.get("skills") or []:
        record = (skill.get("record") or "").lower()
        hard = int(skill.get("level") or 0)
        direct = direct_bonuses.get(record) or {"itemBonus": 0, "sources": []}
        cid = _mastery_class_id(record)
        m_bonus = mastery_bonuses.get(cid) if cid else None

        item_bonus = direct["itemBonus"]
        sources = list(direct["sources"])
        # Grim Dawn applies +to Mastery and +to All Skills only when >= 1 hard point is invested
        if hard > 0:
            if m_bonus:
                item_bonus += m_bonus["itemBonus"]
                sources.extend(m_bonus["sources"])
            if all_skill_bonus["itemBonus"]:
                item_bonus += all_skill_bonus["itemBonus"]
                sources.extend(all_skill_bonus["sources"])

        max_level, ultimate = _skill_caps(record, rows)
        raw_total = hard + item_bonus
        effective = min(raw_total, ultimate) if ultimate is not None else raw_total
        wasted = max(0, raw_total - ultimate) if (ultimate is not None and hard > 0) else 0
        skill_effective_by_rec[record] = effective

        entry = {
            "name": skill.get("name"),
            "level": hard,
            "itemBonus": item_bonus,
            "effective": effective,
            "enabled": skill.get("enabled", True),
        }
        if max_level is not None:
            entry["max"] = max_level
        if ultimate is not None:
            entry["ultimate"] = ultimate
        if wasted > 0:
            entry["overcapWasted"] = wasted
        if sources:
            entry["bonusSources"] = sources
        skills_out.append(entry)

    # 4. Add allocated devotion passive stars & check devotion stars/procs for RR
    for group in view.get("devotions") or []:
        cname = group.get("name") or "Devotion"
        for rec in group.get("records") or []:
            rec_l = rec.lower()
            if "_skill" in _record_basename(rec_l).lower():
                continue
            drow = rows.get(rec_l)
            if not drow:
                continue
            dfields = drow.get("fields") or {}
            _add_stat_contribution(resists, max_resists, totals, dfields, 0,
                                   f"Devotion: {cname}", source_resists)
            for rr_item in extract_rr_from_fields(dfields, index=0):
                rr_sources.append({"source": f"Devotion: {cname}", **rr_item})
        for proc in group.get("procs") or []:
            prec = (proc.get("record") or "").lower()
            rank = max(1, int(proc.get("rank") or 1))
            prow = rows.get(prec)
            pfields = (prow or {}).get("fields") or {}
            # Check proc and its buff target for RR
            for check_rec in (prec, _first_ref(pfields.get("buffSkillName"))):
                if not check_rec:
                    continue
                crow = rows.get(str(check_rec).lower())
                cfields = (crow or {}).get("fields") or {}
                for rr_item in extract_rr_from_fields(cfields, index=rank - 1):
                    rr_sources.append({
                        "source": f"Devotion: {proc.get('name')} (rank {rank})",
                        **rr_item,
                    })

    # 5. Add permanent passive / toggled class skills at their effective level & extract skill RR
    all_player_skills = view.get("skills") or []
    for skill in all_player_skills:
        rec = (skill.get("record") or "").lower()
        eff = skill_effective_by_rec.get(rec, int(skill.get("level") or 0))
        if eff <= 0 or not skill.get("enabled", True):
            continue
        srow = rows.get(rec)
        if not srow:
            continue
        sfields = srow.get("fields") or {}
        buff_ref = _first_ref(sfields.get("buffSkillName"))
        buff_row = rows.get(str(buff_ref).lower()) if buff_ref else None
        buff_fields = (buff_row or {}).get("fields") or {}
        sname = skill.get("name") or _humanize(rec)

        # Extract RR from ANY invested player skill (e.g. Spectral Wrath, Devouring Swarm, CoF)
        for check_fields in (sfields, buff_fields):
            for rr_item in extract_rr_from_fields(check_fields, index=eff - 1):
                rr_sources.append({"source": f"Skill: {sname} ({eff})", **rr_item})

        # Only add permanent passive / toggled skills to estimated sheet stats
        if _is_permanent_modifier_skill(rec, sfields, all_player_skills, rows):
            _add_stat_contribution(resists, max_resists, totals, sfields, eff - 1,
                                   f"Skill: {sname} ({eff})", source_resists)
            if buff_fields:
                _add_stat_contribution(resists, max_resists, totals, buff_fields, eff - 1,
                                       f"Skill: {sname} ({eff})", source_resists)

    # 6. Apply difficulty resistance penalties and compute uncapped / overcap summary
    difficulty = view.get("difficulty") or "Normal"
    penalties = DIFFICULTY_PENALTIES.get(difficulty, DIFFICULTY_PENALTIES["Normal"])
    primary_summary = {}
    uncapped = []
    for label, _field, _mfield, row_pos in PRIMARY_RESISTS:
        raw_total = round(resists[label], 1)
        penalty = penalties[row_pos]
        net = round(raw_total + penalty, 1)
        cap = round(min(max_resists[label], 100.0), 1)
        overcap = round(net - cap, 1)
        primary_summary[label] = {
            "estimated": net,
            "cap": cap,
            "overcap": overcap,
            "rawBeforePenalty": raw_total,
        }
        if net < cap:
            uncapped.append({
                "resistance": label,
                "estimated": net,
                "cap": cap,
                "deficit": round(cap - net, 1),
            })

    secondary_summary = {
        label: round(resists.get(label, 0.0), 1)
        for label, _field in SECONDARY_RESISTS
        if resists.get(label, 0.0)
    }

    # Summarize top damage mods
    dmg_mods = {
        k: round(v, 1)
        for k, v in sorted((totals.pop("damageMods", {}) or {}).items(),
                           key=lambda kv: -kv[1])
        if v
    }

    # Armor total across equipped armor pieces
    armor_total = 0.0
    for item in equipped:
        base_rec = item_stat_records(item).get("base", "").lower()
        base_fields = (rows.get(base_rec) or {}).get("fields") or {}
        if str(base_fields.get("Class") or "").startswith("ArmorProtective"):
            armor_total += _num_at(base_fields.get("defensiveProtection"), 0) or 0.0
    armor_abs = round(min(100.0, 70.0 + totals.get("armorAbsorptionBonus", 0.0)), 1)

    core_bonuses = {
        k: round(v, 1) for k, v in totals.items() if v
    }
    if armor_total:
        core_bonuses["baseArmorSum"] = round(armor_total, 1)
    core_bonuses["estimatedArmorAbsorption%"] = armor_abs

    # Deduplicate RR entries
    seen_rr = set()
    dedup_rr = []
    for entry in rr_sources:
        key = (entry["source"], entry["bucket"], entry["type"], entry["value"])
        if key not in seen_rr:
            seen_rr.add(key)
            dedup_rr.append(entry)

    estimated_stats = {
        "disclaimer": (
            f"Estimated from base DB values (gear, active sets, devotions, permanent passives/toggles) "
            f"with {difficulty} penalties; random-affix seed rolls and temporary combat buffs may differ."
        ),
        "difficulty": difficulty,
        "resistances": primary_summary,
        "uncappedResistances": sorted(uncapped, key=lambda r: -r["deficit"]),
        "secondaryResistances": secondary_summary,
        "bonusesFromGearSkillsDevotions": core_bonuses,
        "topDamageModifiers": dict(list(dmg_mods.items())[:8]),
    }

    conversion_list = sorted(
        conversions.values(),
        key=lambda entry: (entry.get("skill") or "", entry["from"], entry["to"]))
    if conversion_list:
        facts["conversions"] = conversion_list
    if active_sets:
        facts["activeSets"] = active_sets
    if skill_modifiers:
        facts["skillModifiers"] = skill_modifiers
    if skills_out:
        facts["skillLevels"] = skills_out
    if dedup_rr:
        facts["resistanceReduction"] = dedup_rr
    if granted_skills:
        facts["grantedSkills"] = granted_skills
    if relic_bonus_summary:
        facts["relicBonusSummary"] = relic_bonus_summary
    facts["estimatedStats"] = estimated_stats
    return facts


def summarize_item_instance(item, rows, names=None, include_sockets=True):
    """Aggregate an item instance's combined mechanics (base + affixes [+ sockets])."""
    stat_recs = item_stat_records(item)
    if not include_sockets:
        stat_recs = {k: v for k, v in stat_recs.items()
                     if k not in ("component", "augment")}
    resists = {label: 0.0 for label, _f, _mf, _row in PRIMARY_RESISTS}
    max_resists = {label: 0.0 for label, _f, _mf, _row in PRIMARY_RESISTS}
    totals = {}
    source_resists = {}
    skill_bonuses = {}
    mastery_bonuses = {}
    all_skills = 0
    conversions = []
    skill_mods = []
    granted = []
    pet_related = False
    req_level = 0
    armor = 0.0
    rarity = None
    item_class = None

    for role, record in stat_recs.items():
        row = rows.get(record.lower())
        if not row:
            continue
        fields = row.get("fields") or {}
        if row.get("is_pet"):
            pet_related = True
        if role == "base":
            rarity = fields.get("itemClassification")
            item_class = fields.get("Class")
            armor = _num_at(fields.get("defensiveProtection"), 0) or 0.0
        rl = _num_at(fields.get("levelRequirement"), 0)
        if rl and rl > req_level:
            req_level = int(rl)
        _add_stat_contribution(resists, max_resists, totals, fields, 0, role, source_resists)
        for sk_rec, lvl in _augment_skill_bonuses(fields):
            sk_name = _chained_display_name(sk_rec, rows.get(sk_rec), rows, names) or _humanize(sk_rec)
            skill_bonuses[sk_name] = skill_bonuses.get(sk_name, 0) + lvl
        for m_rec, lvl in _augment_mastery_bonuses(fields):
            m_name = _chained_display_name(m_rec, rows.get(m_rec), rows, names) or _humanize(m_rec)
            mastery_bonuses[m_name] = mastery_bonuses.get(m_name, 0) + lvl
        all_skills += _augment_all_bonus(fields)
        for in_t, out_t, pct in _iter_conversions(_effect_fields(fields)):
            conversions.append(f"{pct:g}% {in_t}->{out_t}")
        for mod_rec, sk_rec in _paired_skill_modifiers(fields):
            mrow = rows.get(mod_rec)
            if not mrow:
                continue
            sk_name = _chained_display_name(sk_rec, rows.get(sk_rec), rows, names) or _humanize(sk_rec)
            msum = summarize_fields_compact(mrow.get("fields") or {})
            if msum:
                skill_mods.append({"skill": sk_name, **msum})
        item_sk = _first_ref(fields.get("itemSkillName"))
        if item_sk:
            sk_l = str(item_sk).lower()
            granted.append(_chained_display_name(sk_l, rows.get(sk_l), rows, names) or _humanize(sk_l))

    res_out = {k: round(v, 1) for k, v in resists.items() if v}
    max_res_out = {k: round(v, 1) for k, v in max_resists.items() if v}
    dmg_mods = {k: round(v, 1) for k, v in (totals.pop("damageMods", {}) or {}).items() if v}
    stats_out = {k: round(v, 1) for k, v in totals.items() if v}
    if armor:
        stats_out["armor"] = round(armor, 1)
    return {
        "class": item_class,
        "rarity": rarity,
        "requiredLevel": req_level or None,
        "petRelated": pet_related,
        "resistances": res_out,
        "maxResistances": max_res_out,
        "stats": stats_out,
        "damageMods": dmg_mods,
        "skillBonuses": skill_bonuses,
        "masteryBonuses": mastery_bonuses,
        "allSkillsBonus": all_skills,
        "conversions": conversions,
        "skillModifiers": skill_mods,
        "grantedSkills": granted,
    }


def compare_items(equipped_item, candidate_item, names=None,
                  item_db_path=DEFAULT_ITEM_DB, include_sockets=False):
    """Compare two item dicts (or raw record dicts) side-by-side.

    By default `include_sockets=False` compares raw item power (base+prefix+suffix)
    so you can judge an unsocketed drop fairly against an augmented equipped item.
    """
    if ItemDatabase is None or not os.path.isfile(item_db_path or ""):
        raise DatabaseError("item database is required for item comparison")
    roots = set()
    for item in (equipped_item, candidate_item):
        if item:
            roots.update(r.lower() for r in item_stat_records(item).values())
    with ItemDatabase(item_db_path) as database:
        graph = database.graph(roots, max_depth=3, gear_only=True)
    rows = graph["records"]

    cur = summarize_item_instance(equipped_item, rows, names, include_sockets) if equipped_item else None
    cand = summarize_item_instance(candidate_item, rows, names, include_sockets) if candidate_item else None

    def _dict_delta(old_d, new_d):
        keys = sorted(set(old_d or {}) | set(new_d or {}))
        out = {}
        for k in keys:
            diff = round((new_d or {}).get(k, 0.0) - (old_d or {}).get(k, 0.0), 1)
            if diff:
                out[k] = diff
        return out

    delta = {}
    if cur and cand:
        for field in ("resistances", "maxResistances", "stats", "damageMods",
                      "skillBonuses", "masteryBonuses"):
            d = _dict_delta(cur.get(field), cand.get(field))
            if d:
                delta[field] = d
        all_diff = (cand.get("allSkillsBonus") or 0) - (cur.get("allSkillsBonus") or 0)
        if all_diff:
            delta["allSkillsBonus"] = all_diff
    return {
        "includeSockets": include_sockets,
        "equipped": cur,
        "candidate": cand,
        "deltaCandidateMinusEquipped": delta,
    }
