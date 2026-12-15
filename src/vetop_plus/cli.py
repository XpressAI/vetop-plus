"""Watch a NEC SX-Aurora VE1, an AMD or NVIDIA GPU and AVEO on the same timeline."""

import argparse
import curses
import json
import os
import signal
import sys
import time
from pathlib import Path

from .display import View, colors
from .metrics import Sampler, gpu_list, ve_devices, ve_list


def parse_ves(spec):
    if spec is None or spec.strip().lower() == "all":
        return ve_devices() or [0]
    nodes = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            raise ValueError("empty VE node")
        node = int(part)
        if node < 0:
            raise ValueError("negative VE node")
        if node not in nodes:
            nodes.append(node)
    if not nodes:
        raise ValueError("no VE nodes specified")
    return nodes


def arguments():
    parser = argparse.ArgumentParser(prog="vetop+", description=__doc__)
    parser.add_argument(
        "-i", "--interval", type=float, default=1, help="seconds per sample (0.25 to 10)"
    )
    parser.add_argument(
        "--ve",
        type=str,
        default=None,
        help="VE node number(s), comma-separated or 'all' (default: all detected)",
    )
    parser.add_argument("--list-ves", action="store_true", help="show available VE node IDs and exit")
    parser.add_argument("--gpu", type=int, help="AMD DRM card number or NVIDIA NVML index")
    parser.add_argument(
        "--gpu-vendor",
        choices=("auto", "amd", "nvidia"),
        default="auto",
        help="GPU backend (auto prefers matching AMD DRM cards)",
    )
    parser.add_argument("--list-gpus", action="store_true", help="show available GPU IDs and exit")
    config = Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config")
    log = parser.add_mutually_exclusive_group()
    log.add_argument(
        "--log",
        type=Path,
        default=os.getenv("VETOP_LOG") or config / "vetop-plus" / "server.log",
        help="llama-server log with optional [aveo] activity lines",
    )
    log.add_argument(
        "--no-log", action="store_const", const=None, dest="log", help="disable server integration"
    )
    fmt = parser.add_mutually_exclusive_group()
    fmt.add_argument("--once", action="store_true", help="one plain text dashboard")
    fmt.add_argument("--json", action="store_true", help="emit one JSON object per interval")
    parser.add_argument("-n", "--count", type=int, help="stop after N samples")
    style = parser.add_mutually_exclusive_group()
    style.add_argument("--no-color", action="store_true", help="disable terminal colors")
    style.add_argument("--color", action="store_true", help="use colors even when NO_COLOR is set")
    a = parser.parse_args()
    if not 0.25 <= a.interval <= 10 or (a.count is not None and a.count < 1):
        parser.error("interval must be 0.25 to 10 seconds and count must be positive")
    try:
        a.ves = parse_ves(a.ve)
    except ValueError:
        parser.error("--ve must be nonnegative integer(s), comma-separated, or 'all'")
    a.ve = a.ves[0]
    if a.gpu is not None and a.gpu < 0:
        parser.error("device numbers must be nonnegative")
    return a


def interactive(screen, sampler, view, args):
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    palette = colors(args.no_color or (not args.color and "NO_COLOR" in os.environ))
    screen.keypad(True)
    curses.set_escdelay(40)
    next_sample, count = 0, 0
    while True:
        now = time.monotonic()
        if now >= next_sample:
            view.add(sampler.sample())
            count += 1
            next_sample = now + view.interval
        view.render(*screen.getmaxyx()).paint(screen, palette)
        if args.count and count >= args.count:
            return
        screen.timeout(max(1, int(1000 * (next_sample - time.monotonic()))))
        k = screen.getch()
        if k >= 0:
            old = view.interval
            if not view.key(k):
                return
            if old != view.interval:
                next_sample = min(next_sample, time.monotonic() + view.interval)


def run():
    args = arguments()
    if args.list_ves:
        ves = list(ve_list())
        if not ves:
            print("No NEC Vector Engine devices found")
        for node, name, pcie in ves:
            extra = f"  ({pcie})" if pcie else ""
            print(f"--ve {node}  {name}{extra}")
        return
    if args.list_gpus:
        devices = list(gpu_list())
        if not devices:
            print("No AMD or NVIDIA devices found")
        for vendor, index, name in devices:
            print(f"--gpu-vendor {vendor} --gpu {index}  {name}")
        return
    sampler = Sampler(args)
    view = View(args)
    try:
        if sys.stdout.isatty() and sys.stdin.isatty() and not (args.json or args.once):
            curses.wrapper(interactive, sampler, view, args)
            return
        sampler.sample()
        count = 0
        while True:
            time.sleep(args.interval)
            data = sampler.sample()
            if args.json:
                print(json.dumps(data, ensure_ascii=False, allow_nan=False), flush=True)
            else:
                view.add(data)
                if sys.stdout.isatty():
                    width, height = os.get_terminal_size(sys.stdout.fileno())
                else:
                    width, height = 120, 37
                print(view.render(max(22, height), max(80, width)).printout(), flush=True)
            count += 1
            if args.once or (args.count and count >= args.count) or (not args.json and not args.count):
                return
    finally:
        sampler.close()


def main():

    def stop(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    try:
        run()
    except (KeyboardInterrupt, BrokenPipeError):
        pass
