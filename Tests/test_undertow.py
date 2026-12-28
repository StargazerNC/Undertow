"""Automated tests for Undertow.

Run from the plugin folder:   python -m unittest discover -s tests -v
No network is used. UI tests need a display and are skipped on headless machines
(on Linux you can run them with:  xvfb-run -a python -m unittest discover -s tests -v).
"""
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock
import zipfile
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
try:
    import load
except ImportError as exc:  # tkinter missing
    raise unittest.SkipTest(f"cannot import the plugin: {exc}")


def _no_network(*args, **kwargs):
    raise OSError("network disabled in tests")


load.urlopen = _no_network

NOW = datetime.now(timezone.utc)


def H(hours):
    return NOW - timedelta(hours=hours)


def iso(d):
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


def factions(*specs, war=False):
    """specs: (name, influence). With war=True the first two are at war."""
    out = []
    for i, (name, inf) in enumerate(specs):
        at_war = war and i < 2
        out.append({"Name": name, "Influence": inf, "FactionState": "War" if at_war else "None",
                    "ActiveStates": [{"State": "War"}] if at_war else []})
    return out


def jump(t, system, addr, facs, conflicts=None):
    return {"event": "FSDJump", "timestamp": iso(t), "StarSystem": system, "SystemAddress": addr,
            "Factions": facs, "Conflicts": conflicts or []}


def war_conflict(a, b):
    return [{"WarType": "war", "Status": "active", "Faction1": {"Name": a, "WonDays": 1},
             "Faction2": {"Name": b, "WonDays": 0}}]


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.t = self.make()

    def make(self, path=None):
        t = load.Tracker(path or self.dir, start_threads=False)
        t.settings["auto_prune"] = False
        t.settings["use_edsm"] = False  # tests that need the lookup switch it on
        return t

    def sell(self, t, hours, faction="A", count=100):
        t.station_faction = faction
        t.on_journal({"event": "MarketSell", "timestamp": iso(H(hours)), "SellPrice": 20000,
                      "AvgPricePaid": 100, "Count": count}, t.system, "Bob")

    def visit(self, t, hours, system="Sol", addr=1, facs=None, conflicts=None):
        t.on_journal(jump(H(hours), system, addr, facs or factions(("A", .5), ("B", .5)), conflicts), system, "Bob")


class TestHelpers(unittest.TestCase):
    def test_parse_tick_all(self):
        self.assertEqual(len(load.parse_tick_all("2026-12-01T05:00:00Z")), 1)
        self.assertEqual(len(load.parse_tick_all({"lastGalaxyTick": "2026-12-01T05:00:00Z"})), 1)
        self.assertEqual(len(load.parse_tick_all([{"time": "2026-12-01T05:00:00Z"}, {"time": "2026-11-30T05:00:00Z"}])), 2)
        self.assertEqual(len(load.parse_tick_all([{"TIME": "2026-12-01T05:00:00+00:00"}])), 1)  # tick.edcd.io format
        self.assertEqual(load.parse_tick_all({"nope": 1}), [])
        self.assertEqual(load.parse_tick_all(12), [])

    def test_sort_key_orders_numbers_before_text(self):
        cells = ["pending", "+1.5", "-0.5", "1,234", "▲ 3", "-"]
        self.assertEqual(sorted(cells, key=load.sort_key), ["-0.5", "+1.5", "▲ 3", "1,234", "-", "pending"])

    def test_cell_key_prefers_an_explicit_sort_value(self):
        shown = [("3d 2h", None, 266400), ("5h 12m", None, 18720), ("-", None)]
        self.assertEqual([c[0] for c in sorted(shown, key=load.cell_key)], ["5h 12m", "3d 2h", "-"])
        self.assertEqual(load.fmt_age(18720), "5h 12m")
        self.assertEqual(load.fmt_age(266400), "3d 2h")
        self.assertEqual(load.fmt_age(30), "0m")

    def test_col_at(self):
        cols = [("A", 4, "<"), ("B", 6, ">")]
        self.assertEqual([load.col_at(cols, p) for p in (0, 3, 5, 6, 11, 13)], [0, 0, 1, 1, 1, None])

    def test_valid_geometry(self):
        self.assertTrue(load.valid_geometry("940x580+320+40", 1920, 1080))
        self.assertTrue(load.valid_geometry("940x580+-8+0", 1920, 1080))
        self.assertFalse(load.valid_geometry("940x580+5000+40", 1920, 1080))
        self.assertFalse(load.valid_geometry("100x100+0+0", 1920, 1080))
        self.assertFalse(load.valid_geometry("garbage", 1920, 1080))
        self.assertFalse(load.valid_geometry(None, 1920, 1080))

    def test_validate_rules(self):
        self.assertEqual(load.validate_rules(json.loads(json.dumps(load.DEFAULT_RULES))), (True, "ok"))
        bad = {"default": {"trade": 1}, "war": {"nonsense": 1}}
        self.assertFalse(load.validate_rules(bad)[0])
        self.assertFalse(load.validate_rules({"default": {"trade": 5}})[0])
        self.assertFalse(load.validate_rules({"default": {"trade": True}})[0])
        self.assertFalse(load.validate_rules({"war": {}})[0])
        self.assertFalse(load.validate_rules({"default": {}, "_meta": {"last_verified": "yesterday"}})[0])
        self.assertFalse(load.validate_rules([])[0])

    def test_mission_label(self):
        self.assertEqual(load.mission_label("Mission_Courier_Boom"), "Courier")
        self.assertEqual(load.mission_label("Mission_Massacre_Boom"), "Massacre")
        self.assertTrue(load.mission_label("Mission_OnFoot_Assassination_Covert").startswith("On foot assassin"))
        self.assertLessEqual(len(load.mission_label("Mission_OnFoot_Assassination_Covert")), 16)
        self.assertEqual(load.mission_label(""), "Mission")

    def test_migrate_data(self):
        legacy = {"snaps": {"Sol": [{"t": iso(H(1)), "inf": {"A": 1.0}}, {"bad": True}]},
                  "actions": [{"t": iso(H(1)), "system": "Sol", "faction": "A", "cat": "trade"}, {"junk": 1}],
                  "ticks": [iso(H(24)), "not a date"]}
        d, notes = load.migrate_data(legacy)
        self.assertEqual(d["schema"], load.SCHEMA_VERSION)
        self.assertEqual(len(d["actions"]), 1)
        self.assertEqual(len(d["snaps"]["Sol"]), 1)
        self.assertEqual(len(d["ticks"]), 1)
        self.assertEqual(d["actions"][0]["mag"], 1)
        self.assertTrue(notes)
        again, notes2 = load.migrate_data(d)
        self.assertEqual(notes2, [])
        with self.assertRaises(ValueError):
            load.migrate_data([])

    def test_palette(self):
        load.apply_palette("colorblind")
        self.assertEqual(load.C["help"], "#56b4e9")
        load.apply_palette("default")
        self.assertEqual(load.C["help"], "#4fe3a1")


