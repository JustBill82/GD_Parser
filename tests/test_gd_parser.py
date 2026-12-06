import json
import os
import sqlite3
import struct
import tempfile
import unittest

import db_parser
import gd_crypto
import gd_mcp
import gd_parser
import gd_stats
from gd_crypto import ParseError
from gd_sections import parse_formulas, parse_gdc, parse_transfer_stash


class _TestCryptoWriter:
    """Test-only XOR stream encoder for verifying read-only decoders offline."""

    def __init__(self, seed=0x12345678):
        self.buf = bytearray(struct.pack("<I", seed))
        key = seed ^ gd_crypto.XOR_KEY
        self.key = key
        self.table = [0] * 256
        for i in range(256):
            key = ((key >> 1) | (key << 31)) & gd_crypto.MASK
            key = (key * gd_crypto.TABLE_PRIME) & gd_crypto.MASK
            self.table[i] = key

    def _update(self, raw):
        for b in raw:
            self.key ^= self.table[b]

    def u32(self, value, update=True):
        raw = struct.pack("<I", (value ^ self.key) & gd_crypto.MASK)
        self.buf.extend(raw)
        if update:
            self._update(raw)

    def u8(self, value):
        b = (value ^ (self.key & 0xFF)) & 0xFF
        raw = bytes([b])
        self.buf.extend(raw)
        self._update(raw)

    def f32(self, value):
        self.u32(struct.unpack("<I", struct.pack("<f", value))[0])

    def encrypt_bytes(self, plain):
        out = bytearray(len(plain))
        key = self.key
        for i, b in enumerate(plain):
            enc = b ^ (key & 0xFF)
            out[i] = enc
            key ^= self.table[enc]
        self.key = key
        self.buf.extend(out)

    def string(self, text):
        raw = text.encode("latin-1")
        self.u32(len(raw))
        if raw:
            self.encrypt_bytes(raw)

    def wstring(self, text):
        self.u32(len(text))
        if text:
            self.encrypt_bytes(text.encode("utf-16-le"))

    def write_state(self):
        self.buf.extend(struct.pack("<I", self.key))

    def block(self, block_id, body_fn):
        self.u32(block_id)
        len_pos = len(self.buf)
        len_key = self.key
        self.buf.extend(b"\x00\x00\x00\x00")
        start = len(self.buf)
        body_fn()
        length = len(self.buf) - start
        self.buf[len_pos:len_pos + 4] = struct.pack("<I", (length ^ len_key) & gd_crypto.MASK)
        self.write_state()

    def write_item(self, base, version=2, prefix="", suffix="", component="", augment=""):
        for s in (base, prefix, suffix, "", ""):
            self.string(s)
        self.u32(42)  # seed
        self.string(component)
        self.string("")  # relicBonus
        self.u32(0)  # componentSeed
        self.string(augment)
        self.u32(0)  # unknown
        self.u32(0)  # augmentSeed
        if version == 2:
            self.string("")  # ascended
            self.string("")  # unknownRecord
        self.u32(0)  # var1
        self.u32(1)  # stackCount
        if version == 2:
            self.u32(0)  # seedRerolls
            self.u32(0)  # affixRerolls


class SaveParserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.saves = gd_parser.find_saves()

    def test_every_discovered_save_reaches_current_sections_cleanly(self):
        if not self.saves:
            self.skipTest("no local Grim Dawn saves")
        for _, path in self.saves:
            with self.subTest(character=gd_parser.char_name_of(path)):
                parsed = parse_gdc(path, include_sacks=False)
                self.assertEqual(parsed["warnings"], [])
                self.assertIn("inventory", parsed)
                self.assertIn("character_skills", parsed)
                self.assertIn("faction_pack", parsed)
                self.assertIn("play_stats", parsed)

    def test_lev_baseline_is_ai_readable(self):
        matches = [path for _, path in self.saves
                   if gd_parser.char_name_of(path).lower() == "lev"]
        if not matches:
            self.skipTest("lEV baseline save not found")
        names = db_parser.load_name_map()
        view = gd_parser.build_view(parse_gdc(matches[0]), names)
        self.assertEqual(view["name"], "lEV")
        self.assertEqual([m["name"] for m in view["masteries"]],
                         ["Occultist", "Necromancer"])
        self.assertTrue(view["skills"])
        self.assertTrue(view["devotions"])
        self.assertEqual(len(view["equipment"]), 12)
        self.assertIn("records", view["weapons"]["set1"][0])
        self.assertIn("baseAttributes", view)
        self.assertNotIn("attributes", view)
        self.assertFalse(view["derivedSheetStats"]["available"])

    def test_bad_magic_is_rejected(self):
        with tempfile.NamedTemporaryFile() as temp:
            temp.write(b"not a save file")
            temp.flush()
            with self.assertRaises(ParseError):
                parse_gdc(temp.name)


class RealtimeAssessmentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.saves = gd_parser.find_saves()

    def _view(self):
        matches = [path for _, path in self.saves
                   if gd_parser.char_name_of(path).lower() == "lev"]
        if not matches:
            self.skipTest("lEV baseline save not found")
        return gd_parser.build_view(gd_parser.parse_gdc(matches[0]),
                                    db_parser.load_name_map())

    def test_semantic_diff_reports_meaningful_changes_and_silences_noise(self):
        view = self._view()
        new = json.loads(json.dumps(view))
        new["level"] = view["level"] + 1
        new["unspent"]["skill"] = 1
        new["equipment"][0]["label"] = "Changed"
        new["playStats"]["deaths"] = view["playStats"]["deaths"] + 1
        # volatility that must stay silent
        new["equipment"][0]["seed"] = 1
        new["equipment"][0]["attached"] = False
        new["devotions"][1]["procs"][0]["experience"] += 1
        new["experience"] += 5  # below XP grain
        lines = gd_parser.semantic_diff(view, new)
        blob = "\n".join(lines)
        self.assertIn("level", blob)
        self.assertIn("unspent.skill", blob)
        self.assertIn("gear", blob)
        self.assertIn("deaths", blob)
        self.assertNotIn("seed", blob)
        self.assertNotIn("experience:", blob)

    def test_compact_assessment_is_terse_and_keeps_identity(self):
        view = self._view()
        out = gd_parser.compact_assessment(view)
        self.assertEqual(out["kind"], "gd_assessment")
        self.assertEqual(out["name"], "lEV")
        self.assertEqual(out["level"], view["level"])
        self.assertDictEqual(out["masteries"][0],
                             {"name": "Occultist", "level": 50})
        self.assertIsInstance(out["equipment"], dict)
        self.assertEqual(len(out["equipment"]), 12)
        # noise is dropped
        self.assertNotIn("sacks", out)
        self.assertNotIn("otherSkillRecords", out)
        self.assertNotIn("devotionBindings", out)
        for value in out["equipment"].values():
            self.assertIsInstance(value, str)  # labels only by default

    def test_compact_assessment_gear_records_opt_in(self):
        view = self._view()
        out = gd_parser.compact_assessment(view, include_gear_records=True)
        first = next(iter(out["equipment"].values()))
        self.assertIn("records", first)
        self.assertIn("base", first["records"])


class RecordDatabaseTests(unittest.TestCase):
    def test_database_is_read_only_queryable(self):
        if not os.path.isfile(db_parser.DEFAULT_DB):
            self.skipTest("gd_records.sqlite has not been built")
        uri = f"file:{os.path.abspath(db_parser.DEFAULT_DB)}?mode=ro"
        con = sqlite3.connect(uri, uri=True)
        try:
            name = con.execute(
                "SELECT display_name FROM records WHERE record=?",
                ("records/skills/playerclass03/summon_hellhound1.dbr",)
            ).fetchone()[0]
        finally:
            con.close()
        self.assertEqual(name, "Summon Hellhound")

    def test_record_search(self):
        if not os.path.isfile(db_parser.DEFAULT_DB):
            self.skipTest("gd_records.sqlite has not been built")
        rows = db_parser.query_database(db_parser.DEFAULT_DB, "Crown of Command")
        self.assertTrue(any(row["display_name"] == "Crown of Command"
                            for row in rows))


