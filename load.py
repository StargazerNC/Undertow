"""Undertow - a BGS tracker plugin for EDMarketConnector.

Tracks faction influence/state/conflict movement per system from journal
snapshots, detects ticks, logs your own BGS-relevant actions and tells you
whether each one helps, is wasted, or hurts a faction given the state it is in
(e.g. violence does nothing in an Election).

Install: copy the Undertow folder into EDMC's plugins folder and restart EDMC.
Edit rules.json / settings.json (created on first run) to tune behaviour.
Click [open] in the EDMC panel for the tabbed window; REFRESH reloads those files.
"""
import json
import copy
import csv
import logging
import math
import os
import queue
import re
import shutil
import sys
import threading
import time
import zipfile
import tkinter as tk
from collections import Counter, deque
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
from urllib.error import HTTPError
from urllib.request import Request, urlopen

try:
    from config import appname
except ImportError:  # running outside EDMC
    appname = "EDMarketConnector"

try:
    import myNotebook as nb
except ImportError:
    nb = None

logger = logging.getLogger(f"{appname}.Undertow")

PLUGIN_NAME = "Undertow"
VERSION = "1.1.0"
SCHEMA_VERSION = 2  # data.json layout; older files are migrated (after a backup) on load
BACKUP_DIR = "backups"
UA = f"EDMC-Undertow/{VERSION}"
RELEVANT_EVENTS = {"FSDJump", "Location", "CarrierJump", "Docked", "Undocked", "LoadGame",
                   "MissionAccepted", "MissionFailed", "MissionAbandoned", "MissionCompleted", "Missions",
                   "RedeemVoucher", "SellExplorationData", "MultiSellExplorationData",
                   "SellOrganicData", "MarketSell", "CommitCrime", "FactionKillBond", "SearchAndRescue"}
# Maintained community tick service (EDCD TickDetector). /api/tick returns the latest tick as a JSON string,
# /api/ticks?start=YYYY-MM-DD returns [{"TIME": "..."}]. See https://github.com/EDCD/TickDetector
TICK_LATEST_URL = "https://tick.edcd.io/api/tick"
TICK_HISTORY_URL = "https://tick.edcd.io/api/ticks?start={start}"
TICK_HISTORY_DAYS = 14
# EDSM's documented system API: each faction has "isPlayer" (true for player-controlled factions).
EDSM_FACTIONS_URL = "https://www.edsm.net/api-system-v1/factions?systemName={}"
KINDS_REFRESH_DAYS = 30
EDDB2_BASE = "https://eddb2.io/api/v1"
EDDB2_DAYS = 14              # influence history to fetch for the current system
EDDB2_MAX_FACTIONS = 12
EDDB2_REQUEST_GAP = 0.6      # seconds; the service allows 2 requests a second
HISTORY_REFETCH_SECONDS = 1800
TICK_POLL_SECONDS = 900
PAUSE_SECONDS = 3600         # after repeated lookup failures
MAX_FAILS = 3
UI_REFRESH_MS = 30000
MAX_ACTIONS = 3000
MAX_SNAPSHOTS = 150
SAVE_INTERVAL = 15  # seconds: autosave at most this often after a change
VIOLENT_KEYS = ("massacre", "assassin", "piracy", "hitlist", "kill", "disable")

CAT_LABELS = {"trade": "Trade profit", "exploration": "Exploration / bio data",
              "mission_peaceful": "Mission (peaceful)", "mission_violent": "Mission (violent)",
              "mission_failed": "Mission failed / abandoned", "search_rescue": "Search & rescue",
              "bounty": "Bounty voucher", "combat_bond": "Combat bond",
              "crime": "Crime", "murder": "Murder", "cz_kill": "Conflict zone kill"}

# state -> category -> multiplier (1 counts, 0 doesn't count, -1 inverted).
# Crime/murder carry an intrinsic negative sign, so 1 = "hurts the victim faction".
DEFAULT_RULES = {
    "_comment": "Community-derived starting point. Verify and edit as the game changes.",
    "default": {"trade": 1, "exploration": 1, "mission_peaceful": 1, "mission_violent": 1,
                "bounty": 1, "combat_bond": 1, "crime": 1, "murder": 1, "cz_kill": 0,
                "mission_failed": 1, "search_rescue": 1},
    "election": {"trade": 1, "exploration": 1, "mission_peaceful": 1, "mission_violent": 0,
                 "bounty": 0, "combat_bond": 0, "crime": 1, "murder": 1, "cz_kill": 0,
                 "mission_failed": 1, "search_rescue": 1},
    "war": {"trade": 0, "exploration": 0, "mission_peaceful": 0, "mission_violent": 1,
            "bounty": 0, "combat_bond": 1, "crime": 1, "murder": 1, "cz_kill": 1,
            "mission_failed": 1, "search_rescue": 0},
    "civilwar": {"trade": 0, "exploration": 0, "mission_peaceful": 0, "mission_violent": 1,
                 "bounty": 0, "combat_bond": 1, "crime": 1, "murder": 1, "cz_kill": 1,
                 "mission_failed": 1, "search_rescue": 0},
    "_meta": {"name": "Undertow defaults", "version": 1, "last_verified": None,
              "notes": "Community-derived starting point, not official rules. Verify before relying on it."},
}
DEFAULT_SETTINGS = {
    "_comment": "tracked_factions are starred in the panel. squadron_map is faction -> squadron tag.",
    "tracked_factions": [],
    "squadron_map": {},
    "eddb2_key": "",             # your own API key; blank = no history lookups
    "journal_dir": "",
    "backfill_days": 7,
    "backfill_done": False,
    "retreat_below": 2.5,
    "expansion_above": 75.0,
    "risk_margin": 3.0,
    "palette": "default",
    "auto_prune": True,
    "prune_days": 90,
    "prune_actions_days": 365,
    "window": {},
    "col_widths": {},
    "use_edsm": True,
    "faction_types": {},
    "faction_homes": {},
    "settings_version": 2,
}


