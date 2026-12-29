"""Lightweight process and host metrics for the admin health view."""
from __future__ import annotations
import os
import time

_started = time.monotonic()


def _read_proc_status():
    values = {}
    try:
        with open('/proc/self/status', encoding='utf-8') as handle:
            for line in handle:
                if line.startswith(('VmRSS:', 'VmHWM:')):
                    key, raw = line.split(':', 1)
                    values[key] = raw.strip()
    except OSError:
        pass
    return values


def snapshot():
    """Return best-effort CPU, RAM, load and uptime without blocking the event loop."""
    result = {'uptime_seconds': int(time.monotonic() - _started), 'cpu_percent': None,
              'process_rss': _read_proc_status().get('VmRSS'), 'process_peak_rss': _read_proc_status().get('VmHWM'),
              'system_load_1m': None, 'memory_total': None, 'memory_available': None}
    try:
        import psutil
        process = psutil.Process(os.getpid())
        result['process_rss'] = f"{process.memory_info().rss / (1024 * 1024):.1f} MiB"
        result['cpu_percent'] = round(psutil.cpu_percent(interval=0.05), 1)
        memory = psutil.virtual_memory()
        result['memory_total'] = f"{memory.total / (1024 ** 3):.2f} GiB"
        result['memory_available'] = f"{memory.available / (1024 ** 3):.2f} GiB"
    except Exception:
        try:
            result['system_load_1m'] = round(os.getloadavg()[0], 2)
        except (AttributeError, OSError):
            pass
    return result
