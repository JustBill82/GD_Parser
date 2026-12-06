#!/usr/bin/env python3
"""Zero-dependency Model Context Protocol (MCP) server for Grim Dawn inspection.

Exposes live read-only Grim Dawn save parsing (player.gdc, transfer.gst,
formulas.gst) and GrimTools-style game database queries (gd_records.sqlite,
gd_items.sqlite) over stdio JSON-RPC 2.0 so any MCP-capable AI agent can
discuss gear, builds, resistances, devotions, and upgrades without a wiki.

Usage:
  python3 gd_mcp.py
"""

from __future__ import annotations

import json
import os
import sys
import time
import traceback

import db_parser
import gd_parser
import gd_sections
import gd_stats


SERVER_NAME = "grim-dawn-inspector"
SERVER_VERSION = "1.3.0"
PROTOCOL_VERSION = "2024-11-05"

_NAME_MAP_CACHE = None


def _names():
    global _NAME_MAP_CACHE
    if _NAME_MAP_CACHE is None:
        _NAME_MAP_CACHE = db_parser.load_name_map(db_parser.DEFAULT_DB) or {}
    return _NAME_MAP_CACHE


def _resolve_save_path(character=None, path=None):
    if path:
        expanded = os.path.expanduser(path)
        if not os.path.isfile(expanded):
            raise FileNotFoundError(f"save file not found: {expanded}")
        return expanded
    saves = gd_parser.find_saves()
    if not saves:
        raise FileNotFoundError(
            "no player.gdc saves found under known Grim Dawn save locations; "
            "pass an explicit `path` if saves live elsewhere"
        )
    if character:
        frag = character.lower().strip()
        matches = [p for _m, p in saves if frag in gd_parser.char_name_of(p).lower()]
        if not matches:
            known = [gd_parser.char_name_of(p) for _m, p in saves]
            raise ValueError(f"no character matching '{character}'; discovered: {known}")
        return matches[0]
    return saves[0][1]


def _load_save(character=None, path=None, include_stash=False):
    resolved = _resolve_save_path(character=character, path=path)
    # Allow inspecting pre-dumped JSON snapshots (e.g., karag_raw.json) as well as .gdc
    if resolved.lower().endswith(".json"):
        with open(resolved, encoding="utf-8") as fh:
            return json.load(fh)
    return gd_sections.parse_gdc(resolved, include_stash_items=include_stash)


# ---- Tool handlers ----

def tool_list_characters(_args):
    names = _names()
    chars = []
    for modified, path in gd_parser.find_saves():
        try:
            view = gd_parser.build_view(gd_sections.parse_gdc(path, include_sacks=False), names)
            chars.append({
                "name": view.get("name") or gd_parser.char_name_of(path),
                "folder": gd_parser.char_name_of(path),
                "level": view.get("level"),
                "className": view.get("className"),
                "masteries": [f"{m['name']} {m['level']}" for m in view.get("masteries", [])],
                "difficulty": view.get("difficulty"),
                "hardcore": view.get("hardcore"),
                "lastPlayed": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(modified)),
                "path": path,
            })
        except Exception as exc:
            chars.append({"folder": gd_parser.char_name_of(path), "path": path, "error": str(exc)})
    return {"count": len(chars), "characters": chars}


def tool_inspect_character(args):
    names = _names()
    save = _load_save(
        character=args.get("character"),
        path=args.get("path"),
        include_stash=bool(args.get("include_stash")),
    )
    view = gd_parser.build_view(save, names)
    return gd_parser.compact_assessment(
        view,
        include_gear_records=bool(args.get("include_gear_records")),
        names=names,
        item_db_path=db_parser.DEFAULT_ITEM_DB,
    )


def tool_gear_report(args):
    names = _names()
    save = _load_save(
        character=args.get("character"),
        path=args.get("path"),
        include_stash=bool(args.get("include_stash")),
    )
    return gd_parser.build_gear_report(
        save,
        names=names,
        item_db_path=db_parser.DEFAULT_ITEM_DB,
        item_filter=args.get("filter") or "gear",
        include_stash=bool(args.get("include_stash")),
    )


