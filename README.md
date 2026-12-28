# Undertow

*A BGS tracker for EDMarketConnector.*

Undertow is an [EDMarketConnector (EDMC)](https://github.com/EDCD/EDMarketConnector) plugin for *Elite Dangerous*.
It tracks how the Background Simulation (BGS) is moving in the systems you visit, and tells you whether
your own actions are helping, wasted, or hurting a faction given the state that faction is in.

> **Status:** v1.1.0. The logic and the window UI were tested outside EDMC: an automated suite of 84 tests
> (see [Development and tests](#10-development-and-tests)) plus a real Tk window rendered on Linux, Python 3.12 / Tk 8.6.
> It has **not** been run inside a live EDMC
> install, and the two web endpoints it reads were written from memory of their APIs, not verified live.
> Expect some first-run fixes. See [Troubleshooting](#troubleshooting).

---

## 1. What it does

- **Tracks system movement:** every jump or login stores each faction's influence, states and conflict
  scores. It shows the change since the last tick.
- **Detects ticks** from the community's maintained tick service (`tick.edcd.io`) and keeps a tick history.
- **Logs your actions:** trade profit, exploration and bio data sales, mission completions, redeemed
  bounties and combat bonds, crimes and murders.
- **Judges each action** against the faction's current state (Election, War, Civil War, or none) using an
  editable rule table: *helping*, *no effect*, or *hurting*.
- **Logs failed and abandoned missions** as hurting actions on the faction that gave them, and counts search and rescue.
- **Labels each faction** as native, player or npc (TYPE column in the Overview, [P] / [N] marks elsewhere), and never warns that a native faction will retreat.
- **Tracks your open missions:** every mission you accept, with the faction it will move and what finishing it would do
  *right now* under that faction's current state (helping, no effect, hurting), plus expiry and reward. Finished ones move to a history list.
- **Warns about risk:** factions near the retreat or expansion line, with a 7-day trend per faction, and a
  warning when you helped a faction last tick but it still lost influence.
- **Tracks conflict zone kills** (kill bonds) against the active war or civil war they belong to.
- **Keeps a tick history:** a report per tick that pairs what the tick did with what you did the day before.
- **Tallies your effort** per faction per tick: counted vs wasted credits, mission + marks and a net score, next to the faction's real movement.
- **Shows history:** an influence chart, conflict days won, and an action log with CSV export and a
  copy-to-clipboard summary for squadron reports.
- **Imports your recent journals** on first run (about 7 days by default), so the chart, tally and action log
  have data from day one. It only adds events older than anything already recorded, so it never duplicates.
- **Imports history** from [eddb2](https://eddb2.io) (last 14 days, optional, needs your own API key) for the current system, for the chart, trend and tick changes.
- **Edits its own rules:** click a cell in the RULES tab. Rule sets carry a name, a version and a "last verified" date,
  and can be exported, imported and re-scored against your history.
- **Protects your data:** a schema version with safe migration, a rolling daily backup, backup and restore, and
  pruning of systems you have not visited for a while.
- **Polish:** sortable tables, remembered window size, position and tab, and a colour-blind-safe palette.

### What it cannot do

- It cannot say **which commander or squadron** caused a change. The game does not publish that. It shows net
  movement, and your own contribution from your own journal.
- Squadron information is limited to the game's `SquadronFaction` flag (your own squadron's faction)
  plus a manual faction-to-squadron map you maintain in settings.
- The exact influence value of an action is not published. The credits columns show what you earned,
  not how much influence it gave. The TALLY tab adds up effort, never measured influence. The only influence
  signal the game gives is the + / ++ / +++ mark on completed missions, and the tally reports those as "mission +".
- Actions older than the journal import window (default about 7 days, up to 60) are not logged. Missions you
- Odyssey coverage is limited to what the journal reports through the events listed in section 6: on-foot missions,
  organic data sales, bounties and kill bonds. Other on-foot activity is not tracked.
- The influence penalty for failed or abandoned missions, and the effect of search and rescue, are community-derived
  guesses in the rule table. Check them in the RULES tab.
  accepted before the window have no stored route, so their roles are inferred.

---

## 2. Requirements

| Requirement | Detail |
|---|---|
| EDMarketConnector | 5.x or later (needs `plugin_start3`, `plugin_app`, `plugin_prefs` support) |
| Python | The interpreter bundled with EDMC. No separate install. Developed against 3.12. |
| Internet | Optional but recommended: tick detection and eddb2 history. Without it, the plugin still works from your journals alone; deltas fall back to "vs previous snapshot". |
| Third-party packages | **None.** Standard library only. Nothing to `pip install`. |

---

## 3. Installation

1. In EDMC open **File → Settings → Plugins → Open** to find the plugins folder.
2. Copy this whole `Undertow` folder into it (the folder must contain `load.py`).
3. Restart EDMC.
4. The panel appears in the EDMC main window. Click **[open]** for the tabbed window.

To uninstall, close EDMC and delete the `Undertow` folder.

### Files in the folder

| File | Purpose | Created by |
|---|---|---|
| `load.py` | The plugin (single file) | You (shipped) |
| `README.md` | This document | You (shipped) |
| `rules.json` | Which actions count in which state | Plugin, first run |
| `settings.json` | Tracked factions, squadron map, eddb2 API key, journal folder, import days | Plugin, first run; also written by the settings screen |
| `data.json` | Saved snapshots, conflict history, action log, tick history | Plugin, saved periodically and on exit |
| `backups/` | Rolling daily backups plus safety copies made before migrations, prunes, imports and rule resets | Plugin |
| `tests/` | Automated tests (not needed to run the plugin) | You (shipped) |

Deleting `data.json` resets all history. Deleting `rules.json` or `settings.json` restores defaults.

---

## 4. Using it

### EDMC main panel

A deliberately small summary: current system, tick age, up to five factions (your tracked and squadron
factions first) with influence %, change, and a verdict symbol:

| Symbol | Meaning |
|---|---|
| ★ | A faction you track, or your squadron's faction |
| ▲ | Your actions this tick are helping the faction |
| • | Your actions had no effect in that faction's current state |
| ▼ | Your actions are hurting the faction |
| ⚔ | Conflict zone kills you earned for this faction since the tick count in an active war |
| ⚠ | You helped this faction last tick
| ‼ | Risk: near or past the retreat line, or near or past the expansion line |

### Tabbed window (click **[open]**)

Eight tabs, in the order you use them (SETTINGS holds the data and diagnostics pages, switch with the buttons top right). Every tab uses the same layout: filters top left, actions bottom right (**COPY SUMMARY**, then **EXPORT CSV**
as the rightmost button), **REFRESH** always top right.

| Tab | Shows |
|---|---|
| **OVERVIEW** | Where things stand in the current system. A headline per faction of yours (influence, state, effort since the tick, open missions helping / wasted / hurting), one row per faction (influence, change at the latest tick, 7-day trend, type native / player / npc / ?, state, pending and recovering states, squadron tag, **conflict zone kills**, your effort since the tick), risk (‼) and warning (⚠) lines, and a **conflicts section** underneath: kind, status, days won per side with the change, your kills for each side and whether they count |
| **MISSIONS** | **OPEN** (default): each open mission with the faction(s) it moves (`origin` = issuer in the system you took it, `target` = the faction a violent mission hits, `dest` = receiver, shown as `?` because the game names it only at hand-in), **EFFECT NOW** (helping / no effect / hurting under the faction's *current* state, and which state), expiry and reward. **TICK / PREV / 24H / 7D**: finished missions with what each did to each faction (failed and abandoned ones included). **ALL / MINE** limits rows to your factions. **CLEAR OPEN LIST** forgets every open mission (use it when the game shows none). Copy a summary or export CSV |
| **ACTIONS** | Your logged actions (TICK / PREV / 24H / 7D / ALL, all systems or current), verdict per action, credits spent on actions that did not count. Copy a squadron-ready summary or export CSV |
| **TALLY** | Your effort, in two views (toggle **VIEW** top right). **By faction:** credits in actions that counted, credits wasted, mission + marks split by whether the faction was the mission's **origin** or **destination**, net score (helping minus hurting), helping / no-effect / hurting counts, and the faction's real influence change since the tick. **By mission:** completed missions with each faction and system moved. Same range filters as ACTIONS. **REAL Δ** is filled in for PREV and shows *pending* for TICK. Copy a summary or export CSV. This is an **effort tally, not measured influence** |
| **INFLUENCE** | Influence-over-time chart (24H / 7D / 30D / ALL) with tick markers. Tracked factions are drawn thicker. Export the plotted data as CSV |
| **TICKS** | A report per past tick (last 3 / 6 / 10): for each faction you moved or track, or that moved 1 point or more, the influence after the tick, what the tick changed, your net effort and counted credits in the day before it, and a RESULT such as `helped -> lost`. Copy a summary or export CSV |
| **RULES** | The rule grid. **Click a cell** to cycle it (· default → ● counts → ○ does not count → ▼ inverted). Shows the rule set's name, version and last-verified date. Buttons: **RESET**, **ADD STATE**, **MARK VERIFIED**, **RE-SCORE** (re-judge past actions with the current rules), **IMPORT**, **EXPORT** |
| **SETTINGS** → DATA | Every system you have data for with last-seen date, snapshot, action and kill counts, and a STALE flag against the 30D / 60D / 90D / 180D horizon. Buttons: **PRUNE NOW**, **IMPORT BACKUP**, **BACKUP NOW** |
| **SETTINGS** → DIAGNOSTICS | Health checks with OK / WARN / FAIL: tick sources, current tick, eddb2 history per system (plus a sample of the last response), journal folder, journal import result, **vouchers redeemed** (logged / seen per type, with a warning when bounties or combat bonds could not be attributed), saving, and whether live journal events are arriving. Recent journal events and errors are listed underneath. Buttons: **RE-CHECK TICK**, **RUN IMPORT** (re-run the journal import) and **FILL GAPS** (read the journals again and add any actions or kill bonds that are missing, without duplicating anything or touching snapshots) and **COPY REPORT** (paste it when asking for help) |

**REFRESH** reloads `rules.json` and `settings.json` and redraws.

**Column widths:** drag the right edge of a column title to resize it (the cursor changes at the edge); double-click the edge to restore the default. Widths are remembered per table (`col_widths` in settings.json).

**Sorting:** click a column header in OVERVIEW, ACTIONS, TALLY (by faction) and DATA to sort (again for
descending, a third time to clear). **Window:** size, position and last tab are remembered in `settings.json`; a saved
position that is now off-screen is ignored.

### Settings (EDMC → Settings → Plugins → Undertow)

- **Tracked factions:** comma separated names, starred in the panel and window.
- **Squadron map:** one `Faction=TAG` per line.
- **eddb2.io API key:** optional. See [Influence history from eddb2](#influence-history-from-eddb2).
- **Journal folder:** blank for automatic detection (EDMC's setting, then the standard game folders).
- **Journal import days:** how far back the import reads (1-60, default 7). Press **RUN IMPORT** on the
- **Colour-blind-safe palette:** blue and yellow instead of green and red, and an Okabe-Ito chart palette. The words
  Use **FILL GAPS** to re-read the same window and add anything that was missed (for example after an update fixed a bug).
  helping / hurting always accompany the colour. Applies immediately.
- **Look up player factions on EDSM:** on by default; turn it off to stop all EDSM requests (your own overrides
  in `settings.json` still apply).
- **Backups:** the rolling daily backup is also checked hourly while EDMC is open, so a session left running for days still gets one.
- **Auto-prune:** on by default. At startup, after a backup, drops systems not seen for 90 days and actions older than
  365 days (`prune_days` and `prune_actions_days` in `settings.json`). The current system is never pruned.
  DIAGNOSTICS tab after raising it to pull in older days.

### The MISSIONS tab: how the effect is worked out

When you accept a mission Undertow stores the issuing faction, the system you took it in, the destination, the reward, the expiry,
the target faction of violent missions and the game's influence marks. EFFECT NOW applies your rule table to the faction's
*current* state: a peaceful mission for a faction in a war shows *no effect*, a massacre mission for a faction in an Election
shows *no effect*, and so on, so it changes if the state changes before you hand in. The receiving faction of a delivery is
not known until hand-in (the game reports it only in the completion event), so that row shows `?`. Missions accepted before Undertow
was running are unknown (entries saved by versions before 1.0 are dropped on load, and expired ones a day after they expire); at each login the game's own list of active missions removes any that finished or failed while the plugin was off.

### Effort versus result: how ticks line up

The BGS applies your actions **at the next tick**. So:

- **YOUR EFFORT** (Overview, TICK range) is work done since the latest tick. Its result does not exist yet.
- **PREV** (Actions, Tally) is the day before the latest tick. The latest tick's change is the result of that work.
- The **TICKS** tab shows this pairing for each past tick, and the ⚠ warning uses it.

Ticks are known from the EDCD tick service (the latest tick, polled every 15 minutes, plus a 14-day history list fetched once per session), and the ticks seen while
the plugin ran. Per-tick results need a snapshot on both sides of the tick, which the journal import and the
eddb2 history usually provide.

### Faction types: native, player, npc

**Native** (Inara's definition) means the faction was established in that system, its home system, so it can never be removed
or retreat from it. Only factions that expanded in can retreat. A faction is native in exactly one system, and a player
faction can be native at its home too (shown `player·N`, mark `[PN]`).

The journal does not say any of this, so Undertow combines these sources:

1. **`faction_homes`** in `settings.json`: `{"Some Faction": "Home System"}`. Authoritative; the only way to mark a player faction's
   home. A faction is native in that system and not native anywhere else.
2. **Player or not:** your own squadron's faction (the journal flags it), your `faction_types` override (`player` or `npc`), or
   **EDSM**, which publishes an `isPlayer` flag per faction. Undertow asks once per system you visit (the system name only),
   keeps the answers 30 days in `data.json`, and pauses for an hour after three failed requests.
3. **A name rule of thumb for NPCs:** system-generated faction names contain their home system's name (the BGS community's
   own shortcut), so a non-player faction named for the system you are in is labelled **native**. This is a heuristic, not game
   data: it can miss a native with an unusual name, or mislabel a faction whose name happens to match. Fix those with `faction_homes`.

Any other NPC is **npc** (typically one that expanded in), and `?` means no answer yet (offline, or EDSM does not know the system).
If the type is unknown but the name matches the system, retreat warnings are still suppressed rather than risk a false alarm.

The TYPE column is in OVERVIEW; `[P]` `[N]` `[PN]` are appended to faction names in the EDMC panel, the OVERVIEW conflicts section and TALLY (by faction).

### Risk lines and trend

- **TREND** is the average influence change per day over the last 7 days of snapshots. It is a trend, not a forecast.
- **Retreat and expansion lines** default to 2.5% and 75%, with a 3-point warning margin (`retreat_below`, `expansion_above` and
  `risk_margin` in `settings.json`). The 2.5% retreat line follows the BGS community's collected guide; an earlier version of
  Undertow used 5%, and an unchanged 5% in your `settings.json` is upgraded to 2.5% automatically. The 75% expansion line is
  still a community figure I could not verify.
- A faction is flagged when it is in retreat, below the retreat line, or near it and falling, **but never a native faction**
  (it cannot retreat) and never in a system with 3 or fewer factions (retreat cannot start there). It is also flagged when it is
  above the expansion line, or near it and rising.

### Conflict zone kills

Kill bonds come from the game's `FactionKillBond` event and are stored per system with the awarding and victim
faction. A kill is attributed to a conflict when the two factions are its two sides, and the `cz_kill` rule decides
whether it counts (war and civil war: yes; election and no conflict: no). Bond value is paid, and counted in the
tally, only when you redeem it, so kills are shown in the OVERVIEW conflicts section and not added to the credit tally.
Conflict zone wins themselves (the days won) are not an event the game logs, so only kills are tracked.

### Tick deltas: how "change" is computed

1. If the tick time is known and you have a snapshot from before it and after it: change **since tick**.
2. If your latest snapshot is older than the tick: shown as **stale** (visit the system again).
3. Otherwise: change **vs previous snapshot**.

Imported eddb2 history can feed step 1 for a system you did not visit before the tick.

### Influence history from eddb2

Create a free API key on your eddb2.io account page and paste it in EDMC → Settings → Plugins → Undertow. Do not share it.
It is stored **unencrypted** in `settings.json`; it is left out of backups and diagnostics reports.

When you jump into a system, Undertow asks for its factions and then each one's daily influence (about 10 requests, at most once per
system per 30 minutes; eddb2 allows 20,000 a day). Limits:

- **One value per day, with no time of day.** It is filed at the end of that day, so a change computed from it can cover up to two ticks.
  Today's value is ignored, and so is any day you observed yourself.
- **Influence only.** States, conflicts and war scores come from your journals.
- **Not verified live.** The request and response format come from eddb2's documentation. Check DIAGNOSTICS after your first jump.

---

## 5. Rules (`rules.json`)

Structure: `state → action category → multiplier`. `1` counts, `0` does not count, `-1` inverts.
Crime and murder carry an intrinsic negative effect on the victim faction, so `1` means "this hurts them".

Categories: `trade`, `exploration`, `mission_peaceful`, `mission_violent`, `mission_failed`, `search_rescue`,
`bounty`, `combat_bond`,
`crime`, `murder`, `cz_kill` (a conflict zone kill bond).

New categories added by newer versions are merged into your `rules.json` automatically, without touching
your edits.

State lookup order: an **active conflict** involving the faction (election / war / civil war) first, then
the faction's other active states, then `default`.

Shipped defaults:

| Action | default | election | war | civilwar |
|---|---|---|---|---|
| Trade profit | counts | counts | no | no |
| Exploration / bio data | counts | counts | no | no |
| Mission (peaceful) | counts | counts | no | no |
| Mission (violent) | counts | no | counts | counts |
| Mission failed / abandoned | hurts | hurts | hurts | hurts |
| Search & rescue | counts | counts | no | no |
| Bounty voucher | counts | no | no | no |
| Combat bond | counts | no | counts | counts |
| Crime | hurts victim | hurts victim | hurts victim | hurts victim |
| Murder | hurts victim | hurts victim | hurts victim | hurts victim |
| Conflict zone kill | no | no | counts | counts |

**These defaults are my best reading of community documentation, not official rules.** War and civil war are the
least certain. Frontier changes BGS mechanics over time, so verify against current community sources and
edit the grid in the RULES tab. Add your own states with **ADD STATE** (for example `lockdown`).

---

### Editing, versioning and sharing rules

- Clicking a cell saves `rules.json` immediately and raises `_meta.version` by one. Past actions keep their old
  verdicts until you press **RE-SCORE**, which re-judges them with the current rules (actions logged by very old versions
  cannot be re-scored and are skipped).
- `_meta` holds the rule set's `name`, `version`, `last_verified` (`YYYY-MM-DD` or `null`) and `notes`. The shipped
  defaults are **never verified**: press **MARK VERIFIED** after you have checked them against current community sources.
- **EXPORT** writes the rule set to a file you can share. **IMPORT** checks it first (known categories, values of -1, 0 or 1,
  a `default` state, a valid date), asks for confirmation, and saves your current `rules.json` into `backups/`.
- An invalid `rules.json` is reported on the DIAGNOSTICS tab and the shipped defaults are used for that session. The file is
  left alone so you can fix it.

---

## 6. Third-party tools and services

### Software it depends on (all provided by EDMC or Python)

| Component | Used for | Notes |
|---|---|---|
| **EDMarketConnector** (EDCD, GPLv2) | Plugin host, journal monitoring, settings window | Plugin API: `plugin_start3`, `plugin_app`, `journal_entry`, `plugin_prefs`, `prefs_changed`, `plugin_stop` |
| `config` (EDMC module) | Reads `appname` for log naming | Falls back gracefully outside EDMC |
| `myNotebook` (EDMC module) | Themed widgets on the settings screen | Optional import |
| **Python standard library** | `tkinter` (UI), `json`, `csv`, `datetime`, `threading`, `queue`, `urllib`, `logging`, `math`, `os`, `time`, `collections` | No external packages |

### Web services it contacts (outbound only, HTTPS GET)

| Service | URL | Used for | What is sent |
|---|---|---|---|
| EDCD tick service (community) | `https://tick.edcd.io/api/tick` | The latest galaxy tick, polled every 15 minutes | A plain GET with User-Agent `EDMC-Undertow/1.0.0`. Nothing else |
| EDCD tick service, history | `https://tick.edcd.io/api/ticks?start=YYYY-MM-DD` | Tick history for the TICKS tab (last 14 days), once per session and on RE-CHECK TICK | Same as above, plus a start date |
| eddb2 API (optional) | `https://eddb2.io/api/v1/systems/<system id>` and `/factions/<id>/influence?system_id64=<system id>&days=14` | Daily influence history for the system you are in | The **system and faction ids** and **your API key**, plus normal HTTP metadata (your IP address). Only if you enter a key |

EDSM (`https://www.edsm.net/api-system-v1/factions?systemName=<system>`) is used only to learn which factions are
player factions. It receives the system name plus normal HTTP metadata (your IP address), can be switched off in
settings, and is looked up at most once per system per hour (and only while a faction there is unknown or older than
30 days). EDSM is run by a third party.

The older Zoy's Tick Detector (`tick.infomancer.uk`) is deliberately **not** used: its author asks not to be
polled. eddb2 is used only for per-system influence history (optional). A rejected key is not retried, and a rate-limit answer is honoured. After three failed requests in a row it is
paused for an hour, then two, four and so on up to a day while it keeps failing, and the DIAGNOSTICS tab says so (EDSM
lookups back off the same way).

Nothing else is uploaded: no commander name, credits, journal contents or action log. Everything else stays
in the plugin folder. The plugin does not write to EDDN and does not use the Frontier cAPI.

These services are run by third parties. Their availability, response format and terms can change without
notice. Please be a considerate client: the plugin already rate-limits itself.

### Journal events consumed

`LoadGame` (commander name only), `FSDJump`, `Location`, `CarrierJump` (faction snapshots and conflicts), `Docked` / `Undocked` (station faction),
`MissionAccepted` / `MissionCompleted`, `MissionFailed` / `MissionAbandoned` (logged as hurting actions on the
faction that gave the mission, using the origin system stored when you accepted it), `Missions` (the game's list of active missions at login: removes finished ones from the open list), `SearchAndRescue`, `RedeemVoucher` (bounties list their factions in `Factions`; combat bonds carry a single `Faction`; both are read) (bounties and
combat bonds), `SellExplorationData`, `MultiSellExplorationData`, `SellOrganicData`, `MarketSell` (profit only,
legal goods only), `CommitCrime`, `FactionKillBond` (conflict zone kills).

Courier and delivery missions give influence to **two** factions: the origin faction in the origin system and the
destination faction in the destination system. Undertow remembers the origin system and destination when you
accept a mission, then logs each faction the completion moved with its own system and role. The reward is
credited to every faction that gained, but the totals count it once. Missions accepted before Undertow was
installed have no stored route, so their roles are inferred from the faction order the game reports.

Missions are classed as violent when the mission name contains `massacre`, `assassin`, `piracy`, `hitlist`,
`kill` or `disable`; otherwise peaceful. Mission effects use the influence trend the game reports
(`UpGood`, `DownBad`, and so on) together with the rule table.

---

## 7. Architecture

```
EDMC journal ──► journal_entry() ──► Tracker.on_journal()
                                        ├─ handle_system()   snapshots, conflicts, conflict history
                                        ├─ handle_mission()  mission effects
                                        └─ add_action()      applies rules.json -> effect -1/0/+1

Background threads (never touch UI or state directly):
  UndertowTick    ─► sets tick time every 10 min
  UndertowHistory ─► fetches eddb2 history ─► queue ─► merged on the main thread
  UndertowImport  ─► reads old journal files ─► replayed on the main thread into a scratch copy of the state,
                     merged by timestamp when finished (live events wait in a buffer meanwhile, and nothing
                     is saved until the merge completes)

UI (main thread): EDMC panel (Tracker.build_ui) and BGSWindow (tabs)
Storage: data.json (atomic write via temp file + replace, versioned schema), backups/ (zip), rules.json, settings.json
```

| Limit | Value |
|---|---|
| Snapshots kept per system | 150 |
| Rolling backups kept | 7 daily, 30 manual, 5 of each safety kind |
| data.json schema version | 2 |
| Actions kept | 3000 |
| Tick poll interval | 10 minutes |
| eddb2 refetch per system | 30 minutes |
| UI refresh | 30 seconds, plus on every relevant journal event |
| Autosave | within 15 seconds of any change, and on exit. The current system is saved too, so the window is populated right after a restart |

---

## 8. Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| Plugin does not load | The folder must contain `load.py`. Check EDMC's log file for a traceback (`Help → Open Log Folder`) and look for `Undertow` |
| "tick unknown" never goes away | `tick.edcd.io` is unreachable from your network (check the two tick lines on the DIAGNOSTICS tab for the exact error), or its answer was not understood. Allow HTTPS to `tick.edcd.io`. Meanwhile deltas fall back to "vs previous snapshot" |
| No imported history | Check the **eddb2** line on DIAGNOSTICS: no key, key rejected, system unknown to eddb2, or an unexpected answer. Send that line and the response sample (never your key) |
| Deltas show "stale" | Your last snapshot is older than the tick. Jump into the system again |
| Verdict shows nothing | No logged actions for that faction since the tick. Trade, exploration and bio sales need you to be **docked** so the station's faction is known |
| Rules edit has no effect on old actions | Edits apply to new actions. Press **RE-SCORE** in the RULES tab to re-judge history |
| Anything seems off | Open the **DIAGNOSTICS** tab. It shows what failed and why. **COPY REPORT** gives you text to paste when asking for help |
| Faction numbers do not change while I fly conflict zones | By design: the game only reports a system's factions when you jump or log in, and they change only at the tick. While you fly, the **KILLS** and **EFFORT** columns (Overview) and **YOUR KILLS** (Conflicts) update live. After the tick, re-enter the system to see the new influence and days won; **PREV** on the Conflicts tab pairs the kills before the tick with that result |
| Combat bonds or bounties I redeemed are missing | Check **Vouchers redeemed** on the DIAGNOSTICS tab. A bounty handed in through a Legal Contact or broker names no faction in the journal, so it cannot be attributed (the tab warns). Versions before 0.7.2 ignored combat bond redemptions entirely: press **FILL GAPS** (raise the import days in settings first if needed) to recover them from your journals |
| Journal import found nothing | Check the DIAGNOSTICS tab: is the journal folder found? Set `journal_dir` in settings if not. It also skips events newer than your earliest recorded data, so a plugin that has been running for a while has little left to import |
| TICKS tab is empty or says no data | Needs at least two known ticks and a snapshot on both sides of each tick. Check **Tick history** on the DIAGNOSTICS tab. Run the journal import and add an eddb2 key |
| Weird layout or fonts | The window uses Consolas. Other systems substitute a monospace font, so column spacing may differ slightly |
| History looks wrong after an update | Open the **DATA** tab and use **IMPORT BACKUP** to restore the safety copy that was made before the migration (or the daily backup). Deleting `data.json` resets everything |
| DIAGNOSTICS says the data file is from a newer Undertow | You have an older version installed than the one that wrote `data.json`. It is deliberately not overwritten. Update the plugin, or restore a backup |
| DIAGNOSTICS says rules.json is invalid | The message names the bad entry. Fix it (or press RESET in the RULES tab). Meanwhile the shipped defaults are used |

---

## 9. Privacy and data

All history is stored locally in `data.json`, and backups in the `backups/` folder (zip files you can copy or delete).
name and your IP address in the optional eddb2 history request (see section 6). Copy summary and CSV
export only write to your clipboard or a file you choose.

---

## 10. Development and tests

From the plugin folder:

```
python -m unittest discover -s tests -v
```

The suite (84 tests)
reports, risk flags, journal import, persistence, migration, backups, pruning, rule editing and rule-set import
validation. No test touches the network. The UI tests build the real window and are skipped on machines without a
display; on Linux use `xvfb-run -a python -m unittest discover -s tests -v`. Run the suite after changing `load.py`.

---

## 11. Credits, trademarks and licence

- Built for EDMarketConnector by EDCD. This plugin is an independent community project and is not
  affiliated with or endorsed by EDCD, eddb2, the tick service's maintainers
- *Elite Dangerous* is a trademark of Frontier Developments plc.
- Rule tables are derived from publicly shared community knowledge of BGS mechanics.
- **Licence:** none has been chosen yet. Add one before redistributing. (EDMC itself is GPLv2. Plugins that
  are distributed publicly are commonly released under a compatible licence such as GPLv2 or MIT.)