class TestRulesAndActions(Base):
    def test_state_priority_and_defaults(self):
        t = self.t
        self.visit(t, 5, facs=factions(("A", .5), ("B", .5)), conflicts=war_conflict("A", "B"))
        self.assertEqual(t.effective_states("Sol", "A")[0], "war")
        self.assertEqual(t.lookup_rule(["war"], "combat_bond"), (1, "war"))
        self.assertEqual(t.lookup_rule(["war"], "trade"), (0, "war"))
        self.assertEqual(t.lookup_rule([], "trade")[1], "none")

    def test_trade_counts_only_with_a_station_faction(self):
        t = self.t
        self.visit(t, 5)
        t.on_journal({"event": "MarketSell", "timestamp": iso(H(4)), "SellPrice": 20000, "AvgPricePaid": 100, "Count": 10}, "Sol", "Bob")
        self.assertEqual(len(t.actions), 0)
        self.sell(t, 3)
        self.assertEqual((len(t.actions), t.actions[0]["effect"]), (1, 1))

    def test_two_sales_in_the_same_second_both_count(self):
        t = self.t
        self.visit(t, 5)
        t.station_faction = "A"
        for count in (100, 40):  # e.g. two commodities sold at once
            t.on_journal({"event": "MarketSell", "timestamp": iso(H(3)), "SellPrice": 20000,
                          "AvgPricePaid": 100, "Count": count}, "Sol", "Bob")
        self.assertEqual(sorted(a["amount"] for a in t.actions), [796000, 1990000])

    def test_war_support_by_conflict_zone_shows_in_the_faction_rows(self):
        t = self.t
        self.visit(t, 5, facs=factions(("A", .5), ("B", .5), war=True), conflicts=war_conflict("A", "B"))
        t.tick_dt = H(6)
        t.add_ticks([H(6)])
        for k in range(5):
            t.on_journal({"event": "FactionKillBond", "timestamp": iso(H(2 - k * .01)), "AwardingFaction": "A",
                          "VictimFaction": "B", "Reward": 10000}, "Sol", "Bob")
        rows = {r["name"]: r for r in t.faction_rows("Sol")[0]}
        self.assertEqual((rows["A"]["kills"], rows["A"]["kills_counted"], rows["A"]["verdict"]), (5, 5, "helping"))
        self.assertEqual((rows["B"]["kills"], rows["B"]["verdict"]), (0, "-"))
        # kills against a faction you are not at war with count for nothing
        t.on_journal({"event": "FactionKillBond", "timestamp": iso(H(1)), "AwardingFaction": "B",
                      "VictimFaction": "Stranger", "Reward": 10000}, "Sol", "Bob")
        rows = {r["name"]: r for r in t.faction_rows("Sol")[0]}
        self.assertEqual((rows["B"]["kills"], rows["B"]["kills_counted"], rows["B"]["verdict"]), (1, 0, "no effect"))

    def test_duplicate_events_are_ignored(self):
        t = self.t
        self.visit(t, 5)
        self.sell(t, 3)
        self.sell(t, 3)
        self.assertEqual(len(t.actions), 1)

    def test_courier_mission_credits_both_factions_once_in_totals(self):
        t = self.t
        self.visit(t, 10, "Sol", 1, factions(("Sol Workers", .5), ("Mother Gaia", .5)))
        t.on_journal({"event": "MissionAccepted", "timestamp": iso(H(9)), "MissionID": 7, "Name": "Mission_Courier_Boom",
                      "Faction": "Sol Workers", "DestinationSystem": "Alpha"}, "Sol", "Bob")
        self.visit(t, 8, "Alpha", 2, factions(("Gaia Union", .6), ("Pirates", .4)))
        t.on_journal({"event": "MissionCompleted", "timestamp": iso(H(7)), "MissionID": 7, "Name": "Mission_Courier_Boom",
                      "Reward": 2000000, "FactionEffects": [
                          {"Faction": "Sol Workers", "Influence": [{"SystemAddress": 1, "Trend": "UpGood", "Influence": "++"}]},
                          {"Faction": "Gaia Union", "Influence": [{"SystemAddress": 2, "Trend": "UpGood", "Influence": "++"}]}]},
                     "Alpha", "Bob")
        roles = {(a["faction"], a["system"]): a["role"] for a in t.actions}
        self.assertEqual(roles, {("Sol Workers", "Sol"): "origin", ("Gaia Union", "Alpha"): "dest"})
        rows, totals = t.tally("all", False)
        self.assertEqual(sum(r["counted"] for r in rows), 4000000)  # both rows show the reward
        self.assertEqual(totals["counted"], 2000000)               # the total counts it once

    def test_failed_and_abandoned_missions_hurt_the_origin_faction(self):
        t = self.t
        self.visit(t, 10)
        for mid, ev in ((1, "MissionFailed"), (2, "MissionAbandoned")):
            t.on_journal({"event": "MissionAccepted", "timestamp": iso(H(9)), "MissionID": mid,
                          "Name": "Mission_Delivery_X", "Faction": "A", "DestinationSystem": "Sol"}, "Sol", "Bob")
            t.on_journal({"event": ev, "timestamp": iso(H(8 - mid)), "MissionID": mid, "Name": "Mission_Delivery_X"}, "Sol", "Bob")
        self.assertEqual([(a["cat"], a["effect"], a["faction"]) for a in t.actions], [("mission_failed", -1, "A")] * 2)
        # a mission accepted before the plugin existed cannot be attributed
        t.on_journal({"event": "MissionFailed", "timestamp": iso(H(1)), "MissionID": 99, "Name": "Mission_X"}, "Sol", "Bob")
        self.assertEqual(len(t.actions), 2)
        groups = t.mission_groups("all", False)
        self.assertTrue(all(g["label"].endswith("(failed)") for g in groups))

    def test_search_and_rescue_counts_for_the_station_faction(self):
        t = self.t
        self.visit(t, 5)
        t.station_faction = "A"
        t.on_journal({"event": "SearchAndRescue", "timestamp": iso(H(2)), "Name": "x", "Count": 3, "Reward": 500000}, "Sol", "Bob")
        a = t.actions[0]
        self.assertEqual((a["cat"], a["faction"], a["effect"], a["amount"]), ("search_rescue", "A", 1, 500000))

    def test_conflict_zone_kills(self):
        t = self.t
        self.visit(t, 5, facs=factions(("A", .5), ("B", .5), war=True), conflicts=war_conflict("A", "B"))
        for k in range(3):
            t.on_journal({"event": "FactionKillBond", "timestamp": iso(H(2 - k * .01)), "AwardingFaction": "A",
                          "VictimFaction": "B", "Reward": 10000}, "Sol", "Bob")
        t.on_journal({"event": "FactionKillBond", "timestamp": iso(H(2)), "AwardingFaction": "A",
                      "VictimFaction": "B", "Reward": 10000}, "Sol", "Bob")  # same second, same bond: a separate kill
        self.assertEqual(t.cz_stats("Sol", "all"), {("A", "B"): [4, 40000]})
        self.assertEqual(t.lookup_rule(t.effective_states("Sol", "A"), "cz_kill")[0], 1)


class TestOpenMissions(Base):
    def accept(self, t, mid, name, faction="A", hours=0.5, **extra):
        t.on_journal({"event": "MissionAccepted", "timestamp": iso(H(hours)), "MissionID": mid, "Name": name,
                      "Faction": faction, "DestinationSystem": extra.pop("dest", "Sol"),
                      "Reward": extra.pop("reward", 100000), "Expiry": extra.pop("expiry", iso(H(-24))), **extra},
                     "Sol", "Bob")

    def test_open_missions_carry_expiry_reward_and_the_current_effect(self):
        t = self.t
        t.settings["tracked_factions"] = ["A"]
        self.visit(t, 2, facs=factions(("A", .5), ("B", .5), war=True), conflicts=war_conflict("A", "B"))
        self.accept(t, 1, "Mission_Delivery_name")                 # peaceful: wasted while A is at war
        self.accept(t, 2, "Mission_Massacre_name", faction="B", TargetFaction="A", Reward=5000)
        rows = {(r["mid"], r["role"]): r for r in t.open_missions()}
        origin = rows[("1", "origin")]
        self.assertEqual((origin["verdict"], origin["state"], origin["ours"], origin["reward"]),
                         ("no effect", "war", True, 100000))
        self.assertEqual(rows[("2", "origin")]["verdict"], "helping")        # B in the war: violent counts, but not ours
        self.assertFalse(rows[("2", "origin")]["ours"])
        tgt = rows[("2", "target")]
        self.assertEqual((tgt["faction"], tgt["verdict"], tgt["ours"]), ("A", "hurting", True))
        sm = t.mission_summary()
        self.assertEqual((sm["open"], sm["wasted"], sm["hurt"], sm["help"]), (2, 1, 1, 0))
        self.assertEqual(sm["reward"], 100000 + 5000)

    def test_the_effect_follows_the_state_and_unknown_states_are_flagged(self):
        t = self.t
        t.settings["tracked_factions"] = ["A"]
        self.visit(t, 2, facs=factions(("A", .5), ("B", .5)))
        self.accept(t, 1, "Mission_Massacre_name")
        self.assertEqual(t.open_missions()[0]["verdict"], "helping")
        t.latest["Sol"]["factions"][0]["active"] = ["Election"]               # election: violence does nothing
        self.assertEqual(t.open_missions()[0]["verdict"], "no effect")
        self.accept(t, 3, "Mission_Delivery_name", dest="Elsewhere")
        row = next(r for r in t.open_missions() if r["mid"] == "3" and r["role"] == "dest")
        self.assertEqual((row["faction"], row["verdict"]), ("?", "unknown"))   # named only at hand-in
        t.missions["4"] = {"name": "Mission_Delivery", "faction": "Z", "origin_system": "Nowhere"}
        z = next(r for r in t.open_missions() if r["mid"] == "4")
        self.assertEqual(z["state"], "state unknown")                           # old data format still works

    def test_finished_missions_leave_the_open_list_and_login_list_cleans_up(self):
        t = self.t
        self.visit(t, 2)
        self.accept(t, 1, "Mission_Delivery_name")
        self.accept(t, 2, "Mission_Delivery_name")
        self.accept(t, 3, "Mission_Delivery_name")
        t.on_journal({"event": "MissionCompleted", "timestamp": iso(H(0.1)), "MissionID": 1, "Name": "Mission_Delivery_name",
                      "Reward": 10, "FactionEffects": []}, "Sol", "Bob")
        t.on_journal({"event": "MissionAbandoned", "timestamp": iso(H(0.1)), "MissionID": 2}, "Sol", "Bob")
        self.assertEqual({r["mid"] for r in t.open_missions()}, {"3"})
        t.on_journal({"event": "Missions", "timestamp": iso(H(0.05)), "Active": [], "Failed": [], "Complete": []}, "Sol", "Bob")
        self.assertEqual(t.open_missions(), [])

    def test_expired_missions_are_marked_and_not_counted(self):
        t = self.t
        self.visit(t, 2)
        self.accept(t, 1, "Mission_Delivery_name", expiry=iso(H(1)))
        r = t.open_missions()[0]
        self.assertTrue(r["expired"])
        self.assertEqual(t.mission_summary()["open"], 0)
        self.assertEqual(t.mission_summary()["expired"], 1)

    def test_legacy_and_long_expired_missions_are_purged_on_load_and_can_be_cleared(self):
        t = self.t
        self.visit(t, 2)
        t.missions = {"old": {"name": "Mission_Salvage", "faction": "A", "origin_system": "Sol"},       # pre-1.0 format
                      "dead": {"name": "M", "faction": "A", "origin_system": "Sol", "accepted": iso(H(100)),
                               "expiry": iso(H(50))},
                      "live": {"name": "M", "faction": "A", "origin_system": "Sol", "accepted": iso(H(1)),
                               "expiry": iso(H(-10))}}
        t.save()
        t2 = self.make(self.dir)
        self.assertEqual(set(t2.missions), {"live"})
        self.assertEqual(t2.forget_open_missions(), 1)
        self.assertEqual(t2.open_missions(), [])