class ItemDatabaseTests(unittest.TestCase):
    def test_meaningful_arrays_keep_level_positions(self):
        fields = db_parser._meaningful_fields({
            "levelValues": [0.0, 0.0, 12.0, 18.0],
            "emptyValues": [0, 0, 0],
            "reference": [r"records\skills\example.dbr"],
        })
        self.assertEqual(fields["levelValues"], [0.0, 0.0, 12.0, 18.0])
        self.assertNotIn("emptyValues", fields)
        self.assertEqual(fields["reference"], "records/skills/example.dbr")

    def test_item_database_chains_and_stat_search(self):
        if not os.path.isfile(db_parser.DEFAULT_ITEM_DB):
            self.skipTest("gd_items.sqlite has not been built")
        with db_parser.ItemDatabase() as database:
            metadata = database.metadata()
            if metadata.get("format") != "item-2":
                self.skipTest("gd_items.sqlite needs an item-2 rebuild")
            records = database.records((
                "records/items/materia/compb_bindingsofbysmiel.dbr",
                "records/items/materia/compa_serratedspike.dbr",
            ))
        self.assertTrue(all(row["is_pet"] for row in records.values()))
        rows = db_parser.item_query(
            db_parser.DEFAULT_ITEM_DB, "characterOffensiveAbilityModifier", 10)
        self.assertTrue(rows)

    def test_live_gear_report_is_universal_and_targeted(self):
        if not os.path.isfile(db_parser.DEFAULT_ITEM_DB):
            self.skipTest("gd_items.sqlite has not been built")
        saves = gd_parser.find_saves()
        if not saves:
            self.skipTest("no local Grim Dawn saves")
        with db_parser.ItemDatabase() as database:
            if database.metadata().get("format") != "item-2":
                self.skipTest("gd_items.sqlite needs an item-2 rebuild")
        save = parse_gdc(saves[0][1])
        report = gd_parser.build_gear_report(
            save, db_parser.load_name_map(), db_parser.DEFAULT_ITEM_DB)
        self.assertEqual(report["character"], save["header"]["name"])
        self.assertEqual(report["itemDatabaseFormat"], "item-2")
        self.assertTrue(report["items"])
        self.assertTrue(any(item["location"]["kind"] == "equipment"
                            for item in report["items"]))
        self.assertTrue(any(
            part.get("effects") for item in report["items"]
            for part in item["parts"]))