def tool_compare_gear(args):
    names = _names()
    include_sockets = bool(args.get("include_sockets", False))
    cand_record = args.get("candidate_record")
    eq_record = args.get("equipped_record")

    if cand_record and eq_record:
        return gd_stats.compare_items(
            {"base": eq_record},
            {"base": cand_record},
            names=names,
            item_db_path=db_parser.DEFAULT_ITEM_DB,
            include_sockets=include_sockets,
        )

    save = _load_save(
        character=args.get("character"),
        path=args.get("path"),
        include_stash=bool(args.get("include_stash")),
    )
    if cand_record:
        slot = (args.get("slot") or "").lower().strip()
        view = gd_parser.build_view(save, names)
        equipped_item = None
        if slot:
            for item in view.get("equipment") or []:
                if slot in (item.get("slot") or "").lower():
                    equipped_item = item
                    break
            if not equipped_item and slot in ("weapon", "main hand", "off hand"):
                w = view.get("weapons") or {}
                active = w.get("set2" if w.get("usingAlternate") else "set1") or []
                if active:
                    equipped_item = active[1] if (slot == "off hand" and len(active) > 1) else active[0]
        return gd_stats.compare_items(
            equipped_item,
            {"base": cand_record},
            names=names,
            item_db_path=db_parser.DEFAULT_ITEM_DB,
            include_sockets=include_sockets,
        )

    return gd_parser.compare_bag_candidates(
        save,
        names=names,
        item_db_path=db_parser.DEFAULT_ITEM_DB,
        include_stash=bool(args.get("include_stash")),
        include_sockets=include_sockets,
    )


def tool_suggest_fixes(args):
    names = _names()
    save = _load_save(character=args.get("character"), path=args.get("path"))
    view = gd_parser.build_view(save, names)
    facts = gd_stats.derive_build_facts(view, names, db_parser.DEFAULT_ITEM_DB)
    return db_parser.suggest_socket_fixes(
        view,
        facts,
        db_path=db_parser.DEFAULT_ITEM_DB,
        per_slot=int(args.get("per_slot") or 3),
    )


def tool_search_items(args):
    return {
        "results": db_parser.search_items(
            name=args.get("name"),
            slot=args.get("slot"),
            rarity=args.get("rarity"),
            resist=args.get("resist"),
            stat=args.get("stat"),
            modifies_skill=args.get("modifies_skill"),
            bonus_skill=args.get("bonus_skill"),
            bonus_mastery=args.get("bonus_mastery"),
            min_level=args.get("min_level"),
            max_level=args.get("max_level"),
            pet_only=bool(args.get("pet_only", False)),
            limit=int(args.get("limit") or 20),
            db_path=db_parser.DEFAULT_ITEM_DB,
            names=_names(),
        )
    }


def tool_search_sockets(args):
    return {
        "results": db_parser.search_sockets(
            kind=args.get("kind") or "all",
            slot=args.get("slot"),
            resist=args.get("resist"),
            stat=args.get("stat"),
            max_level=args.get("max_level"),
            faction=args.get("faction"),
            limit=int(args.get("limit") or 20),
            db_path=db_parser.DEFAULT_ITEM_DB,
        )
    }


def tool_lookup_skill(args):
    return {
        "results": db_parser.lookup_skill(
            query=args["query"],
            level=args.get("level"),
            db_path=db_parser.DEFAULT_ITEM_DB,
            names=_names(),
            limit=int(args.get("limit") or 5),
        )
    }


def tool_lookup_set(args):
    return {
        "results": db_parser.lookup_item_set(
            query=args["query"],
            db_path=db_parser.DEFAULT_ITEM_DB,
            names=_names(),
            limit=int(args.get("limit") or 8),
        )
    }