def parse_ts(s):
    dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def ago(dt):
    mins = int((datetime.now(timezone.utc) - dt).total_seconds() // 60)
    h, m = divmod(max(mins, 0), 60)
    return f"{h}h{m:02d}m ago" if h else f"{m}m ago"


def parse_tick_all(data):
    """Tolerant parser for the tick endpoints (string, dict, or list of either). Returns all times found."""
    def one(v):
        try:
            return parse_ts(v)
        except Exception:
            return None
    if isinstance(data, str):
        dt = one(data)
        return [dt] if dt else []
    if isinstance(data, dict):
        for k, v in data.items():
            if k.lower() in ("lastgalaxytick", "time", "tick") and one(v):
                return [one(v)]
        return []
    if isinstance(data, list):
        return [dt for x in data for dt in parse_tick_all(x)]
    return []


def parse_tick(data):
    times = parse_tick_all(data)
    return max(times) if times else None
    if isinstance(data, str):
        return one(data)
    if isinstance(data, dict):
        for k in ("lastGalaxyTick", "time", "tick"):
            if k in data and one(data[k]):
                return one(data[k])
    if isinstance(data, list):
        found = [parse_tick(x) for x in data]
        found = [f for f in found if f]
        return max(found) if found else None
    return None


def eddb2_get(path, key):
    """GET a JSON document from eddb2. The key is never sent on to a redirect target."""
    req = Request(EDDB2_BASE + path, headers={"User-Agent": UA, "Accept": "application/json"})
    req.add_unredirected_header("Authorization", f"Bearer {key}")
    with urlopen(req, timeout=20) as r:
        return r.read().decode("utf-8", "replace")


MISSION_LABELS = (("courier", "Courier"), ("delivery", "Delivery"), ("massacre", "Massacre"),
                  ("assassin", "Assassination"), ("piracy", "Piracy"), ("salvage", "Salvage"),
                  ("mining", "Mining"), ("collect", "Collect"), ("sightseeing", "Sightseeing"),
                  ("passenger", "Passenger"), ("altruism", "Altruism"), ("rescue", "Rescue"),
                  ("scan", "Scan"), ("hack", "Hack"), ("disable", "Disable"), ("hitlist", "Hit list"))


def mission_label(name):
    low = (name or "").lower()
    parts = [p for p in (name or "").split("_") if p]
    if "onfoot" in low:
        i = [p.lower() for p in parts].index("onfoot")
        return f"On foot {parts[i + 1].lower() if i + 1 < len(parts) else ''}".strip()[:16]
    for key, label in MISSION_LABELS:
        if key in low:
            return label
    parts = [p for p in (name or "").split("_") if p and p.lower() != "mission"]
    return parts[0].title() if parts else "Mission"


def validate_rules(d):
    """(ok, message) for a rule set: states -> action category -> -1 / 0 / 1, plus optional _meta."""
    if not isinstance(d, dict):
        return False, "not a JSON object"
    if not isinstance(d.get("default"), dict):
        return False, "missing the 'default' state"
    for state, cats in d.items():
        if state.startswith("_"):
            continue
        if not isinstance(cats, dict):
            return False, f"state '{state}' is not an object"
        for cat, v in cats.items():
            if cat not in CAT_LABELS:
                return False, f"unknown action category '{cat}' in '{state}'"
            if type(v) is not int or v not in (-1, 0, 1):
                return False, f"'{state}.{cat}' must be -1, 0 or 1"
    meta = d.get("_meta")
    if meta is not None:
        if not isinstance(meta, dict) or type(meta.get("version", 1)) is not int:
            return False, "_meta must be an object with an integer version"
        lv = meta.get("last_verified")
        if lv is not None:
            try:
                datetime.strptime(lv, "%Y-%m-%d")
            except (TypeError, ValueError):
                return False, "_meta.last_verified must be YYYY-MM-DD or null"
    return True, "ok"


def migrate_data(d):
    """Bring a loaded data.json up to SCHEMA_VERSION. Returns (data, notes); notes is empty when nothing changed."""
    if not isinstance(d, dict):
        raise ValueError("data is not a JSON object")
    notes = []
    v = d.get("schema", 1 if ("snaps" in d or "actions" in d) else 0)
    if v < 1:
        for k, default in (("snaps", {}), ("latest", {}), ("actions", []), ("missions", {}),
                           ("addr_names", {}), ("conflict_hist", {}), ("ticks", []), ("cz_events", [])):
            d.setdefault(k, default)
        v = 1
    if v < 2:
        acts = d.get("actions") or []
        good = [a for a in acts if isinstance(a, dict) and a.get("t") and a.get("system")
                and a.get("faction") and a.get("cat")]
        for a in good:
            for k, default in (("ev", ""), ("cmdr", None), ("amount", 0), ("mag", 1), ("effect", 0),
                               ("rule_state", "none")):
                a.setdefault(k, default)
        d["actions"] = good
        for k, default in (("cz_events", []), ("conflict_hist", {}), ("missions", {}), ("addr_names", {})):
            if not isinstance(d.get(k), type(default)):
                d[k] = default
        ticks = set()
        for t in d.get("ticks") or []:
            try:
                ticks.add(parse_ts(t).isoformat())
            except Exception:
                pass
        d["ticks"] = sorted(ticks)
        for system, snaps in list((d.get("snaps") or {}).items()):
            d["snaps"][system] = [x for x in snaps if isinstance(x, dict) and "t" in x and isinstance(x.get("inf"), dict)]
        dropped = len(acts) - len(good)
        notes.append("data schema 1 -> 2" + (f" (dropped {dropped} malformed actions)" if dropped else ""))
        v = 2
    d["schema"] = v
    return d, notes


GEOM_RE = re.compile(r"^(\d+)x(\d+)([+-]-?\d+)([+-]-?\d+)$")


def valid_geometry(geom, screen_w, screen_h):
    """True when a saved Tk geometry string is sane and at least partly on screen."""
    m = GEOM_RE.match(geom or "")
    if not m:
        return False
    w, h = int(m[1]), int(m[2])
    x, y = int(m[3].replace("+-", "-")), int(m[4].replace("+-", "-"))  # Tk can report "+-8"
    return 600 <= w <= screen_w and 400 <= h <= screen_h and -w + 120 <= x <= screen_w - 120 and 0 <= y <= screen_h - 80


def cell_key(cell):
    """Sort key for a table cell (text, tag[, sort value]): an explicit number or text wins over the shown text."""
    if len(cell) > 2 and cell[2] is not None:
        v = cell[2]
        return (0, float(v), "") if isinstance(v, (int, float)) else (1, 0.0, str(v).lower())
    return sort_key(cell[0])


def sort_key(text):
    """Sort key for table cells: numbers (also '+1.2/d', '1,234', '▲ 3') before text."""
    t = str(text).replace(",", "").strip()
    m = re.match(r"^[▲▼▬★]?\s*([+-]?\d+(?:\.\d+)?)", t)
    return (0, float(m.group(1)), "") if m else (1, 0.0, t.lower())


def col_at(cols, char_pos):
    """Index of the table column under a character position (columns are separated by two spaces)."""
    start = 0
    for i, (_, width, _) in enumerate(cols):
        if char_pos < start + width + 1:
            return i
        start += width + 2
    return None


def is_native_name(system, name):
    """Heuristic: NPC factions are generated with the home system's name in theirs (e.g. 'Party of <system>')."""
    return bool(system) and len(system) >= 3 and bool(
        re.search(r"(?<![A-Za-z0-9])" + re.escape(system) + r"(?![A-Za-z0-9])", name or "", re.I))


def kind_mark(kind, native=False):
    """' [P]' player, ' [N]' native NPC, ' [PN]' a player faction at its home system."""
    if kind == "player":
        return " [PN]" if native else " [P]"
    return " [N]" if (kind == "native" or native) else ""


def fmt_age(seconds):
    m = int(max(seconds, 0) // 60)
    d, rem = divmod(m, 1440)
    h, mm = divmod(rem, 60)
    return f"{d}d {h}h" if d else f"{h}h {mm:02d}m" if h else f"{mm}m"


def action_key(a):
    """Identity of a logged action. Includes the amount and mission, so two sales in the same second are two actions."""
    return (a["t"], a.get("ev"), a["faction"], a["cat"], a["system"], a.get("amount"), a.get("mid"), a.get("role"))


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(default, f, indent=2)
        return json.loads(json.dumps(default))
    except Exception:
        logger.exception("Could not read %s, using defaults", path)
        return json.loads(json.dumps(default))


class Tracker:
    def __init__(self, plugin_dir, start_threads=True):
        self.dir = plugin_dir
        self.data_locked = False  # True when data.json comes from a newer Undertow: never overwrite it
        self.data_path = os.path.join(plugin_dir, "data.json")
        self.system = None
        self.station_faction = None
        self.tick_dt = None
        self.snaps = {}        # system -> [{"t", "inf", "states"}]
        self.latest = {}       # system -> {"t", "factions", "conflicts"}
        self.actions = []
        self.missions = {}
        self.addr_names = {}
        self.dirty = False
        self._last_save = 0.0
        self._last_backup_check = time.time()
        self.diag = {"tick": {}, "history": {}, "backfill": None, "save": None, "raw": ""}
        self.recent_events = deque(maxlen=30)
        self.errors = deque(maxlen=10)
        self.replaying = False
        self.live_buffer = []
        self.cz_events = []      # [time, system, awarding faction, victim faction, bond reward]
        self._ticks_loaded = False
        self._stash = None
        self._bf_entries, self._bf_ready, self._bf_error, self._bf_pos = [], False, None, 0
        self.conflict_hist = {}  # system -> [{"t", "conflicts", "sig"}]
        self.ticks = []          # ISO strings of ticks seen
        self.window = None
        self.cmdr = None
        self._hist_fetched = {}
        self._hist_bad_key = None  # a key eddb2 rejected: do not retry it
        self.voucher_stats = {}  # RedeemVoucher type -> [seen, logged] this session
        self._bf_fill = False
        self._hist_fails, self._hist_pause_until, self._hist_level = 0, 0.0, 0
        self.kinds = {}  # faction name -> {"player": bool, "t": iso} (from EDSM)
        self._kinds_queue = queue.Queue()
        self._kinds_fetched = {}
        self._edsm_fails, self._edsm_pause_until, self._edsm_level = 0, 0.0, 0
        self._hist_queue = queue.Queue()
        self._stop = threading.Event()
        self.frame = self.header = self.body = None
        self.load_config()
        self.load_data()
        apply_palette(self.settings.get("palette", "default"))
        self.auto_backup()
        self.auto_prune()
        self._tick_thread = threading.Thread(target=self._tick_worker, daemon=True, name="UndertowTick")
        if start_threads:
            self._tick_thread.start()

    # ---------- config / persistence ----------
    def load_config(self):
        self.rules = load_json(os.path.join(self.dir, "rules.json"), DEFAULT_RULES)
        ok, msg = validate_rules(self.rules)
        if not ok:
            logger.error("rules.json is invalid (%s); using the defaults this session", msg)
            self.diag["rules_error"] = msg
            self.rules = copy.deepcopy(DEFAULT_RULES)  # the file is left alone so you can fix it
        else:
            self.diag.pop("rules_error", None)
            if self.merge_rule_defaults():
                self.write_rules()
        self.settings = load_json(os.path.join(self.dir, "settings.json"), DEFAULT_SETTINGS)
        added = False
        if self.settings.get("settings_version", 1) < 2:
            # v2: the retreat line is 2.5% (the 5% shipped earlier was wrong); keep any value you chose yourself
            if self.settings.get("retreat_below") == 5.0:
                self.settings["retreat_below"] = 2.5
            self.settings["settings_version"] = 2
            added = True
        for k, v in DEFAULT_SETTINGS.items():
            if k not in self.settings:
                self.settings[k] = copy.deepcopy(v)
                added = True
        if added:
            try:
                self.save_settings()
            except OSError:
                logger.exception("could not update settings.json")

    def merge_rule_defaults(self):
        """Add categories and metadata introduced by newer versions, never touching your edits."""
        changed = False
        for state, cats in DEFAULT_RULES.items():
            if state == "_meta":
                if not isinstance(self.rules.get("_meta"), dict):
                    self.rules["_meta"] = copy.deepcopy(cats)
                    changed = True
            elif isinstance(cats, dict) and isinstance(self.rules.get(state), dict):
                for cat, val in cats.items():
                    if cat not in self.rules[state]:
                        self.rules[state][cat] = val
                        changed = True
        return changed

    def apply_data(self, d):
        self.snaps = d.get("snaps", {})
        self.latest = d.get("latest", {})
        self.actions = d.get("actions", [])
        self.missions = self.clean_missions(d.get("missions", {}))
        self.addr_names = d.get("addr_names", {})
        self.conflict_hist = d.get("conflict_hist", {})
        self.ticks = d.get("ticks", [])
        self.cz_events = d.get("cz_events", [])
        self.kinds = d.get("kinds") if isinstance(d.get("kinds"), dict) else {}
        self.system = d.get("system")
        self.station_faction = d.get("station_faction")
        self.tick_dt = None
        if d.get("tick"):
            try:
                self.tick_dt = parse_ts(d["tick"])
            except Exception:
                pass

    def load_data(self):
        try:
            with open(self.data_path, encoding="utf-8") as f:
                d = json.load(f)
            if not isinstance(d, dict):
                raise ValueError("data.json is not a JSON object")
            schema = d.get("schema", 1)
            if isinstance(schema, int) and schema > SCHEMA_VERSION:
                self.data_locked = True
                self.diag["load"] = (f"data.json is from a newer Undertow (schema {schema}); "
                                     "it will not be overwritten")
                return
            d, notes = migrate_data(d)
        except FileNotFoundError:
            return
        except Exception as e:
            logger.exception("Could not read data.json, starting fresh")
            self.diag["load"] = f"data.json unreadable ({type(e).__name__}: {e}); starting fresh"
            try:
                os.makedirs(self.backup_dir(), exist_ok=True)
                shutil.copy2(self.data_path, os.path.join(
                    self.backup_dir(), f"corrupt_data_{datetime.now(timezone.utc):%Y%m%d_%H%M%S}.json"))
            except OSError:
                pass
            return
        if notes:
            try:
                self.write_backup("pre_migration")  # the original files are still untouched on disk
            except Exception:
                logger.exception("pre-migration backup failed")
            self.diag["load"] = "; ".join(notes)
            self.dirty = True
        self.apply_data(d)

    def save(self):
        if self.replaying:
            return  # in-memory state is a scratch copy while importing
        if self.data_locked:
            self.diag["save"] = {"t": datetime.now(timezone.utc), "ok": False,
                                 "msg": "locked: data.json is from a newer Undertow and was not overwritten"}
            return
        d = {"schema": SCHEMA_VERSION, "snaps": self.snaps, "latest": self.latest, "actions": self.actions[-MAX_ACTIONS:],
             "missions": self.missions, "addr_names": self.addr_names,
             "conflict_hist": self.conflict_hist, "ticks": self.ticks[-60:],
             "cz_events": self.cz_events[-5000:], "kinds": dict(list(self.kinds.items())[-5000:]),
             "system": self.system, "station_faction": self.station_faction,
             "tick": self.tick_dt.isoformat() if self.tick_dt else None}
        tmp = self.data_path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f)
            os.replace(tmp, self.data_path)
        except Exception as e:
            self.diag["save"] = {"t": datetime.now(timezone.utc), "ok": False, "msg": f"{type(e).__name__}: {e}"}
            raise
        self.dirty = False
        self._last_save = time.time()
        self.diag["save"] = {"t": datetime.now(timezone.utc), "ok": True,
                             "msg": f"{os.path.getsize(self.data_path):,} bytes"}

    def save_settings(self):
        with open(os.path.join(self.dir, "settings.json"), "w", encoding="utf-8") as f:
            json.dump(self.settings, f, indent=2)

    def note_error(self, msg):
        logger.exception(msg)
        self.errors.append((datetime.now(timezone.utc), f"{msg}: {sys.exc_info()[1]}"))

    def maybe_save(self):
        if self.dirty and time.time() - self._last_save >= SAVE_INTERVAL:
            self.save()

    # ---------- tick detection ----------
    def _tick_worker(self):
        while not self._stop.is_set():
            self.fetch_tick_once()
            self._stop.wait(TICK_POLL_SECONDS)

    def check_tick_now(self):
        threading.Thread(target=self.fetch_tick_once, daemon=True, name="UndertowTickNow").start()

    def add_ticks(self, times):
        merged = {parse_ts(t) for t in self.ticks} | set(times)
        self.ticks = [d.isoformat() for d in sorted(merged)][-60:]

    def _get_ticks(self, label, url, timeout):
        """One request to the tick service. Records the outcome for DIAGNOSTICS and returns the times found."""
        info = {"t": datetime.now(timezone.utc), "ok": False, "msg": "", "url": url}
        self.diag["tick"][label] = info
        try:
            with urlopen(Request(url, headers={"User-Agent": UA}), timeout=timeout) as r:
                raw = r.read().decode("utf-8", "replace")
            times = parse_tick_all(json.loads(raw))
            if not times:
                info["msg"] = "unrecognised response: " + raw[:80].replace("\n", " ")
                return []
            info.update(ok=True, msg=f"{len(times)} tick(s), newest {max(times):%Y-%m-%d %H:%M}Z")
            return times
        except Exception as e:
            info["msg"] = f"{type(e).__name__}: {e}"
            logger.debug("Tick fetch failed for %s: %s", url, e)
            return []

    def fetch_tick_once(self):
        latest = self._get_ticks("latest", TICK_LATEST_URL, 10)
        if latest:
            self.tick_dt = max(latest)
            self.add_ticks(latest)
        if not self._ticks_loaded:  # the history list is fetched once per session (and on RE-CHECK TICK)
            start = (datetime.now(timezone.utc) - timedelta(days=TICK_HISTORY_DAYS)).strftime("%Y-%m-%d")
            history = self._get_ticks("history", TICK_HISTORY_URL.format(start=start), 15)
            if history:
                self.add_ticks(history)
                self._ticks_loaded = True
                if not latest:
                    self.tick_dt = max(history)  # the latest endpoint failed, but the list works

    # ---------- journal handling ----------
    def on_journal(self, entry, system, cmdr=None):
        """Live event from EDMC. Held back while a journal import runs, to keep events in order."""
        if self.replaying:
            self.live_buffer.append((entry, system, cmdr))
            return
        handled = self._on_journal(entry, system, cmdr)
        self.recent_events.append((datetime.now(timezone.utc), entry.get("event"), handled))

    def _on_journal(self, entry, system, cmdr=None, replay=False):
        ev = entry.get("event")
        if ev == "LoadGame":
            if entry.get("Commander"):
                self.cmdr = entry["Commander"]
            return False
        if cmdr:
            self.cmdr = cmdr
        if system and not replay:
            self.system = system  # EDMC's own idea of the current system (also fixes restarts)
        if ev in ("FSDJump", "Location", "CarrierJump"):
            self.station_faction = None
            self.handle_system(entry)
            if not replay:
                self.maybe_fetch_history(self.system)
            if entry.get("StationFaction"):
                self.station_faction = entry["StationFaction"].get("Name")
        elif ev == "Docked":
            self.station_faction = (entry.get("StationFaction") or {}).get("Name")
        elif ev == "Undocked":
            self.station_faction = None
        elif ev == "MissionAccepted":
            self.missions[str(entry.get("MissionID"))] = {
                "name": entry.get("Name", ""), "faction": entry.get("Faction"),
                "origin_system": self.system, "dest_system": entry.get("DestinationSystem") or self.system,
                "reward": entry.get("Reward") or 0, "expiry": entry.get("Expiry"),
                "accepted": entry.get("timestamp"), "influence": entry.get("Influence") or "",
                "target_faction": entry.get("TargetFaction") or ""}
        elif ev == "Missions" and isinstance(entry.get("Active"), list):
            # At login the game lists the missions that are really still open: forget the others.
            live = {str(m.get("MissionID")) for m in entry["Active"] if isinstance(m, dict)}
            for k in [k for k in self.missions if k not in live]:
                self.missions.pop(k, None)
        elif ev in ("MissionFailed", "MissionAbandoned"):
            m = self.missions.pop(str(entry.get("MissionID")), None)
            if m and m.get("faction") and m.get("origin_system"):
                self.add_action(entry, m["origin_system"], m["faction"], "mission_failed", 0, -1, 1,
                                extra={"mid": entry.get("MissionID"), "role": "origin",
                                       "mission": m.get("name", ""), "dup": False})
        elif ev == "SearchAndRescue":
            self.add_action(entry, self.system, self.station_faction, "search_rescue", entry.get("Reward", 0))
        elif ev == "MissionCompleted":
            self.handle_mission(entry)
        elif ev == "RedeemVoucher":
            vtype = entry.get("Type")
            cat = {"bounty": "bounty", "CombatBond": "combat_bond"}.get(vtype)
            logged = False
            if cat:
                # Bounties list their factions in "Factions"; other vouchers (combat bonds) carry one "Faction".
                rewards = entry.get("Factions")
                if not rewards and entry.get("Faction"):
                    rewards = [{"Faction": entry["Faction"], "Amount": entry.get("Amount", 0)}]
                for f in rewards or []:
                    if f.get("Faction") and self.add_action(entry, self.system, f["Faction"], cat, f.get("Amount", 0)):
                        logged = True
            if not replay:
                seen = self.voucher_stats.setdefault(vtype or "?", [0, 0])
                seen[0] += 1
                seen[1] += 1 if logged else 0
        elif ev in ("SellExplorationData", "MultiSellExplorationData", "SellOrganicData"):
            amount = entry.get("TotalEarnings") or sum(b.get("Value", 0) for b in entry.get("BioData", []))
            self.add_action(entry, self.system, self.station_faction, "exploration", amount)
        elif ev == "MarketSell":
            profit = (entry.get("SellPrice", 0) - entry.get("AvgPricePaid", 0)) * entry.get("Count", 0)
            if profit > 0 and not entry.get("BlackMarket") and not entry.get("IllegalGoods"):
                self.add_action(entry, self.system, self.station_faction, "trade", profit)
        elif ev == "FactionKillBond":
            row = [entry.get("timestamp"), self.system, entry.get("AwardingFaction"),
                   entry.get("VictimFaction"), entry.get("Reward", 0)]
            if row[0] and row[1] and row[2]:
                self.cz_events.append(row)
                del self.cz_events[:-5000]
        elif ev == "CommitCrime":
            cat = "murder" if entry.get("CrimeType") == "murder" else "crime"
            self.add_action(entry, self.system, entry.get("Faction"), cat,
                            entry.get("Bounty") or entry.get("Fine", 0), raw=-1)
        else:
            return False
        self.dirty = True
        if not replay:
            self.refresh()
        return True

    def handle_system(self, entry):
        name, addr = entry.get("StarSystem"), entry.get("SystemAddress")
        self.system = name
        if addr is not None:
            self.addr_names[str(addr)] = name
        raw = entry.get("Factions")
        if not raw:
            return
        factions = [{
            "name": f.get("Name"), "inf": f.get("Influence", 0.0), "state": f.get("FactionState", "None"),
            "active": [s.get("State", "") for s in f.get("ActiveStates", [])],
            "pending": [s.get("State", "") for s in f.get("PendingStates", [])],
            "recovering": [s.get("State", "") for s in f.get("RecoveringStates", [])],
            "pending_t": [[s.get("State", ""), s.get("Trend", 0)] for s in f.get("PendingStates", [])],
            "recovering_t": [[s.get("State", ""), s.get("Trend", 0)] for s in f.get("RecoveringStates", [])],
            "squadron": bool(f.get("SquadronFaction")),
        } for f in raw]
        conflicts = [{
            "type": c.get("WarType", ""), "status": c.get("Status", ""),
            "f1": {"name": c.get("Faction1", {}).get("Name"), "won": c.get("Faction1", {}).get("WonDays", 0)},
            "f2": {"name": c.get("Faction2", {}).get("Name"), "won": c.get("Faction2", {}).get("WonDays", 0)},
        } for c in entry.get("Conflicts", [])]
        t = entry.get("timestamp") or datetime.now(timezone.utc).isoformat()
        self.latest[name] = {"t": t, "factions": factions, "conflicts": conflicts,
                             "controlling": (entry.get("SystemFaction") or {}).get("Name")}
        if conflicts:
            ch = self.conflict_hist.setdefault(name, [])
            sig = [[c["type"], c["status"], c["f1"]["name"], c["f1"]["won"],
                    c["f2"]["name"], c["f2"]["won"]] for c in conflicts]
            crossing = bool(self.tick_dt and ch and parse_ts(ch[-1]["t"]) < self.tick_dt <= parse_ts(t))
            if ch and ch[-1]["sig"] == sig and not crossing:
                ch[-1]["t"] = t
            else:
                ch.append({"t": t, "conflicts": conflicts, "sig": sig})
                del ch[:-MAX_SNAPSHOTS]

        inf = {f["name"]: f["inf"] for f in factions}
        states = {f["name"]: f["active"] for f in factions}
        snaps = self.snaps.setdefault(name, [])
        if snaps:
            last = snaps[-1]
            crossing = self.tick_dt and parse_ts(last["t"]) < self.tick_dt <= parse_ts(t)
            if last["inf"] == inf and not crossing:
                last["t"], last["states"] = t, states
                return
        snaps.append({"t": t, "inf": inf, "states": states})
        del snaps[:-MAX_SNAPSHOTS]

    def handle_mission(self, entry):
        """Log every faction/system a mission moved, tagged origin / dest / local / target.

        Courier and delivery missions give influence to the origin faction in the origin system
        AND the destination faction in the destination system. Each is logged separately."""
        m = self.missions.pop(str(entry.get("MissionID")), {})
        name = entry.get("Name") or m.get("name", "")
        cat = "mission_violent" if any(k in name.lower() for k in VIOLENT_KEYS) else "mission_peaceful"
        effects = entry.get("FactionEffects", [])
        origin_fac = m.get("faction") or (effects[0].get("Faction") if effects else None)
        origin_sys, dest_sys = m.get("origin_system"), m.get("dest_system")
        reward, first_up = entry.get("Reward", 0), True
        for fe in effects:
            fac = fe.get("Faction")
            for inf in fe.get("Influence", []) or []:
                raw = -1 if str(inf.get("Trend", "")).startswith("Down") else 1
                mag = len(inf.get("Influence", "+")) or 1
                sysname = (self.addr_names.get(str(inf.get("SystemAddress")))
                           or (origin_sys if fac == origin_fac else dest_sys) or self.system)
                if raw < 0:
                    role = "target"
                elif origin_sys and origin_sys == dest_sys and fac == origin_fac:
                    role = "local"
                elif sysname == dest_sys and sysname != origin_sys:
                    role = "dest"
                elif sysname == origin_sys or fac == origin_fac:
                    role = "origin"
                else:
                    role = "dest"
                self.add_action(entry, sysname, fac, cat, reward if raw > 0 else 0, raw, mag,
                                extra={"mid": entry.get("MissionID"), "role": role, "mission": name,
                                       "dup": raw > 0 and not first_up})
                if raw > 0:
                    first_up = False

    # ---------- rules / actions ----------
    def effective_states(self, system, faction):
        latest = self.latest.get(system)
        if not latest:
            return []
        states = [c["type"].lower() for c in latest["conflicts"]
                  if c["status"] == "active" and faction in (c["f1"]["name"], c["f2"]["name"])]
        for f in latest["factions"]:
            if f["name"] == faction:
                states += [s.lower() for s in f["active"] if s.lower() not in states]
        return states

    def lookup_rule(self, states, cat):
        for s in states:
            r = self.rules.get(s)
            if isinstance(r, dict) and cat in r:
                return r[cat], s
        return self.rules.get("default", {}).get(cat, 1), "none"

    def add_action(self, entry, system, faction, cat, amount, raw=1, mag=1, extra=None):
        if not faction or not system:
            return
        t = entry.get("timestamp") or datetime.now(timezone.utc).isoformat()
        probe = {"t": t, "ev": entry.get("event"), "faction": faction, "cat": cat, "system": system,
                 "amount": amount, **(extra or {})}
        if any(action_key(a) == action_key(probe) for a in self.actions[-100:]):
            return
        states = self.effective_states(system, faction)
        rule, rule_state = self.lookup_rule(states, cat)
        effect = max(-1, min(1, raw * rule))
        self.actions.append({"t": t, "ev": entry.get("event"), "cmdr": self.cmdr, "system": system,
                             "faction": faction,
                             "cat": cat, "amount": amount, "mag": mag, "raw": raw, "effect": effect,
                             "rule_state": rule_state, "states": states, **(extra or {})})
        return True

    # ---------- backups ----------
    def backup_dir(self):
        return os.path.join(self.dir, BACKUP_DIR)

    def list_backups(self):
        d = self.backup_dir()
        if not os.path.isdir(d):
            return []
        out = []
        for f in os.listdir(d):
            if f.endswith(".zip"):
                st = os.stat(os.path.join(d, f))
                out.append((f, st.st_size, datetime.fromtimestamp(st.st_mtime, timezone.utc)))
        return sorted(out, key=lambda x: x[2], reverse=True)

    def prune_backups(self):
        keep = {"auto": 7, "manual": 30}
        groups = {}
        for f, _, _ in self.list_backups():
            groups.setdefault(f.rsplit("_", 2)[0], []).append(f)
        for kind, files in groups.items():
            for f in files[keep.get(kind, 5):]:
                try:
                    os.remove(os.path.join(self.backup_dir(), f))
                except OSError:
                    pass

    def write_backup(self, kind="manual", path=None):
        """Zip data.json, settings.json and rules.json as they are on disk, plus a manifest."""
        os.makedirs(self.backup_dir(), exist_ok=True)
        now = datetime.now(timezone.utc)
        path = path or os.path.join(self.backup_dir(), f"{kind}_{now:%Y%m%d_%H%M%S}.zip")
        manifest = {"undertow": VERSION, "schema": SCHEMA_VERSION, "kind": kind, "created": now.isoformat(),
                    "systems": len(self.snaps), "actions": len(self.actions)}
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            for name in ("data.json", "settings.json", "rules.json"):
                p = os.path.join(self.dir, name)
                if not os.path.exists(p):
                    continue
                if name == "settings.json":
                    safe = load_json(p, {})
                    safe.pop("eddb2_key", None)
                    z.writestr(name, json.dumps(safe, indent=2))
                else:
                    z.write(p, name)
            z.writestr("manifest.json", json.dumps(manifest, indent=2))
        self.prune_backups()
        return path

    def auto_backup(self):
        """One rolling backup per day (the last 7 are kept)."""
        if not os.path.exists(self.data_path):
            return
        prefix = f"auto_{datetime.now(timezone.utc):%Y%m%d}"
        if any(f.startswith(prefix) for f, _, _ in self.list_backups()):
            return
        try:
            self.write_backup("auto")
        except Exception:
            self.note_error("automatic backup failed")

    def import_backup(self, path):
        """Restore data.json and rules.json from a backup zip (settings stay as they are on this machine)."""
        with zipfile.ZipFile(path) as z:
            names = set(z.namelist())
            if "data.json" not in names:
                raise ValueError("this zip has no data.json")
            d = json.loads(z.read("data.json"))
            rules = json.loads(z.read("rules.json")) if "rules.json" in names else None
        if not isinstance(d, dict):
            raise ValueError("data.json in the zip is not a JSON object")
        if isinstance(d.get("schema", 1), int) and d.get("schema", 1) > SCHEMA_VERSION:
            raise ValueError("this backup comes from a newer Undertow")
        if rules is not None:
            ok, msg = validate_rules(rules)
            if not ok:
                raise ValueError(f"rules.json in the zip is invalid: {msg}")
        d, _ = migrate_data(d)
        self.save()
        self.write_backup("pre_import")  # the state you are about to replace
        self.data_locked = False
        self.apply_data(d)
        if rules is not None:
            self.rules = rules
            self.merge_rule_defaults()
            self.write_rules()
        self.dirty = True
        self.save()
        return f"restored {len(self.snaps)} systems, {len(self.actions)} actions"

    # ---------- pruning ----------
    def system_inventory(self):
        last_act, n_act, n_kill, last_kill = {}, Counter(), Counter(), {}
        for a in self.actions:
            ts = parse_ts(a["t"])
            n_act[a["system"]] += 1
            if a["system"] not in last_act or ts > last_act[a["system"]]:
                last_act[a["system"]] = ts
        for e in self.cz_events:
            ts = parse_ts(e[0])
            n_kill[e[1]] += 1
            if e[1] not in last_kill or ts > last_kill[e[1]]:
                last_kill[e[1]] = ts
        names = set(self.snaps) | set(self.latest) | set(self.conflict_hist) | set(last_act) | set(last_kill)
        out = []
        for n in names:
            times = [parse_ts(x["t"]) for x in self.snaps.get(n, []) if not x.get("src")]
            if n in self.latest:
                times.append(parse_ts(self.latest[n]["t"]))
            times += [t for t in (last_act.get(n), last_kill.get(n)) if t]
            out.append({"system": n, "last": max(times) if times else None, "snaps": len(self.snaps.get(n, [])),
                        "actions": n_act[n], "kills": n_kill[n]})
        return sorted(out, key=lambda r: (r["last"] is None, -(r["last"].timestamp() if r["last"] else 0)))

    def prune_plan(self, days, action_days=None):
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(days=days)
        stale = {r["system"] for r in self.system_inventory()
                 if r["last"] and r["last"] < cutoff and r["system"] != self.system}
        acut = now - timedelta(days=action_days) if action_days else None
        n_actions = sum(1 for a in self.actions
                        if a["system"] in stale or (acut and parse_ts(a["t"]) < acut))
        return {"systems": stale, "snaps": sum(len(self.snaps.get(x, [])) for x in stale),
                "actions": n_actions, "kills": sum(1 for e in self.cz_events if e[1] in stale)}

    def prune(self, days, action_days=None):
        """Drop systems not seen for `days` days (never the current one) and actions older than `action_days`."""
        plan = self.prune_plan(days, action_days)
        stale = plan["systems"]
        if not stale and not plan["actions"]:
            return plan
        acut = datetime.now(timezone.utc) - timedelta(days=action_days) if action_days else None
        for x in stale:
            self.snaps.pop(x, None)
            self.latest.pop(x, None)
            self.conflict_hist.pop(x, None)
        self.cz_events = [e for e in self.cz_events if e[1] not in stale]
        self.actions = [a for a in self.actions
                        if a["system"] not in stale and not (acut and parse_ts(a["t"]) < acut)]
        self.dirty = True
        return plan

    def auto_prune(self):
        if not self.settings.get("auto_prune", True) or self.data_locked:
            return
        try:
            days = int(self.settings.get("prune_days", 90))
            adays = int(self.settings.get("prune_actions_days", 365))
            plan = self.prune_plan(days, adays)
            if plan["systems"] or plan["actions"]:
                self.write_backup("pre_prune")
                self.prune(days, adays)
                self.diag["prune"] = (f"pruned {len(plan['systems'])} systems and {plan['actions']} actions "
                                      f"(not seen for {days} days / older than {adays} days)")
        except Exception:
            self.note_error("automatic pruning failed")

    # ---------- rules editing ----------
    def rules_meta(self):
        return self.rules.setdefault("_meta", copy.deepcopy(DEFAULT_RULES["_meta"]))

    def rule_states(self):
        return [k for k, v in self.rules.items() if not k.startswith("_") and isinstance(v, dict)]

    def write_rules(self):
        path = os.path.join(self.dir, "rules.json")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.rules, f, indent=2)
        os.replace(tmp, path)

    def save_rules(self, bump=True):
        if bump:
            meta = self.rules_meta()
            meta["version"] = int(meta.get("version", 1)) + 1
        self.write_rules()

    def cycle_rule(self, state, cat):
        """Click-to-edit: inherit -> counts -> no effect -> inverted (the default state has no 'inherit')."""
        order = [1, 0, -1] if state == "default" else [None, 1, 0, -1]
        cur = self.rules[state].get(cat)
        nxt = order[(order.index(cur) + 1) % len(order)] if cur in order else order[0]
        if nxt is None:
            self.rules[state].pop(cat, None)
        else:
            self.rules[state][cat] = nxt
        self.save_rules()

    def add_rule_state(self, name):
        name = re.sub(r"[^a-z0-9]", "", (name or "").lower())
        if not name:
            raise ValueError("use letters and digits only")
        if name in self.rules:
            raise ValueError(f"'{name}' already exists")
        self.rules[name] = {}
        self.save_rules()
        return name

    def mark_rules_verified(self):
        self.rules_meta()["last_verified"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self.save_rules(bump=False)

    def reset_rules(self):
        self.backup_rules_file("before_reset")
        self.rules = copy.deepcopy(DEFAULT_RULES)
        self.write_rules()

    def backup_rules_file(self, label):
        src = os.path.join(self.dir, "rules.json")
        if os.path.exists(src):
            os.makedirs(self.backup_dir(), exist_ok=True)
            dst = os.path.join(self.backup_dir(), f"rules_{label}_{datetime.now(timezone.utc):%Y%m%d_%H%M%S}.json")
            shutil.copy2(src, dst)
            return dst

    def export_rules(self, path):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(self.rules, f, indent=2)

    def read_rules_file(self, path):
        """Load and validate a shared rule set. Returns the dict; raises ValueError if it is not valid."""
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        ok, msg = validate_rules(d)
        if not ok:
            raise ValueError(msg)
        return d

    def apply_rules(self, d):
        self.backup_rules_file("before_import")
        self.rules = d
        self.merge_rule_defaults()
        self.write_rules()

    def rescore(self):
        """Re-judge logged actions with the current rules. Returns how many verdicts changed."""
        changed = 0
        for a in self.actions:
            if "raw" not in a:
                continue  # logged before the sign was stored: cannot be re-scored safely
            states = a.get("states")
            if states is None:
                states = [] if a.get("rule_state") in (None, "none") else [a["rule_state"]]
            rule, rule_state = self.lookup_rule(states, a["cat"])
            effect = max(-1, min(1, a["raw"] * rule))
            if effect != a["effect"]:
                changed += 1
            a["effect"], a["rule_state"] = effect, rule_state
        if changed:
            self.dirty = True
        return changed

    # ---------- deltas ----------
    def deltas(self, system):
        snaps = self.snaps.get(system, [])
        if not snaps:
            return {}, "no data"
        latest = snaps[-1]

        def diff(a, b):
            return {n: (v - a["inf"].get(n, v)) * 100 for n, v in b["inf"].items()}
        if self.tick_dt:
            pre = [s for s in snaps if parse_ts(s["t"]) < self.tick_dt]
            if parse_ts(latest["t"]) < self.tick_dt:
                return {}, "stale: visit again after the tick"
            if pre:
                return diff(pre[-1], latest), "since tick"
        if len(snaps) >= 2:
            return diff(snaps[-2], latest), "vs previous snapshot"
        return {}, "first snapshot"

    # ---------- ticks / conflict score movement ----------
    def note_tick(self):
        if self.tick_dt and self.tick_dt.isoformat() not in self.ticks:
            self.add_ticks([self.tick_dt])

    def conflict_delta(self, system, c):
        """Change in days won for (faction1, faction2) since the tick, else since previous snapshot."""
        hist = self.conflict_hist.get(system, [])
        if not hist:
            return None
        if self.tick_dt and parse_ts(hist[-1]["t"]) < self.tick_dt:
            return None  # data predates the tick
        pair = {c["f1"]["name"], c["f2"]["name"]}
        ref = None
        if self.tick_dt:
            pre = [e for e in hist if parse_ts(e["t"]) < self.tick_dt]
            ref = pre[-1] if pre else None
        if ref is None and len(hist) >= 2:
            ref = hist[-2]
        if ref is None:
            return None
        for x in ref["conflicts"]:
            if x["type"] == c["type"] and {x["f1"]["name"], x["f2"]["name"]} == pair:
                def won(name):
                    return x["f1"]["won"] if x["f1"]["name"] == name else x["f2"]["won"]
                return (c["f1"]["won"] - won(c["f1"]["name"]), c["f2"]["won"] - won(c["f2"]["name"]))
        return None

    # ---------- shared view data ----------
    def tick_bounds(self):
        """Known tick times, oldest first (includes the current tick)."""
        times = {parse_ts(t) for t in self.ticks}
        if self.tick_dt:
            times.add(self.tick_dt)
        return sorted(times)

    def window_pred(self, rng):
        """Predicate on datetimes for a range key, or None when that range is unavailable.

        'tick' = since the latest tick (effort so far; the BGS applies it at the NEXT tick).
        'prev' = the day before the latest tick (its result is what that tick changed)."""
        now = datetime.now(timezone.utc)
        if rng == "all":
            return lambda ts: True
        if rng == "24h":
            start = now - timedelta(hours=24)
            return lambda ts: ts >= start
        if rng == "7d":
            start = now - timedelta(days=7)
            return lambda ts: ts >= start
        b = self.tick_bounds()
        if rng == "tick":
            start = b[-1] if b else now - timedelta(hours=24)
            return lambda ts: ts >= start
        if rng == "prev":
            if len(b) < 2:
                return None
            lo, hi = b[-2], b[-1]
            return lambda ts: lo <= ts < hi
        return None

    def log_actions(self, rng="tick", current_only=False):
        """Actions in a range ('tick', 'prev', '24h', '7d', 'all'), newest first."""
        pred = self.window_pred(rng)
        if pred is None:
            return []
        return [a for a in reversed(self.actions)
                if (not current_only or a["system"] == self.system) and pred(parse_ts(a["t"]))]

    def impacts(self, system, rng="tick"):
        """{faction: {net, helped, wasted, hurt}} for your actions in a range."""
        out = {}
        for a in self.log_actions(rng, False):
            if a["system"] != system:
                continue
            r = out.setdefault(a["faction"], {"net": 0, "helped": 0, "wasted": 0, "hurt": 0})
            r["net"] += a["effect"] * a["mag"]
            key = "helped" if a["effect"] > 0 else "hurt" if a["effect"] < 0 else "wasted"
            r[key] += 1
        return out

    def tick_snapshots(self, system, k=0):
        """(before, after) snapshots around the tick k ticks back (0 = latest), or (None, None)."""
        b = self.tick_bounds()
        if len(b) < 1 + k:
            return None, None
        T = b[-1 - k]
        prev_T = b[-2 - k] if len(b) >= 2 + k else None
        next_T = b[-k] if k > 0 else None
        snaps = self.snaps.get(system, [])
        pre = [x for x in snaps if parse_ts(x["t"]) < T and (prev_T is None or parse_ts(x["t"]) >= prev_T)]
        post = [x for x in snaps if parse_ts(x["t"]) >= T and (next_T is None or parse_ts(x["t"]) < next_T)]
        return (pre[-1], post[0]) if pre and post else (None, None)

    def tick_change(self, system, k=0):
        """What the tick k back actually did: {faction: influence change in % points}."""
        pre, post = self.tick_snapshots(system, k)
        if not pre:
            return {}
        return {n: (v - pre["inf"][n]) * 100 for n, v in post["inf"].items() if n in pre["inf"]}

    def is_ours(self, system, name):
        if name in set(self.settings.get("tracked_factions", [])):
            return True
        return any(f["name"] == name and f["squadron"] for f in self.latest.get(system, {}).get("factions", []))

    def faction_trend(self, system, name):
        """Average influence change per day over the last 7 days of snapshots (a trend, not a forecast)."""
        pts = [(parse_ts(x["t"]), x["inf"][name]) for x in self.snaps_in_range(system, 7) if name in x["inf"]]
        if len(pts) < 2:
            return None
        (t0, v0), (t1, v1) = pts[0], pts[-1]
        span = (t1 - t0).total_seconds() / 86400
        return (v1 - v0) * 100 / span if span >= 0.25 else None

    def cz_stats(self, system, rng="tick"):
        """{(awarding faction, victim faction): [kills, bond value]} for your conflict zone kills."""
        pred = self.window_pred(rng)
        agg = {}
        if pred is None:
            return agg
        for t, sysn, aw, vi, rw in self.cz_events:
            if sysn == system and pred(parse_ts(t)):
                r = agg.setdefault((aw, vi), [0, 0])
                r[0] += 1
                r[1] += rw or 0
        return agg

    def tick_report(self, n=6, current_only=True):
        """Per past tick: what it did to each faction next to your effort in the day before it."""
        b = self.tick_bounds()
        systems = [self.system] if current_only else sorted(self.snaps)
        out = []
        for k in range(min(n, len(b))):
            T = b[-1 - k]
            prev_T = b[-2 - k] if len(b) >= 2 + k else None
            for system in systems:
                if not system:
                    continue
                pre, post = self.tick_snapshots(system, k)
                change = self.tick_change(system, k)
                effort = {}
                if prev_T is not None:
                    for a in self.actions:
                        if a["system"] == system and prev_T <= parse_ts(a["t"]) < T:
                            e = effort.setdefault(a["faction"], [0, 0])
                            e[0] += a["effect"] * a["mag"]
                            if a["effect"] > 0:
                                e[1] += a.get("amount") or 0
                names = set(effort) | {nm for nm, d in change.items() if self.is_ours(system, nm) or abs(d) >= 1.0}
                for nm in names:
                    net, counted = effort.get(nm, [0, 0])
                    d = change.get(nm)
                    if d is None:
                        result, tag = "no data", "dim"
                    else:
                        moved = "gained" if d > 0.05 else "lost" if d < -0.05 else "held"
                        who = "helped" if net > 0 else "hurt" if net < 0 else "no input"
                        result = f"{who} -> {moved}"
                        tag = "hurt" if (net > 0 and moved == "lost") else "help" if (net > 0 and moved != "lost") else "dim"
                    out.append({"tick": T, "system": system, "faction": nm, "ours": self.is_ours(system, nm),
                                "inf": post["inf"][nm] * 100 if post and nm in post["inf"] else None,
                                "delta": d, "net": net, "counted": counted, "effort_known": prev_T is not None,
                                "result": result, "tag": tag})
        out.sort(key=lambda r: (-r["tick"].timestamp(), r["system"], not r["ours"], -abs(r["net"]), -abs(r["delta"] or 0)))
        return out

    @staticmethod
    def verdict_of(a):
        return "helping" if a["effect"] > 0 else "hurting" if a["effect"] < 0 else "no effect"

    def tally(self, rng="tick", current_only=True):
        """Per (system, faction) effort tally plus de-duplicated credit totals.

        A mission that helps two factions shows its reward on both rows, but the totals count it once.
        This is effort, not measured influence."""
        agg, groups = {}, {}
        totals = {"counted": 0, "wasted": 0}
        for a in self.log_actions(rng, current_only):
            r = agg.setdefault((a["system"], a["faction"]), {
                "system": a["system"], "faction": a["faction"], "counted": 0, "wasted": 0,
                "orig": 0, "dest": 0, "net": 0, "help": 0, "none": 0, "hurt": 0, "delta": None})
            amount = a.get("amount") or 0
            w = a["effect"] * a["mag"]
            r["net"] += w
            if a["effect"] > 0:
                r["help"] += 1
                r["counted"] += amount
            elif a["effect"] < 0:
                r["hurt"] += 1
            else:
                r["none"] += 1
                r["wasted"] += amount
            if a["cat"].startswith("mission") and a["effect"] > 0:
                if a.get("role") == "dest":
                    r["dest"] += w
                elif a.get("role") in ("origin", "local"):
                    r["orig"] += w
            mid = a.get("mid")
            if mid is None:
                if a["effect"] > 0:
                    totals["counted"] += amount
                elif a["effect"] == 0:
                    totals["wasted"] += amount
            else:
                g = groups.setdefault(mid, [0, False])
                g[0] = max(g[0], amount)
                g[1] = g[1] or a["effect"] > 0
        for amount, counted in groups.values():
            totals["counted" if counted else "wasted"] += amount
        tracked = set(self.settings.get("tracked_factions", []))
        cache = {}
        for r in agg.values():
            r["ours"] = r["faction"] in tracked
            r["kind"], r["native"] = self.faction_flags(r["system"], r["faction"])
            r["pending"] = rng == "tick"  # this tick's effort is applied at the NEXT tick
            if rng == "prev":
                if r["system"] not in cache:
                    cache[r["system"]] = self.tick_change(r["system"], 0)
                r["delta"] = cache[r["system"]].get(r["faction"])
        return sorted(agg.values(), key=lambda r: (-r["net"], -r["counted"])), totals

    ROLE_ORDER = {"origin": 0, "local": 0, "dest": 1, "target": 2}

    def mission_groups(self, rng="tick", current_only=False):
        """Completed missions (newest first), each with every faction/system it moved."""
        groups, order = {}, []
        for a in self.log_actions(rng, False):
            mid = a.get("mid")
            if mid is None:
                continue
            if mid not in groups:
                groups[mid] = {"mid": mid, "t": a["t"], "label": mission_label(a.get("mission", "")) + (
                                   " (failed)" if a.get("ev") in ("MissionFailed", "MissionAbandoned") else ""),
                               "rows": [], "reward": 0}
                order.append(mid)
            g = groups[mid]
            g["rows"].append(a)
            g["reward"] = max(g["reward"], a.get("amount") or 0)
        out = []
        for mid in order:
            g = groups[mid]
            g["rows"].sort(key=lambda a: self.ROLE_ORDER.get(a.get("role"), 3))
            if not current_only or any(a["system"] == self.system for a in g["rows"]):
                out.append(g)
        return out

    @staticmethod
    def clean_missions(missions):
        """Drop saved missions that cannot be real any more: entries from before v1.0 (no accepted time:
        nobody can tell whether they are still open) and ones that expired more than a day ago."""
        now = datetime.now(timezone.utc)
        keep = {}
        for k, m in (missions or {}).items():
            if not isinstance(m, dict) or not m.get("accepted"):
                continue
            exp = parse_ts(m["expiry"]) if m.get("expiry") else None
            if exp and exp < now - timedelta(days=1):
                continue
            keep[k] = m
        return keep

    def forget_open_missions(self):
        n = len(self.missions)
        self.missions = {}
        self.dirty = True
        return n

    def open_missions(self):
        """One row per faction an open mission will move, with its effect under the CURRENT state.

        origin = the issuer in the system you took it (known now); target = the faction a violent mission
        hits (known now); dest = the receiving faction (the game only names it when you hand in: shown as '?')."""
        now = datetime.now(timezone.utc)
        rows = []
        for mid, m in self.missions.items():
            name = m.get("name", "")
            cat = "mission_violent" if any(k in name.lower() for k in VIOLENT_KEYS) else "mission_peaceful"
            exp = parse_ts(m["expiry"]) if m.get("expiry") else None
            base = {"mid": mid, "label": mission_label(name), "name": name, "reward": m.get("reward") or 0,
                    "expiry": exp, "expired": bool(exp and exp < now), "influence": m.get("influence") or "",
                    "accepted": parse_ts(m["accepted"]) if m.get("accepted") else None, "cat": cat}
            origin, osys = m.get("faction"), m.get("origin_system")
            if origin and osys:
                rows.append(dict(base, role="origin", system=osys, faction=origin, **self._impact(osys, origin, cat, 1)))
            tf = m.get("target_faction")
            if tf:
                rows.append(dict(base, role="target", system=m.get("dest_system") or osys, faction=tf,
                                 **self._impact(m.get("dest_system") or osys, tf, cat, -1)))
            dsys = m.get("dest_system")
            if dsys and dsys != osys and not tf:
                rows.append(dict(base, role="dest", system=dsys, faction="?", ours=False, effect=None,
                                 verdict="unknown", state="named at hand-in", known=False))
        order = {"origin": 0, "dest": 1, "target": 2}
        rows.sort(key=lambda r: (r["expired"], r["expiry"] or datetime.max.replace(tzinfo=timezone.utc),
                                 r["mid"], order[r["role"]]))
        return rows

    def _impact(self, system, faction, cat, raw):
        """Effect of one more mission of this kind on `faction` in `system` under its current state."""
        known = system in self.latest
        states = self.effective_states(system, faction)
        rule, st = self.lookup_rule(states, cat)
        effect = max(-1, min(1, raw * rule))
        return {"ours": self.is_ours(system, faction), "effect": effect, "known": known,
                "verdict": "helping" if effect > 0 else "hurting" if effect < 0 else "no effect",
                "state": st if st != "none" else ("no special state" if known else "state unknown")}

    def mission_summary(self, rows=None):
        """Counts over open-mission rows that touch your faction."""
        rows = self.open_missions() if rows is None else rows
        mine = [r for r in rows if r["ours"] and not r["expired"]]
        return {"open": len({r["mid"] for r in rows if not r["expired"]}), "expired": len({r["mid"] for r in rows if r["expired"]}),
                "help": sum(r["effect"] > 0 for r in mine), "wasted": sum(r["effect"] == 0 for r in mine),
                "hurt": sum(r["effect"] < 0 for r in mine),
                "reward": sum({r["mid"]: r["reward"] for r in rows if not r["expired"]}.values())}

    def snaps_in_range(self, system, days):
        snaps = self.snaps.get(system, [])
        if days:
            cutoff = datetime.now(timezone.utc) - timedelta(days=days)
            snaps = [x for x in snaps if parse_ts(x["t"]) >= cutoff]
        return snaps

    @staticmethod
    def pending_text(f):
        pend = [x[0] if isinstance(x, (list, tuple)) else x for x in (f.get("pending_t") or f.get("pending", []))]
        rec = ["~" + (x[0] if isinstance(x, (list, tuple)) else x)
               for x in (f.get("recovering_t") or f.get("recovering", []))]
        return " ".join(p for p in pend + rec if p and p != "~")

    def faction_rows(self, system):
        """One dict per faction in the system, used by the panel and the Overview tab."""
        latest = self.latest.get(system)
        if not latest:
            return [], "no data"
        deltas, basis = self.deltas(system)
        cur, prev = self.impacts(system, "tick"), self.impacts(system, "prev")
        last_change = self.tick_change(system, 0)
        squads = self.settings.get("squadron_map", {})
        kill_stats = self.cz_stats(system, "tick")
        sides = set()
        for c in latest.get("conflicts", []):
            if c["status"] == "active":
                sides |= {(c["f1"]["name"], c["f2"]["name"]), (c["f2"]["name"], c["f1"]["name"])}
        retreat = float(self.settings.get("retreat_below", 2.5))
        expand = float(self.settings.get("expansion_above", 75.0))
        margin = float(self.settings.get("risk_margin", 3.0))
        rows = []
        for f in sorted(latest["factions"], key=lambda x: -x["inf"]):
            n, inf = f["name"], f["inf"] * 100
            c, p = cur.get(n), prev.get(n)
            verdict = "-" if not c else "helping" if c["net"] > 0 else "hurting" if c["net"] < 0 else "no effect"
            d = deltas.get(n)
            kills = sum(v[0] for (aw, vi), v in kill_stats.items() if aw == n)
            kills_counted = sum(v[0] for (aw, vi), v in kill_stats.items() if aw == n and (aw, vi) in sides
                                and self.lookup_rule(self.effective_states(system, n), "cz_kill")[0] > 0)
            if verdict == "-" and kills:  # conflict zone work is effort too, even with no logged actions
                verdict = "helping" if kills_counted else "no effect"
            trend = self.faction_trend(system, n)
            slope = trend or 0
            states = self.effective_states(system, n)
            risk = None
            kind, native = self.faction_flags(system, n)
            # Native factions can never retreat from their home system; if we cannot tell, do not cry wolf.
            maybe_native = native or (kind == "?" and is_native_name(system, n))
            line_applies = not maybe_native and len(latest["factions"]) > 3  # no retreat from 3 or fewer factions
            if "retreat" in states and not maybe_native:
                risk = "in retreat"
            elif line_applies and inf < retreat:
                risk = f"below the retreat line ({retreat:g}%)"
            elif line_applies and inf < retreat + margin and slope < -0.1:
                risk = f"near the retreat line ({retreat:g}%) and falling"
            elif inf >= expand:
                risk = f"above the expansion line ({expand:g}%)"
            elif inf >= expand - margin and slope > 0.1:
                risk = f"near the expansion line ({expand:g}%) and rising"
            lc = last_change.get(n)
            rows.append({"name": n, "kind": kind, "native": native, "inf": inf, "delta": d, "trend": trend,
                         "states": ", ".join(states) or f["state"], "pending": self.pending_text(f),
                         "squad": squads.get(n, ""), "ours": self.is_ours(system, n),
                         "verdict": verdict, "risk": risk, "kills": kills, "kills_counted": kills_counted,
                         "warn": bool(p and p["net"] > 0 and lc is not None and lc < -0.05)})
        return rows, basis

    # ---------- my faction across systems (from your own snapshots) ----------
    # ---------- EDMC main-window panel (kept tiny; details live in the window) ----------
    def build_ui(self, parent):
        self.frame = tk.Frame(parent)
        self.frame.columnconfigure(0, weight=1)
        self.header = tk.Label(self.frame, text=PLUGIN_NAME, anchor="w")
        self.header.grid(row=0, column=0, sticky="w")
        self.open_btn = tk.Label(self.frame, text="[open]", cursor="hand2")
        self.open_btn.grid(row=0, column=1, sticky="e", padx=(8, 0))
        self.open_btn.bind("<Button-1>", lambda e: self.open_window())
        self.body = tk.Label(self.frame, text="Jump to a system to start tracking.",
                             justify="left", anchor="w")
        self.body.grid(row=1, column=0, columnspan=2, sticky="w")
        self.frame.after(UI_REFRESH_MS, self._poll)
        if not self.settings.get("backfill_done"):
            self.frame.after(1500, self.start_backfill)  # one-time import of recent journals
        self.refresh()
        return self.frame

    def open_window(self, tab=None):
        saved = (self.settings.get("window") or {}).get("tab")
        if self.window and self.window.alive():
            self.window.win.lift()
            if tab:
                self.window.show(tab)
            return
        self.window = BGSWindow(self, self.frame, tab or saved or "OVERVIEW")

    def reopen_window(self):
        if self.window and self.window.alive():
            tab = self.window.active
            self.window.close()
            self.open_window(tab)

    def reload(self):
        self.load_config()
        self.refresh()
        if self.window:
            self.window.say("Rules and settings reloaded.")

    def _poll(self):
        try:
            self.refresh()
            self.frame.after(UI_REFRESH_MS, self._poll)
        except tk.TclError:
            pass

    def refresh(self):
        try:
            self.maybe_save()
        except Exception:
            logger.exception("autosave failed")
        if not self.replaying and time.time() - self._last_backup_check > 3600:
            self._last_backup_check = time.time()  # EDMC can stay open for days: check hourly, not only at startup
            self.auto_backup()
        self.note_tick()
        if not self.replaying:
            self.drain_history()
            self.drain_kinds()
            self.maybe_fetch_kinds(self.system)
        try:
            if self.body:
                self._refresh_panel()
            if self.window:
                self.window.refresh()
        except Exception:
            self.note_error("refresh failed")

    def _refresh_panel(self):
        tick = f"tick {ago(self.tick_dt)}" if self.tick_dt else "tick ?"
        self.header.config(text="Undertow · importing journals…" if self.replaying
                           else f"Undertow · {self.system or '-'} · {tick}")
        rows, _ = self.faction_rows(self.system)
        if not rows:
            self.body.config(text="No faction data for this system.")
            return
        glyph = {"helping": "▲", "hurting": "▼", "no effect": "•", "-": " "}
        ordered = [r for r in rows if r["ours"]] + [r for r in rows if not r["ours"]]
        lines = []
        for r in ordered[:5]:
            mark = kind_mark(r["kind"], r["native"])
            name = (r["name"] if len(r["name"]) + len(mark) <= 22 else r["name"][:21 - len(mark)] + "…") + mark
            d = f"{r['delta']:+.1f}" if r["delta"] is not None else "-"
            lines.append(f"{'★' if r['ours'] else ' '} {name}  {r['inf']:.1f}%  {d}  "
                         f"{glyph[r['verdict']]}{'⚔' if r['kills_counted'] else ''}"
                         f"{'⚠' if r['warn'] else ''}{'‼' if r['risk'] else ''}")
        if len(ordered) > 5:
            lines.append(f"  +{len(ordered) - 5} more in the window")
        self.body.config(text="\n".join(lines))

    # ---------- journal import (backfill) ----------
    STASH_KEYS = ("snaps", "latest", "conflict_hist", "actions", "missions", "addr_names",
                  "system", "station_faction", "tick_dt", "cmdr", "cz_events")
    EVENT_RE = re.compile(r'"event":\s*"(\w+)"')

    def journal_dir(self):
        cands = [self.settings.get("journal_dir") or ""]
        try:
            from config import config
            getter = getattr(config, "get_str", None) or config.get
            cands.append(getter("journaldir") or "")
            for attr in ("default_journal_dir_path", "default_journal_dir"):
                cands.append(str(getattr(config, attr, "") or ""))
        except Exception:
            pass
        home = os.path.expanduser("~")
        cands += [os.path.join(home, "Saved Games", "Frontier Developments", "Elite Dangerous"),
                  os.path.join(home, "Library", "Application Support", "Frontier Developments", "Elite Dangerous")]
        for c in cands:
            if c and os.path.isdir(c):
                return c
        return None

    def _after(self, ms, fn):
        if self.frame:
            try:
                self.frame.after(ms, fn)
                return
            except tk.TclError:
                pass
        fn()

    def earliest_record(self):
        """Oldest timestamp already recorded from the journal (imported history is ignored)."""
        times = [parse_ts(a["t"]) for a in self.actions]
        times += [parse_ts(x["t"]) for sn in self.snaps.values() for x in sn if not x.get("src")]
        times += [parse_ts(e["t"]) for h in self.conflict_hist.values() for e in h]
        times += [parse_ts(e[0]) for e in self.cz_events]
        return min(times) if times else None

    def start_backfill(self, manual=False, fill_gaps=False):
        """Import recent journal files.

        Default: only events older than your earliest recorded data are added (history before you installed).
        fill_gaps=True: read the whole window and add whatever is missing from your action log and kill bonds
        (for example after a bug fix), without touching snapshots or conflict history."""
        if self.replaying:
            return
        self._bf_fill = fill_gaps
        try:
            days = max(1, min(60, int(self.settings.get("backfill_days", 7) or 7)))
        except (TypeError, ValueError):
            days = 7
        folder = self.journal_dir()
        bf = {"status": "starting", "days": days, "dir": folder, "files": 0, "events": 0,
              "actions": 0, "snaps": 0, "kills": 0, "t": None, "error": None,
              "mode": "gaps" if fill_gaps else "older"}
        self.diag["backfill"] = bf
        if not folder:
            bf.update(status="FAILED", error="journal folder not found: set journal_dir in settings.json")
            return
        self.replaying, self.live_buffer = True, []
        self._bf_entries, self._bf_ready, self._bf_error = [], False, None
        cutoff = None if fill_gaps else self.earliest_record()
        bf["status"] = "reading journals"
        if self.frame:
            threading.Thread(target=self._backfill_read, args=(folder, days, cutoff), daemon=True,
                             name="UndertowImport").start()
            self._after(250, self._backfill_poll)
        else:
            self._backfill_read(folder, days, cutoff)
            self._backfill_begin()

    def _backfill_read(self, folder, days, cutoff):
        bf = self.diag["backfill"]
        try:
            start = datetime.now(timezone.utc) - timedelta(days=days, hours=12)
            files = sorted(f for f in os.listdir(folder) if f.startswith("Journal") and f.endswith(".log")
                           and os.path.getmtime(os.path.join(folder, f)) >= start.timestamp() - 86400)
            found = []
            for name in files:
                with open(os.path.join(folder, name), encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        m = self.EVENT_RE.search(line)
                        if not m or m.group(1) not in RELEVANT_EVENTS:
                            continue
                        try:
                            e = json.loads(line)
                            ts = parse_ts(e["timestamp"])
                        except Exception:
                            continue
                        if ts < start or (cutoff and ts >= cutoff):
                            continue
                        found.append((ts, e))
            found.sort(key=lambda p: p[0])
            self._bf_entries = [e for _, e in found]
            bf.update(files=len(files), events=len(found))
        except Exception as e:
            self._bf_error = f"{type(e).__name__}: {e}"
            logger.exception("journal import: read failed")
        self._bf_ready = True

    def _backfill_poll(self):
        if self._bf_ready:
            self._backfill_begin()
        else:
            self._after(250, self._backfill_poll)

    def _backfill_begin(self):
        bf = self.diag["backfill"]
        if self._bf_error:
            bf.update(status="FAILED", error=self._bf_error)
            self.replaying = False
            self._flush_live_buffer()
            return
        # Replay into a scratch copy of the state, then merge. Live events wait in live_buffer.
        self._stash = {k: getattr(self, k) for k in self.STASH_KEYS}
        known_addr = dict(self.addr_names)
        self.snaps, self.latest, self.conflict_hist = {}, {}, {}
        self.actions, self.missions, self.addr_names = [], {}, known_addr
        self.cz_events = []
        self.system = self.station_faction = self.tick_dt = None
        self._bf_pos = 0
        bf["status"] = "importing 0%"
        self._backfill_step()

    def _backfill_step(self):
        entries, n = self._bf_entries, len(self._bf_entries)
        end = min(self._bf_pos + 400, n)
        for e in entries[self._bf_pos:end]:
            try:
                self._on_journal(e, None, None, replay=True)
            except Exception:
                self.note_error("journal import: event failed")
        self._bf_pos = end
        if end < n:
            self.diag["backfill"]["status"] = f"importing {end * 100 // n}%"
            self._after(5, self._backfill_step)
        else:
            self._backfill_finish()

    def _backfill_finish(self):
        bf, st = self.diag["backfill"], self._stash
        replay_system, replay_station, replay_cmdr = self.system, self.station_faction, self.cmdr
        fresh_tick = self.tick_dt  # the tick thread may have found a newer tick meanwhile
        added_actions = added_snaps = added_kills = 0
        fill = self._bf_fill
        error = None
        try:
            for name, new in ({} if fill else self.snaps).items():
                old = st["snaps"].setdefault(name, [])
                known = {parse_ts(x["t"]) for x in old}
                add = [x for x in new if parse_ts(x["t"]) not in known]
                added_snaps += len(add)
                old.extend(add)
                old.sort(key=lambda x: parse_ts(x["t"]))
                del old[:-MAX_SNAPSHOTS]
            for name, lat in ({} if fill else self.latest).items():
                cur = st["latest"].get(name)
                if not cur or parse_ts(lat["t"]) > parse_ts(cur["t"]):
                    st["latest"][name] = lat
            for name, new in ({} if fill else self.conflict_hist).items():
                old = st["conflict_hist"].setdefault(name, [])
                known = {parse_ts(x["t"]) for x in old}
                old.extend(x for x in new if parse_ts(x["t"]) not in known)
                old.sort(key=lambda x: parse_ts(x["t"]))
                del old[:-MAX_SNAPSHOTS]
            keys = {action_key(a) for a in st["actions"]}
            add = [a for a in self.actions if action_key(a) not in keys]
            added_actions = len(add)
            st["actions"].extend(add)
            st["actions"].sort(key=lambda a: parse_ts(a["t"]))
            have = Counter(tuple(e) for e in st["cz_events"])
            for e in self.cz_events:  # multiset merge: identical kills in one second are separate kills
                if have[tuple(e)] > 0:
                    have[tuple(e)] -= 1
                else:
                    st["cz_events"].append(e)
                    added_kills += 1
            st["cz_events"].sort(key=lambda e: parse_ts(e[0]))
            del st["cz_events"][:-5000]
            for k, v in self.missions.items():
                st["missions"].setdefault(k, v)
            st["addr_names"].update(self.addr_names)
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
            logger.exception("journal import: merge failed")
        for k, v in st.items():
            setattr(self, k, v)
        if st["system"] is None:
            self.system, self.station_faction = replay_system, replay_station
        self.cmdr = st["cmdr"] or replay_cmdr
        if fresh_tick and (not self.tick_dt or fresh_tick > self.tick_dt):
            self.tick_dt = fresh_tick
        self.replaying, self._stash = False, None
        if error:
            bf.update(status="FAILED", error=error)
        else:
            if fill:
                note = "done (gaps filled)" if bf["events"] else "done: no events in that window"
            else:
                note = "done" if bf["events"] else "done: nothing older than your existing data"
            bf.update(status=note, t=datetime.now(timezone.utc), actions=added_actions, snaps=added_snaps,
                      kills=added_kills)
            if not self.settings.get("backfill_done"):
                self.settings["backfill_done"] = True
                self.save_settings()
        self._flush_live_buffer()
        self.dirty = True
        try:
            self.save()
        except Exception:
            self.note_error("autosave failed")
        self.refresh()

    def _flush_live_buffer(self):
        buf, self.live_buffer = self.live_buffer, []
        for entry, system, cmdr in buf:
            try:
                handled = self._on_journal(entry, system, cmdr)
                self.recent_events.append((datetime.now(timezone.utc), entry.get("event"), handled))
            except Exception:
                self.note_error("live event failed")

    def _bf_restore_only(self):
        for k, v in (self._stash or {}).items():
            setattr(self, k, v)
        self.replaying, self._stash = False, None
        if self.diag.get("backfill"):
            self.diag["backfill"]["status"] = "interrupted"

    # ---------- diagnostics ----------
    def diagnostic_report(self):
        """(rows of (check, status, detail), notes of (text, tag)) for the DIAGNOSTICS tab and copy."""
        now = datetime.now(timezone.utc)
        rows, notes = [], []
        nsnap = sum(len(v) for v in self.snaps.values())
        rows.append(("Plugin", "OK", f"v{VERSION}; {len(self.snaps)} systems, {nsnap} snapshots, "
                                       f"{len(self.actions)} actions"))
        for label in ("latest", "history"):
            i = self.diag["tick"].get(label)
            if not i:
                rows.append((f"Tick: tick.edcd.io ({label})", "-", "not checked yet"))
            else:
                rows.append((f"Tick: tick.edcd.io ({label})", "…" if not i["msg"] else "OK" if i["ok"] else "FAIL",
                             f"{i['msg'] or 'checking'} · {ago(i['t'])}"))
        rows.append(("Current tick", "OK" if self.tick_dt else "WARN",
                     f"{self.tick_dt:%Y-%m-%d %H:%M}Z ({ago(self.tick_dt)})" if self.tick_dt
                     else "unknown: changes fall back to 'vs previous snapshot'"))
        key = self.settings.get("eddb2_key", "").strip()
        if not key:
            rows.append(("eddb2 history", "-", "off: add your API key in the EDMC settings to enable it"))
        elif key == self._hist_bad_key:
            rows.append(("eddb2 history", "FAIL", "eddb2 rejected the API key: check it in the EDMC settings"))
        elif time.time() < self._hist_pause_until:
            resume = datetime.fromtimestamp(self._hist_pause_until).strftime("%H:%M")
            rows.append(("eddb2 history", "WARN", f"paused until {resume}; everything else works without it"))
        elif not self.diag["history"]:
            rows.append(("eddb2 history", "-", "no system fetched yet this session"))
        for system, i in list(self.diag["history"].items()):
            status = "…" if not i["msg"] else "OK" if i["ok"] else "WARN" if i.get("soft") else "FAIL"
            rows.append((f"eddb2: {system}", status, f"{i['msg'] or 'asking…'}; {i['added']} new · {ago(i['t'])}"))
        k = self.diag.get("kinds")
        if not self.settings.get("use_edsm", True):
            rows.append(("Faction types (EDSM)", "-", "disabled in settings (overrides in settings.json still apply)"))
        elif time.time() < self._edsm_pause_until:
            resume = datetime.fromtimestamp(self._edsm_pause_until).strftime("%H:%M")
            rows.append(("Faction types (EDSM)", "WARN", f"paused until {resume} after repeated failures"))
        elif not k:
            rows.append(("Faction types (EDSM)", "-", f"no lookup yet this session; {len(self.kinds)} factions known"))
        else:
            status = "…" if not k["msg"] else "OK" if k["ok"] else "WARN" if k["msg"].startswith("no factions") else "FAIL"
            rows.append(("Faction types (EDSM)", status, f"{k['msg']} · {ago(k['t'])}; {len(self.kinds)} factions known"))
        known = len(self.tick_bounds())
        rows.append(("Tick history", "OK" if known >= 2 else "WARN",
                     f"{known} ticks known" + ("" if known >= 2 else "; builds as ticks pass or when the tick list loads")))
        rows.append(("Conflict zone kills", "-", f"{len(self.cz_events)} kill bonds logged"))
        if self.voucher_stats:
            parts = [f"{k} {done}/{seen}" for k, (seen, done) in sorted(self.voucher_stats.items())]
            missed = {k: seen - done for k, (seen, done) in self.voucher_stats.items()
                      if k in ("bounty", "CombatBond") and seen > done}
            rows.append(("Vouchers redeemed", "WARN" if missed else "OK",
                         "logged/seen: " + ", ".join(parts)
                         + ("; some had no faction (legal contact or broker) or an unreadable format" if missed else "")))
        else:
            rows.append(("Vouchers redeemed", "-", "none redeemed yet this session"))
        folder = self.journal_dir()
        rows.append(("Journal folder", "OK" if folder else "FAIL", folder or "not found: set journal_dir in settings.json"))
        bf = self.diag["backfill"]
        if not bf:
            rows.append(("Journal import", "-", "has not run" if self.settings.get("backfill_done")
                         else "runs once when the panel first loads"))
        else:
            status = "OK" if bf["status"].startswith("done") else "FAIL" if bf["status"] == "FAILED" else "…"
            detail = (f"{bf['status']}; ~{bf['days']} days, {bf['files']} files, {bf['events']} events "
                      f"-> {bf['actions']} actions, {bf['snaps']} snapshots"
                      + (f", {bf['kills']} kills" if bf.get("kills") else ""))
            rows.append(("Journal import", status, detail + (f"; {bf['error']}" if bf["error"] else "")))
        meta = self.rules_meta()
        if self.diag.get("rules_error"):
            rows.append(("Ruleset", "FAIL", f"rules.json invalid ({self.diag['rules_error']}); using defaults"))
        else:
            rows.append(("Ruleset", "OK" if meta.get("last_verified") else "WARN",
                         f"{meta.get('name', 'unnamed')} v{meta.get('version', 1)}; "
                         + (f"verified {meta['last_verified']}" if meta.get("last_verified")
                            else "never marked as verified (community figures, check them)")))
        load_note = self.diag.get("load")
        bad = self.data_locked or (load_note or "").startswith("data.json unreadable")
        rows.append(("Data file", "FAIL" if bad else "OK",
                     f"schema {SCHEMA_VERSION}" + (f"; {load_note}" if load_note else "")
                     + (f"; {self.diag['prune']}" if self.diag.get("prune") else "")))
        backups = self.list_backups()
        rows.append(("Backups", "OK" if backups else "WARN",
                     f"{len(backups)} in {BACKUP_DIR}/, newest {backups[0][0]} ({ago(backups[0][2])})" if backups
                     else "none yet: a rolling backup is made once a day"))
        sv = self.diag["save"]
        rows.append(("Saving", "-" if not sv else "OK" if sv["ok"] else "FAIL",
                     "nothing saved yet this session" if not sv else f"{sv['msg']} · {ago(sv['t'])}"))
        if self.recent_events:
            t, name, _ = self.recent_events[-1]
            rows.append(("Live journal events", "OK", f"{len(self.recent_events)} recent; last: {name} {ago(t)}"))
        else:
            rows.append(("Live journal events", "WARN", "none received yet this session: do something in game, "
                                                         "and check EDMC is reading your journals"))
        notes.append((f"Data file: {self.data_path}", "dim"))
        if self.recent_events:
            notes.append(("", None))
            notes.append(("Recent journal events (newest first):", "white"))
            for t, name, handled in list(self.recent_events)[::-1][:10]:
                notes.append((f"  {t:%H:%M:%S}  {name}  ({'tracked' if handled else 'ignored'})", "dim"))
        if self.diag.get("kinds_raw"):
            notes.append(("", None))
            notes.append(("Last EDSM response, first 200 characters:", "white"))
            notes.append(("  " + self.diag["kinds_raw"][:200].replace("\n", " "), "dim"))
        if self.diag["raw"]:
            notes.append(("", None))
            notes.append(("Last eddb2 response, first 200 characters:", "white"))
            notes.append(("  " + self.diag["raw"][:200].replace("\n", " "), "dim"))
        if self.errors:
            notes.append(("", None))
            notes.append(("Recent errors:", "hurt"))
            for t, msg in list(self.errors)[::-1][:5]:
                notes.append((f"  {t:%H:%M:%S}  {msg[:110]}", "dim"))
        return rows, notes

    def diagnostic_text(self):
        rows, notes = self.diagnostic_report()
        lines = [f"Undertow v{VERSION} diagnostics ({datetime.now(timezone.utc):%Y-%m-%d %H:%M}Z)"]
        lines += [f"{c:<26} {st:<5} {d}" for c, st, d in rows]
        lines += [t for t, _ in notes]
        return "\n".join(lines)

    # ---------- faction types: player / native / npc ----------
    def home_match(self, system, name):
        home = (self.settings.get("faction_homes") or {}).get(name)
        return bool(home) and home.strip().lower() == (system or "").strip().lower()

    def faction_kind(self, system, name):
        """'player', 'native', 'npc' or '?' (not looked up).

        native = the faction was established in this system (Inara's definition) and can never retreat from it.
        player: EDSM says so, your own squadron's faction, or your override in settings.json (faction_types).
        native: its home system (settings.json: faction_homes), or for an NPC the community rule of thumb that
                generated names contain the home system's name.
        npc: any other NPC faction, including ones that expanded in."""
        forced = (self.settings.get("faction_types") or {}).get(name)
        info = self.kinds.get(name)
        if forced in ("player", "npc"):
            base = forced
        elif any(f["name"] == name and f.get("squadron") for f in self.latest.get(system, {}).get("factions", [])):
            base = "player"
        elif info:
            base = "player" if info.get("player") else "npc"
        else:
            base = None
        if base == "player":
            return "player"
        if self.home_match(system, name):
            return "native"
        if base is None:
            return "?"
        homes = self.settings.get("faction_homes") or {}
        if name in homes:
            return "npc"  # you told us its home is elsewhere
        return "native" if is_native_name(system, name) else "npc"

    def faction_flags(self, system, name):
        """(kind, native): native is also True for a player faction sitting in its home system."""
        kind = self.faction_kind(system, name)
        return kind, kind == "native" or self.home_match(system, name)

    def maybe_fetch_kinds(self, system):
        if not system or not self.settings.get("use_edsm", True) or time.time() < self._edsm_pause_until:
            return
        latest = self.latest.get(system)
        if not latest:
            return
        cutoff = datetime.now(timezone.utc) - timedelta(days=KINDS_REFRESH_DAYS)

        def fresh(n):
            try:
                return parse_ts(self.kinds[n]["t"]) > cutoff
            except Exception:
                return False
        if all(fresh(f["name"]) for f in latest["factions"]):
            return
        if time.time() - self._kinds_fetched.get(system, 0) < 3600:
            return
        self._kinds_fetched[system] = time.time()
        threading.Thread(target=self._fetch_kinds, args=(system,), daemon=True, name="UndertowKinds").start()

    def _fetch_kinds(self, system):
        info = {"t": datetime.now(timezone.utc), "ok": False, "msg": "", "system": system, "n": 0}
        self.diag["kinds"] = info
        try:
            with urlopen(Request(EDSM_FACTIONS_URL.format(quote(system)), headers={"User-Agent": UA}), timeout=15) as r:
                raw = r.read().decode("utf-8", "replace")
            self.diag["kinds_raw"] = raw[:300]
            data = json.loads(raw)
            found = {}
            if isinstance(data, dict):
                for f in data.get("factions") or []:
                    if isinstance(f, dict) and f.get("name") and "isPlayer" in f:
                        found[f["name"]] = bool(f["isPlayer"])
            info.update(n=len(found), ok=bool(found),
                        msg=f"{len(found)} faction(s) for {system}" if found
                        else f"no factions in the response ({system} unknown to EDSM?)")
            self._kinds_queue.put(found)
            self._edsm_fails = self._edsm_level = 0
        except Exception as e:
            info["msg"] = f"{type(e).__name__}: {e}"
            logger.debug("EDSM lookup failed for %s: %s", system, e)
            self._edsm_fails += 1
            if self._edsm_fails >= MAX_FAILS:
                self._edsm_pause_until = time.time() + min(PAUSE_SECONDS * 2 ** self._edsm_level, 86400)
                self._edsm_level += 1
                self._edsm_fails = 0

    def drain_kinds(self):
        """Merge EDSM answers on the main thread (the worker never touches state)."""
        while True:
            try:
                found = self._kinds_queue.get_nowait()
            except queue.Empty:
                return
            stamp = datetime.now(timezone.utc).isoformat()
            for name, is_player in found.items():
                self.kinds[name] = {"player": is_player, "t": stamp}
            if found:
                self.dirty = True
            while len(self.kinds) > 5000:
                self.kinds.pop(next(iter(self.kinds)))

    # ---------- eddb2 history (fed by EDDN) ----------
    def address_of(self, system):
        return next((a for a, n in self.addr_names.items() if n == system and str(a).isdigit()), None)

    def maybe_fetch_history(self, system):
        key = self.settings.get("eddb2_key", "").strip()
        if not system or not key or key == self._hist_bad_key:
            return
        addr = self.address_of(system)
        if addr is None or time.time() < self._hist_pause_until:
            return
        if time.time() - self._hist_fetched.get(system, 0) < HISTORY_REFETCH_SECONDS:
            return
        self._hist_fetched[system] = time.time()
        threading.Thread(target=self._fetch_history, args=(system, addr, key), daemon=True,
                         name="UndertowHistory").start()

    def _fetch_history(self, system, addr, key):
        """Current factions of the system, then each one's daily influence there. Worker thread."""
        info = {"t": datetime.now(timezone.utc), "ok": False, "soft": False, "msg": "", "added": 0}
        self.diag["history"][system] = info
        while len(self.diag["history"]) > 8:
            self.diag["history"].pop(next(iter(self.diag["history"])), None)
        try:
            raw = eddb2_get(f"/systems/{int(addr)}", key)
            self.diag["raw"] = raw[:400]
            facs = [f for f in (json.loads(raw).get("factions") or [])
                    if isinstance(f, dict) and isinstance(f.get("id"), int) and f.get("name")]
            days = {}
            for f in facs[:EDDB2_MAX_FACTIONS]:
                if self._stop.wait(EDDB2_REQUEST_GAP):
                    return
                raw = eddb2_get(f"/factions/{f['id']}/influence?system_id64={int(addr)}&days={EDDB2_DAYS}", key)
                self.diag["raw"] = raw[:400]
                items = json.loads(raw)
                if isinstance(items, dict):
                    items = items.get("data") or items.get("items") or []
                for it in items:
                    if (isinstance(it, dict) and isinstance(it.get("day"), str)
                            and isinstance(it.get("influence"), (int, float))
                            and str(it.get("system_id64", addr)) == str(addr)):
                        days.setdefault(it["day"][:10], {})[f["name"]] = it["influence"]
            info.update(ok=bool(days), soft=not days,
                        msg=f"{len(days)} days of history" if days else "answered, but no usable history")
            self._hist_queue.put((system, days))
            self._hist_fails = self._hist_level = 0
        except Exception as e:
            self._history_failed(system, info, e, key)

    def _history_failed(self, system, info, e, key):
        code = getattr(e, "code", None)
        info["msg"] = f"{type(e).__name__}: {e}"
        logger.debug("History fetch failed for %s: %s", system, e)
        if code in (401, 403):
            self._hist_bad_key = key
            info["msg"] = f"API key rejected (HTTP {code})"
        elif code == 404:
            info.update(soft=True, msg="eddb2 does not know this system or faction yet")
        elif code == 429:
            try:
                wait = int(e.headers.get("Retry-After", 60))
            except (AttributeError, TypeError, ValueError):
                wait = 60
            self._hist_pause_until = time.time() + max(1, min(wait, 86400))
        else:
            self._hist_fails += 1
            if self._hist_fails >= MAX_FAILS:  # 1 h, then 2 h, 4 h ... up to a day while it keeps failing
                self._hist_pause_until = time.time() + min(PAUSE_SECONDS * 2 ** self._hist_level, 86400)
                self._hist_level += 1
                self._hist_fails = 0

    def drain_history(self):
        """Merge fetched history on the main thread (the worker never touches state).

        A daily value is filed at the END of its day, so it is never taken as the state before a tick that
        happened that day. Days you observed yourself, and the unfinished current day, are left alone."""
        while True:
            try:
                system, days = self._hist_queue.get_nowait()
            except queue.Empty:
                return
            latest = self.latest.get(system)
            if not latest:
                continue
            names = {f["name"].lower(): f["name"] for f in latest["factions"]}
            snaps = self.snaps.setdefault(system, [])
            taken = {parse_ts(x["t"]).date() for x in snaps}
            today = datetime.now(timezone.utc).date()
            added = 0
            for day, inf in days.items():
                try:
                    dt = datetime.fromisoformat(day).replace(hour=23, minute=59, second=59, tzinfo=timezone.utc)
                except ValueError:
                    continue
                inf = {names[n.lower()]: v for n, v in inf.items() if n.lower() in names}
                if dt.date() >= today or dt.date() in taken or len(inf) < max(1, len(names) - 1):
                    continue
                snaps.append({"t": dt.isoformat(), "inf": inf, "states": {}, "src": "eddb2"})
                added += 1
            info = self.diag["history"].get(system)
            if info:
                info["added"] = added
            if added:
                snaps.sort(key=lambda x: parse_ts(x["t"]))
                del snaps[:-MAX_SNAPSHOTS]
                self.dirty = True

    # ---------- settings screen ----------
    def build_prefs(self, parent):
        frame = nb.Frame(parent)
        frame.columnconfigure(1, weight=1)
        nb.Label(frame, text="Undertow").grid(row=0, column=0, columnspan=2, sticky="w", padx=5, pady=3)
        nb.Label(frame, text="Tracked factions (comma separated)").grid(row=1, column=0, sticky="w", padx=5)
        self._tracked_var = tk.StringVar(value=", ".join(self.settings.get("tracked_factions", [])))
        entry_cls = getattr(nb, "EntryMenu", None) or nb.Entry  # nb.Entry is deprecated in EDMC 5.11+
        entry_cls(frame, textvariable=self._tracked_var).grid(row=1, column=1, sticky="ew", padx=5)
        nb.Label(frame, text="Squadron map (one per line: Faction=TAG)").grid(
            row=2, column=0, columnspan=2, sticky="w", padx=5, pady=(8, 0))
        self._squad_text = tk.Text(frame, height=6, width=50)
        self._squad_text.insert("1.0", "\n".join(
            f"{k}={v}" for k, v in self.settings.get("squadron_map", {}).items()))
        self._squad_text.grid(row=3, column=0, columnspan=2, sticky="ew", padx=5)
        nb.Label(frame, text="eddb2.io API key (optional: influence history)").grid(
            row=4, column=0, sticky="w", padx=5, pady=8)
        self._key_var = tk.StringVar(value=self.settings.get("eddb2_key", ""))
        entry_cls(frame, textvariable=self._key_var, show="*").grid(row=4, column=1, sticky="ew", padx=5)
        nb.Label(frame, text="Journal folder (blank = automatic)").grid(row=5, column=0, sticky="w", padx=5)
        self._jdir_var = tk.StringVar(value=self.settings.get("journal_dir", ""))
        entry_cls(frame, textvariable=self._jdir_var).grid(row=5, column=1, sticky="ew", padx=5)
        nb.Label(frame, text="Journal import: days to read (1-60)").grid(row=6, column=0, sticky="w", padx=5, pady=4)
        self._days_var = tk.StringVar(value=str(self.settings.get("backfill_days", 7)))
        entry_cls(frame, textvariable=self._days_var, width=6).grid(row=6, column=1, sticky="w", padx=5)
        self._pal_var = tk.IntVar(value=1 if self.settings.get("palette") == "colorblind" else 0)
        nb.Checkbutton(frame, text="Colour-blind-safe palette (blue / yellow instead of green / red)",
                       variable=self._pal_var).grid(row=7, column=0, columnspan=2, sticky="w", padx=5, pady=(8, 0))
        self._prune_var = tk.IntVar(value=1 if self.settings.get("auto_prune", True) else 0)
        nb.Checkbutton(frame, text="Auto-prune old systems and actions at startup (a backup is made first)",
                       variable=self._prune_var).grid(row=8, column=0, columnspan=2, sticky="w", padx=5)
        self._edsm_var = tk.IntVar(value=1 if self.settings.get("use_edsm", True) else 0)
        nb.Checkbutton(frame, text="Look up player factions on EDSM (sends the system name only)",
                       variable=self._edsm_var).grid(row=9, column=0, columnspan=2, sticky="w", padx=5)
        return frame

    def apply_prefs(self):
        tracked = [n.strip() for n in self._tracked_var.get().split(",") if n.strip()]
        squads = {}
        for line in self._squad_text.get("1.0", "end").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                if k.strip() and v.strip():
                    squads[k.strip()] = v.strip()
        try:
            days = max(1, min(60, int(self._days_var.get())))
        except ValueError:
            days = 7
        palette = "colorblind" if self._pal_var.get() else "default"
        palette_changed = palette != self.settings.get("palette", "default")
        self.settings.update({"tracked_factions": tracked, "squadron_map": squads,
                              "eddb2_key": self._key_var.get().strip(),
                              "journal_dir": self._jdir_var.get().strip(), "backfill_days": days,
                              "palette": palette, "auto_prune": bool(self._prune_var.get()),
                              "use_edsm": bool(self._edsm_var.get())})
        self.save_settings()
        self._hist_fetched.clear()
        self._hist_pause_until = 0.0
        self.maybe_fetch_history(self.system)  # a freshly entered key works straight away
        if palette_changed:
            apply_palette(palette)
            self.reopen_window()
        self.refresh()

    def stop(self):
        self._stop.set()
        if self.replaying and self._stash:
            self._bf_restore_only()  # never save the scratch copy
        try:
            self.save()
        except Exception:
            logger.exception("save failed")
        try:
            if self._tick_thread.is_alive():
                self._tick_thread.join(timeout=2)  # let an in-flight request finish before EDMC exits
        except Exception:
            pass


# =====================================================================
# Window UI (Elite-style: orange on black). Layout is identical on every tab:
#   [filters, left]            <- top bar
#   [content]
#   [actions, right-aligned]   <- bottom bar: COPY first, EXPORT last (far right)
# REFRESH is always top right. Plain tk widgets only, so EDMC's ttk theme is untouched.
# =====================================================================
C = {"bg": "#0a0a0a", "panel": "#161009", "line": "#3d2208", "orange": "#ff7100",
     "dim": "#a0612a", "text": "#ffb870", "white": "#ffe6c8",
     "help": "#4fe3a1", "none": "#8c8c8c", "hurt": "#ff5a4d"}
FONT = ("Consolas", 10)
FONT_B = ("Consolas", 10, "bold")
FONT_S = ("Consolas", 9)
PALETTE = ["#ff7100", "#4fc3f7", "#4fe3a1", "#ffd54f", "#ba68c8",
           "#ff5a4d", "#80cbc4", "#f48fb1", "#a1887f", "#cfd8dc"]
PALETTES = {  # (status colours, chart series). The words (helping / hurting ...) always accompany the colour.
    "default": ({"help": "#4fe3a1", "none": "#8c8c8c", "hurt": "#ff5a4d"},
                ["#ff7100", "#4fc3f7", "#4fe3a1", "#ffd54f", "#ba68c8", "#ff5a4d", "#80cbc4", "#f48fb1",
                 "#a1887f", "#cfd8dc"]),
    "colorblind": ({"help": "#56b4e9", "none": "#9a9a9a", "hurt": "#f0e442"},  # Okabe-Ito blue / yellow
                   ["#e69f00", "#56b4e9", "#009e73", "#f0e442", "#0072b2", "#d55e00", "#cc79a7", "#999999",
                    "#ffffff", "#88ccee"]),
}


def apply_palette(name):
    colors, series = PALETTES.get(name, PALETTES["default"])
    C.update(colors)
    PALETTE[:] = series


RANGE_LABELS = {"tick": "since last tick", "prev": "previous tick", "24h": "last 24h", "7d": "last 7 days", "all": "all time"}


class Btn(tk.Label):
    """Flat label-button (labels honour colours on every OS, unlike tk.Button on macOS)."""

    def __init__(self, parent, text, command):
        super().__init__(parent, text=text, font=FONT_B, fg=C["orange"], bg=C["panel"], padx=12, pady=3,
                         cursor="hand2", bd=0, highlightthickness=1, highlightbackground=C["line"])
        self.command, self.on = command, False
        self.bind("<Enter>", lambda e: self._paint(True))
        self.bind("<Leave>", lambda e: self._paint(False))
        self.bind("<Button-1>", lambda e: self.command())

    def _paint(self, hover):
        lit = self.on or hover
        self.config(bg=C["orange"] if lit else C["panel"], fg=C["bg"] if lit else C["orange"])

    def set_active(self, on):
        self.on = on
        self._paint(False)


class Segmented(tk.Frame):
    """A row of mutually exclusive buttons (range pickers)."""

    def __init__(self, parent, options, command, value):
        super().__init__(parent, bg=C["bg"])
        self.command, self.btns = command, {}
        for label, key in options:
            b = Btn(self, label, lambda k=key: self.select(k))
            b.pack(side="left", padx=(0, 4))
            self.btns[key] = b
        self.set(value)

    def select(self, key):
        self.set(key)
        self.command(key)

    def set(self, key):
        for k, b in self.btns.items():
            b.set_active(k == key)


class TabBtn(tk.Frame):
    def __init__(self, parent, text, command):
        super().__init__(parent, bg=C["bg"])
        self.lbl = tk.Label(self, text=text, font=FONT_B, fg=C["dim"], bg=C["bg"], padx=14, pady=5,
                            cursor="hand2")
        self.lbl.pack()
        self.line = tk.Frame(self, height=2, bg=C["bg"])
        self.line.pack(fill="x")
        for w in (self, self.lbl):
            w.bind("<Button-1>", lambda e: command())

    def set_active(self, on):
        self.lbl.config(fg=C["orange"] if on else C["dim"])
        self.line.config(bg=C["orange"] if on else C["bg"])


class Table(tk.Frame):
    """Monospace read-only table. Rows are lists of (text, colour_tag) cells.

    sortable=True: click a header to sort (again for descending, a third time to clear).
    on_click(row, column): called when a cell is clicked (used by the rules editor)."""

    def __init__(self, parent, sortable=False, on_click=None):
        super().__init__(parent, bg=C["bg"])
        self.cols, self.defaults, self.sortable, self.on_click, self.sort = [], [], sortable, on_click, None
        self._rows, self._notes, self._empty, self._shown, self._cw = [], (), "No data.", [], None
        self.head = tk.Label(self, bg=C["panel"], fg=C["dim"], font=FONT_B, anchor="w", padx=8, pady=3)
        self.head.pack(fill="x")
        self.text = tk.Text(self, bg=C["bg"], fg=C["text"], font=FONT, bd=0, highlightthickness=0,
                            wrap="none", cursor="arrow", state="disabled", padx=8, pady=6,
                            height=1, width=1, spacing1=2, spacing3=2, selectbackground=C["line"])
        bar = tk.Scrollbar(self, command=self.text.yview, bg=C["panel"], troughcolor=C["bg"],
                           activebackground=C["dim"], bd=0, relief="flat", width=10)
        self.text.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        self.text.pack(side="left", fill="both", expand=True)
        for tag in ("dim", "white", "orange", "help", "none", "hurt"):
            self.text.tag_configure(tag, foreground=C[tag] if tag in C else C["text"])
        self.head.bind("<ButtonPress-1>", self._head_press)
        self.head.bind("<B1-Motion>", self._head_drag)
        self.head.bind("<ButtonRelease-1>", self._head_release)
        self.head.bind("<Double-Button-1>", self._head_reset)
        self.head.bind("<Motion>", self._head_hover)
        self._drag = None
        self.text.bind("<Button-1>", self._text_click)

    @staticmethod
    def _cell(text, width, align):
        text = str(text)
        if len(text) > width:
            text = text[:width - 1] + "…"
        return f"{text:>{width}}" if align == ">" else f"{text:<{width}}"

    def char_w(self):
        if self._cw is None:
            from tkinter import font as tkfont
            self._cw = max(1, tkfont.Font(font=FONT).measure("0"))
        return self._cw

    def _update_head(self):
        parts = []
        for i, (title, w, a) in enumerate(self.cols):
            if self.sortable and self.sort and self.sort[0] == i:
                title = (title[:max(w - 2, 1)] if len(title) + 2 > w else title) + (" ▼" if self.sort[1] else " ▲")
            parts.append(self._cell(title, w, a))
        self.head.config(text="  ".join(parts))

    # Column widths (in characters) can be dragged in the header and are remembered per table and column.
    WIDTHS = {}          # "col1|col2|...:index" -> width; shared, saved by the window
    ON_WIDTHS = None     # called after a drag so the window can save
    MIN_W, MAX_W = 3, 90

    def _sig(self):
        return "|".join(c[0] for c in self.defaults)

    def set_columns(self, cols):
        if [c[0] for c in cols] != [c[0] for c in self.cols]:
            self.sort = None  # a different table: forget the old sort
        self.defaults = list(cols)
        self.cols = [(t, max(self.MIN_W, min(self.MAX_W, int(self.WIDTHS.get(f"{self._sig()}:{i}", w)))), a)
                     for i, (t, w, a) in enumerate(cols)]
        self._update_head()

    def _edge_at(self, x):
        """Index of the column whose right edge is within a character of pixel x, else None."""
        cw, pos = self.char_w(), 0
        for i, (_, w, _a) in enumerate(self.cols):
            edge = 9 + (pos + w + 1) * cw
            if abs(x - edge) <= max(5, cw * 0.8):
                return i
            pos += w + 2
        return None

    def _head_hover(self, e):
        self.head.config(cursor="sb_h_double_arrow" if self._edge_at(e.x) is not None else "")

    def _head_press(self, e):
        i = self._edge_at(e.x)
        self._drag = {"i": i, "x": e.x, "w": self.cols[i][1], "moved": False} if i is not None else \
                     {"i": None, "x": e.x, "w": 0, "moved": False}

    def _head_drag(self, e):
        d = self._drag
        if not d or d["i"] is None:
            return
        w = max(self.MIN_W, min(self.MAX_W, d["w"] + round((e.x - d["x"]) / self.char_w())))
        if w != self.cols[d["i"]][1]:
            d["moved"] = True
            self._set_width(d["i"], w, save=False)

    def _head_release(self, e):
        d, self._drag = self._drag, None
        if d and d["i"] is not None:
            if d["moved"] and Table.ON_WIDTHS:
                Table.ON_WIDTHS()
            return
        self._head_click(e)                      # a plain click on a title sorts

    def _head_reset(self, e):
        i = self._edge_at(e.x)
        if i is not None:
            self.WIDTHS.pop(f"{self._sig()}:{i}", None)
            self._set_width(i, self.defaults[i][1], save=True)

    def _set_width(self, i, w, save):
        t, _, a = self.cols[i]
        self.cols[i] = (t, w, a)
        if w != self.defaults[i][1]:
            self.WIDTHS[f"{self._sig()}:{i}"] = w
        self._update_head()
        self._render()
        if save and Table.ON_WIDTHS:
            Table.ON_WIDTHS()

    def _head_click(self, e):
        if not self.sortable:
            return
        i = col_at(self.cols, int((e.x - 9) / self.char_w()))
        if i is None:
            return
        if self.sort and self.sort[0] == i:
            self.sort = (i, True) if not self.sort[1] else None
        else:
            self.sort = (i, False)
        self._update_head()
        self._render()

    def _text_click(self, e):
        if not self.on_click:
            return
        line, col = (int(x) for x in self.text.index(f"@{e.x},{e.y}").split("."))
        if 1 <= line <= len(self._shown):
            c = col_at(self.cols, col)
            if c is not None:
                self.on_click(line - 1, c)

    def set_rows(self, rows, notes=(), empty="No data."):
        self._rows, self._notes, self._empty = list(rows), notes, empty
        self._render()

    def _sorted(self):
        rows = self._rows
        if self.sortable and self.sort:
            i, desc = self.sort
            keyed = [(cell_key(r[i]) if i < len(r) else (1, 0.0, ""), r) for r in rows]
            nums = sorted((k for k in keyed if k[0][0] == 0), key=lambda k: k[0][1], reverse=desc)
            txts = sorted((k for k in keyed if k[0][0] == 1), key=lambda k: k[0][2], reverse=desc)
            rows = [r for _, r in nums + txts]
        return rows

    def _render(self):
        t = self.text
        top = t.yview()[0]
        rows = self._shown = self._sorted()
        t.config(state="normal")
        t.delete("1.0", "end")
        if not rows:
            t.insert("end", self._empty, "dim")
        for cells in rows:
            for i, (cell, (_, w, a)) in enumerate(zip(cells, self.cols)):
                txt, tag = cell[0], cell[1]
                t.insert("end", self._cell(txt, w, a) + ("  " if i < len(cells) - 1 else ""), tag or ())
            t.insert("end", "\n")
        if self._notes:
            t.insert("end", "\n")
            for txt, tag in self._notes:
                t.insert("end", txt + "\n", tag)
        t.config(state="disabled")
        t.yview_moveto(top)


class BGSWindow:
    TABS = ("OVERVIEW", "MISSIONS", "ACTIONS", "TALLY", "INFLUENCE", "TICKS", "RULES", "SETTINGS")
    SETTINGS_PAGES = ("DATA", "DIAGNOSTICS")      # SETTINGS shows one of these; the choice is remembered
    LEGACY_TABS = {"FACTION": "OVERVIEW", "CONFLICTS": "OVERVIEW"}

    def __init__(self, tracker, parent, tab="OVERVIEW"):
        self.tr = tracker
        self.chart_days, self.log_range, self.log_current = 7, "tick", False
        self.tally_range, self.tally_current, self.tally_view = "tick", True, "faction"
        self.cz_range, self.tick_count, self.tick_current = "tick", 6, True
        self.mis_view, self.mis_ours, self.settings_page = "open", False, "DATA"
        self.active, self.tabs, self.tabbtns, self.drawers, self._ready = None, {}, {}, {}, False
        Table.WIDTHS = dict(self.tr.settings.get("col_widths") or {})
        Table.ON_WIDTHS = self.save_widths
        w = self.win = tk.Toplevel(parent)
        w.title("Undertow")
        w.configure(bg=C["bg"])
        saved = (self.tr.settings.get("window") or {}).get("geometry")
        w.geometry(saved if valid_geometry(saved, w.winfo_screenwidth(), w.winfo_screenheight()) else "940x580")
        w.minsize(760, 440)
        w.columnconfigure(0, weight=1)
        w.rowconfigure(3, weight=1)
        w.protocol("WM_DELETE_WINDOW", self.close)

        head = tk.Frame(w, bg=C["bg"])
        head.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 6))
        tk.Label(head, text="UNDERTOW", font=("Consolas", 13, "bold"), fg=C["orange"],
                 bg=C["bg"]).pack(side="left")
        self.sub = tk.Label(head, font=FONT, fg=C["white"], bg=C["bg"])
        self.sub.pack(side="left", padx=18)
        Btn(head, "REFRESH", self.tr.reload).pack(side="right")

        bar = tk.Frame(w, bg=C["bg"])
        bar.grid(row=1, column=0, sticky="ew", padx=10)
        for name in self.TABS:
            b = TabBtn(bar, name, lambda n=name: self.show(n))
            b.pack(side="left")
            self.tabbtns[name] = b
        tk.Frame(w, height=1, bg=C["line"]).grid(row=2, column=0, sticky="ew")

        self.content = tk.Frame(w, bg=C["bg"])
        self.content.grid(row=3, column=0, sticky="nsew", padx=14, pady=8)
        self.content.columnconfigure(0, weight=1)
        self.content.rowconfigure(0, weight=1)
        self.status = tk.Label(w, anchor="w", fg=C["dim"], bg=C["bg"], font=FONT_S)
        self.status.grid(row=4, column=0, sticky="ew", padx=14, pady=(0, 8))

        self.build_overview()
        self.build_missions()
        self.build_actions()
        self.build_tally()
        self.build_influence()
        self.build_ticks()
        self.build_rules()
        self.build_data()
        self.build_diag()
        tab = self.LEGACY_TABS.get(tab, tab)
        self.show(tab if tab in self.TABS or tab in self.SETTINGS_PAGES else "OVERVIEW")

    # ----- frame plumbing -----
    def alive(self):
        try:
            return bool(self.win.winfo_exists())
        except tk.TclError:
            return False

    def save_widths(self):
        try:
            self.tr.settings["col_widths"] = dict(Table.WIDTHS)
            self.tr.save_settings()
        except (tk.TclError, OSError):
            pass

    def remember(self):
        """Save window size, position and tab to settings.json."""
        try:
            self.tr.settings["window"] = {"geometry": self.win.geometry(), "tab": self.active}
            self.tr.save_settings()
        except (tk.TclError, OSError):
            pass

    def close(self):
        self.remember()
        self.win.destroy()
        self.tr.window = None

    def say(self, msg):
        self.status.config(text=msg)

    def make_tab(self, name, drawer):
        f = tk.Frame(self.content, bg=C["bg"])
        f.grid(row=0, column=0, sticky="nsew")
        f.columnconfigure(0, weight=1)
        f.rowconfigure(1, weight=1)
        filt = tk.Frame(f, bg=C["bg"], height=36)
        filt.grid(row=0, column=0, sticky="ew")
        filt.pack_propagate(False)
        body = tk.Frame(f, bg=C["bg"])
        body.grid(row=1, column=0, sticky="nsew")
        act = tk.Frame(f, bg=C["bg"], height=40)
        act.grid(row=2, column=0, sticky="ew")
        act.pack_propagate(False)
        self.tabs[name], self.drawers[name] = f, drawer
        return filt, body, act

    def show(self, name):
        name = self.LEGACY_TABS.get(name, name)
        if name == "SETTINGS":
            name = self.settings_page
        if name in self.SETTINGS_PAGES:
            self.settings_page = name
        self.active = name
        lit = "SETTINGS" if name in self.SETTINGS_PAGES else name
        for n, b in self.tabbtns.items():
            b.set_active(n == lit)
        self.tabs[name].tkraise()
        self.say("")
        self.refresh()
        if self._ready:
            self.remember()

    def refresh(self):
        if not self.alive():
            return
        sysname = self.tr.system
        tick = f"tick {self.tr.tick_dt:%H:%M}Z ({ago(self.tr.tick_dt)})" if self.tr.tick_dt else "tick unknown"
        basis = self.tr.deltas(sysname)[1] if sysname in self.tr.latest else "-"
        self.sub.config(text=f"{(sysname or '-').upper()}   ·   {tick}   ·   Δ {basis}")
        if self.active:
            self.drawers[self.active]()

    # ----- OVERVIEW -----
    def build_overview(self):
        _, body, _ = self.make_tab("OVERVIEW", self.draw_overview)
        self.ov_head = tk.Label(body, anchor="w", justify="left", font=FONT, fg=C["white"], bg=C["bg"], pady=4)
        self.ov_head.pack(fill="x", side="top")
        self.ov_conf = Table(body)                       # conflicts in this system (always visible, small)
        self.ov_conf.pack(fill="x", side="bottom")
        self.ov = Table(body, sortable=True)
        self.ov.pack(fill="both", expand=True)
        self.ov.set_columns([("", 1, "<"), ("FACTION", 18, "<"), ("TYPE", 8, "<"), ("INF %", 6, ">"),
                             ("Δ", 6, ">"), ("TREND", 8, ">"), ("STATE", 11, "<"), ("PENDING/~REC", 12, "<"),
                             ("SQUAD", 6, "<"), ("KILLS", 5, ">"), ("EFFORT", 10, "<")])

    def draw_overview(self):
        rows, basis = self.tr.faction_rows(self.tr.system)
        out, warns, risks = [], [], []
        for r in rows:
            d, tr = r["delta"], r["trend"]
            dtag = ("help" if d > 0 else "hurt") if (r["ours"] and d is not None and abs(d) >= 0.05) else None
            vtag = {"helping": "help", "hurting": "hurt", "no effect": "none"}.get(r["verdict"], "dim")
            if tr is None:
                ttxt, ttag = "-", "dim"
            else:
                ttxt = f"{'▲' if tr >= 0.25 else '▼' if tr <= -0.25 else '▬'} {tr:+.1f}/d"
                ttag = ("help" if tr >= 0.25 else "hurt" if tr <= -0.25 else "none") if r["ours"] else "dim"
            ktag = {"player": "orange", "native": "white"}.get(r["kind"], "dim")
            ktxt = r["kind"] + ("·N" if (r["kind"] == "player" and r["native"]) else "")
            out.append([("★" if r["ours"] else "", "orange"), (r["name"], "white" if r["ours"] else None),
                        (ktxt, ktag), (f"{r['inf']:.1f}", None), (f"{d:+.1f}" if d is not None else "-", dtag),
                        (ttxt, ttag), (r["states"], "dim"), (r["pending"], "dim"), (r["squad"], "dim"),
                        (str(r["kills"]) if r["kills"] else "", "help" if r["kills_counted"] else "none"),
                        (r["verdict"], vtag)])
            if r["risk"]:
                risks.append((f"‼ {r['name']}: {r['risk']}", "orange"))
            if r["warn"]:
                warns.append((f"⚠ {r['name']}: you helped last tick but its influence still fell", "hurt"))
        notes = risks[:6] + warns[:6]
        if basis.startswith("stale"):
            notes.append(("Visit the system again after the tick for fresh deltas.", "dim"))
        if out:
            notes += [("", None),
                      ("Δ = last tick's change · TREND = average per day over 7 days · EFFORT = your actions since the tick "
                       "(applied at the NEXT tick).", "dim"),
                      ("KILLS = conflict-zone kill bonds for that faction (green when they count). Data refreshes when you "
                       "jump or log into a system.", "dim"),
                      ("Retreat / expansion lines: 2.5% / 75% (community figures, settings.json). Natives never retreat.", "dim"),
                      ("TYPE: native = from this system, player = player faction, npc = other, ? = not looked up. "
                       "Marks elsewhere: [P] [N] [PN].", "dim")]
        self.ov.set_rows(out, notes, "Jump into a populated system to start tracking.")
        self.draw_overview_head(rows)
        self.draw_overview_conflicts()

    def draw_overview_head(self, rows):
        """One line per faction of yours in this system: where it stands and what is in flight."""
        lines = []
        mission_rows = [r for r in self.tr.open_missions() if not r["expired"]]
        for r in rows:
            if not r["ours"]:
                continue
            d = f" ({r['delta']:+.1f})" if r["delta"] is not None else ""
            mine = [m for m in mission_rows if m["faction"] == r["name"] and m["system"] == self.tr.system]
            miss = (f"   open missions: {sum(m['effect'] > 0 for m in mine)} helping, "
                    f"{sum(m['effect'] == 0 for m in mine)} wasted, {sum(m['effect'] < 0 for m in mine)} hurting") if mine else ""
            lines.append(f"★ {r['name']}  {r['inf']:.1f}%{d}  {r['states']}   effort since tick: {r['verdict']}{miss}")
        self.ov_head.config(text="\n".join(lines[:3]) or "No faction of yours in this system "
                            "(set Tracked factions in the settings, or join a squadron).")

    def draw_overview_conflicts(self):
        system = self.tr.system
        tracked = set(self.tr.settings.get("tracked_factions", []))
        data, stray = self.conflict_rows()
        self.ov_conf.set_columns([("CONFLICT", 9, "<"), ("STATUS", 8, "<"), ("FACTION 1", 24, "<"), ("DAYS", 8, ">"),
                                  ("FACTION 2", 24, "<"), ("DAYS", 8, ">"), ("YOUR KILLS", 10, ">")])
        rows, notes = [], []
        for d in data:
            c, cd, k1, k2 = d["c"], d["cd"], d["k1"], d["k2"]
            f1, f2 = c["f1"], c["f2"]
            kills = f"{k1[0]} / {k2[0]}" if (k1[0] or k2[0]) else "-"
            rows.append([(c["type"], "dim"),
                         (c["status"] or "pending", "white" if c["status"] == "active" else "dim"),
                         (("★ " if f1["name"] in tracked else "") + f1["name"]
                          + kind_mark(*self.tr.faction_flags(system, f1["name"])), None),
                         (f"{f1['won']}" + (f" ({cd[0]:+d})" if cd else ""), "white"),
                         (("★ " if f2["name"] in tracked else "") + f2["name"]
                          + kind_mark(*self.tr.faction_flags(system, f2["name"])), None),
                         (f"{f2['won']}" + (f" ({cd[1]:+d})" if cd else ""), "white"),
                         (kills, "orange" if kills != "-" else "dim")])
            for aw, k in ((f1["name"], k1), (f2["name"], k2)):
                if k[0]:
                    rule, st = self.tr.lookup_rule(self.tr.effective_states(system, aw), "cz_kill")
                    verdict = ("count toward the conflict" if rule > 0 else
                               "do not count: no war between them" if st == "none" else f"do not count in {st}")
                    notes.append((f"Your kills for {aw}: {k[0]} ({k[1]:,} cr in bonds) {verdict}", "dim"))
        if stray:
            notes.append((f"{stray} other kill bond(s) in this system matched no active conflict.", "dim"))
        self.ov_conf.text.config(height=max(2, min(8, len(rows) + len(notes) + 1)))
        self.ov_conf.set_rows(rows, notes, "No active or pending conflicts in this system.")

    # ----- MISSIONS (open ones with their effect right now, then finished ones) -----
    def build_missions(self):
        filt, body, act = self.make_tab("MISSIONS", self.draw_missions)
        Segmented(filt, [("OPEN", "open"), ("TICK", "tick"), ("PREV", "prev"), ("24H", "24h"), ("7D", "7d")],
                  self.set_mis_view, self.mis_view).pack(side="left", pady=2)
        self.mis_scope = Segmented(filt, [("ALL", False), ("MINE", True)], self.set_mis_ours, self.mis_ours)
        self.mis_scope.pack(side="left", padx=(14, 0), pady=2)
        self.msum = tk.Label(body, anchor="w", font=FONT, fg=C["white"], bg=C["bg"], pady=4)
        self.msum.pack(fill="x")
        self.ml = Table(body)
        self.ml.pack(fill="both", expand=True)
        self.mlegend = tk.Label(body, anchor="w", justify="left", font=FONT_S, fg=C["dim"], bg=C["bg"], pady=6)
        self.mlegend.pack(fill="x")
        Btn(act, "CLEAR OPEN LIST", self.clear_missions).pack(side="left", pady=4)
        Btn(act, "EXPORT CSV", self.export_missions).pack(side="right", pady=4)
        Btn(act, "COPY SUMMARY", self.copy_missions).pack(side="right", padx=6, pady=4)

    def clear_missions(self):
        if not self.ask_yes_no("Clear open missions", "Forget every open mission Undertow is tracking?\n"
                               "Use this when the game shows none. New ones are tracked as you accept them."):
            return
        self.say(f"Forgot {self.tr.forget_open_missions()} open mission(s).")
        self.draw_missions()

    def set_mis_view(self, key):
        self.mis_view = key
        self.draw_missions()

    def set_mis_ours(self, key):
        self.mis_ours = key
        self.draw_missions()

    VERDICT_TAG = {"helping": "help", "hurting": "hurt", "no effect": "none", "unknown": "dim"}

    def mission_table_rows(self):
        """(header, rows) for the current view. Open rows carry the effect under TODAY's state."""
        if self.mis_view == "open":
            rows = self.tr.open_missions()
            if self.mis_ours:
                rows = [r for r in rows if r["ours"]]
            return rows
        out = []
        for g in self.tr.mission_groups(self.mis_view, False):
            kept = [a for a in g["rows"] if not self.mis_ours or self.tr.is_ours(a["system"], a["faction"])]
            if kept:
                out.append(dict(g, rows=kept))
        return out

    def draw_missions(self):
        if self.mis_view == "open":
            rows = self.mission_table_rows()
            sm = self.tr.mission_summary(rows)
            self.msum.config(text=f"{sm['open']} open   on your factions: {sm['help']} helping, {sm['wasted']} wasted, "
                                  f"{sm['hurt']} hurting   rewards {sm['reward']:,} cr"
                                  + (f"   {sm['expired']} expired" if sm["expired"] else ""))
            self.ml.sortable = False
            self.ml.set_columns([("", 1, "<"), ("MISSION", 17, "<"), ("ROLE", 7, "<"), ("SYSTEM", 14, "<"),
                                 ("FACTION", 22, "<"), ("EFFECT NOW", 10, "<"), ("BECAUSE", 18, "<"),
                                 ("EXPIRES", 8, ">"), ("REWARD", 11, ">")])
            out, last = [], None
            for r in rows:
                first = r["mid"] != last
                last = r["mid"]
                exp = "expired" if r["expired"] else (fmt_age((r["expiry"] - datetime.now(timezone.utc)).total_seconds())
                                                      if r["expiry"] else "-")
                out.append([("★" if r["ours"] else "", "orange"), (r["label"] if first else "", "white"),
                            (r["role"], "orange"), (r["system"], None),
                            (r["faction"], "white" if r["ours"] else None),
                            (r["verdict"], self.VERDICT_TAG.get(r["verdict"], "dim") if not r["expired"] else "dim"),
                            (r["state"], "dim"), (exp if first else "", "orange" if r["expired"] else "dim"),
                            (f"{r['reward']:,}" if first else "", None)])
            self.ml.set_rows(out, empty="No open missions known. They appear when you accept one "
                                        "(and are cleaned up from the game's mission list at login).")
            self.mlegend.config(text="EFFECT NOW = what finishing it would do under the faction's CURRENT state (see RULES); "
                                     "it can change before you hand in.\n"
                                     "origin = issuer · target = faction a violent mission hits · dest = receiver, "
                                     "named by the game only at hand-in.  ★ = your faction.\n"
                                     "Applied at the NEXT tick. Missions accepted before Undertow ran are not known.")
            return
        groups = self.mission_table_rows()
        self.ml.sortable = False
        self.ml.set_columns([("", 1, "<"), ("TIME", 11, "<"), ("MISSION", 17, "<"), ("ROLE", 7, "<"),
                             ("SYSTEM", 14, "<"), ("FACTION", 20, "<"), ("INF", 5, "<"), ("RESULT", 9, "<"),
                             ("CREDITS", 11, ">")])
        out = []
        for g in groups[:300]:
            for i, a in enumerate(g["rows"]):
                v = self.tr.verdict_of(a)
                out.append([("★" if self.tr.is_ours(a["system"], a["faction"]) else "", "orange"),
                            (f"{parse_ts(a['t']):%m-%d %H:%M}" if i == 0 else "", "dim"),
                            (g["label"] if i == 0 else "", "white"), (a.get("role") or "-", "orange"),
                            (a["system"], None), (a["faction"], None), (self.marks_text(a), None),
                            (v, self.VERDICT_TAG[v]), (f"{g['reward']:,}" if i == 0 else "", None)])
            out.append([("", None)] * 9)
        counts = Counter(self.tr.verdict_of(a) for g in groups for a in g["rows"]
                         if self.tr.is_ours(a["system"], a["faction"]))
        self.msum.config(text=f"{len(groups)} finished ({RANGE_LABELS[self.mis_view]})   on your factions: "
                              f"{counts['helping']} helped, {counts['no effect']} wasted, {counts['hurting']} hurt   "
                              f"rewards {sum(g['reward'] for g in groups):,} cr")
        self.ml.set_rows(out, empty="No finished missions in this range.")
        self.mlegend.config(text="RESULT = what the mission did to that faction under the state it was in when you handed in.\n"
                                 "Failed and abandoned missions count against the issuer. One mission can move several factions.")

    def export_missions(self):
        if self.mis_view == "open":
            rows = [[r["label"], r["role"], r["system"], r["faction"], "yes" if r["ours"] else "", r["verdict"],
                     r["state"], f"{r['expiry']:%Y-%m-%d %H:%M}" if r["expiry"] else "", r["reward"]]
                    for r in self.mission_table_rows()]
            self.save_csv("bgs_open_missions", ["mission", "role", "system", "faction", "ours", "effect_now",
                                                "because", "expires", "reward"], rows)
        else:
            rows = [[g["label"], a["t"], a.get("role") or "", a["system"], a["faction"],
                     "yes" if self.tr.is_ours(a["system"], a["faction"]) else "", self.tr.verdict_of(a), g["reward"]]
                    for g in self.mission_table_rows() for a in g["rows"]]
            self.save_csv("bgs_missions", ["mission", "time", "role", "system", "faction", "ours", "result", "reward"], rows)

    def copy_missions(self):
        who = f" - CMDR {self.tr.cmdr}" if self.tr.cmdr else ""
        stamp = f"({datetime.now(timezone.utc):%Y-%m-%d %H:%M}Z){who}"
        if self.mis_view == "open":
            rows = [r for r in self.mission_table_rows() if not r["expired"]]
            if not rows:
                self.say("Nothing to summarise.")
                return
            lines = [f"Open BGS missions {stamp}"]
            lines += [f"{r['label']} [{r['reward']:,} cr] {r['role']}: {r['faction']} @ {r['system']} - {r['verdict']} ({r['state']})"
                      for r in rows]
        else:
            groups = self.mission_table_rows()
            if not groups:
                self.say("Nothing to summarise.")
                return
            lines = [f"BGS missions, {RANGE_LABELS[self.mis_view]} {stamp}"]
            lines += [f"{g['label']} [{g['reward']:,} cr]: " + ", ".join(
                f"{a['faction']} @ {a['system']} ({self.tr.verdict_of(a)})" for a in g["rows"]) for g in groups]
        self.win.clipboard_clear()
        self.win.clipboard_append("\n".join(lines))
        self.say(f"Copied {len(lines) - 1} line(s) to the clipboard.")

    # ----- INFLUENCE -----
    def build_influence(self):
        filt, body, act = self.make_tab("INFLUENCE", self.draw_influence)
        Segmented(filt, [("24H", 1), ("7D", 7), ("30D", 30), ("ALL", 0)], self.set_days,
                  self.chart_days).pack(side="left", pady=2)
        self.canvas = tk.Canvas(body, bg=C["bg"], highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", lambda e: self.active == "INFLUENCE" and self.draw_influence())
        Btn(act, "EXPORT CSV", self.export_influence).pack(side="right", pady=4)

    def set_days(self, d):
        self.chart_days = d
        self.draw_influence()

    def draw_influence(self):
        c = self.canvas
        c.delete("all")
        w, h = c.winfo_width(), c.winfo_height()
        if w < 80 or h < 80:
            return
        left, right, top, bottom = 40, 170, 24, 28
        snaps = self.tr.snaps_in_range(self.tr.system, self.chart_days)
        if len(snaps) < 2:
            c.create_text(w / 2, h / 2, fill=C["dim"], font=FONT,
                          text="Need at least 2 snapshots in this range.")
            return
        t0, t1 = parse_ts(snaps[0]["t"]), parse_ts(snaps[-1]["t"])
        span = max((t1 - t0).total_seconds(), 1)
        names = sorted({n for x in snaps for n in x["inf"]}, key=lambda n: -snaps[-1]["inf"].get(n, 0))
        vals = [v * 100 for x in snaps for v in x["inf"].values()]
        lo, hi = max(0, math.floor(min(vals) - 2)), min(100, math.ceil(max(vals) + 2))
        if hi - lo < 4:
            hi = lo + 4

        def X(t):
            return left + (t - t0).total_seconds() / span * (w - left - right)

        def Y(v):
            return top + (hi - v) / (hi - lo) * (h - top - bottom)
        for i in range(5):
            v = lo + (hi - lo) * i / 4
            c.create_line(left, Y(v), w - right, Y(v), fill=C["line"])
            c.create_text(left - 6, Y(v), anchor="e", fill=C["dim"], font=FONT_S, text=f"{v:.0f}%")
        for iso in self.tr.ticks:
            tt = parse_ts(iso)
            if t0 <= tt <= t1:
                c.create_line(X(tt), top, X(tt), h - bottom, fill=C["dim"], dash=(2, 4))
                c.create_text(X(tt), top - 10, fill=C["dim"], font=FONT_S, text="TICK")
        tracked = set(self.tr.settings.get("tracked_factions", []))
        for idx, n in enumerate(names):
            col = PALETTE[idx % len(PALETTE)]
            pts = [(X(parse_ts(x["t"])), Y(x["inf"][n] * 100)) for x in snaps if n in x["inf"]]
            width = 3 if n in tracked else 2
            if len(pts) >= 2:
                c.create_line(*[v for p in pts for v in p], fill=col, width=width)
            if len(pts) <= 60:
                for px, py in pts:
                    c.create_oval(px - 2, py - 2, px + 2, py + 2, fill=col, outline=col)
            ly = top + idx * 18
            c.create_line(w - right + 14, ly + 7, w - right + 32, ly + 7, fill=col, width=width)
            c.create_text(w - right + 38, ly + 7, anchor="w", fill=C["text"], font=FONT_S,
                          text=n[:19] + ("…" if len(n) > 19 else ""))
        c.create_text(left, h - 12, anchor="w", fill=C["dim"], font=FONT_S, text=f"{t0:%m-%d %H:%M}Z")
        c.create_text(w - right, h - 12, anchor="e", fill=C["dim"], font=FONT_S, text=f"{t1:%m-%d %H:%M}Z")

    def export_influence(self):
        snaps = self.tr.snaps_in_range(self.tr.system, self.chart_days)
        rows = [[x["t"], self.tr.system, n, round(v * 100, 3), x.get("src", "journal")]
                for x in snaps for n, v in x["inf"].items()]
        self.save_csv(f"bgs_influence_{self.tr.system}", ["time_utc", "system", "faction", "influence_pct", "source"], rows)

    # ----- CONFLICTS -----
    def conflict_rows(self):
        """Conflicts in the current system with day changes and your conflict-zone kills for each side."""
        system = self.tr.system
        stats = self.tr.cz_stats(system, self.cz_range)
        used, out = set(), []
        for c in (self.tr.latest.get(system) or {}).get("conflicts", []):
            f1, f2 = c["f1"], c["f2"]
            k1 = stats.get((f1["name"], f2["name"]), [0, 0])
            k2 = stats.get((f2["name"], f1["name"]), [0, 0])
            used |= {(f1["name"], f2["name"]), (f2["name"], f1["name"])}
            out.append({"c": c, "cd": self.tr.conflict_delta(system, c), "k1": k1, "k2": k2})
        stray = sum(v[0] for key, v in stats.items() if key not in used)
        return out, stray

    # ----- ACTIONS -----
    def build_actions(self):
        filt, body, act = self.make_tab("ACTIONS", self.draw_actions)
        Segmented(filt, [("TICK", "tick"), ("PREV", "prev"), ("24H", "24h"), ("7D", "7d"), ("ALL", "all")],
                  self.set_log_range, self.log_range).pack(side="left", pady=2)
        self.scope = Btn(filt, "SYSTEM: ALL", self.toggle_scope)
        self.scope.pack(side="right", pady=2)
        self.summary = tk.Label(body, anchor="w", font=FONT, fg=C["white"], bg=C["bg"], pady=4)
        self.summary.pack(fill="x")
        self.log = Table(body, sortable=True)
        self.log.pack(fill="both", expand=True)
        self.log.set_columns([("TIME", 11, "<"), ("SYSTEM", 12, "<"), ("FACTION", 20, "<"),
                              ("ACTION", 20, "<"), ("CREDITS", 10, ">"), ("RULE", 9, "<"),
                              ("VERDICT", 9, "<")])
        Btn(act, "EXPORT CSV", self.export_actions).pack(side="right", pady=4)
        Btn(act, "COPY SUMMARY", self.copy_summary).pack(side="right", padx=6, pady=4)

    def set_log_range(self, key):
        self.log_range = key
        self.draw_actions()

    def toggle_scope(self):
        self.log_current = not self.log_current
        self.draw_actions()

    def draw_actions(self):
        acts = self.tr.log_actions(self.log_range, self.log_current)
        counts, wasted, rows = Counter(), 0, []
        for a in acts:
            v = self.tr.verdict_of(a)
            counts[v] += 1
            if v == "no effect":
                wasted += a.get("amount") or 0
            if len(rows) < 500:
                vtag = {"helping": "help", "hurting": "hurt", "no effect": "none"}[v]
                rows.append([(f"{parse_ts(a['t']):%m-%d %H:%M}", "dim"), (a["system"], None),
                             (a["faction"], None), (CAT_LABELS.get(a["cat"], a["cat"]), None),
                             (f"{int(a.get('amount') or 0):,}", None),
                             ("-" if a["rule_state"] == "none" else a["rule_state"], "dim"), (v, vtag)])
        self.scope.config(text="SYSTEM: CURRENT" if self.log_current else "SYSTEM: ALL")
        self.summary.config(text=f"{len(acts)} actions   ▲ {counts['helping']} helping   "
                                 f"• {counts['no effect']} no effect   ▼ {counts['hurting']} hurting"
                                 f"   |   credits on actions that did not count: {wasted:,}")
        self.log.set_rows(rows, empty="No actions logged in this range.")

    def export_actions(self):
        acts = list(reversed(self.tr.log_actions(self.log_range, self.log_current)))
        rows = [[a["t"], a.get("cmdr") or "", a["system"], a["faction"], CAT_LABELS.get(a["cat"], a["cat"]),
                 int(a.get("amount") or 0), a["rule_state"], self.tr.verdict_of(a), a["mag"]] for a in acts]
        self.save_csv("bgs_log", ["time_utc", "commander", "system", "faction", "action", "credits",
                                  "state_rule", "verdict", "weight"], rows)

    def copy_summary(self):
        acts = self.tr.log_actions(self.log_range, self.log_current)
        if not acts:
            self.say("Nothing to summarise in this range.")
            return

        def short(n):
            return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.0f}k" if n >= 1e3 else str(int(n))
        agg = {}
        for a in acts:
            row = agg.setdefault((a["system"], a["faction"]),
                                 {"helping": [0, 0], "no effect": [0, 0], "hurting": [0, 0]})
            v = row[self.tr.verdict_of(a)]
            v[0] += 1
            v[1] += a.get("amount") or 0
        who = f" - CMDR {self.tr.cmdr}" if self.tr.cmdr else ""
        lines = [f"BGS report, {RANGE_LABELS[self.log_range]} ({datetime.now(timezone.utc):%Y-%m-%d %H:%M}Z){who}"]
        cache = {}
        for (system, faction), row in sorted(agg.items()):
            if system not in cache:
                cache[system] = self.tr.deltas(system)[0]
            d = cache[system].get(faction)
            parts = [f"{sym} {n} {name} ({short(cr)} cr)" for name, sym, (n, cr) in
                     (("helping", "▲", row["helping"]), ("no effect", "•", row["no effect"]),
                      ("hurting", "▼", row["hurting"])) if n]
            lines.append(f"{system} / {faction}" + (f" [{d:+.1f}%]" if d is not None else "")
                         + ": " + ", ".join(parts))
        self.win.clipboard_clear()
        self.win.clipboard_append("\n".join(lines))
        self.say(f"Summary for {len(agg)} faction(s) copied to the clipboard.")

    # ----- TALLY -----
    FACTION_LEGEND = ("Effort tally, not measured influence: the game does not report influence per action.\n"
                      "COUNTED = credits in actions that count in the faction's state.  WASTED = credits that did not.\n"
                      "MISSION O / D = + marks from missions where this faction was the ORIGIN / the DESTINATION.\n"
                      "A mission that helps two factions shows its reward on both rows; totals count it once.\n"
                      "NET = helping minus hurting.  H / N / X = helping / no effect / hurting.\n"
                      "REAL Δ = what the tick actually did with these actions. Shown for PREV.\n"
                      "For TICK it is pending: the BGS applies this tick's effort at the NEXT tick.")
    MISSION_LEGEND = ("Each completed mission lists every faction it moved. Courier and delivery missions help the "
                      "ORIGIN faction in the origin system\nAND the DESTINATION faction in the destination system "
                      "(local = same faction and system, target = the faction it hurt).\n"
                      "INF = the game's + / - marks.  Credits are shown once per mission.")

    def build_tally(self):
        filt, body, act = self.make_tab("TALLY", self.draw_tally)
        Segmented(filt, [("TICK", "tick"), ("PREV", "prev"), ("24H", "24h"), ("7D", "7d"), ("ALL", "all")],
                  self.set_tally_range, self.tally_range).pack(side="left", pady=2)
        self.tscope = Btn(filt, "SYSTEM: CURRENT", self.toggle_tally_scope)
        self.tscope.pack(side="right", pady=2)
        self.tviewbtn = Btn(filt, "VIEW: BY FACTION", self.toggle_tally_view)
        self.tviewbtn.pack(side="right", padx=6, pady=2)
        self.tsummary = tk.Label(body, anchor="w", font=FONT, fg=C["white"], bg=C["bg"], pady=4)
        self.tsummary.pack(fill="x")
        self.tl = Table(body)
        self.tl.pack(fill="both", expand=True)
        self.tlegend = tk.Label(body, anchor="w", justify="left", font=FONT_S, fg=C["dim"], bg=C["bg"], pady=6)
        self.tlegend.pack(fill="x")
        Btn(act, "EXPORT CSV", self.export_tally).pack(side="right", pady=4)
        Btn(act, "COPY SUMMARY", self.copy_tally).pack(side="right", padx=6, pady=4)

    def set_tally_range(self, key):
        self.tally_range = key
        self.draw_tally()

    def toggle_tally_scope(self):
        self.tally_current = not self.tally_current
        self.draw_tally()

    def toggle_tally_view(self):
        self.tally_view = "mission" if self.tally_view == "faction" else "faction"
        self.draw_tally()

    @staticmethod
    def marks_text(a):
        return ("+" if a["raw"] > 0 else "-") * min(a["mag"], 5)

    def draw_tally(self):
        self.tscope.config(text="SYSTEM: CURRENT" if self.tally_current else "SYSTEM: ALL")
        self.tviewbtn.config(text="VIEW: BY MISSION" if self.tally_view == "mission" else "VIEW: BY FACTION")
        self.tlegend.config(text=self.MISSION_LEGEND if self.tally_view == "mission" else self.FACTION_LEGEND)
        if self.tally_view == "mission":
            self.draw_tally_missions()
            return
        data, totals = self.tr.tally(self.tally_range, self.tally_current)
        self.tl.sortable = True
        self.tl.set_columns([("SYSTEM", 12, "<"), ("FACTION", 21, "<"), ("COUNTED CR", 11, ">"),
                             ("WASTED CR", 10, ">"), ("MISSION O / D", 13, ">"), ("NET", 5, ">"),
                             ("H / N / X", 9, ">"), ("REAL Δ", 8, ">")])
        rows = []
        for r in data:
            ntag = "help" if r["net"] > 0 else "hurt" if r["net"] < 0 else "none"
            d = r["delta"]
            od = f"{r['orig']:+d} / {r['dest']:+d}" if (r["orig"] or r["dest"]) else "-"
            rows.append([(r["system"], None),
                         (("★ " if r["ours"] else "") + r["faction"] + kind_mark(r["kind"], r["native"]),
                          "white" if r["ours"] else None),
                         (f"{r['counted']:,}", None), (f"{r['wasted']:,}", "none" if r["wasted"] else "dim"),
                         (od, None), (f"{r['net']:+d}", ntag),
                         (f"{r['help']} / {r['none']} / {r['hurt']}", "dim"),
                         ("pending" if r.get("pending") else f"{d:+.1f}" if d is not None else "-", "dim" if r.get("pending") else None)])
        self.tsummary.config(text=(f"{len(data)} factions   counted {totals['counted']:,} cr"
                                   f"   wasted {totals['wasted']:,} cr"
                                   f"   net {sum(r['net'] for r in data):+d}"
                                   f"   ({RANGE_LABELS[self.tally_range]})"))
        self.tl.set_rows(rows, empty="No actions logged in this range.")

    def draw_tally_missions(self):
        groups = self.tr.mission_groups(self.tally_range, self.tally_current)
        self.tl.sortable = False
        self.tl.set_columns([("TIME", 11, "<"), ("MISSION", 17, "<"), ("ROLE", 7, "<"), ("SYSTEM", 14, "<"),
                             ("FACTION", 16, "<"), ("INF", 5, "<"), ("VERDICT", 9, "<"), ("CREDITS", 11, ">")])
        rows, multi = [], 0
        for g in groups[:300]:
            if len(g["rows"]) > 1:
                multi += 1
            for i, a in enumerate(g["rows"]):
                v = self.tr.verdict_of(a)
                vtag = {"helping": "help", "hurting": "hurt", "no effect": "none"}[v]
                rows.append([(f"{parse_ts(a['t']):%m-%d %H:%M}" if i == 0 else "", "dim"),
                             (g["label"] if i == 0 else "", "white"), (a.get("role") or "-", "orange"),
                             (a["system"], None), (a["faction"], None), (self.marks_text(a), None),
                             (v, vtag), (f"{g['reward']:,}" if i == 0 else "", None)])
            rows.append([("", None)] * 8)
        self.tsummary.config(text=(f"{len(groups)} missions   {multi} moved more than one faction   "
                                   f"rewards {sum(g['reward'] for g in groups):,} cr"
                                   f"   ({RANGE_LABELS[self.tally_range]})"))
        self.tl.set_rows(rows, empty="No completed missions logged in this range.")

    def export_tally(self):
        if self.tally_view == "mission":
            rows = []
            for g in self.tr.mission_groups(self.tally_range, self.tally_current):
                for i, a in enumerate(g["rows"]):
                    rows.append([a["t"], g["label"], g["mid"], a.get("role") or "", a["system"], a["faction"],
                                 self.marks_text(a), self.tr.verdict_of(a), g["reward"] if i == 0 else ""])
            self.save_csv("bgs_missions", ["time_utc", "mission", "mission_id", "role", "system", "faction",
                                           "influence_marks", "verdict", "reward_credits_once"], rows)
            return
        data, _ = self.tr.tally(self.tally_range, self.tally_current)
        rows = [[r["system"], r["faction"], r["counted"], r["wasted"], r["orig"], r["dest"], r["net"],
                 r["help"], r["none"], r["hurt"], "" if r["delta"] is None else round(r["delta"], 2)]
                for r in data]
        self.save_csv("bgs_tally", ["system", "faction", "counted_credits", "wasted_credits",
                                    "mission_marks_as_origin", "mission_marks_as_destination", "net",
                                    "helping", "no_effect", "hurting", "real_influence_change_pct"], rows)

    def copy_tally(self):
        def short(n):
            return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.0f}k" if n >= 1e3 else str(int(n))
        who = f" - CMDR {self.tr.cmdr}" if self.tr.cmdr else ""
        stamp = f"({datetime.now(timezone.utc):%Y-%m-%d %H:%M}Z){who}"
        if self.tally_view == "mission":
            groups = self.tr.mission_groups(self.tally_range, self.tally_current)
            if not groups:
                self.say("Nothing to summarise in this range.")
                return
            lines = [f"BGS missions, {RANGE_LABELS[self.tally_range]} {stamp}"]
            for g in groups:
                moved = ", ".join(f"{a['faction']} @ {a['system']} ({a.get('role') or '-'}) {self.marks_text(a)}"
                                  for a in g["rows"])
                lines.append(f"{g['label']} [{short(g['reward'])} cr]: {moved}")
            count = len(groups)
        else:
            data, totals = self.tr.tally(self.tally_range, self.tally_current)
            if not data:
                self.say("Nothing to summarise in this range.")
                return
            lines = [f"BGS tally, {RANGE_LABELS[self.tally_range]} {stamp}"]
            for r in data:
                d = f" [{r['delta']:+.1f}%]" if r["delta"] is not None else ""
                parts = [f"net {r['net']:+d}", f"counted {short(r['counted'])} cr"]
                if r["wasted"]:
                    parts.append(f"wasted {short(r['wasted'])} cr")
                if r["orig"] or r["dest"]:
                    parts.append(f"missions origin {r['orig']:+d} / dest {r['dest']:+d}")
                lines.append(f"{r['system']} / {r['faction']}{d}: " + ", ".join(parts))
            lines.append(f"Totals: counted {short(totals['counted'])} cr, wasted {short(totals['wasted'])} cr")
            count = len(data)
        self.win.clipboard_clear()
        self.win.clipboard_append("\n".join(lines))
        self.say(f"Copied {count} entr{'y' if count == 1 else 'ies'} to the clipboard.")

    # ----- TICKS -----
    def build_ticks(self):
        filt, body, act = self.make_tab("TICKS", self.draw_ticks)
        Segmented(filt, [("LAST 3", 3), ("LAST 6", 6), ("LAST 10", 10)], self.set_tick_count,
                  self.tick_count).pack(side="left", pady=2)
        self.tkscope = Btn(filt, "SYSTEM: CURRENT", self.toggle_tick_scope)
        self.tkscope.pack(side="right", pady=2)
        self.tksummary = tk.Label(body, anchor="w", font=FONT, fg=C["white"], bg=C["bg"], pady=4)
        self.tksummary.pack(fill="x")
        self.tkt = Table(body)
        self.tkt.pack(fill="both", expand=True)
        self.tkt.set_columns([("TICK", 11, "<"), ("SYSTEM", 10, "<"), ("FACTION", 16, "<"), ("INF %", 6, ">"),
                              ("Δ AT TICK", 9, ">"), ("YOUR NET", 8, ">"), ("COUNTED CR", 11, ">"),
                              ("RESULT", 19, "<")])
        tk.Label(body, anchor="w", justify="left", font=FONT_S, fg=C["dim"], bg=C["bg"], pady=6,
                 text="Each row pairs what a tick did (Δ AT TICK) with what you did in the day BEFORE it,\n"
                      "because the BGS applies your actions at the next tick.\n"
                      "Rows show factions you moved or tracked, or that moved 1 point or more.\n"
                      "RESULT flags a mismatch: helped -> lost means others pushed back harder than you pushed.\n"
                      "'no data' means there is no snapshot on both sides of that tick."
                 ).pack(fill="x")
        Btn(act, "EXPORT CSV", self.export_ticks).pack(side="right", pady=4)
        Btn(act, "COPY SUMMARY", self.copy_ticks).pack(side="right", padx=6, pady=4)

    def set_tick_count(self, n):
        self.tick_count = n
        self.draw_ticks()

    def toggle_tick_scope(self):
        self.tick_current = not self.tick_current
        self.draw_ticks()

    def draw_ticks(self):
        data = self.tr.tick_report(self.tick_count, self.tick_current)
        self.tkscope.config(text="SYSTEM: CURRENT" if self.tick_current else "SYSTEM: ALL")
        rows, last = [], None
        for r in data:
            group = (r["tick"], r["system"])
            if last is not None and group[0] != last[0]:
                rows.append([("", None)] * 8)
            first = group != last
            last = group
            dtag = None
            if r["delta"] is not None and r["ours"] and abs(r["delta"]) >= 0.05:
                dtag = "help" if r["delta"] > 0 else "hurt"
            ntag = "help" if r["net"] > 0 else "hurt" if r["net"] < 0 else "dim"
            rows.append([(f"{r['tick']:%m-%d %H:%M}" if first else "", "dim"), (r["system"], None),
                         (("★ " if r["ours"] else "") + r["faction"], "white" if r["ours"] else None),
                         (f"{r['inf']:.1f}" if r["inf"] is not None else "-", None),
                         (f"{r['delta']:+.1f}" if r["delta"] is not None else "-", dtag),
                         (f"{r['net']:+d}" if r["effort_known"] else "-", ntag),
                         (f"{r['counted']:,}" if r["effort_known"] else "-", None), (r["result"], r["tag"])])
        nticks = len({r["tick"] for r in data})
        self.tksummary.config(text=f"{nticks} ticks   {len(data)} rows   ({len(self.tr.tick_bounds())} ticks known)")
        self.tkt.set_rows(rows, empty="Not enough tick history yet. It builds as ticks pass, or when the "
                                      "tick list loads (see DIAGNOSTICS).")

    def export_ticks(self):
        rows = [[f"{r['tick']:%Y-%m-%dT%H:%M}Z", r["system"], r["faction"], "" if r["inf"] is None else round(r["inf"], 2),
                 "" if r["delta"] is None else round(r["delta"], 2), r["net"] if r["effort_known"] else "",
                 r["counted"] if r["effort_known"] else "", r["result"]]
                for r in self.tr.tick_report(self.tick_count, self.tick_current)]
        self.save_csv("bgs_ticks", ["tick_utc", "system", "faction", "influence_pct", "change_at_tick_pct",
                                    "your_net_effort", "counted_credits", "result"], rows)

    def copy_ticks(self):
        data = self.tr.tick_report(self.tick_count, self.tick_current)
        if not data:
            self.say("Nothing to summarise yet.")
            return
        who = f" - CMDR {self.tr.cmdr}" if self.tr.cmdr else ""
        lines = [f"BGS tick report ({datetime.now(timezone.utc):%Y-%m-%d %H:%M}Z){who}"]
        for r in data:
            d = f"{r['delta']:+.1f}" if r["delta"] is not None else "?"
            eff = f"net {r['net']:+d}, {r['counted'] / 1e6:.1f}M cr" if r["effort_known"] else "effort unknown"
            lines.append(f"{r['tick']:%m-%d %H:%MZ} {r['system']} / {r['faction']}: {d} at tick, {eff}, {r['result']}")
        self.win.clipboard_clear()
        self.win.clipboard_append("\n".join(lines))
        self.say(f"Copied {len(data)} rows to the clipboard.")

    # ----- dialogs (overridable in tests) -----
    def ask_yes_no(self, title, msg):
        from tkinter import messagebox
        return messagebox.askyesno(title, msg, parent=self.win)

    def ask_text(self, title, prompt):
        from tkinter import simpledialog
        return simpledialog.askstring(title, prompt, parent=self.win)

    def ask_open(self, **kw):
        from tkinter import filedialog
        return filedialog.askopenfilename(parent=self.win, **kw)

    def ask_save(self, **kw):
        from tkinter import filedialog
        return filedialog.asksaveasfilename(parent=self.win, **kw)

    # ----- RULES (click a cell to edit) -----
    def build_rules(self):
        filt, body, act = self.make_tab("RULES", self.draw_rules)
        self.rl_meta = tk.Label(filt, anchor="w", font=FONT, fg=C["white"], bg=C["bg"])
        self.rl_meta.pack(side="left", pady=2)
        self.rl_cats, self.rl_states = list(CAT_LABELS), []
        self.rl = Table(body, on_click=self.rules_click)
        self.rl.pack(fill="both", expand=True)
        tk.Label(body, anchor="w", justify="left", font=FONT_S, fg=C["dim"], bg=C["bg"], pady=6,
                 text="Click a cell to change it:  ·  uses the default rule  →  ●  counts  →  ○  does not count  →  ▼  inverted.\n"
                      "Edits save to rules.json at once and raise the ruleset version. They do not change past actions\n"
                      "until you press RE-SCORE. EXPORT / IMPORT share a rule set (name, version and verified date travel with it)."
                 ).pack(fill="x")
        Btn(act, "EXPORT", self.export_rules).pack(side="right", pady=4)
        Btn(act, "IMPORT", self.import_rules).pack(side="right", padx=6, pady=4)
        Btn(act, "RE-SCORE", self.rescore_history).pack(side="right", pady=4)
        Btn(act, "MARK VERIFIED", self.mark_verified).pack(side="right", padx=6, pady=4)
        Btn(act, "ADD STATE", self.add_state).pack(side="right", pady=4)
        Btn(act, "RESET", self.reset_rules).pack(side="right", padx=6, pady=4)

    def draw_rules(self):
        rules, meta = self.tr.rules, self.tr.rules_meta()
        states = self.rl_states = self.tr.rule_states()
        verified = meta.get("last_verified")
        self.rl_meta.config(text=f"{meta.get('name', 'unnamed')}  ·  v{meta.get('version', 1)}  ·  "
                                 f"last verified: {verified or 'NEVER'}",
                            fg=C["white"] if verified else C["orange"])
        self.rl.set_columns([("ACTION", 27, "<")] + [(s.upper(), 10, ">") for s in states])
        rows = []
        for cat, label in CAT_LABELS.items():
            cells = [(label, None)]
            for s in states:
                if cat not in rules[s]:
                    cells.append(("·", "dim"))
                else:
                    v = rules[s][cat]
                    cells.append(("●", "help") if v > 0 else ("○", "none") if v == 0 else ("▼", "hurt"))
            rows.append(cells)
        self.rl.set_rows(rows)

    def rules_click(self, row, col):
        if col < 1 or row >= len(self.rl_cats) or col - 1 >= len(self.rl_states):
            return
        self.tr.cycle_rule(self.rl_states[col - 1], self.rl_cats[row])
        self.draw_rules()
        self.say(f"Saved rules.json (version {self.tr.rules_meta().get('version')}). "
                 "Press RE-SCORE to apply it to past actions.")

    def add_state(self):
        name = self.ask_text("Add state", "State name (letters and digits, e.g. lockdown):")
        if not name:
            return
        try:
            n = self.tr.add_rule_state(name)
        except ValueError as e:
            self.say(f"Cannot add state: {e}")
            return
        self.draw_rules()
        self.say(f"Added state '{n}'. Click its cells to set rules (· = uses the default).")

    def mark_verified(self):
        self.tr.mark_rules_verified()
        self.draw_rules()
        self.say("Rule set marked as verified today.")

    def rescore_history(self):
        if not self.ask_yes_no("Re-score history", "Re-judge all logged actions with the current rules?\n"
                                                   "This changes the verdicts in ACTIONS, TALLY and TICKS."):
            return
        n = self.tr.rescore()
        self.tr.refresh()
        self.say(f"Re-scored: {n} verdict(s) changed.")

    def reset_rules(self):
        if not self.ask_yes_no("Reset rules", "Reset to the shipped defaults?\nYour current rules.json is saved to backups first."):
            return
        self.tr.reset_rules()
        self.draw_rules()
        self.say("Rules reset to the defaults (the previous file is in backups).")

    def export_rules(self):
        meta = self.tr.rules_meta()
        stem = re.sub(r"[^A-Za-z0-9]+", "_", str(meta.get("name", "rules"))).strip("_") or "rules"
        path = self.ask_save(defaultextension=".json", filetypes=[("Undertow rules", "*.json")],
                             initialfile=f"undertow_rules_{stem}_v{meta.get('version', 1)}.json")
        if not path:
            return
        try:
            self.tr.export_rules(path)
            self.say(f"Exported rules to {path}")
        except OSError as e:
            self.say(f"Export failed: {e}")

    def import_rules(self):
        path = self.ask_open(filetypes=[("Undertow rules", "*.json")])
        if not path:
            return
        try:
            d = self.tr.read_rules_file(path)
        except (OSError, ValueError) as e:
            self.say(f"Not a valid rule set: {e}")
            return
        meta, cur = d.get("_meta") or {}, self.tr.rules_meta()
        if not self.ask_yes_no("Import rules", f"Import '{meta.get('name', 'unnamed')}' v{meta.get('version', '?')} "
                                               f"(last verified: {meta.get('last_verified') or 'never'})?\n"
                                               f"Your current rules (v{cur.get('version', 1)}) are saved to backups first."):
            return
        self.tr.apply_rules(d)
        self.draw_rules()
        self.say("Rules imported. Press RE-SCORE to apply them to past actions.")

    # ----- DATA (storage, backups, pruning) -----
    def build_data(self):
        filt, body, act = self.make_tab("DATA", self.draw_data)
        days = int(self.tr.settings.get("prune_days", 90) or 90)
        self.prune_days = days
        Segmented(filt, [("30D", 30), ("60D", 60), ("90D", 90), ("180D", 180)], self.set_prune_days,
                  days).pack(side="left", pady=2)
        Segmented(filt, [("DATA", "DATA"), ("DIAGNOSTICS", "DIAGNOSTICS")], self.show, "DATA").pack(side="right", pady=2)
        self.dsum = tk.Label(body, anchor="w", font=FONT, fg=C["white"], bg=C["bg"], pady=4)
        self.dsum.pack(fill="x")
        self.ds = Table(body, sortable=True)
        self.ds.pack(fill="both", expand=True)
        self.ds.set_columns([("SYSTEM", 22, "<"), ("LAST SEEN", 16, "<"), ("SNAPSHOTS", 10, ">"),
                             ("ACTIONS", 8, ">"), ("KILLS", 6, ">"), ("STATUS", 8, "<")])
        self.dnote = tk.Label(body, anchor="w", justify="left", font=FONT_S, fg=C["dim"], bg=C["bg"], pady=6)
        self.dnote.pack(fill="x")
        Btn(act, "BACKUP NOW", self.backup_now).pack(side="right", pady=4)
        Btn(act, "IMPORT BACKUP", self.import_backup).pack(side="right", padx=6, pady=4)
        Btn(act, "PRUNE NOW", self.prune_now).pack(side="right", pady=4)

    def set_prune_days(self, days):
        self.prune_days = days
        self.tr.settings["prune_days"] = days
        try:
            self.tr.save_settings()
        except OSError:
            pass
        self.draw_data()

    def draw_data(self):
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(days=self.prune_days)
        inv, rows, stale = self.tr.system_inventory(), [], 0
        for r in inv:
            cur = r["system"] == self.tr.system
            old = r["last"] is not None and r["last"] < cutoff and not cur
            stale += 1 if old else 0
            rows.append([(r["system"], "white" if cur else None),
                         (f"{r['last']:%Y-%m-%d %H:%M}" if r["last"] else "-", "dim"),
                         (str(r["snaps"]), None), (str(r["actions"]), None), (str(r["kills"]), None),
                         ("current" if cur else "stale" if old else "ok", "orange" if old else "dim")])
        size = os.path.getsize(self.tr.data_path) / 1024 if os.path.exists(self.tr.data_path) else 0
        self.dsum.config(text=f"{len(inv)} systems   {stale} not seen for {self.prune_days}+ days   "
                              f"{len(self.tr.actions)} actions   data.json {size:,.0f} KB")
        self.ds.set_rows(rows, empty="No systems recorded yet.")
        backups = self.tr.list_backups()[:3]
        lines = [f"Backups: {self.tr.backup_dir()}"]
        lines += [f"   {f}  ({sz / 1024:,.0f} KB, {ago(t)})" for f, sz, t in backups] or ["   none yet"]
        lines.append("A rolling backup is made once a day (last 7 kept), and before every migration, prune and import.")
        lines.append(f"Auto-prune is {'ON' if self.tr.settings.get('auto_prune', True) else 'OFF'} "
                     f"(settings.json: auto_prune, prune_days, prune_actions_days). Pruning never touches the current system.")
        self.dnote.config(text="\n".join(lines))

    def backup_now(self):
        self.tr.save()
        os.makedirs(self.tr.backup_dir(), exist_ok=True)
        path = self.ask_save(defaultextension=".zip", filetypes=[("Undertow backup", "*.zip")],
                             initialdir=self.tr.backup_dir(),
                             initialfile=f"manual_{datetime.now(timezone.utc):%Y%m%d_%H%M%S}.zip")
        if not path:
            return
        try:
            self.tr.write_backup("manual", path=path)
            self.say(f"Backup saved to {path}")
        except Exception as e:
            self.say(f"Backup failed: {e}")
        self.draw_data()

    def import_backup(self):
        os.makedirs(self.tr.backup_dir(), exist_ok=True)
        path = self.ask_open(initialdir=self.tr.backup_dir(), filetypes=[("Undertow backup", "*.zip")])
        if not path:
            return
        if not self.ask_yes_no("Import backup", "Replace your current data and rules with this backup?\n"
                                                "Your current state is saved to backups first."):
            return
        try:
            msg = self.tr.import_backup(path)
        except (OSError, ValueError, KeyError, zipfile.BadZipFile) as e:
            self.say(f"Import failed: {e}")
            return
        self.tr.refresh()
        self.say(f"Backup imported: {msg}")

    def prune_now(self):
        adays = int(self.tr.settings.get("prune_actions_days", 365) or 365)
        plan = self.tr.prune_plan(self.prune_days, adays)
        if not plan["systems"] and not plan["actions"]:
            self.say("Nothing to prune.")
            return
        if not self.ask_yes_no("Prune", f"Remove {len(plan['systems'])} systems not seen for {self.prune_days}+ days "
                                        f"({plan['snaps']} snapshots, {plan['kills']} kills) and {plan['actions']} "
                                        f"actions (older than {adays} days, or in those systems)?\nA backup is made first."):
            return
        try:
            self.tr.save()
            self.tr.write_backup("pre_prune")
            self.tr.prune(self.prune_days, adays)
            self.tr.save()
        except Exception as e:
            self.say(f"Prune failed: {e}")
            return
        self.tr.refresh()
        self.say(f"Pruned {len(plan['systems'])} systems and {plan['actions']} actions.")

    # ----- DIAGNOSTICS -----
    def build_diag(self):
        filt, body, act = self.make_tab("DIAGNOSTICS", self.draw_diag)
        Segmented(filt, [("DATA", "DATA"), ("DIAGNOSTICS", "DIAGNOSTICS")], self.show, "DIAGNOSTICS").pack(side="right", pady=2)
        self.dg = Table(body)
        self.dg.pack(fill="both", expand=True)
        self.dg.set_columns([("CHECK", 26, "<"), ("STATUS", 6, "<"), ("DETAIL", 64, "<")])
        Btn(act, "COPY REPORT", self.copy_report).pack(side="right", pady=4)
        Btn(act, "RUN IMPORT", self.run_import).pack(side="right", padx=6, pady=4)
        Btn(act, "FILL GAPS", self.fill_gaps).pack(side="right", pady=4)
        Btn(act, "RE-CHECK TICK", self.recheck_tick).pack(side="right", padx=6, pady=4)

    def draw_diag(self):
        rows, notes = self.tr.diagnostic_report()
        tag = {"OK": "help", "WARN": "orange", "FAIL": "hurt"}
        self.dg.set_rows([[(c, None), (s, tag.get(s, "dim")), (d, "dim" if s == "-" else None)]
                          for c, s, d in rows], notes)

    def recheck_tick(self):
        self.tr.check_tick_now()
        self.say("Checking tick sources...")
        for ms in (2500, 6000):
            self.win.after(ms, self.refresh)

    def run_import(self):
        if self.tr.replaying:
            self.say("An import is already running.")
            return
        self.tr.start_backfill(manual=True)
        self.say("Importing recent journals (only events older than your earliest data are added)...")
        self._watch_import()

    def fill_gaps(self):
        if self.tr.replaying:
            self.say("An import is already running.")
            return
        self.tr.start_backfill(manual=True, fill_gaps=True)
        self.say("Reading journals and adding any actions or kill bonds that were missed (nothing is duplicated)...")
        self._watch_import()

    def _watch_import(self):
        if not self.alive():
            return
        self.refresh()
        if self.tr.replaying:
            self.win.after(700, self._watch_import)

    def copy_report(self):
        self.win.clipboard_clear()
        self.win.clipboard_append(self.tr.diagnostic_text())
        self.say("Diagnostics report copied to the clipboard.")

    # ----- shared CSV helper -----
    def save_csv(self, stem, header, rows):
        from tkinter import filedialog
        if not rows:
            self.say("Nothing to export in this range.")
            return
        path = filedialog.asksaveasfilename(
            parent=self.win, defaultextension=".csv", filetypes=[("CSV", "*.csv")],
            initialfile=f"{stem}_{datetime.now(timezone.utc):%Y%m%d_%H%M}.csv")
        if not path:
            return
        try:
            with open(path, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f)
                w.writerow(header)
                w.writerows(rows)
            self.say(f"Exported {len(rows)} rows to {path}")
        except OSError as e:
            self.say(f"Export failed: {e}")


_tracker = None


def plugin_start3(plugin_dir):
    global _tracker
    _tracker = Tracker(plugin_dir)
    return PLUGIN_NAME


def plugin_app(parent):
    return _tracker.build_ui(parent)


def journal_entry(cmdr, is_beta, system, station, entry, state):
    try:
        _tracker.on_journal(entry, system, cmdr)
    except Exception:
        logger.exception("journal_entry failed for %s", entry.get("event"))
        if _tracker:
            _tracker.errors.append((datetime.now(timezone.utc), f"journal_entry failed for {entry.get('event')}: "
                                                                f"{sys.exc_info()[1]}"))


def plugin_prefs(parent, cmdr, is_beta):
    return _tracker.build_prefs(parent)


def prefs_changed(cmdr, is_beta):
    _tracker.apply_prefs()


def plugin_stop():
    if _tracker:
        _tracker.stop()
