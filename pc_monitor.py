#!/usr/bin/env python3
"""Remote Windows PC hardware, real-time power, and cumulative energy dashboard backend."""

from __future__ import annotations

import argparse
import collections
import json
import os
import signal
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import ssh_ctl  # noqa: E402

MONITOR_DIR = Path(__file__).resolve().parent
INDEX_PATH = MONITOR_DIR / "index.html"
DATA_DIR = MONITOR_DIR / "data"
STATE_PATH = DATA_DIR / "energy_state.json"
REMOTE_PROBE_PATH = r"D:\Mac\hw_probe.ps1"
TELEMETRY_PREFIX = "__TELEMETRY__:"


def parse_telemetry_line(line: str) -> dict[str, Any] | None:
    """Extract and parse a telemetry JSON payload from a stdout line."""
    idx = line.find(TELEMETRY_PREFIX)
    if idx < 0:
        return None
    raw_json = line[idx + len(TELEMETRY_PREFIX) :].strip()
    if not raw_json:
        return None
    try:
        data = json.loads(raw_json)
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        return None


def fetch_once(entry: dict[str, Any], user_override: str | None = None) -> dict[str, Any]:
    """Run a single telemetry probe on the remote Windows host."""
    remote_cmd = f"powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File {REMOTE_PROBE_PATH} -Once"
    cmd = ssh_ctl.build_ssh_command(entry, remote_cmd, user_override=user_override, connect_timeout=6)
    proc = subprocess.run(cmd, capture_output=True)
    stdout = ssh_ctl.decode_bytes(proc.stdout)
    stderr = ssh_ctl.decode_bytes(proc.stderr)
    if proc.returncode != 0:
        raise RuntimeError(f"SSH probe failed (code {proc.returncode}): {stderr.strip() or stdout.strip()}")
    for line in stdout.splitlines():
        parsed = parse_telemetry_line(line)
        if parsed is not None:
            return parsed
    raise RuntimeError(f"No telemetry JSON found in remote output: {stdout[:300]}")


