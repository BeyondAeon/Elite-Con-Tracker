#!/usr/bin/env python3
"""
Elite Dangerous Construction Tracker
====================================

Watches your Elite Dangerous journal folder (read-only) and shows one tab per
colonisation construction site.

* Dock at a construction site  -> a tab for that site is created / selected.
* Every depot update, delivery ("sell"), dock, undock or cargo change refreshes
  the tab: required / delivered / remaining / in hold / still to buy.
* Land at any station and open its Commodity Market -> goods on the tab that
  are needed AND for sale there are highlighted green (with stock and price).

Colours:  green = needed and for sale here   blue = fully covered by your hold
          grey  = done

The app only READS the journal folder. The only file it ever writes is
config.json (next to this script / the .exe) when you press Save in Settings.

Run:        python elite_tracker.py
Console:    python elite_tracker.py --dump [--dir "C:\\path\\to\\journals"]
Build exe:  build_exe.bat
"""

import json
import math
import os
import sys
from pathlib import Path

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
except ImportError:  # headless (e.g. --dump on a box without Tk)
    tk = None

APP_NAME = "Elite Construction Tracker"
APP_DIR = (Path(sys.executable).parent if getattr(sys, "frozen", False)
           else Path(__file__).resolve().parent)
CONFIG_PATH = APP_DIR / "config.json"

DEFAULTS = {
    "journal_dir": str(Path.home() / "Saved Games" / "Frontier Developments"
                       / "Elite Dangerous"),
    "cargo_capacity": 1218,   # tonnes per load
    "poll_seconds": 1.0,      # how often the journal is checked
    "history_journals": 2,    # recent journals replayed at start-up
}


# --------------------------------------------------------------------------
# config
# --------------------------------------------------------------------------
def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG_PATH, encoding="utf-8") as fh:
            cfg.update(json.load(fh))
    except (OSError, ValueError):
        pass
    return cfg


def save_config(cfg):
    with open(CONFIG_PATH, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2)


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def norm(name):
    """'$FruitAndVegetables_name;' / 'fruitandvegetables' -> 'fruitandvegetables'"""
    n = (name or "").strip().lower().strip("$;")
    if n.endswith("_name"):
        n = n[:-5]
    return n


def is_construction(station_type, station_name):
    return ((station_type or "").endswith("ConstructionDepot")
            or "Construction Site" in (station_name or ""))


def short_name(full):
    return (full or "").split(": ", 1)[-1]


# --------------------------------------------------------------------------
# data model
# --------------------------------------------------------------------------
class Site:
    def __init__(self, market_id):
        self.market_id = market_id
        self.name = ""
        self.system = ""
        self.items = {}          # key -> {name, required, provided, payment}
        self.progress = 0.0
        self.complete = False
        self.failed = False
        self.updated = ""
        self.pinned = False      # docked at it live this session
        self.hidden = False      # user closed the tab

    @property
    def title(self):
        base = short_name(self.name) or "Site %s" % self.market_id
        return base + ("  \u2713" if self.complete else "")