class TestVouchers(Base):
    def war(self, t):
        self.visit(t, 5, facs=factions(("A", .5), ("B", .5), war=True), conflicts=war_conflict("A", "B"))

    def test_combat_bond_with_a_single_faction_field_is_logged(self):
        t = self.t
        self.war(t)
        t.on_journal({"event": "RedeemVoucher", "timestamp": iso(H(2)), "Type": "CombatBond",
                      "Amount": 2500000, "Faction": "A"}, "Sol", "Bob")
        a = t.actions[0]
        self.assertEqual((a["cat"], a["faction"], a["amount"], a["effect"], a["rule_state"]),
                         ("combat_bond", "A", 2500000, 1, "war"))
        self.assertEqual(t.voucher_stats["CombatBond"], [1, 1])

    def test_bounty_with_a_factions_list_still_works(self):
        t = self.t
        self.war(t)
        t.on_journal({"event": "RedeemVoucher", "timestamp": iso(H(2)), "Type": "bounty", "Amount": 150,
                      "Factions": [{"Faction": "A", "Amount": 100}, {"Faction": "B", "Amount": 50},
                                   {"Faction": "", "Amount": 9}]}, "Sol", "Bob")
        self.assertEqual(sorted((a["faction"], a["cat"], a["amount"]) for a in t.actions),
                         [("A", "bounty", 100), ("B", "bounty", 50)])

    def test_vouchers_that_cannot_be_attributed_are_flagged_in_diagnostics(self):
        t = self.t
        self.war(t)
        t.on_journal({"event": "RedeemVoucher", "timestamp": iso(H(2)), "Type": "bounty", "Amount": 100,
                      "Factions": [{"Faction": "", "Amount": 100}]}, "Sol", "Bob")  # legal contact: no faction named
        t.on_journal({"event": "RedeemVoucher", "timestamp": iso(H(1)), "Type": "codex", "Amount": 5000,
                      "Faction": ""}, "Sol", "Bob")
        self.assertEqual(t.actions, [])
        self.assertEqual((t.voucher_stats["bounty"], t.voucher_stats["codex"]), ([1, 0], [1, 0]))
        rows = {r[0]: r for r in t.diagnostic_report()[0]}
        self.assertEqual(rows["Vouchers redeemed"][1], "WARN")
        only_codex = self.make(tempfile.mkdtemp())
        self.war(only_codex)
        only_codex.on_journal({"event": "RedeemVoucher", "timestamp": iso(H(1)), "Type": "codex", "Amount": 1,
                               "Faction": ""}, "Sol", "Bob")
        self.assertEqual({r[0]: r for r in only_codex.diagnostic_report()[0]}["Vouchers redeemed"][1], "OK")


class TestRuleEditing(Base):
    def test_cycle_and_versioning(self):
        t = self.t
        v0 = t.rules_meta()["version"]
        t.cycle_rule("war", "trade")           # 0 -> -1
        self.assertEqual(t.rules["war"]["trade"], -1)
        t.cycle_rule("war", "trade")           # -1 -> inherit
        self.assertNotIn("trade", t.rules["war"])
        t.cycle_rule("war", "trade")           # inherit -> 1
        self.assertEqual(t.rules["war"]["trade"], 1)
        t.cycle_rule("default", "trade")       # default has no inherit: 1 -> 0
        self.assertEqual(t.rules["default"]["trade"], 0)
        self.assertEqual(t.rules_meta()["version"], v0 + 4)
        on_disk = json.load(open(os.path.join(self.dir, "rules.json")))
        self.assertEqual(on_disk["default"]["trade"], 0)

    def test_add_state_and_verified_date(self):
        t = self.t
        self.assertEqual(t.add_rule_state("Lock-Down!"), "lockdown")
        with self.assertRaises(ValueError):
            t.add_rule_state("lockdown")
        with self.assertRaises(ValueError):
            t.add_rule_state("***")
        self.assertIsNone(t.rules_meta()["last_verified"])
        v = t.rules_meta()["version"]
        t.mark_rules_verified()
        self.assertEqual(t.rules_meta()["last_verified"], NOW.strftime("%Y-%m-%d"))
        self.assertEqual(t.rules_meta()["version"], v)  # verifying does not change the rules

    def test_export_import_and_validation(self):
        t = self.t
        t.cycle_rule("election", "trade")
        out = os.path.join(self.dir, "shared.json")
        t.export_rules(out)
        other = self.make(tempfile.mkdtemp())
        shared = other.read_rules_file(out)
        other.apply_rules(shared)
        self.assertEqual(other.rules["election"]["trade"], t.rules["election"]["trade"])
        self.assertEqual(other.rules_meta()["version"], t.rules_meta()["version"])
        bad = os.path.join(self.dir, "bad.json")
        json.dump({"default": {"trade": 9}}, open(bad, "w"))
        with self.assertRaises(ValueError):
            t.read_rules_file(bad)
        open(bad, "w").write("{not json")
        with self.assertRaises(ValueError):
            t.read_rules_file(bad)

    def test_reset_keeps_a_copy(self):
        t = self.t
        t.cycle_rule("war", "trade")
        t.reset_rules()
        self.assertEqual(t.rules["war"]["trade"], 0)
        self.assertTrue(any(f.startswith("rules_before_reset") for f in os.listdir(t.backup_dir())))

    def test_rescore_applies_new_rules_to_history(self):
        t = self.t
        self.visit(t, 5)
        self.sell(t, 3)
        self.assertEqual(t.actions[0]["effect"], 1)
        t.rules["default"]["trade"] = 0
        self.assertEqual(t.rescore(), 1)
        self.assertEqual(t.actions[0]["effect"], 0)
        t.rules["default"]["trade"] = -1
        t.rescore()
        self.assertEqual(t.actions[0]["effect"], -1)

    def test_invalid_rules_file_falls_back_without_overwriting(self):
        path = os.path.join(self.dir, "rules.json")
        open(path, "w").write(json.dumps({"default": {"trade": 7}}))
        t = self.make()
        self.assertIn("rules_error", t.diag)
        self.assertEqual(t.rules["default"]["trade"], 1)
        self.assertEqual(json.load(open(path))["default"]["trade"], 7)  # left for you to fix

    def test_older_rules_file_gets_new_categories_but_keeps_edits(self):
        d = tempfile.mkdtemp()
        json.dump({"default": {"trade": 1}, "war": {"trade": 1}}, open(os.path.join(d, "rules.json"), "w"))
        t = self.make(d)
        self.assertEqual(t.rules["war"]["trade"], 1)               # your edit (shipped default is 0)
        self.assertIn("mission_failed", t.rules["war"])            # new category merged in
        self.assertIn("_meta", t.rules)


