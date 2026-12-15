"""Convert VE1 counter deltas, sysfs sensors and AVEO log samples to display units."""

import os
import re
import time
from pathlib import Path

from . import veos
from .nvidia import NVML


def read(path, default=None):
    try:
        return path.read_text(errors="replace").strip()
    except OSError:
        return default


def number(path, scale=1):
    try:
        return int(read(path)) / scale
    except (TypeError, ValueError):
        return None


def bounded(pct):
    return min(100.0, max(0.0, pct))


def percent(value, total):
    return bounded(100 * value / total) if value is not None and total else None


def counter_delta(old, new, bits):
    if new >= old:
        return new - old
    # Only count plausible wraps. Resetting a task's counters must not cause a spike.
    if old > (1 << bits) * 0.9 and new < (1 << bits) * 0.1:
        return new + (1 << bits) - old
    return None


def differences(old, new):
    if not old or not new or old[0] != new[0]:
        return {}
    result = {}
    # VE1 performance monitor mode register (PMMR) packs one mode nibble per PMC.
    names = [
        "inst",
        "vx",
        "fp",
        "elements",
        "vector",
        "l1",
        "elements2",
        "arith",
        "load",
        "port",
        "packets",
        "loads",
        "miss_lines",
        "fma",
        "power",
        "thermal",
    ]
    alt = {9: "load_words", 10: "store_words", 12: "miss_elements"}
    for i, name in enumerate(names):
        mode = (new[0] >> (60 - 4 * i)) & 15
        if mode:
            name = alt.get(i) if mode == 1 else None
        if name:
            bits = 52 if i < 2 else 56
            mask = (1 << bits) - 1
            d = counter_delta(old[i + 2] & mask, new[i + 2] & mask, bits)
            if d is not None:
                result[name] = d
    result["user"] = counter_delta(old[1], new[1], 64)
    return result


def rates(items, elapsed, mhz, cores):
    cycles = elapsed * mhz * 1e6 * cores if mhz else None

    def total(key):
        if not items or any(r.get(key) is None for r in items):
            return None
        return sum(r[key] for r in items)

    def rate(key, multiplier=1):
        value = total(key)
        return value * multiplier / elapsed / 1e9 if value is not None and elapsed else None

    vl, vx = total("elements"), total("vx")
    loads, misses = total("loads"), total("miss_elements")
    return {
        "vector": percent(total("vector"), cycles),
        "arithmetic": percent(total("arith"), cycles),
        "load": percent(total("load"), cycles),
        "l1": percent(total("l1"), cycles),
        "port": percent(total("port"), cycles),
        "vector_user": percent(total("vector"), total("user")),
        "gflops": rate("fp"),
        "gload": rate("loads"),
        "gfma": rate("fma"),
        "avgvl": vl / vx if vx and vl is not None else None,
        "llc_hit": percent(loads - misses, loads) if loads and misses is not None else None,
        "load_gbs": rate("load_words", 4),
        "store_gbs": rate("store_words", 4),
    }