class Engine:
    """Reads journals and keeps the current state. No GUI code in here."""

    AUX = ("Cargo.json", "Market.json")

    def __init__(self, cfg):
        self.cfg = cfg
        self.jdir = Path(os.path.expandvars(os.path.expanduser(cfg["journal_dir"])))
        self.sites = {}
        self.hold = {}
        self.market = None
        self.loc = {"system": "", "station": "", "type": "",
                    "market_id": None, "docked": False}
        self.focus = None         # market_id the GUI should select
        self.journal = None
        self.error = ""
        self._pos = 0
        self._buf = b""
        self._mt = {n: None for n in self.AUX}
        self._tick = 0
        self._live = False
        self._changed = False

    # ---- journal files -------------------------------------------------
    def _journals(self):
        try:
            files = [p for p in self.jdir.glob("Journal.*.log") if p.is_file()]
        except OSError:
            return []
        return sorted(files, key=lambda p: p.stat().st_mtime)

    def start(self):
        files = self._journals()
        if not files:
            self.error = "No journal files found in %s" % self.jdir
            return
        self.error = ""
        for path in files[-max(1, int(self.cfg["history_journals"])):]:
            self.journal, self._pos, self._buf = path, 0, b""
            self._read_new()
        self._live = True
        self._load_aux(force=True)
        self._changed = True

    def poll(self):
        """Process new data. Returns True if anything changed."""
        self._tick += 1
        self._changed = False
        if self.journal is not None:
            self._read_new()
        if self._tick % 5 == 0 or self.journal is None:
            files = self._journals()
            if files and files[-1] != self.journal:
                self.journal, self._pos, self._buf = files[-1], 0, b""
                self.error = ""
                self._read_new()
            elif not files and self.journal is None:
                self.error = "No journal files found in %s" % self.jdir
        self._load_aux()
        return self._changed

    def _read_new(self):
        try:
            size = self.journal.stat().st_size
            if size < self._pos:
                self._pos, self._buf = 0, b""
            if size == self._pos:
                return
            with open(self.journal, "rb") as fh:
                fh.seek(self._pos)
                data = fh.read(size - self._pos)
        except OSError:
            return
        self._pos += len(data)
        lines = (self._buf + data).split(b"\n")
        self._buf = lines.pop()
        for raw in lines:
            raw = raw.strip()
            if not raw:
                continue
            try:
                ev = json.loads(raw.decode("utf-8", "ignore"))
            except ValueError:
                continue
            self._apply(ev)

    # ---- Cargo.json / Market.json -------------------------------------
    def _load_aux(self, force=False):
        for name in self.AUX:
            path = self.jdir / name
            try:
                mt = path.stat().st_mtime
            except OSError:
                continue
            if not force and mt == self._mt[name]:
                continue
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
            except (OSError, ValueError):
                continue            # mid-write; try again next tick
            self._mt[name] = mt
            if name == "Cargo.json":
                self._set_hold(data.get("Inventory", []))
            else:
                self._set_market(data)

    def _set_hold(self, inventory):
        hold = {}
        for it in inventory:
            k = norm(it.get("Name"))
            hold[k] = hold.get(k, 0) + int(it.get("Count", 0))
        if hold != self.hold:
            self.hold = hold
            self._changed = True

    def _set_market(self, data):
        items = {}
        for it in data.get("Items", []):
            if int(it.get("Stock", 0)) > 0:
                k = norm(it.get("Name"))
                items[k] = {"name": it.get("Name_Localised") or k.title(),
                            "stock": int(it["Stock"]),
                            "price": int(it.get("BuyPrice", 0))}
        self.market = {"market_id": data.get("MarketID"),
                       "station": data.get("StationName", ""),
                       "system": data.get("StarSystem", ""),
                       "items": items}
        self._changed = True

    def market_here(self):
        m = self.market
        if (m and self.loc["docked"] and m["market_id"] is not None
                and m["market_id"] == self.loc["market_id"]):
            return m
        return None

    # ---- events --------------------------------------------------------
    def _site(self, market_id):
        s = self.sites.get(market_id)
        if s is None:
            s = self.sites[market_id] = Site(market_id)
        return s

    def _set_location(self, ev, docked):
        self.loc["system"] = ev.get("StarSystem", self.loc["system"])
        self.loc["docked"] = docked
        self.loc["station"] = ev.get("StationName", "") if docked else ""
        self.loc["type"] = ev.get("StationType", "") if docked else ""
        self.loc["market_id"] = ev.get("MarketID") if docked else None
        if docked and is_construction(ev.get("StationType"), ev.get("StationName")):
            s = self._site(ev.get("MarketID"))
            s.name = ev.get("StationName") or s.name
            s.system = ev.get("StarSystem") or s.system
            if self._live:
                s.pinned, s.hidden = True, False
                self.focus = s.market_id

    def _apply(self, ev):
        t = ev.get("event")
        if t == "Location":
            self._set_location(ev, bool(ev.get("Docked")))
        elif t == "Docked":
            self._set_location(ev, True)
        elif t == "Undocked":
            self._set_location({"StarSystem": self.loc["system"]}, False)
        elif t in ("FSDJump", "CarrierJump"):
            self._set_location(ev, bool(ev.get("Docked")))
        elif t == "ColonisationConstructionDepot":
            self._depot(ev)
        elif t == "ColonisationContribution":
            self._contribution(ev)
        elif t in ("Cargo", "Market"):
            pass                    # Cargo.json / Market.json are read directly
        else:
            return
        self._changed = True

    def _depot(self, ev):
        s = self._site(ev.get("MarketID"))
        items = {}
        for r in ev.get("ResourcesRequired", []):
            k = norm(r.get("Name"))
            items[k] = {"name": r.get("Name_Localised") or k.title(),
                        "required": int(r.get("RequiredAmount", 0)),
                        "provided": int(r.get("ProvidedAmount", 0)),
                        "payment": int(r.get("Payment", 0))}
        s.items = items
        s.progress = float(ev.get("ConstructionProgress", 0.0))
        s.complete = bool(ev.get("ConstructionComplete"))
        s.failed = bool(ev.get("ConstructionFailed"))
        s.updated = ev.get("timestamp", "")

    def _contribution(self, ev):
        s = self.sites.get(ev.get("MarketID"))
        if not s:
            return
        for c in ev.get("Contributions", []):
            it = s.items.get(norm(c.get("Name")))
            if it:
                it["provided"] = min(it["required"],
                                     it["provided"] + int(c.get("Amount", 0)))
        s.updated = ev.get("timestamp", "")

    # ---- derived data for the GUI -------------------------------------
    def rows(self, site):
        market = self.market_here()
        rows = []
        for k, it in site.items.items():
            remaining = max(it["required"] - it["provided"], 0)
            held = self.hold.get(k, 0)
            tobuy = max(remaining - held, 0)
            m = market["items"].get(k) if market else None
            if remaining == 0:
                tag = "done"
            elif tobuy == 0:
                tag = "covered"
            elif m:
                tag = "avail"
            else:
                tag = ""
            rows.append({"key": k, "name": it["name"], "required": it["required"],
                         "provided": it["provided"], "remaining": remaining,
                         "hold": held, "tobuy": tobuy,
                         "stock": m["stock"] if m else None,
                         "price": m["price"] if m else None, "tag": tag})
        order = {"avail": 0, "": 1, "covered": 2, "done": 3}
        rows.sort(key=lambda r: (order[r["tag"]], -r["remaining"], r["name"]))
        return rows

    def summary(self, site, rows):
        cap = max(int(self.cfg["cargo_capacity"]), 1)
        remaining = sum(r["remaining"] for r in rows)
        tobuy = sum(r["tobuy"] for r in rows)
        buy_here = sum(min(r["tobuy"], r["stock"]) for r in rows
                       if r["stock"] and r["tobuy"])
        return {"required": sum(r["required"] for r in rows),
                "remaining": remaining, "tobuy": tobuy, "buy_here": buy_here,
                "hold_used": sum(self.hold.values()),
                "loads": math.ceil(tobuy / cap) if tobuy else 0}


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------
def fmt(n):
    return "" if n is None else "{:,}".format(n)


