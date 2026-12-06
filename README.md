# Grim Dawn read-only character inspector

This toolkit decrypts a Grim Dawn `player.gdc`, traverses its length-delimited
blocks safely, resolves database record IDs through the locally installed game
data, and emits either a compact terminal summary or a JSON snapshot suitable
for an AI conversation.

It is intentionally read-only. The save parser opens `player.gdc` with `rb` and
contains no save encoder or mutation path. The database builder reads the game
archives and writes only its configured SQLite files in this project directory:
`gd_records.sqlite` for names and `gd_items.sqlite` for full item/skill fields.

The SQLite databases are built locally from your installed Grim Dawn 1.3 data
(including Fangs of Asterkarn) and are intentionally excluded from git. Run
`python3 db_parser.py` once to build them, and rebuild after any game update.

## Quick start

No third-party Python packages are required. Python 3.10+ and the system
`liblz4` used by Grim Dawn are enough.

```bash
cd GD_Parser

# Build local record & item databases from your Grim Dawn installation
python3 db_parser.py

# Most recently modified character
python3 gd_parser.py

# The baseline character
python3 gd_parser.py --char lEV

# Compact JSON context for an AI
python3 gd_parser.py --char lEV --json

# Tight, token-budgeted JSON assessment built for a realtime agent
python3 gd_parser.py --char lEV --agent

# Universal equipment + equippable inventory report backed by SQLite
python3 gd_parser.py --char lEV --gear-report

# Recommend augments & components for uncapped resists and empty sockets
python3 gd_parser.py --char lEV --suggest-fixes

# Compare equippable items in your bags against currently equipped slots
python3 gd_parser.py --char lEV --compare-bag

# Inspect shared transfer stash (transfer.gst) or learned blueprints (formulas.gst)
python3 gd_parser.py --shared-stash --filter "Dark One"
python3 gd_parser.py --blueprints --filter "Relic"

# See every discovered character
python3 gd_parser.py --list
```

## MCP Server (talk to an agent directly)

`gd_mcp.py` is a zero-dependency stdio MCP server exposing your live saves and
Grim Dawn 1.3 SQLite databases as structured tools (`gd_list_characters`,
`gd_inspect_character`, `gd_gear_report`, `gd_compare_gear`, `gd_suggest_fixes`,
`gd_search_items`, `gd_search_sockets`, `gd_lookup_skill`, `gd_lookup_set`,
`gd_search_devotions`, `gd_inspect_shared_stash`, `gd_check_blueprints`).

Register it in your MCP client config:

```json
{
  "mcpServers": {
    "grim-dawn": {
      "command": "python3",
      "args": ["/path/to/GD_Parser/gd_mcp.py"]
    }
  }
}
```

### Future in-game / chat-window UX options

Grim Dawn does not expose a native API or plaintext log for its multiplayer chat
box, and reading/injecting process memory conflicts with this toolkit's strict
read-only design. When you're ready to talk to the agent without alt-tabbing,
the cleanest Linux/KDE Wayland approaches are:

1. **Hotkey / companion overlay window** (e.g. a small borderless KDE/Wayland
   window toggled via global shortcut that talks to the MCP-backed agent).
2. **Watch-mode live feed + voice/hotkey prompt** (`gd_parser.py --watch 3 --diff --agent`)
   pushing semantic loot/level/gear diffs into your agent session automatically.

The parser searches the common Steam Cloud, Proton, and local-save locations.
A `player.gdc` path can always be supplied explicitly.

## Live conversation workflow

For a fresh snapshot, run:

```bash
python3 gd_parser.py --char lEV --json
```

To see what changed after playing:

```bash
python3 gd_parser.py before/player.gdc --diff after/player.gdc
```

Or keep a terminal watcher open while playing:

```bash
python3 gd_parser.py --char lEV --watch 2 --diff
python3 gd_parser.py --char lEV --watch 5 --diff --agent
```

Watch mode polls modification time and rereads only after Steam/Grim Dawn
changes the file. A transient mid-write parse error is reported and retried;
the file is never locked or modified.

## Realtime agent assessment

The toolkit is shaped for a live, read-only agent: `--agent` emits a compact
JSON snapshot (`kind: "gd_assessment"`) tuned for an LLM context window, and
the watcher/`--diff` feed is *semantic* rather than exhaustive. The semantic
feed reports only gameplay-meaningful movement:

- identity, level, XP/money across thresholds, unspent attribute/skill/devotion
  points;
- mastery bars, and only the skills whose level or enabled state changed;
- devotion additions, star movements, and proc rank increases (not XP);
- gear-by-slot and weapon-set swaps;
- inventory / stash count changes;
- faction tier movement (quantized to 1000 rep) and unlock state;
- play-stat milestones (deaths, shrines, kills across thresholds).

Pure volatility is suppressed so the feed stays low-noise: item seeds,
attached flags, raw record ids, devotion creature XP, per-tick money/experience
churn, the 50+ potion-modifier records, and playtime seconds. `--agent-gear`
additionally keeps equipped item record ids in the assessment; `--raw-diff`
falls back to the older exhaustive flat key diff.

Useful switches:

- `--json`: compact interpreted snapshot with display names and raw record IDs.
- `--agent`: tight, token-budgeted assessment JSON for a realtime AI agent;
  combine with `--watch` for a live semantic change feed.