def analyze(prev, curr, mhz, node=None):
    if "error" in curr:
        res = {"error": curr["error"], "cores": [], "processes": [], "threads": [], "metrics": {}}
        if node is not None:
            res["node"] = node
        return res
    before = prev if prev and "error" not in prev else {}
    elapsed = curr["stamp"] - before.get("stamp", curr["stamp"])
    n = len(curr["cores"])
    old = {(t["tid"], t["started"]): t for t in before.get("tasks", [])}
    counters = []
    threads = []
    for t in curr["tasks"]:
        prev_t = old.get((t["tid"], t["started"]), {})
        d = differences(prev_t.get("pmc"), t["pmc"])
        cpu = None
        if prev_t and elapsed and t["utime"] >= prev_t["utime"]:
            cpu = percent(t["utime"] - prev_t["utime"], elapsed * 1e6)
        entry = dict(
            pid=t["pid"],
            tid=t["tid"],
            core=t["core"],
            name=t["name"],
            state=t["state"],
            rss_kib=t["rss"],
            scheduled=cpu,
            **rates([d], elapsed, mhz, 1),
        )
        if node is not None:
            entry["ve"] = node
        threads.append(entry)
        counters.append(d)

    cores = []
    for i, (user, idle) in enumerate(curr["cores"]):
        sched = None
        if i < len(before.get("cores", [])):
            last_user, _ = before["cores"][i]
            if user >= last_user and elapsed:
                sched = percent(user - last_user, elapsed * 1e6)
        indices = [j for j, t in enumerate(threads) if t["core"] == i]
        tid = max((threads[j] for j in indices), key=lambda t: t["scheduled"] or 0, default={}).get(
            "tid"
        )
        cores.append(
            dict(
                core=i,
                scheduled=sched,
                tid=tid,
                **rates([counters[j] for j in indices], elapsed, mhz, 1),
            )
        )

    processes = []
    for pid in sorted({t["pid"] for t in threads}):
        indices = [i for i, t in enumerate(threads) if t["pid"] == pid]
        group = [threads[i] for i in indices]
        main = next((t for t in group if t["tid"] == pid), group[0])
        running = sum(t["state"] == "R" for t in group)
        scheduled = [t["scheduled"] for t in group if t["scheduled"] is not None]
        proc = dict(
            pid=pid,
            name=main["name"],
            workers=len(group),
            running=running,
            rss_kib=main["rss_kib"],
            scheduled=sum(scheduled) if scheduled else None,
            **rates([counters[i] for i in indices], elapsed, mhz, n),
        )
        if node is not None:
            proc["ve"] = node
        processes.append(proc)

    sched = [t["scheduled"] for t in cores if t["scheduled"] is not None]
    valid = [d for d in counters if d.get("vector") is not None]
    res = {
        "cores": cores,
        "processes": processes,
        "threads": threads,
        "interval": elapsed,
        "metrics": rates(valid, elapsed, mhz, n),
        "pmc_threads": len(valid),
        "scheduled": sum(sched) / len(sched) if sched else None,
        "total_kib": curr["total"],
        "used_kib": curr["used"],
        "free_kib": curr["free"],
    }
    if node is not None:
        res["node"] = node
    return res


def link(device):
    speed, width = read(device / "current_link_speed"), read(device / "current_link_width")
    return f"{speed.split()[0].removesuffix('.0')} GT/s x{width}" if speed and width else None


VE_MODELS = {
    ("1", "16"): "10CE",
    ("1", "18"): "10C",
    ("1", "130"): "10C",
    ("1", "131"): "10B",
    ("1", "132"): "10C",
    ("1", "133"): "10BE",
    ("1", "134"): "10A",
    ("1", "135"): "10BE",
    ("1", "136"): "10B",
    ("1", "147"): "10BE",
    ("1", "162"): "10C",
    ("1", "163"): "10B",
    ("1", "165"): "10A",
    ("1", "166"): "10A",
    ("1", "167"): "10AE",
    ("2", "89"): "20C",
    ("2", "201"): "20C",
    ("2", "203"): "20B",
    ("2", "218"): "20B",
    ("2", "233"): "20B",
    ("2", "235"): "20A",
}


def ve_devices(root=Path("/sys/class/ve")):
    nodes = []
    if root.exists():
        for entry in root.glob("ve[0-9]*"):
            if entry.name[2:].isdigit():
                nodes.append(int(entry.name[2:]))
    return sorted(nodes)


def ve_list(root=Path("/sys/class/ve")):
    for node in ve_devices(root):
        info = board(root / f"ve{node}")
        yield node, info.get("name", "SX-Aurora"), info.get("pcie")


def board(root):
    model, code = read(root / "model"), read(root / "type")
    variant = VE_MODELS.get((model, code))
    name = f"SX-Aurora {variant}" if variant else "SX-Aurora"
    result = {
        "name": name,
        "clock": number(root / "clock_chip"),
        "state": read(root / "ve_state"),
        "throttle": number(root / "throttling_level"),
        "pcie": link(root / "device"),
    }
    if model not in ("1", "2"):
        return result

    # VE10/VE20 sensor numbering includes disabled physical core slots.
    def s(i, scale=1):
        return number(root / f"sensor_{i}", scale)

    mask = int(read(root / "cores_enable", "0"), 0)
    temps = [s(14 + i, 1e6) for i in range(10) if mask & (1 << i)]
    hbm = [s(i) for i in range(32, 38)]
    rails = [s(8, 1e6), s(9, 1e6), s(12, 1000), s(13, 1000)]
    power = None if None in rails else rails[0] * rails[2] + rails[1] * rails[3]
    result.update(
        temps=temps,
        temp=max((v for v in temps if v is not None), default=None),
        hbm_temp=max((v for v in hbm if v is not None), default=None),
        fan=s(29),
        watts=power,
    )
    return result