def tool_search_devotions(args):
    return {
        "results": db_parser.search_devotions(
            query=args.get("query"),
            resist=args.get("resist"),
            stat=args.get("stat"),
            limit=int(args.get("limit") or 20),
            db_path=db_parser.DEFAULT_ITEM_DB,
        )
    }


def tool_inspect_shared_stash(args):
    path = args.get("path")
    if not path:
        found = gd_parser.find_shared_files("transfer", hardcore=bool(args.get("hardcore")))
        if not found:
            raise FileNotFoundError("no shared transfer.gst/.gsh found under known Grim Dawn save locations")
        path = found[0][1]
    parsed = gd_sections.parse_transfer_stash(os.path.expanduser(path))
    return gd_parser.build_transfer_stash_view(parsed, _names(), args.get("filter"))


def tool_check_blueprints(args):
    if args.get("query") and not args.get("path") and not args.get("from_save_only"):
        # If save formulas exist, cross-reference known status!
        known_records = set()
        found = gd_parser.find_shared_files("formulas", hardcore=bool(args.get("hardcore")))
        if found:
            try:
                parsed = gd_sections.parse_formulas(found[0][1])
                known_records = {f["record"].lower() for f in parsed.get("formulas") or []}
            except Exception:
                pass
        hits = db_parser.lookup_blueprint(
            args["query"], db_path=db_parser.DEFAULT_ITEM_DB,
            names=_names(), limit=int(args.get("limit") or 15))
        for hit in hits:
            if known_records:
                hit["knownByPlayer"] = hit["record"].lower() in known_records
        return {"results": hits, "checkedSaveFormulas": bool(known_records)}

    path = args.get("path")
    if not path:
        found = gd_parser.find_shared_files("formulas", hardcore=bool(args.get("hardcore")))
        if not found:
            raise FileNotFoundError("no formulas.gst/.gsh found under known Grim Dawn save locations")
        path = found[0][1]
    parsed = gd_sections.parse_formulas(os.path.expanduser(path))
    return gd_parser.build_formulas_view(parsed, _names(), args.get("query") or args.get("filter"))


