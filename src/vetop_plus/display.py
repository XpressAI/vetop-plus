"""Terminal dashboard with a text rendering path for captures and layout tests."""

import curses
import math
import socket
import time
from collections import deque

TEXT, QUIET, LINE, AQUA, PURPLE, GOLD, GREEN, RED, WHITE, VE_BASE, GPU_BASE = range(11)
PALETTE = (252, 246, 240, 80, 141, 221, 114, 203, 231, 30, 61)
BASIC = (7, 7, 7, 6, 5, 3, 2, 1, 7, 6, 5)
BLOCKS = " ▏▎▍▌▋▊▉█"
LEVELS = " ▁▂▃▄▅▆▇█"
SORTS = [("gflops", "GF/s"), ("scheduled", "Sched"), ("vector", "Vec"), ("rss_kib", "RSS")]


def colors(off=False):
    if off or not curses.has_colors():
        return [0] * len(PALETTE)
    curses.start_color()
    try:
        curses.use_default_colors()
        bg = -1
    except curses.error:
        bg = curses.COLOR_BLACK
    pairs = []
    for idx, fg in enumerate(PALETTE if curses.COLORS >= 256 else BASIC, 1):
        try:
            curses.init_pair(idx, fg, bg)
            pairs.append(curses.color_pair(idx))
        except (curses.error, ValueError):
            pairs.append(0)
    return pairs


def num(x, unit="", digits=1):
    return "—" if x is None else f"{x:.{digits}f}{unit}"


def pct(x):
    return num(x, "%")


def temp(x):
    return num(x, "°C", 0)


def gib(x):
    return num(x / 2**20 if x is not None else None, "G", 2)


def meter(value, width):
    if value is None:
        return ""
    full, eighth = divmod(round(max(0, min(100, value)) * 0.08 * width), 8)
    return "█" * full + (BLOCKS[eighth] if eighth else "")


def safe(s):
    return "".join(ch if " " <= ch <= "~" else "?" for ch in s)


class Canvas:
    def __init__(self, height, width):
        self.h, self.w, self.ops = height, width, []

    def put(self, y, x, text, color=TEXT, bold=False):
        if 0 <= y < self.h and 0 <= x < self.w and text:
            self.ops.append((y, x, text[: self.w - x], color, bold))

    def printout(self):
        lines = [[" "] * self.w for _ in range(self.h)]
        for y, x, t, *_ in self.ops:
            lines[y][x : x + len(t)] = t
        return "\n".join("".join(line).rstrip() for line in lines).rstrip()

    def paint(self, screen, palette):
        screen.erase()
        for y, x, t, color, bold in self.ops:
            try:
                screen.addstr(y, x, t, palette[color] | (curses.A_BOLD if bold else 0))
            except curses.error:
                pass  # Resize or the bottom right cell.
        screen.refresh()


