import ctypes as ct
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from vetop_plus import display, metrics, nvidia


def write(value):
    def set_result(*args):
        args[-1]._obj.value = value
        return 0

    return set_result


def driver():
    # Model the NVML calls without requiring any hardware or driver installation.
    lib = Mock()
    lib.nvmlInit_v2.return_value = 0
    lib.nvmlDeviceGetCount_v2.side_effect = write(2)
    lib.nvmlDeviceGetHandleByIndex_v2.side_effect = write(7)
    lib.nvmlErrorString.return_value = b"GPU lost"

    def name(handle, buf, size):
        buf.value = b"NVIDIA Test GPU"
        return 0

    def memory(handle, out):
        m = out._obj
        m.total, m.free, m.used = 24 << 30, 5 << 30, 19 << 30
        return 0

    def utilization(handle, out):
        out._obj.gpu, out._obj.memory = 82, 41
        return 0

    lib.nvmlDeviceGetName.side_effect = name
    lib.nvmlDeviceGetMemoryInfo.side_effect = memory
    lib.nvmlDeviceGetUtilizationRates.side_effect = utilization
    lib.nvmlDeviceGetClockInfo.side_effect = lambda dev, clock, out: write({0: 1425, 2: 9500}[clock])(
        out
    )
    lib.nvmlDeviceGetTemperature.side_effect = write(78)
    lib.nvmlDeviceGetFanSpeed.side_effect = write(0)
    lib.nvmlDeviceGetPowerUsage.side_effect = write(228500)
    lib.nvmlDeviceGetPowerManagementLimit.side_effect = write(300000)
    lib.nvmlDeviceGetCurrPcieLinkGeneration.side_effect = write(4)
    lib.nvmlDeviceGetCurrPcieLinkWidth.side_effect = write(16)
    return lib


class TestGPU(unittest.TestCase):
    def test_index_and_units(self):
        lib = driver()
        with patch.object(ct, "CDLL", return_value=lib):
            reader = metrics.GPU("nvidia", 1)
            sample = reader.read()
            self.assertEqual(lib.nvmlDeviceGetHandleByIndex_v2.call_args.args[0], 1)
            self.assertEqual(sample["vendor"], "nvidia")
            self.assertEqual(sample["used_kib"], 19 << 20)
            self.assertEqual(sample["total_kib"], 24 << 20)
            self.assertEqual(sample["busy"], 82)
            self.assertEqual(sample["memory_busy"], 41)
            self.assertEqual(sample["clock"], 1425)
            self.assertEqual(sample["memory_clock"], 9500)
            self.assertEqual(sample["watts"], 228.5)
            self.assertEqual(sample["power_limit_w"], 300)
            self.assertEqual(sample["pcie"], "Gen 4 x16")
            self.assertEqual(sample["fan_percent"], 0)
            reader.read()
            reader.close()
            lib.nvmlInit_v2.assert_called_once()
            lib.nvmlShutdown.assert_called_once()

    def test_unsupported_sensors(self):
        lib = driver()
        del lib.nvmlDeviceGetPowerManagementLimit
        lib.nvmlDeviceGetUtilizationRates.side_effect = None
        lib.nvmlDeviceGetUtilizationRates.return_value = 3
        lib.nvmlDeviceGetFanSpeed.side_effect = None
        lib.nvmlDeviceGetFanSpeed.return_value = 3
        with patch.object(ct, "CDLL", return_value=lib):
            reader = metrics.GPU("nvidia", 0)
            sample = reader.read()
            reader.close()
        self.assertIsNone(sample["busy"])
        self.assertIsNone(sample["fan_percent"])
        self.assertIsNone(sample["power_limit_w"])
        self.assertEqual(sample["temp"], 78)

    def test_lost_device_reopens(self):
        lib = driver()
        with patch.object(ct, "CDLL", return_value=lib):
            reader = metrics.GPU("nvidia", 0)
            lib.nvmlDeviceGetTemperature.side_effect = None
            lib.nvmlDeviceGetTemperature.return_value = nvidia.GPU_LOST
            self.assertEqual(reader.read()["error"], "GPU lost")
            lib.nvmlShutdown.assert_called_once()
            reader.retry = 0
            lib.nvmlDeviceGetTemperature.side_effect = write(71)
            self.assertEqual(reader.read()["temp"], 71)
            reader.close()

    def test_missing_driver_and_device(self):
        with patch.object(ct, "CDLL", side_effect=OSError("No NVML")):
            self.assertEqual(metrics.GPU("nvidia", 0).read()["error"], "No NVML")
        with patch.object(ct, "CDLL", return_value=driver()):
            self.assertIn("index 3", metrics.GPU("nvidia", 3).read()["error"])

    def test_discovery(self):
        with tempfile.TemporaryDirectory() as root:
            for idx, vendor in [(0, "0x8086"), (1, "0x1002"), (2, "0x10de")]:
                device = Path(root) / f"card{idx}/device"
                device.mkdir(parents=True)
                (device / "vendor").write_text(vendor)
            cards = metrics.amd_devices(Path(root))
            self.assertEqual(list(cards), [1])
            with patch.object(metrics, "amd_devices", return_value=cards):
                self.assertEqual(metrics.GPU("auto", None).index, 1)
                self.assertEqual(metrics.GPU("auto", 1).vendor, "amd")
                self.assertEqual(metrics.GPU("auto", 0).vendor, "nvidia")
                self.assertEqual(metrics.GPU("nvidia", 1).vendor, "nvidia")
                with patch.object(ct, "CDLL", return_value=driver()):
                    self.assertEqual(
                        [v[:2] for v in metrics.gpu_list()], [("amd", 1), ("nvidia", 0), ("nvidia", 1)]
                    )

    def test_nvidia_panel(self):
        with patch.object(ct, "CDLL", return_value=driver()):
            reader = metrics.GPU("nvidia", 1)
            gpu = reader.read()
            reader.close()
        view = display.View(SimpleNamespace(ve=0, gpu=1, interval=1))
        view.add(
            {
                "time": 123,
                "host": {"cpu": 12, "used_kib": 1024, "swap_kib": 0},
                "ve": metrics.analyze(None, {"error": "offline"}, None),
                "gpu": gpu,
                "server": {},
            }
        )
        screen = view.render(37, 120).printout()
        for label in ("VETOP+", "NVIDIA Test GPU", "Fan 0%", "Limit 300 W", "Free 5.00G", "228.5 W"):
            self.assertIn(label, screen)
        self.assertNotIn("Hotspot", screen)
        self.assertNotIn("GTT", screen)