def amd(device):
    if not device.exists():
        return {}
    hw = next((device / "hwmon").glob("hwmon*"), device / "hwmon")
    ids = read(device / "vendor"), read(device / "device")
    model = "Radeon RX 9060 XT" if ids == ("0x1002", "0x7590") else read(hw / "name", "GPU")
    return {
        "name": model,
        "pcie": link(device),
        "busy": number(device / "gpu_busy_percent"),
        "memory_busy": number(device / "mem_busy_percent"),
        "used_kib": number(device / "mem_info_vram_used", 1024),
        "total_kib": number(device / "mem_info_vram_total", 1024),
        "gtt_kib": number(device / "mem_info_gtt_used", 1024),
        "clock": number(hw / "freq1_input", 1e6),
        "memory_clock": number(hw / "freq2_input", 1e6),
        "temp": number(hw / "temp1_input", 1000),
        "junction": number(hw / "temp2_input", 1000),
        "watts": number(hw / "power1_average", 1e6),
        "fan": number(hw / "fan1_input"),
    }


def amd_devices(root=Path("/sys/class/drm")):
    cards = {}
    for card in root.glob("card[0-9]*"):
        if card.name[4:].isdigit() and read(card / "device/vendor") == "0x1002":
            cards[int(card.name[4:])] = card / "device"
    return cards


def gpu_list():
    for index, device in sorted(amd_devices().items()):
        yield "amd", index, amd(device).get("name", "AMD GPU")
    api = None
    try:
        api = NVML()
        for index in range(api.count()):
            try:
                yield "nvidia", index, api.device(index)[1]
            except OSError:
                continue
    except (OSError, AttributeError):
        return
    finally:
        if api is not None:
            api.close()


class GPU:
    def __init__(self, vendor, index):
        cards = amd_devices()
        if vendor == "auto":
            vendor = "amd" if (cards if index is None else index in cards) else "nvidia"
        self.vendor = vendor
        self.index = (min(cards, default=0) if vendor == "amd" else 0) if index is None else index
        self.device = Path(f"/sys/class/drm/card{self.index}/device")
        self.api = None
        self.retry = 0.0
        self.error = ""

    def read(self):
        info = {"vendor": self.vendor, "index": self.index}
        if self.vendor == "amd":
            if read(self.device / "vendor") == "0x1002":
                return {**info, **amd(self.device)}
            return {**info, "error": f"No AMD GPU at card{self.index}"}
        if time.monotonic() >= self.retry:
            try:
                if self.api is None:
                    self.api = NVML()
                return self.api.read(self.index)
            except (AttributeError, OSError) as exc:
                self.error = str(exc)
                self.retry = time.monotonic() + 5
                self.close()
        return {**info, "error": self.error}

    def close(self):
        if self.api is not None:
            self.api.close()
            self.api = None