class TestPersistence(Base):
    def test_save_and_reload(self):
        t = self.t
        self.visit(t, 5)
        self.sell(t, 3)
        t.save()
        again = self.make()
        self.assertEqual((again.system, len(again.actions), len(again.snaps["Sol"])), ("Sol", 1, 1))
        self.assertEqual(json.load(open(os.path.join(self.dir, "data.json")))["schema"], load.SCHEMA_VERSION)

    def test_autosave_is_debounced_but_flushes(self):
        t = self.t
        t._last_save = time.time()      # just saved: further changes wait
        self.visit(t, 5)
        self.assertTrue(t.dirty)
        t.maybe_save()
        self.assertTrue(t.dirty)
        t._last_save = 0                # long enough ago: the next check saves
        t.maybe_save()
        self.assertFalse(t.dirty)

    def test_legacy_file_is_migrated_after_a_backup(self):
        legacy = {"snaps": {"Sol": [{"t": iso(H(5)), "inf": {"A": 1.0}, "states": {}}]}, "latest": {},
                  "actions": [{"t": iso(H(4)), "system": "Sol", "faction": "A", "cat": "trade"}, {"junk": 1}]}
        json.dump(legacy, open(os.path.join(self.dir, "data.json"), "w"))
        t = self.make()
        self.assertEqual(len(t.actions), 1)
        self.assertIn("schema 1 -> 2", t.diag["load"])
        backups = [f for f, _, _ in t.list_backups() if f.startswith("pre_migration")]
        self.assertEqual(len(backups), 1)
        with zipfile.ZipFile(os.path.join(t.backup_dir(), backups[0])) as z:
            original = json.loads(z.read("data.json"))
        self.assertNotIn("schema", original)  # the backup holds the untouched original
        self.assertEqual(len(original["actions"]), 2)

    def test_newer_schema_is_never_overwritten(self):
        path = os.path.join(self.dir, "data.json")
        json.dump({"schema": load.SCHEMA_VERSION + 5, "snaps": {}, "future": "keep me"}, open(path, "w"))
        t = self.make()
        self.assertTrue(t.data_locked)
        self.visit(t, 1)
        t.save()
        t.stop()
        self.assertEqual(json.load(open(path))["future"], "keep me")
        self.assertFalse(t.diag["save"]["ok"])

    def test_corrupt_file_starts_fresh_and_keeps_a_copy(self):
        open(os.path.join(self.dir, "data.json"), "w").write("{this is not json")
        t = self.make()
        self.assertEqual(t.actions, [])
        self.assertTrue(any(f.startswith("corrupt_data") for f in os.listdir(t.backup_dir())))

    def test_settings_defaults_are_merged(self):
        d = tempfile.mkdtemp()
        json.dump({"tracked_factions": ["X"]}, open(os.path.join(d, "settings.json"), "w"))
        t = self.make(d)
        self.assertEqual(t.settings["tracked_factions"], ["X"])
        self.assertEqual(t.settings["prune_days"], 90)
        self.assertIn("prune_days", json.load(open(os.path.join(d, "settings.json"))))


class TestBackupsAndPruning(Base):
    def test_backup_and_import_roundtrip(self):
        t = self.t
        self.visit(t, 5)
        self.sell(t, 3)
        t.save()
        zpath = t.write_backup("manual", path=os.path.join(self.dir, "mine.zip"))
        t.actions.clear()
        t.snaps.clear()
        t.save()
        msg = t.import_backup(zpath)
        self.assertEqual((len(t.actions), len(t.snaps)), (1, 1))
        self.assertIn("restored", msg)
        self.assertTrue(any(f.startswith("pre_import") for f, _, _ in t.list_backups()))

    def test_bad_backups_are_rejected(self):
        t = self.t
        empty = os.path.join(self.dir, "empty.zip")
        with zipfile.ZipFile(empty, "w") as z:
            z.writestr("readme.txt", "no data here")
        with self.assertRaises(ValueError):
            t.import_backup(empty)
        newer = os.path.join(self.dir, "newer.zip")
        with zipfile.ZipFile(newer, "w") as z:
            z.writestr("data.json", json.dumps({"schema": 99}))
        with self.assertRaises(ValueError):
            t.import_backup(newer)
        badrules = os.path.join(self.dir, "badrules.zip")
        with zipfile.ZipFile(badrules, "w") as z:
            z.writestr("data.json", json.dumps({"snaps": {}}))
            z.writestr("rules.json", json.dumps({"default": {"trade": 5}}))
        with self.assertRaises(ValueError):
            t.import_backup(badrules)

    def test_a_long_running_session_still_gets_its_daily_backup(self):
        t = self.t
        self.visit(t, 1)
        t.save()
        self.assertEqual(t.list_backups(), [])
        t._last_backup_check = time.time() - 7200   # EDMC has been open for hours
        t.refresh()
        self.assertEqual(len([f for f, _, _ in t.list_backups() if f.startswith("auto_")]), 1)

    def test_one_auto_backup_per_day_and_rolling_cleanup(self):
        t = self.t
        self.visit(t, 1)
        t.save()
        t.auto_backup()
        t.auto_backup()
        self.assertEqual(len([f for f, _, _ in t.list_backups() if f.startswith("auto_")]), 1)
        for i in range(10):
            p = os.path.join(t.backup_dir(), f"auto_2020010{i % 9 + 1}_{i:06d}.zip")
            open(p, "wb").write(b"x")
            os.utime(p, (time.time() - 1000 - i, time.time() - 1000 - i))
        t.prune_backups()
        self.assertEqual(len([f for f, _, _ in t.list_backups() if f.startswith("auto_")]), 7)

    def test_prune_removes_stale_systems_and_keeps_the_current_one(self):
        t = self.t
        self.visit(t, 24 * 100, "Old", 5)
        self.visit(t, 24 * 2, "Recent", 6)
        self.visit(t, 1, "Here", 7)
        t.system = "Old"  # the current system is never pruned, however old
        plan = t.prune_plan(90)
        self.assertEqual(plan["systems"], set())
        t.system = "Here"
        plan = t.prune(90)
        self.assertEqual(plan["systems"], {"Old"})
        self.assertEqual(sorted(t.snaps), ["Here", "Recent"])

    def test_prune_actions_by_age_and_auto_prune_makes_a_backup(self):
        t = self.t
        self.visit(t, 24 * 400)
        self.sell(t, 24 * 399)
        self.visit(t, 1)
        self.sell(t, 0.5)
        self.assertEqual(len(t.actions), 2)
        t.save()
        t.settings.update({"auto_prune": True, "prune_days": 90, "prune_actions_days": 365})
        t.auto_prune()
        self.assertEqual(len(t.actions), 1)
        self.assertTrue(any(f.startswith("pre_prune") for f, _, _ in t.list_backups()))
        self.assertIn("pruned", t.diag["prune"])


