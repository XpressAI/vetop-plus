"""Read-only VEOS client for the Linux x86-64 libveosinfo.so.3 ABI."""

import ctypes as ct
import json
import os
import select
import subprocess
import sys
import time
from pathlib import Path

U64 = ct.c_uint64
INT = ct.c_int
MAX_CORES = 32


class Stat(ct.Structure):
    _fields_ = [
        (n, U64 * MAX_CORES)
        for n in [
            "user",
            "nice",
            "idle",
            "iowait",
            "sys",
            "hardirq",
            "softirq",
            "steal",
            "guest",
            "guest_nice",
        ]
    ] + [
        ("intr", ct.c_uint),
        ("ctxt", ct.c_uint),
        ("running", ct.c_uint),
        ("blocked", ct.c_uint),
        ("btime", U64),
        ("processes", ct.c_uint),
    ]


class Task(ct.Structure):
    _fields_ = [
        ("state", ct.c_char),
        ("processor", INT),
        ("priority", ct.c_long),
        ("nice", ct.c_long),
        ("policy", ct.c_uint),
        ("rt_priority", ct.c_uint),
        ("utime", U64),
        ("cguest_time", ct.c_long),
        ("guest_time", ct.c_long),
        ("cutime", U64),
        ("stime", U64),
        ("cstime", U64),
        ("wchan", U64),
        ("flags", U64),
        ("vsize", U64),
        ("rsslim", U64),
        ("startcode", U64),
        ("endcode", U64),
        ("startstack", U64),
        ("kstesp", U64),
        ("ksteip", U64),
        ("rss", ct.c_long),
        ("min_flt", U64),
        ("maj_flt", U64),
        ("cmin_flt", U64),
        ("cmaj_flt", U64),
        ("maj_delta", U64),
        ("min_delta", U64),
        ("blkio", U64),
        ("nswap", U64),
        ("cnswap", U64),
        ("itrealvalue", U64),
        ("cmd", ct.c_char * 255),
        ("start_time", U64),
        ("whole", ct.c_bool),
        ("tgid", INT),
    ]


class Power:
    """Use VEDA's board power measurement without creating an execution context."""

    def __init__(self, node):
        self.device = None
        self.api = ct.CDLL("/opt/nec/ve/veos/lib64/libveda.so.1")
        self.api.vedaInit.argtypes = [ct.c_uint]
        self.api.vedaDeviceGetCount.argtypes = [ct.POINTER(INT)]
        self.api.vedaDeviceGet.argtypes = [ct.POINTER(INT), INT]
        self.api.vedaDeviceGetPhysicalId.argtypes = [ct.POINTER(INT), INT]
        self.api.vedaDeviceGetPower.argtypes = [ct.POINTER(ct.c_float), INT]
        if self.api.vedaInit(0):
            raise OSError("VEDA not available")
        count = INT()
        if not self.api.vedaDeviceGetCount(ct.byref(count)):
            for ordinal in range(count.value):
                dev, physical = INT(), INT()
                if self.api.vedaDeviceGet(ct.byref(dev), ordinal):
                    continue
                if (
                    not self.api.vedaDeviceGetPhysicalId(ct.byref(physical), dev)
                    and physical.value == node
                ):
                    self.device = dev
                    break

    def read(self):
        watts = ct.c_float()
        if (
            self.device is not None
            and not self.api.vedaDeviceGetPower(ct.byref(watts), self.device)
            and 0 < watts.value < 2000
        ):
            return watts.value
        return None