class ServerLog:
    rpc = re.compile(
        r"\[aveo\] rpc_busy=([\d.]+)% calls=(\d+) window_ms=([\d.]+) service_ms=([\d.]+) state=(\w+)"
    )
    timing = re.compile(
        r"(prompt )?eval time =\s*[\d.]+ ms /\s*(\d+) tokens .*?,\s*([\d.]+) tokens per second"
    )
    decode = re.compile(r"n_gen =\s*(\d+).*?tg_3s =\s*([\d.]+)")
    progress = re.compile(r"prompt processing, n_tokens =\s*(\d+).*? / ([\d.]+) tokens per second")

    def __init__(self, path):
        self.path, self.inode, self.pos, self.fragment = path, None, 0, b""
        self.reset()

    def reset(self):
        self.info = {"phase": "unknown"}
        self.when = None
        self.fragment = b""

    def parse(self, line, when):
        info = self.info
        if m := self.rpc.search(line):
            self.when = when
            info.update(
                rpc_last=float(m[1]),
                calls=int(m[2]),
                window_ms=float(m[3]),
                service_ms=float(m[4]),
                state=m[5],
            )
        elif m := self.timing.search(line):
            if m[1]:
                info.update(prompt_n=int(m[2]), prefill=float(m[3]))
            else:
                info.update(generated=int(m[2]), decode=float(m[3]))
        elif m := self.decode.search(line):
            info.update(phase="decode", generated=int(m[1]), decode=float(m[2]))
        elif m := self.progress.search(line):
            info.update(phase="request", prompt_n=int(m[1]), prefill=float(m[2]))
        elif "launch_slot_" in line and "processing task" in line:
            info.update(phase="request", prompt_n=None, generated=None, prefill=None, decode=None)
        elif "stop processing:" in line or "listening on http" in line:
            info.update(phase="idle")
        elif "loading model " in line:
            self.when = None
            self.info = {"phase": "loading"}

    def sample(self):
        if not self.path or not self.path.is_file():
            return {}
        try:
            with self.path.open("rb") as f:
                st = os.fstat(f.fileno())
                changed = self.inode != st.st_ino or st.st_size < self.pos
                if changed or st.st_size - self.pos > 131072:
                    self.reset()
                    self.pos = max(st.st_size - 131072, 0)
                    self.inode = st.st_ino
                f.seek(self.pos)
                data = self.fragment + f.read(131072)
                self.pos = f.tell()
        except OSError:
            return {}
        lines = data.split(b"\n")
        self.fragment = lines.pop()[-8192:]
        for line in lines:
            self.parse(line.decode(errors="replace"), st.st_mtime)
        info = self.info.copy()
        if self.when is not None:
            age = info["age_s"] = max(0, time.time() - self.when)
            if age > max(4, info["window_ms"] * 0.003):
                info["state"] = "stale" if info["state"] != "idle" else "idle"
            info["rpc"] = (
                info["rpc_last"]
                if info["state"] == "active"
                else (0.0 if info["state"] == "idle" else None)
            )
        return info


class Sampler:
    def __init__(self, args):
        nodes = list(getattr(args, "ves", None) or [getattr(args, "ve", 0)])
        self.nodes = nodes
        self.readers = {node: veos.Reader(node) for node in nodes}
        self.roots = {node: Path(f"/sys/class/ve/ve{node}") for node in nodes}
        self.previous = {node: None for node in nodes}
        self.gpu = GPU(args.gpu_vendor, args.gpu)
        self.server = ServerLog(args.log)
        self.cpu = None

    def sample(self):
        ves = []
        for node in self.nodes:
            raw = self.readers[node].read()
            hw = board(self.roots[node])
            data = analyze(self.previous[node], raw, hw.get("clock"), node=node)
            self.previous[node] = raw
            data.update(hw)
            if raw.get("board_power") is not None:
                data["watts"] = raw["board_power"]
                data["power_source"] = "VEDA"
            elif hw.get("watts") is not None:
                data["power_source"] = "12V"
            ves.append(data)
        cpu = list(map(int, read(Path("/proc/stat")).splitlines()[0].split()[1:9]))
        total, idle = sum(cpu), sum(cpu[3:5])
        busy = None
        if self.cpu:
            busy = percent(total - self.cpu[0] - idle + self.cpu[1], total - self.cpu[0])
        self.cpu = total, idle
        mem = {
            r.split(":")[0]: int(r.split()[1])
            for r in read(Path("/proc/meminfo")).splitlines()
            if ":" in r
        }
        return {
            "time": time.time(),
            "ve": ves[0],
            "ves": ves,
            "gpu": self.gpu.read(),
            "server": self.server.sample(),
            "host": {
                "cpu": busy,
                "total_kib": mem["MemTotal"],
                "used_kib": mem["MemTotal"] - mem["MemAvailable"],
                "swap_kib": mem["SwapTotal"] - mem["SwapFree"],
            },
        }

    def close(self):
        for reader in self.readers.values():
            reader.close()
        self.gpu.close()