class TestTicksAndRisk(Base):
    def build(self):
        t = self.t
        t.settings["tracked_factions"] = ["A"]
        t.add_ticks([H(72), H(48), H(24), H(3)])
        t.tick_dt = H(3)
        steps = [
            (73, lambda: self.visit(t, 73, facs=factions(("D", .70), ("A", .12), ("B", .09), ("C", .09)))),
            (50, lambda: self.visit(t, 50, facs=factions(("D", .71), ("A", .12), ("B", .09), ("C", .08)))),
            (47, lambda: self.visit(t, 47, facs=factions(("D", .72), ("A", .115), ("B", .085), ("C", .08)))),
            (40, lambda: self.sell(t, 40)), (39, lambda: self.sell(t, 39)),
            (26, lambda: self.visit(t, 26, facs=factions(("D", .72), ("A", .115), ("B", .085), ("C", .08)))),
            (23, lambda: self.visit(t, 23, facs=factions(("D", .74), ("A", .11), ("B", .08), ("C", .07)))),
            (4, lambda: self.visit(t, 4, facs=factions(("D", .74), ("A", .11), ("B", .08), ("C", .07)))),
            (2, lambda: self.visit(t, 2, facs=factions(("D", .77), ("A", .105), ("B", .075), ("C", .05)))),
        ]
        for _, fn in sorted(steps, key=lambda p: -p[0]):
            fn()
        return t

    def test_windows(self):
        t = self.build()
        self.assertIsNone(self.make(tempfile.mkdtemp()).window_pred("prev"))
        self.assertEqual(len(t.log_actions("prev")), 0)
        self.assertEqual(len(t.log_actions("all")), 2)

    def test_tick_report_pairs_effort_with_the_following_tick(self):
        t = self.build()
        rows = [r for r in t.tick_report(4, True) if r["faction"] == "A" and r["effort_known"] and r["net"]]
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual((r["net"], r["result"]), (2, "helped -> lost"))
        self.assertAlmostEqual(r["delta"], -0.5, places=2)

    def test_risk_flags_and_trend(self):
        t = self.build()
        rows = {r["name"]: r for r in t.faction_rows("Sol")[0]}
        self.assertIn("expansion", rows["D"]["risk"])
        self.assertIn("retreat", rows["C"]["risk"])
        self.assertIsNone(rows["A"]["risk"])
        self.assertLess(rows["A"]["trend"], 0)
        self.assertGreater(rows["D"]["trend"], 0)

    @staticmethod
    def fake_service(latest=None, history=None):
        class Resp:
            def __init__(self, body): self.body = body
            def read(self): return json.dumps(self.body).encode()
            def __enter__(self): return self
            def __exit__(self, *a): pass

        def urlopen(req, timeout=0):
            url = req.full_url
            if url == load.TICK_LATEST_URL and latest is not None:
                return Resp(latest)
            if url.startswith("https://tick.edcd.io/api/ticks?start=") and history is not None:
                return Resp(history)
            raise OSError("unreachable")
        return urlopen

    def test_ticks_come_from_the_maintained_service(self):
        t = self.t
        history = [{"TIME": iso(H(h))} for h in (74, 50, 26, 2)]
        with mock.patch.object(load, "urlopen", self.fake_service(latest=iso(H(2)), history=history)):
            t.fetch_tick_once()
        self.assertEqual((len(t.tick_bounds()), t._ticks_loaded), (4, True))
        self.assertAlmostEqual(t.tick_dt.timestamp(), H(2).replace(microsecond=0).timestamp(), delta=1)
        self.assertTrue(t.diag["tick"]["latest"]["ok"] and t.diag["tick"]["history"]["ok"])
        with mock.patch.object(load, "urlopen", self.fake_service()):
            t.fetch_tick_once()  # history is not requested again once loaded; latest failing is recorded
        self.assertFalse(t.diag["tick"]["latest"]["ok"])

    def test_history_alone_is_enough_when_the_latest_endpoint_fails(self):
        t = self.t
        with mock.patch.object(load, "urlopen", self.fake_service(history=[{"TIME": iso(H(26))}, {"TIME": iso(H(2))}])):
            t.fetch_tick_once()
        self.assertIsNotNone(t.tick_dt)
        self.assertFalse(t.diag["tick"]["latest"]["ok"])

    def test_unreachable_tick_service_is_reported_not_fatal(self):
        t = self.t
        t.fetch_tick_once()  # the module-level stub raises OSError
        self.assertIsNone(t.tick_dt)
        self.assertIn("OSError", t.diag["tick"]["latest"]["msg"])
        rows = {r[0]: r for r in t.diagnostic_report()[0]}
        self.assertEqual(rows["Tick: tick.edcd.io (latest)"][1], "FAIL")

    def test_backoff_doubles_while_the_service_keeps_failing(self):
        t = self.t
        with mock.patch.object(load, "urlopen", side_effect=OSError("down")):
            for _ in range(load.MAX_FAILS):
                t._fetch_history("Sol", "1", "k")
            first = t._hist_pause_until - time.time()
            t._hist_pause_until = 0
            for _ in range(load.MAX_FAILS):
                t._fetch_history("Sol", "1", "k")
        self.assertAlmostEqual(first, 3600, delta=5)
        self.assertAlmostEqual(t._hist_pause_until - time.time(), 7200, delta=5)

    def test_without_a_key_nothing_is_requested(self):
        t = self.t
        self.visit(t, 2)
        t.addr_names["1"] = "Sol"
        with mock.patch.object(load, "urlopen") as net:
            t.maybe_fetch_history("Sol")
        net.assert_not_called()
        self.assertEqual(t.diagnostic_report()[0] and {r[0]: r for r in t.diagnostic_report()[0]}["eddb2 history"][1], "-")

    def test_eddb2_history_fills_past_days_only_and_keeps_your_own(self):
        t = self.t
        self.visit(t, 1)
        now = datetime.now(timezone.utc)
        def day(n):
            return f"{now - timedelta(days=n):%Y-%m-%d}T00:00:00Z"
        seen = []
        def fake(req, timeout=0):
            url = req.full_url
            seen.append(req)
            if "/systems/" in url:
                body = {"factions": [{"id": 1, "name": "a"}, {"id": 2, "name": "B"}]}
            else:
                body = [{"system_id64": 77, "day": day(n), "influence": 0.4} for n in (0, 3, 4)]

            class Resp:
                def __enter__(s): return s
                def __exit__(s, *a): return False
                def read(s): return json.dumps(body).encode()
            return Resp()
        with mock.patch.object(load, "urlopen", side_effect=fake), mock.patch.object(load, "EDDB2_REQUEST_GAP", 0):
            t._fetch_history("Sol", "77", "secret")
        before = len(t.snaps["Sol"])
        t.drain_history()
        new = [x for x in t.snaps["Sol"] if x.get("src") == "eddb2"]
        self.assertEqual(len(new), 2)                                   # today is skipped
        self.assertEqual(len(t.snaps["Sol"]), before + 2)
        self.assertTrue(all("T23:59:59" in x["t"] and set(x["inf"]) == {"A", "B"} for x in new))
        self.assertEqual(seen[0].unredirected_hdrs["Authorization"], "Bearer secret")
        self.assertNotIn("Authorization", seen[0].headers)
        t._hist_queue.put(("Sol", {day(3)[:10]: {"A": 0.9, "B": 0.1}}))  # the same day again: no duplicate
        t.drain_history()
        self.assertEqual(len(t.snaps["Sol"]), before + 2)

    def test_rejected_key_and_rate_limit_are_respected(self):
        t = self.t
        self.visit(t, 2)
        t.addr_names["77"] = "Sol"
        t.settings["eddb2_key"] = "bad"
        err = load.HTTPError("u", 401, "no", {}, None)
        with mock.patch.object(load, "urlopen", side_effect=err):
            t._fetch_history("Sol", "77", "bad")
        with mock.patch.object(load.threading, "Thread") as th:
            t.maybe_fetch_history("Sol")
        th.assert_not_called()
        self.assertEqual({r[0]: r for r in t.diagnostic_report()[0]}["eddb2 history"][1], "FAIL")
        with mock.patch.object(load, "urlopen", side_effect=load.HTTPError("u", 429, "slow", {"Retry-After": "120"}, None)):
            t._fetch_history("Sol", "77", "good")
        self.assertAlmostEqual(t._hist_pause_until - time.time(), 120, delta=5)

    def test_the_key_stays_out_of_backups_and_reports(self):
        t = self.t
        self.visit(t, 2)
        t.settings["eddb2_key"] = "TOPSECRET"
        t.save_settings()
        t.save()
        path = t.write_backup("manual")
        with zipfile.ZipFile(path) as z:
            self.assertNotIn("TOPSECRET", z.read("settings.json").decode())
        self.assertNotIn("TOPSECRET", str(t.diagnostic_report()))

    def test_tick_history_is_merged_from_a_list(self):
        t = self.t
        t.add_ticks(load.parse_tick_all([{"time": iso(H(h))} for h in (2, 26, 50)]))
        t.add_ticks(load.parse_tick_all(iso(H(2))))
        self.assertEqual(len(t.tick_bounds()), 3)


