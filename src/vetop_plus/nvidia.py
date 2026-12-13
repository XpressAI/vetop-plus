"""NVML telemetry using the stable, unversioned memory and utilization layouts."""

import ctypes as ct

UINT = ct.c_uint
DEVICE = ct.c_void_p
GPU_LOST = 15
CLOCK_GRAPHICS = 0
CLOCK_MEM = 2
TEMP_GPU = 0


class Utilization(ct.Structure):
    _fields_ = [("gpu", UINT), ("memory", UINT)]


class Memory(ct.Structure):
    _fields_ = [("total", ct.c_ulonglong), ("free", ct.c_ulonglong), ("used", ct.c_ulonglong)]


class NVML:
    """Keep one NVML session for the sampler lifetime. Each sensor is optional."""

    def __init__(self):
        self.lib = ct.CDLL("libnvidia-ml.so.1")
        self.lib.nvmlErrorString.restype = ct.c_char_p
        self.lib.nvmlErrorString.argtypes = [ct.c_int]
        self.lib.nvmlInit_v2.argtypes = []
        self.lib.nvmlShutdown.argtypes = []
        self.lib.nvmlDeviceGetCount_v2.argtypes = [ct.POINTER(UINT)]
        self.lib.nvmlDeviceGetHandleByIndex_v2.argtypes = [UINT, ct.POINTER(DEVICE)]
        self.lib.nvmlDeviceGetName.argtypes = [DEVICE, ct.POINTER(ct.c_char), UINT]
        self.check(self.lib.nvmlInit_v2())
        self.open = True

    def check(self, code):
        if code:
            message = self.lib.nvmlErrorString(code)
            raise OSError(message.decode(errors="replace") if message else f"NVML error {code}")

    def close(self):
        if self.open:
            self.lib.nvmlShutdown()
            self.open = False

    def count(self):
        n = UINT()
        self.check(self.lib.nvmlDeviceGetCount_v2(ct.byref(n)))
        return n.value

    def device(self, index):
        if not 0 <= index < self.count():
            raise OSError(f"No NVIDIA GPU at index {index}")
        handle = DEVICE()
        self.check(self.lib.nvmlDeviceGetHandleByIndex_v2(index, ct.byref(handle)))
        name = ct.create_string_buffer(128)
        self.check(self.lib.nvmlDeviceGetName(handle, name, len(name)))
        return handle, name.value.decode(errors="replace")

    def read(self, index):
        handle, name = self.device(index)

        def query(symbol, *params, kind=UINT):
            fn = getattr(self.lib, "nvmlDeviceGet" + symbol, None)
            if fn is None:
                return None
            fn.argtypes = [DEVICE, *([ct.c_int] * len(params)), ct.POINTER(kind)]
            result = kind()
            rc = fn(handle, *params, ct.byref(result))
            if rc == GPU_LOST:
                self.check(rc)
            if rc:
                return None
            return result.value if kind is UINT else result

        util = query("UtilizationRates", kind=Utilization)
        mem = query("MemoryInfo", kind=Memory)
        power = query("PowerUsage")
        limit = query("PowerManagementLimit")
        gen, width = query("CurrPcieLinkGeneration"), query("CurrPcieLinkWidth")
        return {
            "vendor": "nvidia",
            "index": index,
            "name": name,
            "pcie": f"Gen {gen} x{width}" if gen and width else None,
            "busy": util.gpu if util is not None else None,
            "memory_busy": util.memory if util is not None else None,
            "used_kib": mem.used / 1024 if mem is not None else None,
            "total_kib": mem.total / 1024 if mem is not None else None,
            "clock": query("ClockInfo", CLOCK_GRAPHICS),
            "memory_clock": query("ClockInfo", CLOCK_MEM),
            "temp": query("Temperature", TEMP_GPU),
            "watts": power / 1000 if power is not None else None,
            "power_limit_w": limit / 1000 if limit is not None else None,
            "fan_percent": query("FanSpeed"),
        }
