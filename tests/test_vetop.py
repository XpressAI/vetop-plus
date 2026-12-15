import ctypes
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from vetop_plus import cli, display, metrics, veos


def point(t, threads=8):
    tasks = []
    for core in range(threads):
        regs = [0x1000, t * 1000000000] + [0] * 16
        regs[3] = t * 20
        regs[4] = t * 250000000
        regs[5] = t * 4800
        regs[6] = t * 200000000
        regs[13] = t * 1000
        regs[14] = t * 140
        tasks.append(
            {
                "pid": 10,
                "tid": 10 + core,
                "core": core,
                "state": "R",
                "name": "aveo",
                "utime": t * 1000000,
                "started": 1,
                "rss": 128,
                "pmc": regs,
            }
        )
    return {
        "stamp": t,
        "tasks": tasks,
        "cores": [[t * 1000000, 0] for i in range(8)],
        "total": 1024,
        "used": 128,
        "free": 896,
    }


class TestVE(unittest.TestCase):
    def test_dead_collector(self):
        reader = veos.Reader(0)
        reader.proc = subprocess.Popen(
            [sys.executable, "-c", "pass"], stdin=subprocess.PIPE, stdout=subprocess.PIPE
        )
        reader.proc.wait()
        self.assertIn("error", reader.read())
        self.assertIsNone(reader.proc)
        self.assertIn("error", reader.read())
        reader.close()

    def test_abi(self):
        self.assertEqual(ctypes.sizeof(veos.Task), 512)
        self.assertEqual(veos.Task.cmd.offset, 240)
        self.assertEqual(veos.Task.tgid.offset, 508)
        self.assertEqual(veos.Stat.idle.offset, 512)

    def test_vector_is_not_scheduled(self):
        v = metrics.analyze(point(1), point(2), 1000)
        self.assertEqual(v["scheduled"], 100)
        self.assertEqual(v["processes"][0]["scheduled"], 800)
        self.assertEqual(v["metrics"]["vector"], 20)
        self.assertEqual(v["metrics"]["avgvl"], 240)
        self.assertEqual(v["metrics"]["gflops"], 2)
        self.assertEqual(v["metrics"]["llc_hit"], 86)

    def test_thread_reuse_and_missing_counters(self):
        curr = point(2, 2)
        curr["tasks"][0]["started"] = 2
        curr["tasks"][1]["pmc"] = None
        v = metrics.analyze(point(1), curr, 1000)
        self.assertIsNone(v["metrics"]["vector"])
        self.assertIsNone(v["threads"][0]["scheduled"])
        self.assertEqual(v["pmc_threads"], 0)

    def test_mode_and_width(self):
        self.assertEqual(metrics.counter_delta((1 << 52) - 7, 4, 52), 11)
        self.assertIsNone(metrics.counter_delta(1500, 30, 56))
        a, b = point(1)["tasks"][0]["pmc"], point(2)["tasks"][0]["pmc"]
        b[0] = 1 << 24 | 1 << 20
        self.assertEqual(metrics.differences(a, b), {})
        a[0] = b[0]
        b[11], b[12] = 250000000, 500000000
        x = metrics.rates([metrics.differences(a, b)], 1, 1000, 1)
        self.assertEqual(x["load_gbs"], 1)
        self.assertEqual(x["store_gbs"], 2)
        self.assertIsNone(x["llc_hit"])
        self.assertIsNone(x["port"])

    def test_idle_and_restart(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "run.log"
            log = metrics.ServerLog(path)
            self.assertFalse(log.sample())
            path.write_text(
                "[aveo] rpc_busy=45.20% calls=50 window_ms=1000.0 service_ms=452.0 state=active\n"
            )
            self.assertEqual(log.sample()["rpc"], 45.2)
            with path.open("a") as f:
                f.write(
                    "prompt eval time = 1200 ms / 512 tokens ( 2.34 ms per token, 426.67 tokens per second)\n"
                )
                f.write("[aveo] rpc_busy=41.00% calls=20 window_ms=300.0 service_ms=123.0 state=i")
            self.assertEqual(log.sample()["prefill"], 426.67)
            with path.open("a") as f:
                f.write("dle\n")
            r = log.sample()
            self.assertEqual((r["rpc"], r["rpc_last"]), (0.0, 41.0))
            path.write_text("loading model foo\n")
            self.assertEqual(log.sample(), {"phase": "loading"})

    def test_render_and_keys(self):
        view = display.View(SimpleNamespace(ve=0, gpu=0, interval=1))
        for ve in [
            metrics.analyze(point(1), point(2), 1000),
            metrics.analyze(None, {"error": "offline"}, None),
        ]:
            view.add(
                {
                    "time": 100,
                    "ve": ve,
                    "gpu": {},
                    "server": {},
                    "host": {"cpu": 0, "used_kib": 0, "swap_kib": 0},
                }
            )
            for k in "sr+ - t?ht":
                self.assertTrue(view.key(ord(k)))
                for h, w in [(15, 44), (22, 80), (24, 80), (32, 104), (40, 160)]:
                    frame = view.render(h, w).printout()
                    self.assertLessEqual(len(frame.splitlines()), h)
                    self.assertLessEqual(max(map(len, frame.splitlines())), w)
            self.assertFalse(view.key(ord("q")))

    def test_ve20b_board_and_discovery(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for idx in (0, 1):
                ve = root / f"ve{idx}"
                dev = ve / "device"
                dev.mkdir(parents=True)
                (ve / "model").write_text("2\n")
                (ve / "type").write_text("203\n")
                (ve / "clock_chip").write_text("1600\n")
                (ve / "ve_state").write_text("1\n")
                (ve / "throttling_level").write_text("0\n")
                (ve / "cores_enable").write_text("0x0003cf\n")
                (dev / "current_link_speed").write_text("8.0 GT/s PCIe\n")
                (dev / "current_link_width").write_text("16\n")
                for slot in range(10):
                    val = (50 + slot) * 1000000 if (0x3CF & (1 << slot)) else 0
                    (ve / f"sensor_{14 + slot}").write_text(f"{val}\n")
                for hbm in range(32, 38):
                    (ve / f"sensor_{hbm}").write_text("48\n")
                (ve / "sensor_8").write_text("12125000\n")
                (ve / "sensor_9").write_text("12125000\n")
                (ve / "sensor_12").write_text("6100\n")
                (ve / "sensor_13").write_text("620\n")
                (ve / "sensor_29").write_text("\n")
            self.assertEqual(metrics.ve_devices(root), [0, 1])
            hw = metrics.board(root / "ve0")
            self.assertEqual(hw["name"], "SX-Aurora 20B")
            self.assertEqual(hw["clock"], 1600)
            self.assertEqual(hw["pcie"], "8 GT/s x16")
            self.assertEqual(len(hw["temps"]), 8)
            self.assertEqual(hw["temp"], 59.0)
            self.assertEqual(hw["hbm_temp"], 48.0)
            self.assertIsNone(hw["fan"])
            self.assertAlmostEqual(hw["watts"], 12.125 * 6.72, places=2)

    def test_parse_ves(self):
        self.assertEqual(cli.parse_ves("0"), [0])
        self.assertEqual(cli.parse_ves("0,1"), [0, 1])
        self.assertEqual(cli.parse_ves("1, 0, 1"), [1, 0])
        for bad in ("", "-1", "0,", "abc"):
            with self.assertRaises(ValueError):
                cli.parse_ves(bad)

    def test_multi_ve_render_and_focus(self):
        ve0 = metrics.analyze(point(1), point(2), 1600, node=0)
        ve0.update(
            name="SX-Aurora 20B", clock=1600, temp=56.0, hbm_temp=49.0, watts=86.5, pcie="8 GT/s x16"
        )
        ve1 = metrics.analyze(point(1), point(2), 1600, node=1)
        ve1["processes"][0]["pid"] = 20
        ve1.update(
            name="SX-Aurora 20B", clock=1600, temp=46.0, hbm_temp=38.0, watts=84.0, pcie="8 GT/s x16"
        )
        gpu = {
            "vendor": "nvidia",
            "index": 0,
            "name": "NVIDIA A100 80GB PCIe",
            "pcie": "Gen 4 x16",
            "busy": 40,
            "memory_busy": 22,
            "used_kib": 20 << 20,
            "total_kib": 80 << 20,
            "clock": 1410,
            "memory_clock": 1215,
            "temp": 36,
            "watts": 72.0,
            "power_limit_w": 300,
            "fan_percent": None,
        }
        view = display.View(SimpleNamespace(ve=0, ves=[0, 1], gpu=0, interval=1))
        view.add(
            {
                "time": 200,
                "ve": ve0,
                "ves": [ve0, ve1],
                "gpu": gpu,
                "server": {},
                "host": {"cpu": 10, "used_kib": 4 << 20, "swap_kib": 0},
            }
        )
        screen = view.render(37, 120).printout()
        for label in (
            "▶ VE0  SX-Aurora 20B",
            "VE1  SX-Aurora 20B",
            "NVIDIA A100",
            "Vector cores  VE0",
            "Execution  VE0",
        ):
            self.assertIn(label, screen)
        self.assertTrue(view.key(ord("v")))
        screen1 = view.render(37, 120).printout()
        self.assertIn("▶ VE1  SX-Aurora 20B", screen1)
        self.assertIn("Vector cores  VE1", screen1)
        self.assertIn("Execution  VE1", screen1)
        self.assertTrue(view.key(ord("0")))
        self.assertEqual(view.active_ve, 0)
        for k in "vVt?htsr+-":
            self.assertTrue(view.key(ord(k)))
            for h, w in [(15, 44), (22, 80), (24, 80), (32, 104), (37, 120), (40, 160)]:
                frame = view.render(h, w).printout()
                self.assertLessEqual(len(frame.splitlines()), h)
                self.assertLessEqual(max(map(len, frame.splitlines())), w)