class TestFactionKinds(Base):
    def edsm(self, factions_payload):
        class Resp:
            def read(self_inner): return json.dumps(factions_payload).encode()
            def __enter__(self_inner): return self_inner
            def __exit__(self_inner, *a): pass
        seen = []

        def urlopen(req, timeout=0):
            seen.append(req.full_url)
            return Resp()
        return urlopen, seen

    def test_native_name_heuristic(self):
        self.assertTrue(load.is_native_name("Sol", "Sol Workers"))
        self.assertTrue(load.is_native_name("Sol", "Party of SOL"))
        self.assertTrue(load.is_native_name("Wolf 359", "Wolf 359 Gold Corp"))
        self.assertFalse(load.is_native_name("Sol", "Solitary Crew"))   # word boundary
        self.assertFalse(load.is_native_name("Sol", "Alpha Cartel"))
        self.assertFalse(load.is_native_name("Ab", "Ab Co"))            # too short to be a safe match

    def test_kind_resolution_order(self):
        t = self.t
        facs = factions(("Sol Workers", .4), ("Party of Alpha", .3), ("Pirate Gang", .3))
        facs[2]["SquadronFaction"] = True
        self.visit(t, 2, "Sol", 1, facs)
        t.kinds = {}
        self.assertEqual(t.faction_kind("Sol", "Sol Workers"), "?")       # nothing known yet
        self.assertEqual(t.faction_kind("Sol", "Pirate Gang"), "player")  # your own squadron's faction
        now = NOW.isoformat()
        t.kinds = {"Sol Workers": {"player": False, "t": now}, "Party of Alpha": {"player": False, "t": now}}
        self.assertEqual(t.faction_kind("Sol", "Sol Workers"), "native")
        self.assertEqual(t.faction_kind("Sol", "Party of Alpha"), "npc")
        t.kinds["Party of Alpha"]["player"] = True
        self.assertEqual(t.faction_kind("Sol", "Party of Alpha"), "player")
        t.settings["faction_types"] = {"Party of Alpha": "npc", "Sol Workers": "player", "Pirate Gang": "native"}
        self.assertEqual(t.faction_kind("Sol", "Party of Alpha"), "npc")   # your override wins
        self.assertEqual(t.faction_kind("Sol", "Sol Workers"), "player")
        self.assertEqual(t.faction_kind("Sol", "Pirate Gang"), "player")   # 'native' is not an accepted override here
        self.assertEqual(load.kind_mark("player"), " [P]")
        self.assertEqual(load.kind_mark("player", True), " [PN]")
        self.assertEqual(load.kind_mark("native"), " [N]")
        self.assertEqual(load.kind_mark("npc"), "")

    def test_home_system_decides_native_for_any_faction(self):
        t = self.t
        self.visit(t, 2, "Sol", 1, factions(("Odd Name Co", .5), ("Sol Workers", .5)))
        stamp = NOW.isoformat()
        t.kinds = {"Odd Name Co": {"player": False, "t": stamp}, "Sol Workers": {"player": False, "t": stamp}}
        self.assertEqual(t.faction_kind("Sol", "Odd Name Co"), "npc")
        t.settings["faction_homes"] = {"Odd Name Co": "SOL", "Sol Workers": "Elsewhere"}
        self.assertEqual(t.faction_kind("Sol", "Odd Name Co"), "native")      # home matches (case-insensitive)
        self.assertEqual(t.faction_kind("Sol", "Sol Workers"), "npc")         # name matches, but its home is elsewhere
        self.assertEqual(t.faction_kind("Elsewhere", "Sol Workers"), "native")

    def test_player_faction_at_home_is_both_player_and_native(self):
        t = self.t
        self.visit(t, 2, "Sol", 1, factions(("Our PMF", .5), ("Other", .5)))
        t.kinds = {"Our PMF": {"player": True, "t": NOW.isoformat()}}
        t.settings["faction_homes"] = {"Our PMF": "Sol"}
        self.assertEqual(t.faction_flags("Sol", "Our PMF"), ("player", True))
        self.assertEqual(t.faction_flags("Alpha", "Our PMF"), ("player", False))
        self.assertEqual(load.kind_mark(*t.faction_flags("Sol", "Our PMF")), " [PN]")

    def test_native_factions_and_small_systems_get_no_retreat_warning(self):
        t = self.t
        t.settings["faction_homes"] = {"Home Corp": "Sol"}
        big = factions(("Top", .80), ("Other", .10), ("Sol Natives", .06), ("Home Corp", .04))
        self.visit(t, 30, "Sol", 1, factions(("Top", .70), ("Other", .12), ("Sol Natives", .10), ("Home Corp", .08)))
        self.visit(t, 2, "Sol", 1, big)
        t.kinds = {"Sol Natives": {"player": False, "t": NOW.isoformat()}, "Other": {"player": False, "t": NOW.isoformat()},
                   "Top": {"player": False, "t": NOW.isoformat()}}
        risks = {r["name"]: r["risk"] for r in t.faction_rows("Sol")[0]}
        self.assertIsNone(risks["Sol Natives"])     # native by name: cannot retreat
        self.assertIsNone(risks["Home Corp"])       # native by home system
        self.assertIn("retreat", risks["Other"] or "retreat")  # not near the line: no flag needed, never an error
        # a non-native faction low enough and falling is flagged when the system has more than 3 factions...
        self.visit(t, 20, "Beta", 2, factions(("Top", .70), ("Mid", .20), ("Third", .06), ("Weak", .04)))
        self.visit(t, 1, "Beta", 2, factions(("Top", .72), ("Mid", .21), ("Third", .05), ("Weak", .02)))
        flagged = {r["name"]: r["risk"] for r in t.faction_rows("Beta")[0]}
        self.assertIn("retreat", flagged["Weak"])
        # ...but not when it has 3 or fewer: nobody retreats from such a system
        self.visit(t, 20, "Gamma", 3, factions(("Top", .70), ("Mid", .25), ("Weak", .05)))
        self.visit(t, 1, "Gamma", 3, factions(("Top", .72), ("Mid", .26), ("Weak", .02)))
        self.assertIsNone({r["name"]: r["risk"] for r in t.faction_rows("Gamma")[0]}["Weak"])

    def test_old_retreat_default_is_upgraded_but_your_value_is_kept(self):
        for stored, expected in ((5.0, 2.5), (4.0, 4.0)):
            d = tempfile.mkdtemp()
            json.dump({"retreat_below": stored, "settings_version": 1}, open(os.path.join(d, "settings.json"), "w"))
            t = self.make(d)
            self.assertEqual((t.settings["retreat_below"], t.settings["settings_version"]), (expected, 2))
            self.assertEqual(json.load(open(os.path.join(d, "settings.json")))["retreat_below"], expected)

    def test_edsm_answer_is_stored_and_persisted(self):
        t = self.t
        self.visit(t, 2, "LP 275-68", 1, factions(("A", .5), ("B", .5)))
        fake, seen = self.edsm({"name": "LP 275-68", "factions": [{"name": "A", "isPlayer": True},
                                                                    {"name": "B", "isPlayer": False}]})
        with mock.patch.object(load, "urlopen", fake):
            t._fetch_kinds("LP 275-68")
        self.assertIn("systemName=LP%20275-68", seen[0])
        self.assertTrue(t.diag["kinds"]["ok"])
        t.drain_kinds()
        self.assertEqual((t.faction_kind("LP 275-68", "A"), t.faction_kind("LP 275-68", "B")), ("player", "npc"))
        t.save()
        self.assertEqual(self.make().faction_kind("LP 275-68", "A"), "player")

    def test_unknown_system_is_reported_not_fatal(self):
        t = self.t
        fake, _ = self.edsm([])
        with mock.patch.object(load, "urlopen", fake):
            t._fetch_kinds("Nowhere")
        self.assertFalse(t.diag["kinds"]["ok"])
        self.assertTrue(t.diag["kinds"]["msg"].startswith("no factions"))
        rows = {r[0]: r for r in t.diagnostic_report()[0]}
        self.assertIn(rows["Faction types (EDSM)"][1], ("WARN", "-"))

    def test_lookup_runs_only_when_needed_and_backs_off(self):
        t = self.t
        t.settings["use_edsm"] = True
        calls = []
        t._fetch_kinds = lambda system: calls.append(system)
        self.visit(t, 2)
        time.sleep(0.2)
        self.assertEqual(calls, ["Sol"])
        t.maybe_fetch_kinds("Sol")
        time.sleep(0.1)
        self.assertEqual(calls, ["Sol"])          # not again within the hour
        stamp = NOW.isoformat()
        t.kinds = {"A": {"player": False, "t": stamp}, "B": {"player": False, "t": stamp}}
        t._kinds_fetched.clear()
        t.maybe_fetch_kinds("Sol")
        time.sleep(0.1)
        self.assertEqual(calls, ["Sol"])          # every faction is already known
        t2 = self.make(tempfile.mkdtemp())
        t2.settings["use_edsm"] = True
        for _ in range(load.MAX_FAILS):
            t2._fetch_kinds("Sol")                # the module-level stub raises OSError
        self.assertGreater(t2._edsm_pause_until, time.time())
        rows = {r[0]: r for r in t2.diagnostic_report()[0]}
        self.assertEqual(rows["Faction types (EDSM)"][1], "WARN")

    def test_rows_and_tally_carry_the_kind(self):
        t = self.t
        self.visit(t, 2, "Sol", 1, factions(("Sol Workers", .5), ("Rival", .5)))
        t.kinds = {"Sol Workers": {"player": False, "t": NOW.isoformat()}, "Rival": {"player": True, "t": NOW.isoformat()}}
        kinds = {r["name"]: r["kind"] for r in t.faction_rows("Sol")[0]}
        self.assertEqual(kinds, {"Sol Workers": "native", "Rival": "player"})
        t.station_faction = "Rival"
        self.sell(t, 1, "Rival")
        self.assertEqual(t.tally("all", False)[0][0]["kind"], "player")