TOOLS = [
    {
        "name": "gd_list_characters",
        "description": "List all locally discovered Grim Dawn characters with level, class, masteries, difficulty, and last played time.",
        "inputSchema": {"type": "object", "properties": {}},
        "handler": tool_list_characters,
    },
    {
        "name": "gd_inspect_character",
        "description": (
            "Inspect a Grim Dawn character save (player.gdc or raw JSON snapshot). Returns a full AI-ready build assessment: "
            "identity, masteries, effective skill levels (with +skill/+mastery/+all/+set bonuses and overcap warnings), "
            "devotions & bindings, active item sets, skill modifiers, damage conversions, categorized resistance reduction (RR), "
            "granted skills, estimated resistances (with difficulty penalties & uncapped gaps), gear holes, and faction tiers."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "character": {"type": "string", "description": "Character name fragment (defaults to most recently played)."},
                "path": {"type": "string", "description": "Optional explicit path to player.gdc or raw JSON snapshot."},
                "include_gear_records": {"type": "boolean", "description": "Include raw DBR record IDs for equipped items."},
                "include_stash": {"type": "boolean", "description": "Include personal stash item details."},
            },
        },
        "handler": tool_inspect_character,
    },
    {
        "name": "gd_gear_report",
        "description": "Return detailed DB-backed item mechanics for equipped gear and inventory/stash candidates.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "character": {"type": "string", "description": "Character name fragment."},
                "path": {"type": "string", "description": "Optional explicit path to player.gdc or raw JSON."},
                "filter": {"type": "string", "enum": ["gear", "all", "pet"], "description": "Inventory filter (default: gear)."},
                "include_stash": {"type": "boolean", "description": "Also include personal stash items."},
            },
        },
        "handler": tool_gear_report,
    },
    {
        "name": "gd_compare_gear",
        "description": (
            "Compare gear side-by-side (resistances, OA/DA, armor, damage mods, +skills, skill modifiers). "
            "Either compares all equippable bag items against the character's equipped slots, compares one `candidate_record` "
            "against the character's equipped `slot`, or compares two explicit DB records (`equipped_record` vs `candidate_record`)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "character": {"type": "string", "description": "Character name fragment."},
                "path": {"type": "string", "description": "Optional explicit path to player.gdc or raw JSON."},
                "slot": {"type": "string", "description": "Equipped slot to compare against (e.g. Head, Chest, Weapon)."},
                "candidate_record": {"type": "string", "description": "DB record ID of candidate item."},
                "equipped_record": {"type": "string", "description": "DB record ID of currently equipped item (if not loading a save)."},
                "include_sockets": {"type": "boolean", "description": "Include component/augment stats in comparison (default: false)."},
                "include_stash": {"type": "boolean", "description": "Also compare personal stash items when comparing bag candidates."},
            },
        },
        "handler": tool_compare_gear,
    },
    {
        "name": "gd_suggest_fixes",
        "description": (
            "Analyze a character's uncapped resistances, empty component/augment sockets, character level, and faction reputation "
            "to recommend specific augments and components they can equip right now."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "character": {"type": "string", "description": "Character name fragment."},
                "path": {"type": "string", "description": "Optional explicit path to player.gdc or raw JSON."},
                "per_slot": {"type": "integer", "description": "Max suggestions per empty socket (default: 3)."},
            },
        },
        "handler": tool_suggest_fixes,
    },
    {
        "name": "gd_search_items",
        "description": (
            "GrimTools-style item database search across Grim Dawn 1.3 (including Fangs of Asterkarn). "
            "Filter by name, slot, rarity, resistance, stat, modified skill, +skill bonus, +mastery bonus, level range, or pet relevance."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "slot": {"type": "string", "description": "head, chest, shoulders, hands, legs, feet, waist, ring, neck, medal, relic, shield, offhand, weapon, weapon1h, weapon2h"},
                "rarity": {"type": "string", "description": "Legendary, Epic, Rare, Magical"},
                "resist": {"type": "string", "description": "aether, chaos, vitality, fire, cold, lightning, elemental, poison, pierce, bleeding, physical, stun"},
                "stat": {"type": "string", "description": "oa, da, health, attack speed, cast speed, life steal, crit, cdr, armor absorption, vitality, aether, etc."},
                "modifies_skill": {"type": "string", "description": "Find items with skill modifiers targeting this skill (e.g. Savagery, Bone Harvest)."},
                "bonus_skill": {"type": "string", "description": "Find items granting +levels to this skill."},
                "bonus_mastery": {"type": "string", "description": "Find items granting +levels to this mastery (e.g. Necromancer, Shaman)."},
                "min_level": {"type": "integer"},
                "max_level": {"type": "integer"},
                "pet_only": {"type": "boolean"},
                "limit": {"type": "integer"},
            },
        },
        "handler": tool_search_items,
    },
    {
        "name": "gd_search_sockets",
        "description": "Search Grim Dawn augments and components by slot, resistance, stat, level requirement, and faction.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["all", "augment", "component"], "description": "Default: all."},
                "slot": {"type": "string", "description": "armor, jewelry, weapon, head, chest, shoulders, ring, neck, medal, waist, weapon2h, etc."},
                "resist": {"type": "string", "description": "Resistance name (e.g. aether, chaos, vitality, elemental)."},
                "stat": {"type": "string", "description": "Stat alias or field substring (e.g. oa, da, health, armor absorption, life steal)."},
                "max_level": {"type": "integer"},
                "faction": {"type": "string", "description": "Faction name fragment (e.g. Homestead, Malmouth, Coven)."},
                "limit": {"type": "integer"},
            },
        },
        "handler": tool_search_sockets,
    },
    {
        "name": "gd_lookup_skill",
        "description": "Look up a Grim Dawn skill or devotion proc: description, max/ultimate caps, scaling stats, and items/sets that modify or boost it.",
        "inputSchema": {
            "type": "object",
            "required": ["query"],
            "properties": {
                "query": {"type": "string", "description": "Skill name or record fragment (e.g. Savagery, Spectral Wrath, Hungering Void)."},
                "level": {"type": "integer", "description": "Optional specific skill rank to evaluate."},
                "limit": {"type": "integer"},
            },
        },
        "handler": tool_lookup_skill,
    },
    {
        "name": "gd_lookup_set",
        "description": "Look up a Grim Dawn item set: all member pieces and 2/3/4/5-piece set bonuses.",
        "inputSchema": {
            "type": "object",
            "required": ["query"],
            "properties": {
                "query": {"type": "string", "description": "Set name fragment (e.g. Justicar, Dark One, Krieg)."},
                "limit": {"type": "integer"},
            },
        },
        "handler": tool_lookup_set,
    },
    {
        "name": "gd_search_devotions",
        "description": "Search Grim Dawn devotion constellations and procs by name, resistance, or stat.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Constellation or proc name fragment."},
                "resist": {"type": "string", "description": "Resistance name."},
                "stat": {"type": "string", "description": "Stat alias or field substring."},
                "limit": {"type": "integer"},
            },
        },
        "handler": tool_search_devotions,
    },
    {
        "name": "gd_inspect_shared_stash",
        "description": "Read Grim Dawn's shared transfer stash (transfer.gst / transfer.gsh) and optionally filter items by name or record.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "filter": {"type": "string", "description": "Optional text filter for item names or records."},
                "hardcore": {"type": "boolean", "description": "Read transfer.gsh instead of transfer.gst."},
                "path": {"type": "string", "description": "Optional explicit path to transfer.gst/.gsh."},
            },
        },
        "handler": tool_inspect_shared_stash,
    },
    {
        "name": "gd_check_blueprints",
        "description": "Look up crafting blueprints & reagents from the game DB (cross-referenced with known blueprints in formulas.gst when available) or list learned blueprints.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Blueprint or item name fragment."},
                "hardcore": {"type": "boolean", "description": "Use formulas.gsh instead of formulas.gst."},
                "path": {"type": "string", "description": "Optional explicit path to formulas.gst/.gsh."},
                "from_save_only": {"type": "boolean", "description": "List directly from formulas.gst instead of querying recipe reagents."},
                "limit": {"type": "integer"},
            },
        },
        "handler": tool_check_blueprints,
    },
]