if tk is not None:

    class SiteTab(ttk.Frame):
        COLS = (("item", "Commodity", 200, "w"), ("req", "Required", 80, "e"),
                ("del", "Delivered", 80, "e"), ("rem", "Remaining", 85, "e"),
                ("hold", "In hold", 75, "e"), ("buy", "Still to buy", 90, "e"),
                ("stock", "For sale here", 100, "e"), ("price", "Price", 80, "e"))

        def __init__(self, master, app, site):
            super().__init__(master, padding=6)
            self.app = app
            self.market_id = site.market_id
            self.head = tk.StringVar()
            self.foot = tk.StringVar()
            self.only_needed = tk.BooleanVar(value=True)
            ttk.Label(self, textvariable=self.head,
                      font=("Segoe UI", 11, "bold")).pack(anchor="w")
            bar = ttk.Frame(self)
            bar.pack(fill="x", pady=(2, 4))
            ttk.Checkbutton(bar, text="Only show goods still needed",
                            variable=self.only_needed,
                            command=app.refresh).pack(side="left")
            ttk.Label(bar, text="   green = needed & for sale here   "
                                "blue = covered by hold   grey = done",
                      foreground="#555").pack(side="left")
            frame = ttk.Frame(self)
            frame.pack(fill="both", expand=True)
            self.tree = ttk.Treeview(frame, columns=[c[0] for c in self.COLS],
                                     show="headings", selectmode="browse")
            for cid, text, width, anchor in self.COLS:
                self.tree.heading(cid, text=text)
                self.tree.column(cid, width=width, anchor=anchor,
                                 stretch=(cid == "item"))
            sb = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
            self.tree.configure(yscrollcommand=sb.set)
            self.tree.pack(side="left", fill="both", expand=True)
            sb.pack(side="right", fill="y")
            self.tree.tag_configure("avail", background="#c8f7c5")
            self.tree.tag_configure("covered", background="#d6e8ff")
            self.tree.tag_configure("done", foreground="#999999")
            ttk.Label(self, textvariable=self.foot).pack(anchor="w", pady=(4, 0))

        def update_from(self, engine, site):
            rows = engine.rows(site)
            s = engine.summary(site, rows)
            state = ("COMPLETE" if site.complete else
                     "FAILED" if site.failed else "%.2f%%" % (site.progress * 100))
            self.head.set("%s   \u2014   %s   \u2014   %s" %
                          (short_name(site.name) or site.market_id,
                           site.system, state))
            top = self.tree.yview()[0]
            self.tree.delete(*self.tree.get_children())
            for r in rows:
                if self.only_needed.get() and r["remaining"] == 0:
                    continue
                self.tree.insert("", "end", tags=(r["tag"],), values=(
                    r["name"], fmt(r["required"]), fmt(r["provided"]),
                    fmt(r["remaining"]), fmt(r["hold"]) if r["hold"] else "",
                    fmt(r["tobuy"]), fmt(r["stock"]), fmt(r["price"])))
            self.tree.yview_moveto(top)
            self.foot.set(
                "Remaining %s t   |   Hold covers %s t   |   Still to source %s t "
                "= %d load(s) of %s t   |   Buy here: %s t   |   Updated %s" %
                (fmt(s["remaining"]), fmt(s["remaining"] - s["tobuy"]),
                 fmt(s["tobuy"]), s["loads"], fmt(engine.cfg["cargo_capacity"]),
                 fmt(s["buy_here"]), site.updated.replace("T", " ").rstrip("Z")
                 + (" UTC" if site.updated else "")))

    class SettingsDialog(tk.Toplevel):
        def __init__(self, app):
            super().__init__(app.root)
            self.app = app
            self.title("Settings")
            self.resizable(False, False)
            self.transient(app.root)
            cfg = app.cfg
            self.v_dir = tk.StringVar(value=cfg["journal_dir"])
            self.v_cap = tk.StringVar(value=str(cfg["cargo_capacity"]))
            self.v_poll = tk.StringVar(value=str(cfg["poll_seconds"]))
            self.v_hist = tk.StringVar(value=str(cfg["history_journals"]))
            f = ttk.Frame(self, padding=12)
            f.pack()
            ttk.Label(f, text="Journal folder").grid(row=0, column=0, sticky="w")
            ttk.Entry(f, textvariable=self.v_dir, width=60).grid(row=0, column=1)
            ttk.Button(f, text="Browse\u2026", command=self._browse).grid(row=0, column=2, padx=4)
            ttk.Label(f, text="Cargo per load (t)").grid(row=1, column=0, sticky="w", pady=4)
            ttk.Entry(f, textvariable=self.v_cap, width=10).grid(row=1, column=1, sticky="w")
            ttk.Label(f, text="Check journal every (s)").grid(row=2, column=0, sticky="w")
            ttk.Entry(f, textvariable=self.v_poll, width=10).grid(row=2, column=1, sticky="w")
            ttk.Label(f, text="Recent journals to load at start").grid(row=3, column=0, sticky="w", pady=4)
            ttk.Entry(f, textvariable=self.v_hist, width=10).grid(row=3, column=1, sticky="w")
            ttk.Label(f, foreground="#555",
                      text="Saving writes config.json next to the app. "
                           "The journal folder is never modified.").grid(
                row=4, column=0, columnspan=3, sticky="w", pady=(6, 0))
            b = ttk.Frame(f)
            b.grid(row=5, column=0, columnspan=3, sticky="e", pady=(10, 0))
            ttk.Button(b, text="Save", command=self._save).pack(side="left", padx=4)
            ttk.Button(b, text="Cancel", command=self.destroy).pack(side="left")
            self.grab_set()

        def _browse(self):
            d = filedialog.askdirectory(initialdir=self.v_dir.get() or None,
                                        parent=self)
            if d:
                self.v_dir.set(d)

        def _save(self):
            try:
                cfg = {"journal_dir": self.v_dir.get().strip(),
                       "cargo_capacity": max(1, int(self.v_cap.get())),
                       "poll_seconds": max(0.2, float(self.v_poll.get())),
                       "history_journals": max(1, int(self.v_hist.get()))}
            except ValueError:
                messagebox.showerror(APP_NAME, "Capacity, interval and journal "
                                     "count must be numbers.", parent=self)
                return
            try:
                save_config(cfg)
            except OSError as exc:
                messagebox.showerror(APP_NAME, "Could not write config.json:\n%s"
                                     % exc, parent=self)
                return
            self.app.apply_config(cfg)
            self.destroy()

    class App:
        def __init__(self, root, cfg):
            self.root = root
            self.cfg = cfg
            self.tabs = {}
            root.title(APP_NAME)
            root.geometry("980x600")
            self._style()
            self._menu()
            self.status = tk.StringVar()
            ttk.Label(root, textvariable=self.status, relief="sunken",
                      anchor="w", padding=(6, 2)).pack(side="bottom", fill="x")
            self.nb = ttk.Notebook(root)
            self.nb.pack(fill="both", expand=True, padx=4, pady=4)
            self.empty = ttk.Label(
                root, justify="center", foreground="#555",
                text="No construction sites yet.\n\nDock at a colonisation "
                     "construction site and a tab will appear here.")
            self._start_engine()

        def _style(self):
            st = ttk.Style()

            def fixed_map(option):   # Tk 8.6.9 Treeview tag-colour bug
                return [e for e in st.map("Treeview", query_opt=option)
                        if e[:2] != ("!disabled", "!selected")]
            st.map("Treeview", foreground=fixed_map("foreground"),
                   background=fixed_map("background"))

        def _menu(self):
            m = tk.Menu(self.root)
            f = tk.Menu(m, tearoff=0)
            f.add_command(label="Settings\u2026", command=lambda: SettingsDialog(self))
            f.add_command(label="Rescan journals", command=self.rescan)
            f.add_command(label="Close current tab", command=self.close_tab)
            f.add_separator()
            f.add_command(label="Exit", command=self.root.destroy)
            m.add_cascade(label="File", menu=f)
            self.root.config(menu=m)

        # -- engine lifecycle
        def _start_engine(self):
            self.engine = Engine(self.cfg)
            self.engine.start()
            self.refresh()
            self.root.after(int(float(self.cfg["poll_seconds"]) * 1000), self._tick)

        def _tick(self):
            try:
                if self.engine.poll():
                    self.refresh()
            finally:
                self.root.after(int(float(self.cfg["poll_seconds"]) * 1000),
                                self._tick)

        def rescan(self):
            for t in list(self.tabs.values()):
                t.destroy()
            self.tabs.clear()
            self.engine = Engine(self.cfg)
            self.engine.start()
            self.refresh()

        def apply_config(self, cfg):
            self.cfg = cfg
            self.rescan()

        def close_tab(self):
            cur = self.nb.select()
            for mid, tab in self.tabs.items():
                if str(tab) == cur:
                    self.engine.sites[mid].hidden = True
                    break
            self.refresh()

        # -- drawing
        def refresh(self):
            e = self.engine
            visible = [s for s in e.sites.values()
                       if not s.hidden and (s.pinned or not s.complete)]
            want = {s.market_id for s in visible}
            for mid in list(self.tabs):
                if mid not in want:
                    self.nb.forget(self.tabs[mid])
                    self.tabs.pop(mid).destroy()
            for s in visible:
                tab = self.tabs.get(s.market_id)
                if tab is None:
                    tab = self.tabs[s.market_id] = SiteTab(self.nb, self, s)
                    self.nb.add(tab, text=s.title)
                tab.update_from(e, s)
                self.nb.tab(tab, text=s.title)
            if e.focus in self.tabs:
                self.nb.select(self.tabs[e.focus])
            e.focus = None
            if self.tabs:
                self.empty.place_forget()
            else:
                self.empty.place(relx=0.5, rely=0.5, anchor="center")
            self.status.set(self._status_text())

        def _status_text(self):
            e = self.engine
            if e.error:
                return e.error
            loc = e.loc
            where = loc["system"] or "?"
            if loc["docked"]:
                where += "  \u2014  docked at " + (loc["station"] or "?")
            m = e.market_here()
            if m:
                mk = "market loaded (%d goods in stock)" % len(m["items"])
            elif loc["docked"] and not is_construction(loc["type"], loc["station"]):
                mk = "open the Commodity Market to highlight goods"
            else:
                mk = "no market"
            return "%s   |   %s   |   hold %s t   |   %s" % (
                where, mk, fmt(sum(e.hold.values())),
                e.journal.name if e.journal else "no journal")