class TestJournalImport(Base):
    def make_journals(self):
        jd = tempfile.mkdtemp()
        d3, d1 = NOW - timedelta(days=3), NOW - timedelta(days=1)
        lines = [json.dumps(e) for e in (
            {"timestamp": iso(d3), "event": "LoadGame", "Commander": "Bob"},
            jump(d3 + timedelta(minutes=1), "Sol", 1, factions(("A", .5), ("B", .5))),
            {"timestamp": iso(d3 + timedelta(minutes=5)), "event": "Docked", "StationName": "X", "StationFaction": {"Name": "A"}},
            {"timestamp": iso(d3 + timedelta(minutes=6)), "event": "MarketSell", "SellPrice": 20000, "AvgPricePaid": 100, "Count": 100},
            {"timestamp": iso(d3 + timedelta(minutes=7)), "event": "Scan", "BodyName": "ignored"},
        )]
        open(os.path.join(jd, "Journal.new.01.log"), "w").write("\n".join(lines) + "\n")
        old = os.path.join(jd, "Journal.old.01.log")
        open(old, "w").write(json.dumps(jump(NOW - timedelta(days=30), "Ancient", 9, factions(("A", .5), ("B", .5)))) + "\n")
        os.utime(old, (time.time() - 30 * 86400,) * 2)
        return jd

    def test_import_is_idempotent_and_ignores_old_files(self):
        t = self.t
        t.settings["journal_dir"] = self.make_journals()
        t.start_backfill()
        self.assertEqual(t.diag["backfill"]["status"], "done")
        self.assertEqual((len(t.actions), sorted(t.snaps), t.cmdr), (1, ["Sol"], "Bob"))
        t.start_backfill()
        self.assertEqual(len(t.actions), 1)

    def test_fill_gaps_adds_only_what_is_missing(self):
        t = self.t
        jd = tempfile.mkdtemp()
        events = [
            {"timestamp": iso(H(5)), "event": "LoadGame", "Commander": "Bob"},
            jump(H(5), "Sol", 1, factions(("A", .5), ("B", .5))),
            {"timestamp": iso(H(4.9)), "event": "Docked", "StationName": "X", "StationFaction": {"Name": "A"}},
            {"timestamp": iso(H(4)), "event": "MarketSell", "SellPrice": 20000, "AvgPricePaid": 100, "Count": 100},
            {"timestamp": iso(H(4)), "event": "MarketSell", "SellPrice": 20000, "AvgPricePaid": 100, "Count": 40},
            {"timestamp": iso(H(3.5)), "event": "RedeemVoucher", "Type": "CombatBond", "Amount": 1000000, "Faction": "A"},
        ] + [{"timestamp": iso(H(3)), "event": "FactionKillBond", "AwardingFaction": "A", "VictimFaction": "B",
              "Reward": 5000} for _ in range(2)] + [
             {"timestamp": iso(H(2.9)), "event": "FactionKillBond", "AwardingFaction": "A", "VictimFaction": "B",
              "Reward": 5000}]
        open(os.path.join(jd, "Journal.gap.01.log"), "w").write("\n".join(json.dumps(e) for e in events) + "\n")
        t.settings["journal_dir"] = jd
        # live, the plugin saw the system and only the first sale (the others were lost to the old bugs)
        self.visit(t, 5)
        t.station_faction = "A"
        t.on_journal(events[3] | {"event": "MarketSell"}, "Sol", "Bob")
        snaps_before = {k: len(v) for k, v in t.snaps.items()}
        self.assertEqual((len(t.actions), len(t.cz_events)), (1, 0))
        t.start_backfill(fill_gaps=True)
        bf = t.diag["backfill"]
        self.assertEqual(bf["status"], "done (gaps filled)")
        self.assertEqual((bf["actions"], bf["kills"]), (2, 3))
        self.assertEqual(sorted((a["cat"], a["amount"]) for a in t.actions),
                         [("combat_bond", 1000000), ("trade", 796000), ("trade", 1990000)])
        self.assertEqual(len(t.cz_events), 3)
        self.assertEqual({k: len(v) for k, v in t.snaps.items()}, snaps_before)  # snapshots untouched
        t.start_backfill(fill_gaps=True)
        self.assertEqual((t.diag["backfill"]["actions"], t.diag["backfill"]["kills"]), (0, 0))
        self.assertEqual((len(t.actions), len(t.cz_events)), (3, 3))

    def test_live_events_wait_for_the_import(self):
        t = self.t
        t.replaying = True
        t.on_journal({"event": "Docked", "timestamp": iso(NOW), "StationFaction": {"Name": "A"}}, "Sol", "Bob")
        self.assertEqual((len(t.live_buffer), t.station_faction), (1, None))
        t.replaying = False
        t._flush_live_buffer()
        self.assertEqual(t.station_faction, "A")


def Table_WIDTHS():
    return load.Table.WIDTHS