- `--agent-gear`: include equipped item record ids in the `--agent` output.
- `--raw-diff`: use the exhaustive flat diff instead of the semantic feed.
- `--raw`: full decoded structure before interpretation.
- `--stash`: include personal-stash item details (counts are always shown).
- `--gear-report`: emit structured item mechanics for equipped gear and
  inventory candidates, using targeted read-only queries to `gd_items.sqlite`.
- `--gear-filter gear|all|pet`: choose normal gear/add-ons (the default), every
  inventory item, or a pet-oriented view. Equipped items are always retained.
- `--item-db PATH`: use another full-field item/skill database.
- `--no-db`: leave records unresolved and use readable basenames.
- `--db PATH`: use another resolver database.
- `--names map.json`: use a simple record-ID-to-name JSON map instead.

## Record database

`db_parser.py` directly parses the installed `.arz` record databases and
`Text_EN.arc` localization archives. It does not run `ArchiveTool.exe`, Wine,
Java, or the game.

```bash
# Rebuild after a patch; auto-detects the game installation
python3 db_parser.py --build

# Or provide its root explicitly
python3 db_parser.py --build \
  --game-dir ~/.local/share/Steam/steamapps/common/Grim\ Dawn

# Exact resolution and broader search
python3 db_parser.py --lookup \
  records/skills/playerclass03/summon_hellhound1.dbr
python3 db_parser.py --search "Crown of Command"

# Build/query the universal full-field item and skill database
python3 db_parser.py --build-items
python3 db_parser.py --items-search characterOffensiveAbilityModifier
python3 db_parser.py --pet-gear --limit 50

# GrimTools-style wiki queries
python3 db_parser.py --search-items --modifies "Savagery" --rarity Legendary
python3 db_parser.py --search-augments --slot armor --resist aether --max-level 80
python3 db_parser.py --search-components --slot ring --resist vitality
python3 db_parser.py --lookup-set "Dark One"
python3 db_parser.py --lookup-skill "Spectral Wrath" --skill-level 12
python3 db_parser.py --search-devotions --resist aether
python3 db_parser.py --lookup-blueprint "Necrosis"
```

The SQLite file is opened with `mode=ro` during character inspection. It
contains current display names, descriptions, record classes, source expansion,
and selected metadata such as required level and skill caps.

`gd_items.sqlite` keeps every meaningful ARZ field without collapsing indexed
level arrays. It also indexes DBR-to-DBR references, allowing the parser to
resolve granted skills, buffs, skill modifiers, conversions, retaliation,
summons, and pet bonuses with a handful of targeted queries. The gear report is
build-agnostic: pet relevance is a facet, not its selection model. Skill-bonus
targets are resolved as leaves so a report does not accidentally expand into an
entire mastery tree.

Database values describe the game records. Random affixes can still be scaled
or seed-rolled by the game, so the in-game tooltip remains authoritative for an
exact roll.

## Output model

The compact JSON includes:

- character identity, level, XP, expansion mask, difficulty/challenge/mode;
- explicitly labeled unmodified bio attributes and unspent
  attribute/skill/devotion points;
- mastery bars and hard-point skill allocations;
- grouped devotion constellations, proc ranks/experience, and bindings;
- faction index, resolved name where known, reputation, and unlock state;
- structured equipment and weapon sets with prefix, suffix, component, augment,
  illusion/transmute, ascended affix, seeds, and raw record IDs;
- inventory/stash counts and optional contents;
- play time, deaths, kills, shrines, Crucible, and Shattered Realm counters;
- parser warnings and the deliberately skipped section list.

`player.gdc` does **not** serialize the live character-sheet totals shown by
the game after equipment, skills, devotions, and other modifiers. The bio block
contains unmodified physique, cunning, spirit, health, and energy. The parser
therefore exposes these as `baseAttributes`, marks `derivedSheetStats` as
unavailable, and never labels them as current HP/energy or sheet attributes.
Current OA, DA, armor, damage, and resistances require either a character-sheet
screenshot or a separate stat-calculation engine.

Unresolved values retain their raw IDs. Faction indices 0, 7, and 9 are not
guessed because maintained format references do not assign them public names.

## Architecture

```text
gd_parser.py          CLI, save discovery, interpretation, watch/diff, comparisons
gd_crypto.py          XOR stream state and block boundaries
gd_sections.py        versioned 1.2/1.3 player.gdc, transfer.gst, formulas.gst layouts
gd_stats.py           build math (+skill/+mastery/+all/sets, skill mods, RR, est. stats)
gd_mcp.py             zero-dependency stdio MCP server for AI agents
db_parser.py          ARZ/ARC reader, SQLite builders, GrimTools-style wiki queries
gd_records.sqlite     generated local resolver
gd_items.sqlite       generated full-field item/skill record graph
tests/                offline fixture, synthetic crypto, MCP, and live-save tests
```

The 1.3 layouts and block-state semantics were cross-checked against
[`gdcx` v2](https://codeberg.org/alex-ilchukov/gdcx), whose format work covers
Grim Dawn 1.2.1.6 and 1.3.0.x. The original crypto lineage was checked against
[`GDParser`](https://github.com/ChrisElison/GDParser),
[`Grim-Dawn-Save-Decryption`](https://github.com/AaronHutchinson/Grim-Dawn-Save-Decryption),
and [`iagd`](https://github.com/marius00/iagd). These projects are references;
this toolkit is a dependency-free Python implementation.

## Tests

```bash
python3 -m unittest discover -v
```

On this machine the suite parses every discovered character through inventory,
skills, factions, and play stats with no warnings, and treats `lEV` as the
integration baseline. Tests skip the live-save assertions on a machine without
local characters.
