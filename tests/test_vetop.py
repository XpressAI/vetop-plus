import ctypes
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from vetop_plus import display, metrics, veos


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