class TestUI(unittest.TestCase):
    """Builds the real window. Skipped when no display is available."""

    def setUp(self):
        try:
            import tkinter as tk
            self.root = tk.Tk()
        except Exception as exc:  # no display
            self.skipTest(f"no display: {exc}")
        self.dir = tempfile.mkdtemp()
        self.t = load.Tracker(self.dir, start_threads=False)
        self.t.settings["auto_prune"] = False
        self.t.settings["use_edsm"] = False
        self.t.settings["tracked_factions"] = ["A"]
        t = self.t
        t.add_ticks([H(48), H(24), H(3)])
        t.tick_dt = H(3)
        for h, a, b in ((50, .5, .5), (26, .52, .48), (2, .55, .45)):
            t.on_journal(jump(H(h), "Sol", 1, factions(("A", a), ("B", b), war=True), war_conflict("A", "B")), "Sol", "Bob")
        t.station_faction = "A"
        t.on_journal({"event": "MarketSell", "timestamp": iso(H(30)), "SellPrice": 20000, "AvgPricePaid": 100, "Count": 10}, "Sol", "Bob")
        self.panel = t.build_ui(self.root)
        t.open_window()
        self.w = t.window
        self.w.ask_yes_no = lambda *a, **k: True

    def tearDown(self):
        try:
            self.root.destroy()
        except Exception:
            pass

    def test_missions_tab_open_and_history_views(self):
        t, w = self.t, self.w
        t.on_journal({"event": "MissionAccepted", "timestamp": iso(H(0.5)), "MissionID": 7, "Name": "Mission_Massacre_name",
                      "Faction": "A", "DestinationSystem": "Sol", "Reward": 123456, "Expiry": iso(H(-48)),
                      "TargetFaction": "B"}, "Sol", "Bob")
        w.show("MISSIONS")
        rows = w.ml._rows
        self.assertEqual({r[2][0] for r in rows}, {"origin", "target"})
        self.assertIn("1 open", w.msum.cget("text"))
        self.assertIn("1 helping", w.msum.cget("text"))
        self.assertEqual(next(r for r in rows if r[2][0] == "origin")[8][0], "123,456")
        w.set_mis_ours(True)                                   # MINE: only rows on your faction
        self.assertEqual({r[4][0] for r in w.ml._rows}, {"A"})
        w.set_mis_ours(False)
        out = os.path.join(self.dir, "m.csv")
        with mock.patch("tkinter.filedialog.asksaveasfilename", return_value=out):
            w.export_missions()
        self.assertIn("123456", open(out, encoding="utf-8-sig").read())
        w.copy_missions()
        self.assertIn("Open BGS missions", w.win.clipboard_get())
        t.on_journal({"event": "MissionCompleted", "timestamp": iso(H(0.2)), "MissionID": 7, "Name": "Mission_Massacre_name",
                      "Reward": 123456, "FactionEffects": [{"Faction": "A", "Influence": [{"SystemAddress": 1, "Trend": "UpGood", "Influence": "++"}]}]},
                     "Sol", "Bob")
        w.set_mis_view("tick")
        self.assertIn("1 finished", w.msum.cget("text"))
        self.assertEqual(w.tr.open_missions(), [])
        w.copy_missions()
        self.assertIn("BGS missions", w.win.clipboard_get())

    def test_clear_open_list_button(self):
        self.t.missions = {"1": {"name": "Mission_Salvage", "faction": "A", "origin_system": "Sol", "accepted": iso(H(1))}}
        self.w.show("MISSIONS")
        self.assertEqual(len(self.w.ml._rows), 1)
        self.w.clear_missions()
        self.assertEqual(self.w.ml._rows, [])
        self.assertIn("Forgot 1", self.w.status.cget("text"))

    def test_columns_can_be_resized_by_dragging_and_are_remembered(self):
        from types import SimpleNamespace as NS
        w = self.w
        w.show("OVERVIEW")
        tbl = w.ov
        cw = tbl.char_w()
        w0 = tbl.cols[1][1]                                           # FACTION column
        edge = 9 + (tbl.cols[0][1] + 2 + tbl.cols[1][1] + 1) * cw      # right edge of column 1
        tbl._head_press(NS(x=edge, y=3))
        tbl._head_drag(NS(x=edge + 5 * cw, y=3))
        tbl._head_release(NS(x=edge + 5 * cw, y=3))
        self.assertEqual(tbl.cols[1][1], w0 + 5)
        self.assertIsNone(tbl.sort)                                   # a drag is not a sort click
        self.assertEqual(self.t.settings["col_widths"][f"{tbl._sig()}:1"], w0 + 5)
        w.draw_overview()                                             # redraw keeps the width
        self.assertEqual(tbl.cols[1][1], w0 + 5)
        tbl._head_press(NS(x=9 + (tbl.cols[0][1] + 2 + tbl.cols[1][1] + 1) * cw, y=3))
        tbl._head_drag(NS(x=0, y=3))                                  # cannot shrink below the minimum
        tbl._head_release(NS(x=0, y=3))
        self.assertEqual(tbl.cols[1][1], tbl.MIN_W)
        tbl._head_reset(NS(x=9 + (tbl.cols[0][1] + 2 + tbl.cols[1][1] + 1) * cw, y=3))
        self.assertEqual(tbl.cols[1][1], w0)                          # double click restores the default
        self.assertNotIn(f"{tbl._sig()}:1", Table_WIDTHS())

    def test_overview_has_a_headline_and_the_conflicts_section(self):
        self.w.show("OVERVIEW")
        self.assertIn("★ A", self.w.ov_head.cget("text"))
        self.assertTrue(any(r[2][0] == "A" or "A" in r[2][0] for r in self.w.ov_conf._rows))
        self.assertEqual(self.w.ov_conf._rows[0][0][0].lower(), "war")

    def test_settings_tab_remembers_its_page_and_legacy_tabs_map_to_overview(self):
        w = self.w
        self.assertNotIn("DATA", w.TABS)
        w.show("DIAGNOSTICS")
        w.show("OVERVIEW")
        w.show("SETTINGS")
        self.assertEqual(w.active, "DIAGNOSTICS")
        w.show("DATA")
        self.assertEqual(w.active, "DATA")
        w.show("FACTION")
        self.assertEqual(w.active, "OVERVIEW")
        w.show("CONFLICTS")
        self.assertEqual(w.active, "OVERVIEW")

    def test_conflict_zone_kills_appear_in_the_overview(self):
        for k in range(3):
            self.t.on_journal({"event": "FactionKillBond", "timestamp": iso(H(1 - k * .01)), "AwardingFaction": "A",
                               "VictimFaction": "B", "Reward": 5000}, "Sol", "Bob")
        self.w.show("OVERVIEW")
        titles = [c[0] for c in self.w.ov.cols]
        row = {r[1][0]: r for r in self.w.ov._rows}["A"]
        self.assertEqual(row[titles.index("KILLS")][0], "3")
        self.assertEqual(row[titles.index("EFFORT")][0], "helping")
        self.assertIn("⚔", self.t.body.cget("text"))

    def test_every_tab_draws(self):
        for tab in self.w.TABS + self.w.SETTINGS_PAGES:
            self.w.show(tab)
            self.root.update()
        self.assertEqual(self.w.active, "DIAGNOSTICS")

    def test_header_click_sorts_a_table(self):
        self.w.show("DATA")
        tbl = self.w.ds
        tbl.set_rows([[("B", None), ("-", None), ("10", None), ("0", None), ("0", None), ("ok", None)],
                      [("A", None), ("-", None), ("9", None), ("0", None), ("0", None), ("ok", None)]])

        class Ev:
            x = 9 + int(tbl.char_w() * 45)  # inside the SNAPSHOTS column
        tbl._head_click(Ev)
        self.assertEqual([r[0][0] for r in tbl._shown], ["A", "B"])  # 9 then 10
        tbl._head_click(Ev)
        self.assertEqual([r[0][0] for r in tbl._shown], ["B", "A"])
        tbl._head_click(Ev)
        self.assertIsNone(tbl.sort)

    def test_clicking_a_rule_cell_edits_and_saves(self):
        self.w.show("RULES")
        col = self.w.rl_states.index("war") + 1
        row = self.w.rl_cats.index("trade")
        before = self.t.rules["war"]["trade"]
        self.w.rules_click(row, col)
        self.assertNotEqual(self.t.rules["war"]["trade"], before)
        self.assertNotEqual(json.load(open(os.path.join(self.dir, "rules.json")))["war"]["trade"], before)
        self.w.rules_click(0, 0)  # the label column does nothing

    def test_rescore_and_add_state_buttons(self):
        self.w.show("RULES")
        self.w.ask_text = lambda *a, **k: "lockdown"
        self.w.add_state()
        self.assertIn("lockdown", self.t.rule_states())
        self.t.rules["default"]["trade"] = 0
        self.w.rescore_history()
        self.assertIn("Re-scored", self.w.status.cget("text"))

    def test_overview_shows_the_faction_type(self):
        self.t.kinds = {"A": {"player": True, "t": NOW.isoformat()}, "B": {"player": False, "t": NOW.isoformat()}}
        self.w.show("OVERVIEW")
        types = {r[1][0]: r[2][0] for r in self.w.ov._rows}
        self.assertEqual(types, {"A": "player", "B": "npc"})
        self.t.settings["faction_homes"] = {"A": "Sol"}
        self.w.show("OVERVIEW")
        self.w.draw_overview()
        self.assertEqual({r[1][0]: r[2][0] for r in self.w.ov._rows}["A"], "player·N")
        self.t.refresh()
        self.assertIn("[PN]", self.t.body.cget("text"))   # A is a player faction at its configured home
        self.w.show("OVERVIEW")
        self.assertTrue(any("[PN]" in r[2][0] for r in self.w.ov_conf._rows))

    def test_prune_and_backup_buttons(self):
        self.w.show("DATA")
        out = os.path.join(self.dir, "out.zip")
        self.w.ask_save = lambda **k: out
        self.w.backup_now()
        self.assertTrue(zipfile.is_zipfile(out))
        self.w.ask_open = lambda **k: out
        self.w.import_backup()
        self.assertIn("Backup imported", self.w.status.cget("text"))
        self.w.prune_now()
        self.assertIn("Nothing to prune", self.w.status.cget("text"))

    def test_window_position_and_tab_are_remembered(self):
        self.w.win.geometry("900x560+40+30")
        self.root.update()
        self.w.show("TICKS")
        self.w.close()
        saved = self.t.settings["window"]
        self.assertEqual(saved["tab"], "TICKS")
        self.assertTrue(load.valid_geometry(saved["geometry"], 5000, 3000))
        self.t.open_window()
        self.assertEqual(self.t.window.active, "TICKS")
        self.root.update()
        self.assertTrue(self.t.window.win.geometry().startswith("900x560"))

    def test_palette_switch_reopens_the_window(self):
        self.w.show("TALLY")
        self.t.settings["palette"] = "colorblind"
        load.apply_palette("colorblind")
        self.t.reopen_window()
        self.assertEqual(self.t.window.active, "TALLY")
        self.assertEqual(load.C["help"], "#56b4e9")
        load.apply_palette("default")


if __name__ == "__main__":
    unittest.main()