class VEOS:
    def __init__(self, node):
        self.node = node
        self.root = Path(f"/sys/class/ve/ve{node}")
        self.n = int((self.root / "num_of_core").read_text())
        self.arch = (self.root / "ve_arch_class").read_text().strip()
        if not 1 <= self.n <= MAX_CORES or ct.sizeof(Task) != 512:
            raise ValueError("Unsupported VEOS ABI")
        try:
            self.power = Power(node)
        except (AttributeError, OSError):
            self.power = None
        self.lib = ct.CDLL("/opt/nec/ve/veos/lib64/libveosinfo.so.3", use_errno=True)
        for name, args in {
            "ve_stat_info": [INT, ct.POINTER(Stat)],
            "ve_mem_info": [INT, ct.POINTER(U64)],
            "ve_pidstat_info": [INT, INT, ct.POINTER(Task)],
            "ve_get_regvals": [INT, INT, INT, ct.POINTER(INT), ct.POINTER(U64)],
        }.items():
            proc = getattr(self.lib, name)
            proc.argtypes, proc.restype = args, INT
        # VE1 user register IDs. PMMR, USRCC and PMC00..15 do not require a core halt.
        self.ids = (INT * 18)(24, *range(17))

    def read(self):
        node = self.node
        stat, mem = Stat(), (U64 * 20)()
        if self.lib.ve_stat_info(node, ct.byref(stat)) or self.lib.ve_mem_info(node, mem):
            raise OSError(os.strerror(ct.get_errno()))
        tasks = []
        pids = (self.root / "task_id_all").read_text().split()
        for tid in sorted({int(t) for t in pids if int(t) > 0}):
            task, regs = Task(), (U64 * 18)()
            if self.lib.ve_pidstat_info(node, tid, ct.byref(task)):
                continue  # Task exited between enumeration and sample.
            pmc = None
            if self.arch == "ve1" and not self.lib.ve_get_regvals(
                node, tid, len(self.ids), self.ids, regs
            ):
                pmc = regs[:]
            tasks.append(
                {
                    "tid": tid,
                    "pid": task.tgid or tid,
                    "core": task.processor,
                    "name": task.cmd.decode(errors="replace"),
                    "rss": task.rss,
                    "state": task.state.decode(errors="replace"),
                    "started": task.start_time,
                    "utime": task.utime,
                    "pmc": pmc,
                }
            )
        return {
            "cores": list(zip(stat.user[: self.n], stat.idle[: self.n])),
            "tasks": tasks,
            "board_power": self.power.read() if self.power else None,
            "total": mem[0],
            "used": mem[1],
            "free": mem[2],
            "stamp": time.monotonic(),
        }


def worker(node):
    # libveosinfo can abort on a broken VEOS socket. Confine it to this subprocess.
    import resource

    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    ve = None
    try:
        ve = VEOS(node)
        for _ in sys.stdin:
            print(json.dumps(ve.read()), flush=True)
    except (OSError, ValueError, AttributeError) as error:
        print(json.dumps({"error": str(error)}), flush=True)
    finally:
        if ve and ve.power:
            ve.power.api.vedaExit()


class Reader:
    def __init__(self, node):
        self.node = node
        self.proc = None
        self.retry = 0
        self.error = ""

    def close(self):
        if self.proc is None:
            return
        try:
            self.proc.stdin.close()
        except BrokenPipeError:
            pass
        try:
            self.proc.wait(timeout=0.25)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.proc.stdout.close()
        self.proc = None

    def read(self):
        if time.monotonic() < self.retry:
            return {"error": self.error}
        try:
            if not self.proc:
                self.proc = subprocess.Popen(
                    [sys.executable, __file__, str(self.node)],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
            self.proc.stdin.write(b"sample\n")
            self.proc.stdin.flush()
            if not select.select([self.proc.stdout], [], [], 1.0)[0]:
                raise OSError("VEOS timeout")
            raw = self.proc.stdout.readline()
            if not raw:
                raise OSError("VEOS connection lost")
            sample = json.loads(raw)
            if "error" in sample:
                raise OSError(sample["error"])
            return sample
        except (OSError, ValueError) as error:
            self.close()
            self.retry = time.monotonic() + 4
            self.error = str(error)
            return {"error": self.error}


if __name__ == "__main__":
    worker(int(sys.argv[1]))