class EnergyAccumulator:
    """Thread-safe real-time power tracker and persistent cumulative energy integrator."""

    def __init__(self, state_path: Path = STATE_PATH) -> None:
        self._lock = threading.Lock()
        self._state_path = state_path
        self._dirty_count = 0

        now = time.time()
        self.base_power_w: float = 35.0
        self.kwh_price: float = 0.60
        self.session_started_ts: float = now
        self.active_seconds: float = 0.0
        self.samples_count: int = 0

        self.cpu_wh: float = 0.0
        self.gpu_wh: float = 0.0
        self.base_wh: float = 0.0

        self.peak_cpu_w: float = 0.0
        self.peak_gpu_w: float = 0.0
        self.peak_measured_w: float = 0.0
        self.peak_system_w: float = 0.0

        self._last_sample_wall_ts: float | None = None
        self._last_pkg_energy_pwh: float | None = None
        self._last_cpu_w: float = 0.0
        self._last_gpu_w: float = 0.0

        self._load_state()

    def _load_state(self) -> None:
        if not self._state_path.exists():
            return
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        self.base_power_w = float(data.get("base_power_w", self.base_power_w))
        self.kwh_price = float(data.get("kwh_price", self.kwh_price))
        self.session_started_ts = float(data.get("session_started_ts", self.session_started_ts))
        self.active_seconds = float(data.get("active_seconds", 0.0))
        self.samples_count = int(data.get("samples_count", 0))
        self.cpu_wh = float(data.get("cpu_wh", 0.0))
        self.gpu_wh = float(data.get("gpu_wh", 0.0))
        self.base_wh = float(data.get("base_wh", 0.0))
        self.peak_cpu_w = float(data.get("peak_cpu_w", 0.0))
        self.peak_gpu_w = float(data.get("peak_gpu_w", 0.0))
        self.peak_measured_w = float(data.get("peak_measured_w", 0.0))
        self.peak_system_w = float(data.get("peak_system_w", 0.0))

    def save_state(self) -> None:
        with self._lock:
            payload = self._serialize_state_locked()
        self._write_state_file(payload)

    def _serialize_state_locked(self) -> dict[str, Any]:
        return {
            "base_power_w": round(self.base_power_w, 2),
            "kwh_price": round(self.kwh_price, 4),
            "session_started_ts": self.session_started_ts,
            "active_seconds": round(self.active_seconds, 3),
            "samples_count": self.samples_count,
            "cpu_wh": round(self.cpu_wh, 6),
            "gpu_wh": round(self.gpu_wh, 6),
            "base_wh": round(self.base_wh, 6),
            "peak_cpu_w": round(self.peak_cpu_w, 2),
            "peak_gpu_w": round(self.peak_gpu_w, 2),
            "peak_measured_w": round(self.peak_measured_w, 2),
            "peak_system_w": round(self.peak_system_w, 2),
        }

    def _write_state_file(self, payload: dict[str, Any]) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._state_path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp_path, self._state_path)

    def update(self, snap: dict[str, Any], wall_ts: float) -> tuple[dict[str, Any], dict[str, Any]]:
        """Integrate power/energy from a new sample and return (power_summary, energy_summary)."""
        power = snap.get("power") or {}
        gpu = snap.get("gpu") or {}

        cpu_pkg_w = float(power.get("cpu_pkg_w") or 0.0)
        cpu_pp0_w = float(power.get("cpu_pp0_w") or 0.0)
        cpu_pp1_w = float(power.get("cpu_pp1_w") or 0.0)
        gpu_w = float(gpu.get("power_w") or 0.0)
        gpu_limit_w = float(gpu.get("power_limit_w") or 360.0)
        pkg_energy_pwh = power.get("pkg_energy_pwh")
        pkg_energy_pwh_val = float(pkg_energy_pwh) if pkg_energy_pwh is not None else None

        state_to_flush: dict[str, Any] | None = None

        with self._lock:
            base_w = self.base_power_w
            measured_w = cpu_pkg_w + gpu_w
            system_w = measured_w + base_w

            if self._last_sample_wall_ts is not None:
                dt = wall_ts - self._last_sample_wall_ts
                # Only integrate contiguous live intervals; skip offline gaps > 30s
                if 0.0 < dt <= 30.0:
                    self.active_seconds += dt

                    # Prefer exact Intel RAPL hardware energy delta (pWh -> Wh)
                    cpu_delta_wh: float | None = None
                    if pkg_energy_pwh_val is not None and self._last_pkg_energy_pwh is not None:
                        delta_pwh = pkg_energy_pwh_val - self._last_pkg_energy_pwh
                        if delta_pwh >= 0:
                            cand_wh = delta_pwh / 1e12
                            implied_w = cand_wh * 3600.0 / dt
                            if implied_w <= 1000.0:
                                cpu_delta_wh = cand_wh
                    if cpu_delta_wh is None:
                        avg_cpu_w = 0.5 * (self._last_cpu_w + cpu_pkg_w)
                        cpu_delta_wh = avg_cpu_w * dt / 3600.0

                    avg_gpu_w = 0.5 * (self._last_gpu_w + gpu_w)
                    gpu_delta_wh = avg_gpu_w * dt / 3600.0
                    base_delta_wh = base_w * dt / 3600.0

                    self.cpu_wh += cpu_delta_wh
                    self.gpu_wh += gpu_delta_wh
                    self.base_wh += base_delta_wh

            self._last_sample_wall_ts = wall_ts
            self._last_pkg_energy_pwh = pkg_energy_pwh_val
            self._last_cpu_w = cpu_pkg_w
            self._last_gpu_w = gpu_w
            self.samples_count += 1

            self.peak_cpu_w = max(self.peak_cpu_w, cpu_pkg_w)
            self.peak_gpu_w = max(self.peak_gpu_w, gpu_w)
            self.peak_measured_w = max(self.peak_measured_w, measured_w)
            self.peak_system_w = max(self.peak_system_w, system_w)

            power_summary, energy_summary = self._build_summaries_locked(
                cpu_pkg_w=cpu_pkg_w,
                cpu_pp0_w=cpu_pp0_w,
                cpu_pp1_w=cpu_pp1_w,
                gpu_w=gpu_w,
                gpu_limit_w=gpu_limit_w,
                measured_w=measured_w,
                system_w=system_w,
                power=power,
                uptime_s=float(snap.get("uptime_s") or 0.0),
            )

            self._dirty_count += 1
            if self._dirty_count >= 5:
                self._dirty_count = 0
                state_to_flush = self._serialize_state_locked()

        if state_to_flush is not None:
            self._write_state_file(state_to_flush)

        return power_summary, energy_summary

    def _build_summaries_locked(
        self,
        *,
        cpu_pkg_w: float,
        cpu_pp0_w: float,
        cpu_pp1_w: float,
        gpu_w: float,
        gpu_limit_w: float,
        measured_w: float,
        system_w: float,
        power: dict[str, Any],
        uptime_s: float,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        hours = self.active_seconds / 3600.0
        avg_cpu_w = (self.cpu_wh / hours) if hours > 1e-6 else cpu_pkg_w
        avg_gpu_w = (self.gpu_wh / hours) if hours > 1e-6 else gpu_w
        avg_measured_w = ((self.cpu_wh + self.gpu_wh) / hours) if hours > 1e-6 else measured_w
        avg_system_w = ((self.cpu_wh + self.gpu_wh + self.base_wh) / hours) if hours > 1e-6 else system_w

        measured_wh = self.cpu_wh + self.gpu_wh
        system_wh = measured_wh + self.base_wh
        measured_kwh = measured_wh / 1000.0
        system_kwh = system_wh / 1000.0

        boot_cpu_wh = float(power.get("pkg_energy_wh") or 0.0)
        boot_cpu_kwh = boot_cpu_wh / 1000.0
        rapl_seconds = float(power.get("rapl_time_ms") or 0.0) / 1000.0
        boot_ref_seconds = rapl_seconds if rapl_seconds > 0 else uptime_s
        boot_cpu_avg_w = (boot_cpu_wh * 3600.0 / boot_ref_seconds) if boot_ref_seconds > 0 else 0.0

        daily_kwh_at_current = (system_w * 24.0) / 1000.0
        daily_cost_at_current = daily_kwh_at_current * self.kwh_price

        power_summary = {
            "cpu_pkg_w": round(cpu_pkg_w, 2),
            "cpu_pp0_w": round(cpu_pp0_w, 2),
            "cpu_pp1_w": round(cpu_pp1_w, 2),
            "gpu_w": round(gpu_w, 2),
            "gpu_limit_w": round(gpu_limit_w, 1),
            "base_w": round(self.base_power_w, 2),
            "measured_w": round(measured_w, 2),
            "system_w": round(system_w, 2),
            "peak_cpu_w": round(self.peak_cpu_w, 2),
            "peak_gpu_w": round(self.peak_gpu_w, 2),
            "peak_measured_w": round(self.peak_measured_w, 2),
            "peak_system_w": round(self.peak_system_w, 2),
            "avg_cpu_w": round(avg_cpu_w, 2),
            "avg_gpu_w": round(avg_gpu_w, 2),
            "avg_measured_w": round(avg_measured_w, 2),
            "avg_system_w": round(avg_system_w, 2),
        }

        energy_summary = {
            "session_started_ts": self.session_started_ts,
            "active_seconds": round(self.active_seconds, 1),
            "samples_count": self.samples_count,
            "cpu_wh": round(self.cpu_wh, 4),
            "gpu_wh": round(self.gpu_wh, 4),
            "base_wh": round(self.base_wh, 4),
            "measured_wh": round(measured_wh, 4),
            "measured_kwh": round(measured_kwh, 6),
            "system_wh": round(system_wh, 4),
            "system_kwh": round(system_kwh, 6),
            "estimated_cost_cny": round(system_kwh * self.kwh_price, 4),
            "measured_cost_cny": round(measured_kwh * self.kwh_price, 4),
            "daily_kwh_est": round(daily_kwh_at_current, 3),
            "daily_cost_est_cny": round(daily_cost_at_current, 2),
            "boot_cpu_wh": round(boot_cpu_wh, 3),
            "boot_cpu_kwh": round(boot_cpu_kwh, 5),
            "boot_cpu_avg_w": round(boot_cpu_avg_w, 2),
            "rapl_uptime_s": round(boot_ref_seconds, 0),
        }
        return power_summary, energy_summary

    def get_settings(self) -> dict[str, float]:
        with self._lock:
            return {
                "base_power_w": round(self.base_power_w, 2),
                "kwh_price": round(self.kwh_price, 4),
            }

    def update_settings(self, base_power_w: float | None = None, kwh_price: float | None = None) -> dict[str, float]:
        with self._lock:
            if base_power_w is not None:
                if not (0.0 <= base_power_w <= 500.0):
                    raise ValueError("base_power_w must be between 0 and 500 W")
                self.base_power_w = float(base_power_w)
            if kwh_price is not None:
                if not (0.0 <= kwh_price <= 20.0):
                    raise ValueError("kwh_price must be between 0 and 20")
                self.kwh_price = float(kwh_price)
            payload = self._serialize_state_locked()
            settings = {"base_power_w": payload["base_power_w"], "kwh_price": payload["kwh_price"]}
        self._write_state_file(payload)
        return settings

    def reset(self) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            self.session_started_ts = now
            self.active_seconds = 0.0
            self.samples_count = 0
            self.cpu_wh = 0.0
            self.gpu_wh = 0.0
            self.base_wh = 0.0
            self.peak_cpu_w = 0.0
            self.peak_gpu_w = 0.0
            self.peak_measured_w = 0.0
            self.peak_system_w = 0.0
            self._last_sample_wall_ts = None
            self._last_pkg_energy_pwh = None
            payload = self._serialize_state_locked()
        self._write_state_file(payload)
        return payload


class SSHStreamCollector:
    """Maintains a persistent SSH telemetry stream from the remote Windows PC."""

    def __init__(
        self,
        host_alias: str,
        entry: dict[str, Any],
        accumulator: EnergyAccumulator,
        *,
        user_override: str | None = None,
        interval_ms: int = 1500,
        history_len: int = 360,
    ) -> None:
        self.host_alias = host_alias
        self.entry = entry
        self.user_override = user_override
        self.interval_ms = interval_ms
        self.accumulator = accumulator

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._proc: subprocess.Popen[str] | None = None
        self._thread: threading.Thread | None = None

        self.connected = False
        self.last_error: str | None = None
        self.last_update_ts: float | None = None
        self.sample_interval_ms: float | None = None

        self.latest_snapshot: dict[str, Any] | None = None
        self.latest_power: dict[str, Any] | None = None
        self.latest_energy: dict[str, Any] | None = None
        self.history: collections.deque[dict[str, Any]] = collections.deque(maxlen=history_len)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="ssh-telemetry-collector", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        proc = self._proc
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
        self.accumulator.save_state()

    def _build_stream_cmd(self) -> list[str]:
        remote_cmd = (
            f"powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass "
            f"-File {REMOTE_PROBE_PATH} -IntervalMs {self.interval_ms}"
        )
        cmd = ssh_ctl.build_ssh_command(self.entry, remote_cmd, user_override=self.user_override, connect_timeout=6)
        # Insert SSH keepalive flags right after 'ssh'
        return [cmd[0], "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=3", *cmd[1:]]

    def _record_sample(self, snap: dict[str, Any]) -> None:
        wall_ts = time.time()
        power_summary, energy_summary = self.accumulator.update(snap, wall_ts)

        cpu = snap.get("cpu") or {}
        mem = snap.get("mem") or {}
        gpu = snap.get("gpu") or {}

        hist_point = {
            "ts": round(wall_ts, 3),
            "cpu_pct": float(cpu.get("util_pct") or 0.0),
            "mem_pct": float(mem.get("percent") or 0.0),
            "gpu_pct": float(gpu.get("util_gpu") or 0.0),
            "vram_pct": float(gpu.get("mem_pct") or 0.0),
            "cpu_w": power_summary["cpu_pkg_w"],
            "gpu_w": power_summary["gpu_w"],
            "measured_w": power_summary["measured_w"],
            "system_w": power_summary["system_w"],
            "cpu_temp_c": cpu.get("temp_c"),
            "gpu_temp_c": gpu.get("temp_c"),
        }

        with self._lock:
            if self.last_update_ts is not None:
                self.sample_interval_ms = round((wall_ts - self.last_update_ts) * 1000.0, 0)
            self.connected = True
            self.last_error = None
            self.last_update_ts = wall_ts
            self.latest_snapshot = snap
            self.latest_power = power_summary
            self.latest_energy = energy_summary
            self.history.append(hist_point)

    def _run_loop(self) -> None:
        backoff = 1.5
        while not self._stop_event.is_set():
            cmd = self._build_stream_cmd()
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                )
                self._proc = proc
                assert proc.stdout is not None
                for raw_line in proc.stdout:
                    if self._stop_event.is_set():
                        break
                    parsed = parse_telemetry_line(raw_line)
                    if parsed is not None:
                        self._record_sample(parsed)
                        backoff = 1.5

                rc = proc.wait()
                err_text = proc.stderr.read().strip() if proc.stderr else ""
                if not self._stop_event.is_set():
                    with self._lock:
                        self.connected = False
                        self.last_error = err_text or f"SSH stream exited with code {rc}"
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self.connected = False
                    self.last_error = str(exc)
            finally:
                self._proc = None

            if not self._stop_event.is_set():
                self._stop_event.wait(backoff)
                backoff = min(10.0, backoff * 1.5)

    def get_payload(self) -> dict[str, Any]:
        with self._lock:
            return {
                "status": {
                    "connected": self.connected,
                    "host_alias": self.host_alias,
                    "target_ip": self.entry.get("host"),
                    "user": self.user_override or self.entry.get("user"),
                    "last_update_ts": self.last_update_ts,
                    "sample_interval_ms": self.sample_interval_ms,
                    "error": self.last_error,
                },
                "settings": self.accumulator.get_settings(),
                "latest": self.latest_snapshot,
                "power_summary": self.latest_power,
                "energy": self.latest_energy,
                "history": list(self.history),
            }