# --------------------------------------------------------------------------
# console mode and entry point
# --------------------------------------------------------------------------
def dump(cfg):
    e = Engine(cfg)
    e.start()
    if e.error:
        print(e.error)
        return
    print("journal: %s   location: %s %s   hold: %d t" % (
        e.journal.name, e.loc["system"],
        ("(docked: %s)" % e.loc["station"]) if e.loc["docked"] else "",
        sum(e.hold.values())))
    for s in e.sites.values():
        rows = e.rows(s)
        sm = e.summary(s, rows)
        print("\n== %s [%s] %.2f%% %s remaining %d t, still to buy %d t = %d load(s)"
              % (s.name or s.market_id, s.market_id, s.progress * 100,
                 "COMPLETE" if s.complete else "", sm["remaining"], sm["tobuy"],
                 sm["loads"]))
        for r in rows:
            if r["remaining"]:
                print("   %-28s need %6d  hold %6d  buy %6d  %s" % (
                    r["name"], r["remaining"], r["hold"], r["tobuy"],
                    ("for sale %s @ %s" % (r["stock"], r["price"]))
                    if r["stock"] else ""))


def main():
    cfg = load_config()
    if "--dir" in sys.argv:
        cfg["journal_dir"] = sys.argv[sys.argv.index("--dir") + 1]
    if "--dump" in sys.argv:
        dump(cfg)
        return
    if tk is None:
        print("tkinter is not available in this Python install.")
        return
    root = tk.Tk()
    App(root, cfg)
    root.mainloop()


if __name__ == "__main__":
    main()