TOOL_MAP = {t["name"]: t for t in TOOLS}


def handle_request(message):
    """Handle one JSON-RPC 2.0 MCP message. Returns response dict or None for notifications."""
    method = message.get("method")
    req_id = message.get("id")
    params = message.get("params") or {}

    # Notifications have no id and expect no reply.
    if req_id is None:
        return None

    if method == "initialize":
        client_ver = params.get("protocolVersion") or PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": client_ver,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "tools": [
                    {
                        "name": t["name"],
                        "description": t["description"],
                        "inputSchema": t["inputSchema"],
                    }
                    for t in TOOLS
                ]
            },
        }

    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        tool = TOOL_MAP.get(name)
        if not tool:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"unknown tool: {name}"},
            }
        try:
            payload = tool["handler"](arguments)
            text = json.dumps(payload, indent=1, ensure_ascii=False)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": text}],
                    "isError": False,
                },
            }
        except Exception as exc:
            err_text = json.dumps({"error": str(exc)}, ensure_ascii=False)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": err_text}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"method not found: {method}"},
    }


def serve_stdio():
    """Run newline-delimited JSON-RPC 2.0 MCP loop over stdin/stdout."""
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError as exc:
            reply = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"parse error: {exc}"},
            }
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()
            continue
        try:
            reply = handle_request(message)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            reply = {
                "jsonrpc": "2.0",
                "id": message.get("id"),
                "error": {"code": -32603, "message": f"internal error: {exc}"},
            }
        if reply is not None:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    serve_stdio()