def make_handler(collector: SSHStreamCollector, accumulator: EnergyAccumulator) -> type[BaseHTTPRequestHandler]:
    """Create an HTTP handler bound to the collector and accumulator."""

    class DashboardHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Silence frequent telemetry polling logs
            if args and isinstance(args[0], str) and "/api/telemetry" in args[0]:
                return
            super().log_message(format, *args)

        def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("JSON body must be an object")
            return data

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                if not INDEX_PATH.exists():
                    self._send_json({"error": "index.html missing"}, status=HTTPStatus.NOT_FOUND)
                    return
                html = INDEX_PATH.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return

            if path == "/api/telemetry":
                self._send_json(collector.get_payload())
                return

            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/api/reset":
                state = accumulator.reset()
                self._send_json({"ok": True, "state": state})
                return

            if path == "/api/settings":
                try:
                    body = self._read_json_body()
                    base_w = float(body["base_power_w"]) if "base_power_w" in body else None
                    price = float(body["kwh_price"]) if "kwh_price" in body else None
                    settings = accumulator.update_settings(base_power_w=base_w, kwh_price=price)
                    self._send_json({"ok": True, "settings": settings})
                except (ValueError, KeyError, json.JSONDecodeError) as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                return

            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

    return DashboardHandler


def print_once_summary(host_alias: str, entry: dict[str, Any], user_override: str | None) -> int:
    """Fetch one snapshot and print a concise Chinese/English telemetry report."""
    snap = fetch_once(entry, user_override=user_override)
    cpu = snap.get("cpu") or {}
    mem = snap.get("mem") or {}
    gpu = snap.get("gpu") or {}
    power = snap.get("power") or {}

    cpu_w = float(power.get("cpu_pkg_w") or 0.0)
    gpu_w = float(gpu.get("power_w") or 0.0)
    measured_w = cpu_w + gpu_w
    boot_wh = float(power.get("pkg_energy_wh") or 0.0)

    print(f"Host: {snap.get('hostname')} ({host_alias} -> {entry['host']})")
    print(
        f"CPU : {cpu.get('name')} | {cpu.get('util_pct')}% | {cpu.get('freq_mhz')} MHz | "
        f"Temp {cpu.get('temp_c')}°C | Pkg {cpu_w:.2f} W (Core {power.get('cpu_pp0_w')} W)"
    )
    print(
        f"RAM : {mem.get('used_mb', 0)/1024:.2f} / {mem.get('total_mb', 0)/1024:.2f} GB "
        f"({mem.get('percent')}%)"
    )
    print(
        f"GPU : {gpu.get('name')} | Core {gpu.get('util_gpu')}% | "
        f"VRAM {gpu.get('mem_used_mb')}/{gpu.get('mem_total_mb')} MiB ({gpu.get('mem_pct')}%) | "
        f"Temp {gpu.get('temp_c')}°C | Power {gpu_w:.2f}/{gpu.get('power_limit_w')} W"
    )
    print(
        f"Power: CPU+GPU Measured = {measured_w:.2f} W | "
        f"CPU Boot RAPL Energy = {boot_wh:.3f} Wh ({boot_wh/1000:.5f} kWh)"
    )
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Remote Windows PC telemetry & power dashboard server.")
    parser.add_argument("--host", default=None, help="Host alias or IP from ssh-remote hosts.json (default: win).")
    parser.add_argument("--user", default=None, help="Override SSH username.")
    parser.add_argument("--bind", default="127.0.0.1", help="HTTP bind address (default: 127.0.0.1).")
    parser.add_argument("--port", type=int, default=8765, help="HTTP port (default: 8765).")
    parser.add_argument("--interval-ms", type=int, default=1500, help="Remote sampling interval in ms (default: 1500).")
    parser.add_argument("--once", action="store_true", help="Fetch one sample, print summary, and exit.")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    registry = ssh_ctl.load_registry()
    host_alias, entry = ssh_ctl.find_host_alias(registry, args.host)

    if args.once:
        return print_once_summary(host_alias, entry, args.user)

    accumulator = EnergyAccumulator()
    collector = SSHStreamCollector(
        host_alias,
        entry,
        accumulator,
        user_override=args.user,
        interval_ms=args.interval_ms,
    )
    collector.start()

    server = ThreadingHTTPServer((args.bind, args.port), make_handler(collector, accumulator))

    def handle_sig(_signum: int, _frame: Any) -> None:
        collector.stop()
        sys.exit(0)

    signal.signal(signal.SIGINT, handle_sig)
    signal.signal(signal.SIGTERM, handle_sig)

    print(f"PC Monitor dashboard listening at http://{args.bind}:{args.port} (target: {host_alias} / {entry['host']})", flush=True)
    try:
        server.serve_forever()
    finally:
        collector.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