class Panel:
    def __init__(self, canvas, y, x, h, w, title, color, badge=""):
        self.screen, self.y, self.x, self.h, self.width = canvas, y, x, h, w - 4
        self.color = color
        canvas.put(y, x, "╭" + "─" * (w - 2) + "╮", LINE)
        for i in range(1, h - 1):
            canvas.put(y + i, x, "│", LINE)
            canvas.put(y + i, x + w - 1, "│", LINE)
        canvas.put(y + h - 1, x, "╰" + "─" * (w - 2) + "╯", LINE)
        self.put(0, 0, " " + title + " ", color, True)
        if badge and len(badge) + len(title) + 5 <= self.width:
            self.right(0, " " + badge + " ", QUIET)

    def put(self, row, offset, text, color=TEXT, bold=False):
        if offset >= 0 and row < self.h - 1 and offset < self.width:
            self.screen.put(self.y + row, self.x + 2 + offset, text[: self.width - offset], color, bold)

    def right(self, row, text, color=TEXT, bold=False):
        self.put(row, self.width - len(text), text, color, bold)

    def pair(self, row, left, right, lc=QUIET, rc=WHITE):
        self.put(row, 0, left[: max(0, self.width - len(right) - 1)], lc)
        self.right(row, right, rc, True)

    def bar(self, row, x, width, value, color):
        if width > 0:
            self.put(row, x, "─" * width, LINE)
            self.put(row, x, meter(value, width), color)

    def graph(self, row, height, points, color, base):
        values = list(points)[-self.width :]
        start = self.width - len(values)
        for i in range(height):
            y = row + height - i - 1
            grid = ("┈" if i == 0 else "·   ") * self.width
            self.put(y, 0, grid, LINE)
            bars = "".join(
                LEVELS[min(8, max(0, math.ceil(v * height * 0.08) - 8 * i))] if v is not None else " "
                for v in values
            )
            self.put(
                y,
                start,
                "".join(ch if ch != " " else grid[start + j] for j, ch in enumerate(bars)),
                base if i < height // 2 else color,
            )
            for j, ch in enumerate(bars):
                if ch not in (" ", "█") or (
                    ch == "█" and (i == height - 1 or values[j] * height <= (i + 1) * 100)
                ):
                    self.put(y, start + j, ch, color, True)

    def spark(self, row, offset, width, points, color):
        if width <= 0:
            return
        values = list(points)[-width:]
        text = "".join(LEVELS[min(8, max(1, math.ceil(v * 0.08)))] if v else "·" for v in values)
        self.put(row, offset, text.rjust(width, "·"), color)

    def memory(self, row, label, device):
        used, total = device.get("used_kib"), device.get("total_kib")
        value = used / total * 100 if used is not None and total else None
        if total:
            if self.width >= 26:
                detail = f"{gib(used)}/{gib(total)}"
            else:
                u = "—" if used is None else f"{used / 2**20:.1f}"
                detail = f"{u}/{total / 2**20:.0f}G"
        else:
            detail = "—"
        self.put(row, 0, label, QUIET)
        self.bar(row, 6, self.width - 7 - len(detail), value, self.color)
        self.right(row, detail, WHITE)