class InterpretationTests(unittest.TestCase):
    def test_illusion_records_are_cosmetic_only(self):
        item = {
            "base": "records/items/geartorso/d203_torso.dbr",
            "transmute": "records/items/geartorso/d204_torso.dbr",
            "component": "records/items/materia/compa_runestone.dbr",
        }
        self.assertIn("transmute", gd_parser.item_records(item))
        self.assertNotIn("transmute", gd_parser.item_stat_records(item))
        self.assertEqual(gd_parser.item_stat_records(item)["base"], item["base"])

    def test_faction_tiers(self):
        self.assertEqual(gd_parser.faction_tier(25000), "Revered")
        self.assertEqual(gd_parser.faction_tier(11001), "Honored")
        self.assertEqual(gd_parser.faction_tier(1500), "Friendly")
        self.assertEqual(gd_parser.faction_tier(0), "Tolerated")
        self.assertEqual(gd_parser.faction_tier(-4550), "Despised")
        self.assertEqual(gd_parser.faction_tier(-11740), "Hated")
        self.assertEqual(gd_parser.faction_tier(-20000), "Nemesis")

    def test_item_skill_binds_devotion_proc(self):
        skill_block = {
            "skills": [
                {"name": "records/skills/devotion/tier3_08a.dbr",
                 "level": 1, "enabled": 1, "devotionLevel": 1,
                 "experience": 0, "autoCastSkill": "",
                 "autoCastController": ""},
                {"name": "records/skills/devotion/tier3_08g_skill.dbr",
                 "level": 1, "enabled": 1, "devotionLevel": 13,
                 "experience": 1, "autoCastSkill": "",
                 "autoCastController": ""},
            ],
            "itemSkills": [{
                "name": "records/skills/itemskills/relics/relic_necrosis.dbr",
                "autoCastSkill": "records/skills/devotion/tier3_08g_skill.dbr",
                "autoCastController": "records/controllers/itemskills/"
                                      "cast_@selfonattack_33%.dbr",
                "itemSlot": 11,
                "itemName": "records/items/gearrelic/d009_relic.dbr",
            }],
        }
        names = {
            "records/skills/devotion/tier3_08a.dbr": "Dying God",
            "records/skills/devotion/tier3_08g_skill.dbr": "Hungering Void",
            "records/items/gearrelic/d009_relic.dbr": "Necrosis",
        }
        _masteries, _skills, devotions, _other = gd_parser.classify_skills(
            skill_block)
        constellations, bindings = gd_parser._devotion_view(
            devotions, skill_block, names)
        self.assertEqual(len(bindings), 1)
        self.assertEqual(bindings[0]["boundVia"], "itemSkill")
        dying = next(group for group in constellations
                     if group["name"] == "Dying God")
        proc = dying["procs"][0]
        self.assertEqual(proc["name"], "Hungering Void")
        self.assertEqual(proc["boundTo"], "Necrosis")
        self.assertEqual(proc["boundVia"], "itemSkill")

    def test_residual_devotion_nodes_are_not_allocated_stars(self):
        skill_block = {"skills": [
            {"name": "records/skills/devotion/tier1_15a.dbr",
             "level": 1, "enabled": 1, "devotionLevel": 1,
             "experience": 0, "autoCastSkill": "", "autoCastController": ""},
            {"name": "records/skills/devotion/tier1_15c.dbr",
             "level": 0, "enabled": 1, "devotionLevel": 0,
             "experience": 0, "autoCastSkill": "", "autoCastController": ""},
            {"name": "records/skills/devotion/tier1_15d.dbr",
             "level": 0, "enabled": 1, "devotionLevel": 0,
             "experience": 0, "autoCastSkill": "", "autoCastController": ""},
        ]}
        names = {record["name"]: "Crossroads"
                 for record in skill_block["skills"]}
        _masteries, _skills, devotions, _other = gd_parser.classify_skills(
            skill_block)
        constellations, _bindings = gd_parser._devotion_view(
            devotions, skill_block, names)
        group = constellations[0]
        self.assertEqual(group["starsAllocated"], 1)
        self.assertEqual(group["residualNodes"], 2)
        self.assertEqual(len(group["records"]), 1)

    def test_two_procs_can_share_one_host_skill(self):
        skill_block = {
            "skills": [
                {"name": "records/skills/playerclass06/savagery1.dbr",
                 "level": 16, "enabled": 1, "devotionLevel": 0,
                 "experience": 0,
                 "autoCastSkill": "records/skills/devotion/tier1_01e_skill.dbr",
                 "autoCastController": "x"},
                {"name": "records/skills/devotion/tier1_01a.dbr",
                 "level": 1, "enabled": 1, "devotionLevel": 1,
                 "experience": 0, "autoCastSkill": "",
                 "autoCastController": ""},
                {"name": "records/skills/devotion/tier1_01e_skill.dbr",
                 "level": 1, "enabled": 1, "devotionLevel": 25,
                 "experience": 1, "autoCastSkill": "",
                 "autoCastController": ""},
                {"name": "records/skills/devotion/tier3_08a.dbr",
                 "level": 1, "enabled": 1, "devotionLevel": 1,
                 "experience": 0, "autoCastSkill": "",
                 "autoCastController": ""},
                {"name": "records/skills/devotion/tier3_08g_skill.dbr",
                 "level": 1, "enabled": 1, "devotionLevel": 13,
                 "experience": 1, "autoCastSkill": "",
                 "autoCastController": ""},
            ],
        }
        # Second proc also bound to Savagery: GD stores one autoCast per host,
        # so a second host-side bind is modeled as another skill row with the
        # same autoCast target replaced... here we attach via itemSkills.
        skill_block["itemSkills"] = [{
            "name": "records/skills/itemskills/relics/relic_necrosis.dbr",
            "autoCastSkill": "records/skills/devotion/tier3_08g_skill.dbr",
            "autoCastController": "y",
            "itemName": "records/items/gearrelic/d009_relic.dbr",
        }]
        names = {
            "records/skills/playerclass06/savagery1.dbr": "Savagery",
            "records/skills/devotion/tier1_01a.dbr": "Bat",
            "records/skills/devotion/tier1_01e_skill.dbr": "Twin Fangs",
            "records/skills/devotion/tier3_08a.dbr": "Dying God",
            "records/skills/devotion/tier3_08g_skill.dbr": "Hungering Void",
            "records/items/gearrelic/d009_relic.dbr": "Necrosis",
        }
        _masteries, _skills, devotions, _other = gd_parser.classify_skills(
            skill_block)
        constellations, _bindings = gd_parser._devotion_view(
            devotions, skill_block, names)
        by_name = {group["name"]: group for group in constellations}
        self.assertEqual(by_name["Bat"]["procs"][0]["boundTo"], "Savagery")
        self.assertEqual(by_name["Dying God"]["procs"][0]["boundTo"], "Necrosis")

    def test_gear_holes_report_empty_sockets(self):
        view = {
            "equipment": [{
                "slot": "Shoulders",
                "records": {"base": "records/items/gearshoulders/x.dbr"},
            }],
            "weapons": {"set1": [{"records": {"base": "w.dbr"}}], "set2": []},
        }
        holes = {entry["slot"]: entry["missing"]
                 for entry in gd_parser.gear_holes(view)}
        self.assertEqual(holes["Shoulders"], ["component", "augment"])
        self.assertEqual(holes["weaponSet2"], ["item"])
        self.assertIn("Head", holes)

    def test_semantic_diff_reports_faction_unlock_not_value_vs_bool(self):
        old = {"factions": [{"name": "Rovers", "value": 25000, "unlocked": True,
                             "index": 6}]}
        new = {"factions": [{"name": "Rovers", "value": 25000, "unlocked": False,
                             "index": 6}]}
        blob = "\n".join(gd_parser.semantic_diff(old, new))
        self.assertIn("unlock", blob)

    def test_name_map_includes_class_tags(self):
        if not os.path.isfile(db_parser.DEFAULT_DB):
            self.skipTest("gd_records.sqlite has not been built")
        names = db_parser.load_name_map()
        self.assertEqual(names.get("tagskillclassname0608"), "Ritualist")


class LiveAdvisorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.saves = gd_parser.find_saves()

    def _karag(self):
        matches = [path for _, path in self.saves
                   if gd_parser.char_name_of(path).lower() == "karag"]
        if not matches:
            self.skipTest("KARAg save not found")
        names = db_parser.load_name_map()
        view = gd_parser.build_view(parse_gdc(matches[0]), names)
        return view, names

    def test_hungering_void_bound_to_necrosis_relic(self):
        view, names = self._karag()
        dying = next(group for group in view["devotions"]
                     if group["name"] == "Dying God")
        proc = dying["procs"][0]
        self.assertEqual(proc["name"], "Hungering Void")
        self.assertEqual(proc["boundTo"], "Necrosis")
        self.assertEqual(proc["boundVia"], "itemSkill")
        out = gd_parser.compact_assessment(view, names=names)
        dying_out = next(group for group in out["devotions"]
                         if group["name"] == "Dying God")
        self.assertEqual(dying_out["procs"][0]["boundTo"], "Necrosis")
        self.assertEqual(out.get("className"), "Ritualist")

    def test_illusion_does_not_grant_feral_hunger(self):
        view, names = self._karag()
        chest = next(item for item in view["equipment"] if item["slot"] == "Chest")
        self.assertIn("transmute", chest["records"])
        facts = gd_parser.derive_build_facts(view, names)
        feral = next(skill for skill in facts["skillLevels"]
                     if skill["name"] == "Feral Hunger")
        self.assertEqual(feral["level"], 1)
        self.assertEqual(feral["itemBonus"], 0)
        self.assertEqual(feral["effective"], 1)
        blood = next(skill for skill in facts["skillLevels"]
                     if skill["name"] == "Blood Pact")
        self.assertEqual(blood["max"], 12)
        self.assertEqual(blood["ultimate"], 22)
        binding = next(skill for skill in facts["skillLevels"]
                       if skill["name"] == "Spectral Binding")
        self.assertGreaterEqual(binding["itemBonus"], 6)

    def test_gear_report_marks_illusion_without_stats(self):
        if not os.path.isfile(db_parser.DEFAULT_ITEM_DB):
            self.skipTest("gd_items.sqlite has not been built")
        view, names = self._karag()
        matches = [path for _, path in self.saves
                   if gd_parser.char_name_of(path).lower() == "karag"]
        report = gd_parser.build_gear_report(
            parse_gdc(matches[0]), names, db_parser.DEFAULT_ITEM_DB)
        chest = next(item for item in report["items"]
                     if item["location"].get("slot") == "Chest")
        illusion = next(part for part in chest["parts"]
                        if part.get("role") == "illusion")
        self.assertTrue(illusion.get("cosmetic"))
        self.assertNotIn("effects", illusion)
        self.assertTrue(any(part.get("name") == "Heart of Yugol"
                            and part.get("effects")
                            for part in chest["parts"]))


