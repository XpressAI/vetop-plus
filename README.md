# vetop+

See what a **NEC SX-Aurora Vector Engine** is doing alongside an **AMD or NVIDIA GPU**, directly in your terminal.

An offload process can keep eight cores scheduled while it waits for work. In the capture below, the VE was scheduled **99%** of the time, but executed vector instructions for **17.8%** of its available cycles. The two cyan peaks show prompt processing. Each lower plateau shows token generation.

![vetop+ displaying a VE10CE and a Radeon RX 9060 XT during inference](docs/preview.png)

## Quick start

Use Linux, Python 3.10 or newer, and a UTF-8 terminal with at least 80 columns and 22 rows. A 120 × 37 terminal shows the full dashboard. The monitor uses the Python standard library and reads the installed device drivers.

```sh
git clone https://github.com/XpressAI/vetop-plus.git
cd vetop-plus
./vetop+
```

To install the command in an isolated environment, run the following from the checkout.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
vetop+ --list-gpus
vetop+ --color
```

## Select a device

By default, the dashboard shows all detected VE nodes alongside one GPU (the lowest numbered AMD DRM card, falling back to NVIDIA index 0). Use `--ve` to select one or more specific VE nodes (`--ve 0`, `--ve 0,1`, or `--ve all`) and `--gpu-vendor` / `--gpu` to pick a specific GPU.

```sh
vetop+ --list-ves
vetop+ --list-gpus
vetop+ --ve 0 --gpu-vendor amd --gpu 0
vetop+ --ve 0,1 --gpu-vendor nvidia --gpu 0
```

| Source | Requirements | Readings |
|---|---|---|
| NEC VE | Host access to VEOS and `/opt/nec/ve/veos/lib64/libveosinfo.so.3` on Linux x86-64 | Scheduled time, HBM usage, processes, threads and VE1 hardware counters |
| AMD | Linux amdgpu driver with DRM sysfs and hwmon | Engine and memory activity, VRAM, GTT, clocks, power, temperatures, fan RPM and PCIe link |
| NVIDIA | NVIDIA driver with [NVML](https://docs.nvidia.com/deploy/nvml-api/) (`libnvidia-ml.so.1`) | GPU and memory activity, VRAM, clocks, temperature, power, power limit, fan percentage and PCIe generation and width |
| AVEO and inference | Optional server log | Command service time, prefill and decode speed |

AMD numbers refer to `cardN` in `/sys/class/drm`. NVIDIA numbers are NVML indices. The NVIDIA reader calls the driver directly. It does not need a CUDA toolkit or a Python binding. Unavailable sensors appear as a dash in the terminal and `null` in JSON. GPU telemetry remains visible if VEOS is unavailable.

## Controls

| Key | Action |
|---|---|
| Tab or t | Switch between overview and VE threads |
| v / ← → / 0-9 | Switch the active VE for the cores and execution panels (multi-VE) |
| s | Cycle sort by throughput, scheduled time, vector time and resident memory |
| ↑ / ↓ or k / j | Scroll the table |
| Space | Pause or resume the display |
| + / − | Sample faster or slower, from 0.25 to 10 seconds |
| r | Clear history |
| ? or h | Show or hide the metric guide |
| q or Esc | Close help or quit |

## Record a workload

```sh
vetop+ --once
vetop+ --json -i 0.5 -n 120 > samples.jsonl
vetop+ --no-color
```

Each JSON line contains a Unix timestamp, VE counters and task records, GPU readings, host load and optional server statistics. Memory fields ending in `_kib` are in KiB. Clocks are in MHz and temperatures in °C. The monitor samples once before the first output to establish counter deltas.

## Optional server activity

```sh
vetop+ --log /path/to/llama-server.log
```

Set `VETOP_LOG` or link the log to `~/.config/vetop-plus/server.log` for automatic discovery. The base configuration directory follows `XDG_CONFIG_HOME`. Use `--no-log` to skip it.

The log reader recognizes llama-server timing lines. For RPC activity, an instrumented AVEO helper can emit lines in this format.

```text
[aveo] rpc_busy=42.40% calls=2457 window_ms=1004.2 service_ms=425.71 state=active
```

`state=idle` marks the end of a window as the workers park. The display then shows zero current activity and keeps the previous window under **Last**. RPC service includes transfers and waits inside commands. The VE hardware measurements work independently of this integration.

## Reading the counters

- **Scheduled** includes spin waits. The VE summary averages across cores. A process sums across its threads and can reach 800% on an eight-core card.
- **Vector** measures vector execution cycles as a share of available clock cycles in the sample. **Vector / user time** divides by user cycles instead. Arithmetic and load execution can overlap.
- **VL** is the mean element count per vector instruction. A full vector on VE1 has 256 elements. **GFLOP/s** uses the floating-point element count per wall-clock second.
- **L1 miss** and **Port** show time spent on cache misses and CPU port conflicts. **LLC hit** shows the share of vector load elements served from the last-level cache. **Gelem/s** measures billions of vector load elements per second.
- Memory capacity is displayed in GiB. Per-thread RSS is shared by the process. The traffic counter mode reports core–LLC transfer rates. Direct HBM bandwidth is unavailable in the default VE1 mode.
- VE board power comes from VEDA when available. The fallback marked **12V** sums the auxiliary and slot rails. The temperature and rail mapping supports VE10 and VE20 cards (10A/B/C/CE, 20A/B/C).

The VE collector reads counters permitted by VEOS without changing the performance monitor mode. The core panel shows how many visible threads supplied usable counters. For definitions see the [NEC architecture guide](https://sxauroratsubasa.sakura.ne.jp/documents/guide/pdfs/Aurora_ISA_guide.pdf#page=34), [VEOS host interface](https://github.com/veos-sxarr-NEC/veosinfo/blob/master/veosinfo.h.in) and [SX-Aurora metric formulas](https://github.com/SX-Aurora/py-veosinfo/blob/master/veosinfo/metrics.py).

## Development

```sh
PYTHONPATH=src python3 -m unittest discover -v
```

## License

[Apache License 2.0](LICENSE)