class View:
    def __init__(self, args):
        self.args = args
        self.ve_nodes = list(getattr(args, "ves", None) or [getattr(args, "ve", 0)])
        self.active_ve = 0
        self.interval = args.interval
        self.host = safe(socket.gethostname().split(".")[0])
        self.threads = False
        self.paused = self.help = False
        self.sort = self.scroll = 0
        self.history = {k: deque(maxlen=600) for k in ("gpu", "rpc", "mem")}
        self.ve_history = {}
        self.current = None

    def _ves(self, d):
        ves = d.get("ves")
        if ves:
            return ves
        ve = d["ve"]
        return [ve if "node" in ve else {**ve, "node": self.ve_nodes[0]}]

    def _ve_series(self, node):
        if node not in self.ve_history:
            self.ve_history[node] = {"ve": deque(maxlen=600), "sched": deque(maxlen=600)}
        return self.ve_history[node]

    def _all_series(self):
        yield from self.history.values()
        for entry in self.ve_history.values():
            yield from entry.values()

    def add(self, data):
        if self.paused:
            return
        self.current = data
        gpu = data["gpu"]
        for ve in self._ves(data):
            node = ve.get("node", self.ve_nodes[0])
            series = self._ve_series(node)
            series["ve"].append(ve["metrics"].get("vector"))
            series["sched"].append(ve.get("scheduled"))
        for key, val in [
            ("gpu", gpu.get("busy")),
            ("mem", gpu.get("memory_busy")),
            ("rpc", data["server"].get("rpc")),
        ]:
            self.history[key].append(val)

    def key(self, k):
        ves = self._ves(self.current) if self.current else []
        n_ves = len(ves)
        if k in (ord("q"), ord("Q"), 27):
            if self.help:
                self.help = False
            else:
                return False
        elif k in (ord("?"), ord("h")):
            self.help = not self.help
        elif k in (ord("v"), ord("]"), curses.KEY_RIGHT):
            if n_ves > 1:
                self.active_ve = (self.active_ve + 1) % n_ves
        elif k in (ord("V"), ord("["), curses.KEY_LEFT):
            if n_ves > 1:
                self.active_ve = (self.active_ve - 1) % n_ves
        elif ord("0") <= k <= ord("9"):
            target = k - ord("0")
            for idx, ve in enumerate(ves):
                if ve.get("node") == target:
                    self.active_ve = idx
                    break
        elif k in (ord("t"), 9):
            self.threads = not self.threads
            self.scroll = 0
        elif k == ord("s"):
            self.sort = (self.sort + 1) % len(SORTS)
            self.scroll = 0
        elif k in (ord(" "), ord("p")):
            self.paused = not self.paused
        elif k in (ord("+"), ord("="), ord("-")):
            if not self.paused:
                self.interval = min(10, max(0.25, self.interval * (2 if k == ord("-") else 0.5)))
                for series in self._all_series():
                    if series:
                        newest = series[-1]
                        series.clear()
                        series.append(newest)
        elif k in (curses.KEY_UP, ord("k")):
            self.scroll = max(0, self.scroll - 1)
        elif k in (curses.KEY_DOWN, ord("j")):
            self.scroll += 1
        elif k == ord("r"):
            for series in self._all_series():
                series.clear()
            self.scroll = 0
        return True

    def devices(self, c, top, split, d):
        ves = self._ves(d)
        gpu = d["gpu"]
        multi = len(ves) > 1
        if not multi:
            slots = [
                (0, split, True, 0, ves[0]),
                (split, c.w - split, False, None, gpu),
            ]
        else:
            cards = [(True, idx, ve) for idx, ve in enumerate(ves)] + [(False, None, gpu)]
            xs = [round(i * c.w / len(cards)) for i in range(len(cards) + 1)]
            slots = [
                (xs[i], xs[i + 1] - xs[i], is_ve, idx, dev)
                for i, (is_ve, idx, dev) in enumerate(cards)
            ]
        for x, w, is_ve, idx, dev in slots:
            if is_ve:
                node = dev.get("node", self.ve_nodes[0])
                m = dev["metrics"]
                prefix = "▶ " if (multi and idx == self.active_ve) else ""
                ident = f"{prefix}VE{node}"
                color, base = AQUA, VE_BASE
                ve_hist = self._ve_series(node)
                series = ve_hist["ve"]
                val = m.get("vector")
            else:
                m = {}
                ident = "GPU" + str(gpu.get("index", self.args.gpu or 0))
                color, base = PURPLE, GPU_BASE
                series = self.history["gpu"]
                val = gpu.get("busy")
            p = Panel(
                c,
                1,
                x,
                top,
                w,
                ident + "  " + safe(dev.get("name", "offline")),
                color,
                num(dev.get("clock"), " MHz", 0),
            )
            if not is_ve and (not dev or "error" in dev):
                p.put(2, 0, "No GPU telemetry", QUIET)
                p.put(3, 0, safe(dev.get("error", "")), QUIET)
                continue
            label = "Vector" if is_ve else "Engine"
            p.put(1, 0, label + "  " + pct(val), color, True)
            rate = (
                num(m.get("gflops"), " GFLOP/s" if p.width >= 38 else " GF/s", 1)
                if is_ve
                else ("VRAM busy " if p.width >= 34 else "Mem ") + pct(gpu.get("memory_busy"))
            )
            if len(rate) + len(label) + 10 <= p.width:
                p.right(1, rate, WHITE, True)
            info = top - 5 if top >= 11 else top - 4
            annotated = top >= 13
            p.graph(2, info - 2 - int(annotated), series, color, base)
            if annotated:
                recent = [v for v in list(series)[-p.width :] if v is not None]
                p.pair(
                    info - 1,
                    "Last " + num(min(p.width, len(series)) * self.interval, " s", 1),
                    "Peak " + pct(max(recent, default=None)),
                    QUIET,
                    QUIET,
                )
            if is_ve:
                if p.width >= 38:
                    p.put(info, 0, "Scheduled " + pct(dev.get("scheduled")), GOLD)
                    p.spark(info, 18, p.width - 31, ve_hist["sched"], GOLD)
                    p.right(info, "Avg VL " + num(m.get("avgvl"), "", 0), WHITE)
                else:
                    left = "Sched " + pct(dev.get("scheduled"))
                    right = "VL " + num(m.get("avgvl"), "", 0)
                    p.put(info, 0, left, GOLD)
                    if p.width >= len(left) + len(right) + 5:
                        p.spark(
                            info,
                            len(left) + 2,
                            p.width - len(left) - len(right) - 4,
                            ve_hist["sched"],
                            GOLD,
                        )
                    if p.width >= len(left) + len(right) + 1:
                        p.right(info, right, WHITE)
            else:
                p.pair(
                    info,
                    (
                        "Limit " + num(gpu.get("power_limit_w"), " W", 0)
                        if gpu.get("vendor") == "nvidia"
                        else "Hotspot " + temp(gpu.get("junction"))
                    ),
                    "Mem " + num(gpu.get("memory_clock"), " MHz" if p.width >= 26 else "M", 0),
                )
                if p.width >= 34:
                    p.spark(info, 14, p.width - 28, self.history["mem"], PURPLE)
            p.memory(info + 1, "HBM" if is_ve else "VRAM", dev)
            src = " (12V)" if (dev.get("power_source") == "12V" and p.width >= 26) else ""
            sep = "   " if p.width >= 26 else " "
            sensor = temp(dev.get("temp")) + sep + num(dev.get("watts"), " W") + src
            right = (
                "Fan " + num(dev.get("fan_percent"), "%", 0)
                if dev.get("vendor") == "nvidia"
                else num(dev.get("fan"), " rpm", 0)
            )
            p.pair(info + 2, sensor, right, TEXT, QUIET)
            if top >= 11:
                detail = (
                    "HBM " + temp(dev.get("hbm_temp")) if is_ve else "GTT " + gib(gpu.get("gtt_kib"))
                )
                if dev.get("vendor") == "nvidia":
                    free = (
                        (gpu["total_kib"] - gpu["used_kib"])
                        if gpu.get("total_kib") and gpu.get("used_kib") is not None
                        else None
                    )
                    detail = "Free " + gib(free)
                p.pair(info + 3, detail, dev.get("pcie") or "—", QUIET, QUIET)

    def cores(self, c, y, h, split, d):
        ves = self._ves(d)
        ve = ves[min(self.active_ve, len(ves) - 1)]
        rows = ve["cores"]
        badge = (
            "THROTTLED"
            if ve.get("throttle")
            else f"{ve.get('pmc_threads', 0)}/{len(ve['threads'])} counters"
        )
        title = f"Vector cores  VE{ve.get('node', 0)}" if len(ves) > 1 else "Vector cores"
        p = Panel(c, y, 0, h, split, title, AQUA, badge)
        if ve.get("throttle"):
            p.right(0, " THROTTLED ", RED, True)
        if "error" in ve:
            p.put(2, 0, "VEOS unavailable", RED, True)
            p.put(3, 0, safe(ve["error"]), QUIET)
            return
        if not rows:
            return
        n = p.width
        bar = max(3, (n - 31) // 2)
        s, v = 3, 4 + bar + 7
        p.put(1, 0, "ID", QUIET)
        p.put(1, s, "Sched".rjust(bar + 7), GOLD)
        p.put(1, v, "Vector".rjust(bar + 7), AQUA)
        p.right(1, "  VL   Temp", QUIET)
        for i, core in enumerate(rows[: h - 3]):
            j = i + 2
            p.put(j, 0, str(i).rjust(2), WHITE)
            for x, key, col in [(s, "scheduled", GOLD), (v, "vector", AQUA)]:
                p.bar(j, x, bar, core[key], col)
                p.put(j, x + bar, pct(core[key]).rjust(7), col if core[key] else QUIET)
            ts = ve.get("temps", [])
            t = ts[i] if i < len(ts) else None
            p.right(j, num(core["avgvl"], "", 0).rjust(4) + " " + temp(t).rjust(6), TEXT)
        if h >= len(rows) + 5:
            p.pair(h - 3, "Vector arithmetic", pct(ve["metrics"].get("arithmetic")), QUIET, AQUA)
            p.bar(h - 3, 19, p.width - 28, ve["metrics"].get("arithmetic"), AQUA)
        if h >= len(rows) + 6:
            p.pair(h - 4, "Vector loads", pct(ve["metrics"].get("load")), QUIET, PURPLE)
            p.bar(h - 4, 19, p.width - 28, ve["metrics"].get("load"), PURPLE)
        if h >= len(rows) + 4:
            p.pair(
                h - 2,
                "VE free   "
                + num(ve.get("free_kib") / 1024 if ve.get("free_kib") is not None else None, " MiB", 0),
                "Throttle " + num(ve.get("throttle"), "", 0),
                QUIET,
                RED if ve.get("throttle") else GREEN,
            )

    def detail(self, c, y, h, split, d):
        ves = self._ves(d)
        ve = ves[min(self.active_ve, len(ves) - 1)]
        m = ve["metrics"]
        log = d["server"]
        title = f"Execution  VE{ve.get('node', 0)}" if len(ves) > 1 else "Execution"
        p = Panel(c, y, split, h, c.w - split, title, GOLD, "VE1 counters")
        lines = [
            (
                "Arithmetic" if p.width >= 37 else "ALU",
                pct(m.get("arithmetic")),
                "Loads",
                pct(m.get("load")),
            ),
            ("L1 miss", pct(m.get("l1")), "Port", pct(m.get("port"))),
            ("LLC hit", pct(m.get("llc_hit")), "Gelem/s", num(m.get("gload"))),
        ]
        for j, (a, b, f, g) in enumerate(lines, 1):
            left = p.width // 2
            p.put(j, 0, a, QUIET)
            p.put(j, left - 1 - len(b), b, WHITE)
            p.put(j, left + 1, f, QUIET)
            p.right(j, g, WHITE)
        if h >= 11:
            if m.get("load_gbs") is not None:
                p.pair(4, "LLC read / write", num(m["load_gbs"]) + " / " + num(m["store_gbs"], " GB/s"))
            else:
                p.pair(4, "FMA elements", num(m.get("gfma"), " G/s"))
        j = h - 6 if h == 11 else h - 7
        p.put(j, 0, "─" * p.width, LINE)
        p.put(j, 0, "AVEO  ", GREEN, True)
        if not log:
            p.put(j + 2, 0, "No server log", QUIET)
            return
        state = log.get("state", "unknown")
        phase = log.get("phase", "unknown")
        label = {"idle": "PARKED", "active": "ACTIVE", "stale": "STALE"}.get(state, "NO RPC")
        badge = " " + label
        if phase in ("request", "decode", "loading") and state != "stale":
            badge = " " + phase.upper() + " / " + label
        p.right(j, badge, GREEN if state == "active" else QUIET)
        val = log.get("rpc")
        p.put(j + 1, 0, "RPC busy", QUIET)
        p.bar(j + 1, 10, p.width - 18, val, GREEN)
        p.right(j + 1, pct(val), GREEN)
        p.pair(
            j + 2,
            "Last " + pct(log.get("rpc_last")),
            num(log.get("service_ms"), "", 0) + " / " + num(log.get("window_ms"), " ms", 0),
        )
        p.pair(
            j + 3,
            "Prefill  " + num(log.get("prompt_n"), " tok", 0),
            num(log.get("prefill"), " t/s"),
            QUIET,
            AQUA,
        )
        p.pair(
            j + 4,
            "Decode   " + num(log.get("generated"), " tok", 0),
            num(log.get("decode"), " t/s"),
            QUIET,
            PURPLE,
        )
        if h >= 12:
            p.pair(
                j + 5,
                num(log.get("calls"), " calls", 0),
                num(log.get("age_s"), "s ago", 0) if "age_s" in log else "—",
                QUIET,
                QUIET,
            )
        if h >= 13:
            p.pair(5, "Vector / user time", pct(m.get("vector_user")))
        if h >= 14:
            p.put(6, 0, "RPC", QUIET)
            p.spark(6, 5, p.width - 5, self.history["rpc"], GREEN)

    def tasks(self, c, y, h, d):
        ves = self._ves(d)
        multi = len(ves) > 1
        bucket = "threads" if self.threads else "processes"
        rows = [
            t if "ve" in t else {**t, "ve": ve.get("node", 0)}
            for ve in ves
            for t in ve[bucket]
        ]
        key, heading = SORTS[self.sort]
        rows = sorted(rows, key=lambda t: t[key] if t[key] is not None else -1, reverse=True)
        if h < 4:
            if rows and h:
                t = rows[0]
                tag = f"VE{t['ve']}  " if multi else ""
                c.put(
                    y,
                    2,
                    f"{tag}PID {t['pid']}  {safe(t['name'])[:18]}    Sched {pct(t['scheduled'])}    Vector {pct(t['vector'])}    RSS {gib(t['rss_kib'])}",
                    TEXT,
                )
            if h >= 2:
                frees = [v.get("free_kib") for v in ves if v.get("free_kib") is not None]
                free = sum(frees) if frees else None
                c.put(
                    y + 1,
                    2,
                    "VE free "
                    + num(free / 1024 if free is not None else None, " MiB", 0)
                    + "    Host CPU "
                    + pct(d["host"]["cpu"])
                    + "    RAM "
                    + gib(d["host"]["used_kib"])
                    + "    Swap "
                    + gib(d["host"]["swap_kib"]),
                    QUIET,
                )
            return
        cap = h - 3
        self.scroll = min(max(0, len(rows) - cap), self.scroll)
        title = "Threads" if self.threads else "Processes"
        p = Panel(
            c, y, 0, h, c.w, f"VE {title.lower()}  {len(rows)}", PURPLE, "sort  " + heading + " ↓"
        )
        if not rows:
            all_err = all("error" in v for v in ves)
            p.put(2, 0, "Waiting for VEOS" if all_err else "No VE tasks", QUIET)
            return
        cols = [
            ("PID", 8, lambda t: str(t["pid"])),
            (
                "TID" if self.threads else "Thr",
                8 if self.threads else 4,
                lambda t: str(t["tid"] if self.threads else t["workers"]),
            ),
            (
                "Core" if self.threads else "Run",
                5,
                lambda t: str(t["core"] if self.threads else t["running"]),
            ),
            ("Sched", 9, lambda t: pct(t["scheduled"])),
            ("Vec", 8, lambda t: pct(t["vector"])),
            ("GF/s", 9, lambda t: num(t["gflops"])),
            ("VL", 6, lambda t: num(t["avgvl"], digits=0)),
            ("RSS", 9, lambda t: gib(t["rss_kib"])),
        ]
        if multi:
            cols.insert(0, ("VE", 4, lambda t: f"VE{t['ve']}"))
        if c.w >= (104 if multi else 100):
            idx = 7 if multi else 6
            cols[idx:idx] = [
                ("Arith", 8, lambda t: pct(t["arithmetic"])),
                ("Load", 8, lambda t: pct(t["load"])),
            ]
        if c.w >= (132 if multi else 128):
            idx = 9 if multi else 8
            cols[idx:idx] = [
                ("L1 miss", 9, lambda t: pct(t["l1"])),
                ("LLC hit", 9, lambda t: pct(t["llc_hit"])),
            ]
        name_w = max(8, p.width - sum(w for _, w, _ in cols))
        for i, t in enumerate([None] + rows[self.scroll : self.scroll + cap], 1):
            p.put(
                i,
                0,
                "Command" if not t else safe(t["name"])[: name_w - 1],
                QUIET if not t else WHITE,
                bool(t),
            )
            col = name_w
            for name, w, get in cols:
                val = name if not t else get(t)
                color = (
                    AQUA
                    if (t and name == "VE")
                    else (PURPLE if name == heading else (QUIET if not t else TEXT))
                )
                p.put(i, col, val[-w:].rjust(w), color)
                col += w

    def render(self, h, w):
        c = Canvas(h, w)
        if h < 22 or w < 80:
            c.put(0, 0, "vetop+  Enlarge to 80 x 22   q quit", GOLD, True)
            return c
        d = self.current
        ves = self._ves(d)
        multi = len(ves) > 1
        self.active_ve = min(self.active_ve, len(ves) - 1)
        ve = ves[self.active_ve]
        c.put(0, 1, "VE", AQUA, True)
        c.put(0, 3, "TOP", WHITE, True)
        c.put(0, 6, "+", AQUA, True)
        c.put(0, 8, self.host[:20], QUIET)
        c.put(0, 30, "PAUSED" if self.paused else "● LIVE", GOLD if self.paused else GREEN, True)
        host = d["host"]
        detail = "Host " + pct(host["cpu"]) + "   RAM " + gib(host["used_kib"]) if w >= 96 else ""
        status = (
            f"{detail}    {self.interval:g}s    {time.strftime('%H:%M:%S', time.localtime(d['time']))}"
        )
        c.put(0, w - 1 - len(status), status, TEXT)
        if multi:
            footer = (
                " q quit  ? help  v/←→ VE  Tab threads  s sort  ↑↓ scroll"
                "  Space pause  +/- rate  r reset "
                if w >= 92
                else " q quit  ? help  v VE  Tab threads  s sort  ↑↓ scroll  Space pause  +/-  r "
            )
        else:
            footer = " q quit  ? help  Tab threads  s sort  ↑↓ scroll  Space pause  +/- rate  r reset "
        if self.threads:
            footer = footer.replace("Tab threads", "Tab overview")
        c.put(h - 1, 0, footer, QUIET)
        if self.help:
            self.guide(c)
            return c
        split = max(45, round(0.55 * w))
        n = len(ve["cores"]) or 8
        n_threads = sum(len(v["threads"]) for v in ves)
        n_procs = sum(len(v["processes"]) for v in ves)
        if self.threads:
            top = min(21, max(8, h - 5 - max(8, n_threads)))
        else:
            top = min(
                19,
                max(
                    8,
                    h - 2 - max(11, n + 3 + max(0, min(3, h - 30))) - max(4, n_procs + 3),
                ),
            )
        self.devices(c, top, split, d)
        if self.threads:
            self.tasks(c, top + 1, h - top - 2, d)
        else:
            middle = min(h - top - 2, max(11, n + 3, min(14, h - top - 6)))
            self.cores(c, top + 1, middle, split, d)
            self.detail(c, top + 1, middle, split, d)
            self.tasks(c, top + 1 + middle, h - top - middle - 2, d)
        return c

    def guide(self, c):
        p = Panel(c, 1, 0, c.h - 2, c.w, "Reading vetop+", AQUA, "? to return")
        rows = [
            ("Scheduled", "VEOS time on a core, including spin waits. Node average 0–100%."),
            ("Vector", "Vector execution cycles / wall clock cycles across available cores."),
            ("Arithmetic", "Vector arithmetic and load time can overlap. Do not add them."),
            ("VL", "Average vector elements per instruction. A dash means no sample."),
            ("GF/s", "Billions of floating point elements per second, wall time basis."),
            ("LLC hit", "Vector load elements served by the last-level cache."),
            ("Gelem/s", "Vector load elements per second in billions, across all cores."),
            ("L1 miss", "Time in cache misses. Port measures CPU port conflicts."),
            ("AVEO", "The last reported service window. Idle means it ended in sleep."),
            ("RPC busy", "Reported command service time. Zero when parked. Last shows the"),
            ("", "previous window, including transfers. Silent gaps have no reports."),
            ("Tokens", "Latest reported prompt and generation speeds. Updated by server."),
            ("Processes", "Scheduled time sums across threads. Eight cores can show 800%."),
            ("Memory", "GiB. Per-thread RSS is shared by its process. GPU GTT is host RAM."),
            ("Power", "VE watts from VEDA or 12V rails. NVIDIA reports fan speed in %."),
            ("Graphs", "One column per sample. Both use a fixed scale from 0% to 100%."),
            ("Controls", "Tab switches thread view. v/←→/0-9 selects active VE. Space pauses."),
            ("More", "+/- rate, s sorts, j/k or arrows scroll, r resets history, q quits."),
        ]
        for i, (title, text) in enumerate(rows, 1):
            p.put(i, 0, title, AQUA, True)
            p.put(i, 13, text, TEXT)