class SharedContainerDecoderTests(unittest.TestCase):
    def test_transfer_stash_v11_roundtrip(self):
        w = _TestCryptoWriter(seed=0xCAFEBABE)
        w.u32(2)  # transfer marker

        def outer():
            w.u32(11)  # 1.3 version
            w.u32(0)   # unknown
            w.string("")  # mod
            w.u8(7)    # expansionMask
            w.u32(1)   # 1 tab

            def tab():
                w.u32(10)  # width
                w.u32(18)  # height
                w.u32(1)   # item count
                w.write_item("records/items/geartorso/d203_torso.dbr", version=2)
                w.f32(1.0)
                w.f32(2.0)
                w.u32(1)   # iconBorder
                w.u32(2)   # iconBackgroundColor
                w.u32(3)   # icon
                w.u32(4)   # iconForegroundColor
                w.wstring("Legendaries")

            w.block(0, tab)

        w.block(18, outer)
        with tempfile.NamedTemporaryFile(suffix=".gst") as fh:
            fh.write(w.buf)
            fh.flush()
            parsed = parse_transfer_stash(fh.name)
        self.assertEqual(parsed["warnings"], [])
        self.assertEqual(parsed["version"], 11)
        self.assertEqual(parsed["tabsPurchased"], 1)
        self.assertEqual(parsed["tabs"][0]["title"], "Legendaries")
        self.assertEqual(parsed["tabs"][0]["items"][0]["base"],
                         "records/items/geartorso/d203_torso.dbr")

    def test_formulas_v4_roundtrip(self):
        w = _TestCryptoWriter(seed=0xDEADBEEF)

        def outer():
            w.u32(4)  # version
            w.u32(2)  # count
            w.string("records/items/crafting/blueprints/relic/craft_relic_d009.dbr")
            w.u8(0)
            w.string("records/items/crafting/blueprints/armor/craft_armor_decoratedpauldrons.dbr")
            w.u8(0)
            w.u8(7)  # expansionMask

        w.block(2, outer)
        with tempfile.NamedTemporaryFile(suffix=".gst") as fh:
            fh.write(w.buf)
            fh.flush()
            parsed = parse_formulas(fh.name)
        self.assertEqual(parsed["warnings"], [])
        self.assertEqual(parsed["count"], 2)
        self.assertEqual(parsed["expansionMask"], 7)
        self.assertEqual(
            parsed["formulas"][0]["record"],
            "records/items/crafting/blueprints/relic/craft_relic_d009.dbr",
        )


class OfflineBuildMathAndWikiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "karag_raw.json",
        )
        cls.has_db = (os.path.isfile(db_parser.DEFAULT_DB)
                      and os.path.isfile(db_parser.DEFAULT_ITEM_DB))
        cls.names = db_parser.load_name_map() if cls.has_db else {}
        if os.path.isfile(cls.fixture_path):
            with open(cls.fixture_path, encoding="utf-8") as fh:
                cls.raw = json.load(fh)
        else:
            cls.raw = None

    def test_karag_offline_mastery_bonus_rr_and_estimated_stats(self):
        if not (self.has_db and self.raw):
            self.skipTest("offline fixture or DB missing")
        view = gd_parser.build_view(self.raw, self.names)
        assess = gd_parser.compact_assessment(view, names=self.names)

        # +1 to Necromancer from Death-Watcher Pendant applies to invested Necro skills
        bone = next(s for s in assess["skills"] if s["name"] == "Bone Harvest")
        self.assertEqual(bone["itemBonus"], 1)
        self.assertEqual(bone["effective"], 2)
        self.assertTrue(any("mastery" in src for src in bone["bonusSources"]))

        # Relic bonus gets readable summary instead of raw filename
        self.assertIn("+20% Poison Res", assess["equipment"]["Relic"])

        # Resistance reduction captures Spectral Wrath, Spectral Warmaul modifier, Rattosh, Necrosis, Viper
        rr_sources = {r["source"] for r in assess["resistanceReduction"]}
        self.assertIn("Spectral Warmaul (Spectral Wrath)", rr_sources)
        self.assertIn("Devotion: Viper", rr_sources)
        self.assertIn("Devotion: Will of Rattosh (rank 10)", rr_sources)

        # Estimated Ultimate resistances identify Aether deficit
        est = assess["estimatedStats"]
        self.assertEqual(est["difficulty"], "Ultimate")
        self.assertEqual(est["uncappedResistances"][0]["resistance"], "Aether")
        self.assertGreater(est["uncappedResistances"][0]["deficit"], 0)

        # Skill modifiers include flat damage & conversions
        sav_mods = [m for m in assess["skillModifiers"] if m["skill"] == "Savagery"]
        self.assertTrue(any(m.get("flatDamage", {}).get("Vitality") == 40.0 for m in sav_mods))

    def test_active_item_set_bonuses_and_overcap_detection(self):
        if not self.has_db:
            self.skipTest("DB missing")
        # Construct a synthetic view wearing 4pc Justicar Armor (itemset_d001.dbr)
        sets = db_parser.lookup_item_set("Justicar Armor", names=self.names, limit=1)
        self.assertTrue(sets)
        justicar = sets[0]
        members = justicar["members"]
        slots = ["Head", "Chest", "Hands", "Shoulders"]
        view = {
            "name": "SetTester",
            "level": 94,
            "difficulty": "Ultimate",
            "equipment": [
                {"slot": slots[i], "label": m["name"], "records": {"base": m["record"]}}
                for i, m in enumerate(members[:4])
            ],
            "weapons": {"set1": [], "set2": [], "usingAlternate": False},
            "skills": [
                {
                    "name": "Blitz",
                    "level": 26,  # intentionally at ultimate cap so +3 set bonus wastes 3 pts
                    "enabled": True,
                    "record": "records/skills/playerclass01/blitz1.dbr",
                }
            ],
            "devotions": [],
            "factions": [],
        }
        facts = gd_stats.derive_build_facts(view, self.names)
        self.assertTrue(facts.get("activeSets"))
        self.assertEqual(facts["activeSets"][0]["equipped"], 4)
        self.assertIn("activeBonuses", facts["activeSets"][0])
        blitz = facts["skillLevels"][0]
        self.assertGreaterEqual(blitz["itemBonus"], 3)
        self.assertEqual(blitz["effective"], blitz["ultimate"])
        self.assertGreater(blitz.get("overcapWasted", 0), 0)

    def test_wiki_queries_and_socket_recommendations(self):
        if not (self.has_db and self.raw):
            self.skipTest("offline fixture or DB missing")
        # Search items modifying Savagery
        sav = db_parser.search_items(modifies_skill="Savagery", limit=5, names=self.names)
        self.assertTrue(sav)
        # Search augments for armor with Fire resist
        augs = db_parser.search_sockets(kind="augment", slot="armor", resist="fire", limit=5)
        self.assertTrue(augs)
        self.assertTrue(all(a["kind"] == "augment" for a in augs))
        # Lookup skill
        sk = db_parser.lookup_skill("Savagery", level=16, names=self.names, limit=1)
        self.assertEqual(sk[0]["name"], "Savagery")
        self.assertIn("level_16", sk[0]["scaling"])
        self.assertTrue(sk[0]["modifiedByItems"])
        # Lookup blueprint
        bp = db_parser.lookup_blueprint("Necrosis", names=self.names, limit=1)
        self.assertTrue(bp and bp[0]["reagents"])
        # Socket fix recommendations on KARAg
        view = gd_parser.build_view(self.raw, self.names)
        facts = gd_stats.derive_build_facts(view, self.names)
        fixes = db_parser.suggest_socket_fixes(view, facts)
        self.assertTrue(fixes["slotRecommendations"])
        self.assertTrue(fixes.get("nearbyReveredUnlocks"))

    def test_bag_comparison_and_mcp_protocol(self):
        if not (self.has_db and self.raw):
            self.skipTest("offline fixture or DB missing")
        cmp_res = gd_parser.compare_bag_candidates(self.raw, names=self.names)
        self.assertGreater(cmp_res["candidateCount"], 0)

        # MCP initialize + tools/list + tools/call
        init = gd_mcp.handle_request({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05"},
        })
        self.assertEqual(init["result"]["serverInfo"]["name"], gd_mcp.SERVER_NAME)
        listed = gd_mcp.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tool_names = {t["name"] for t in listed["result"]["tools"]}
        self.assertIn("gd_inspect_character", tool_names)
        self.assertIn("gd_suggest_fixes", tool_names)
        self.assertIn("gd_search_items", tool_names)

        call = gd_mcp.handle_request({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {
                "name": "gd_inspect_character",
                "arguments": {"path": self.fixture_path},
            },
        })
        self.assertFalse(call["result"]["isError"])
        payload = json.loads(call["result"]["content"][0]["text"])
        self.assertEqual(payload["name"], "KARAg")
        self.assertIn("estimatedStats", payload)

        # Notification returns None
        self.assertIsNone(gd_mcp.handle_request({"jsonrpc": "2.0", "method": "notifications/initialized"}))


if __name__ == "__main__":
    unittest.main()
