#!/usr/bin/env python3
"""Automate MBOOT flashing and CTS/GTS Single test runs on Linux.

The script intentionally does not import the existing project serial helper:
that helper depends on project-local modules and its MBOOT detection is device
specific. All paths, commands, prompts, and timeouts live in config.json.
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import zipfile
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

try:
    import pexpect
except ImportError:  # Keep --help usable before dependencies are installed.
    pexpect = None  # type: ignore[assignment]

try:
    import serial
except ImportError:  # Keep --help usable before dependencies are installed.
    serial = None  # type: ignore[assignment]


LOGGER = logging.getLogger("xts-single")
PROJECT_LOGGER: Optional[Any] = None
LOG_SETUP_WARNING: Optional[str] = None
RUN_LOG_PATH: Optional[Path] = None
FAILED_IMAGES_LOCK = threading.Lock()
RUN_COMMAND_START_INTERVAL = 10.0
DEFAULT_MBOOT_PROMPT_REGEX = r"(?m)^\s*<<\s*[^<>\r\n]+\s*>>\s*#\s*$"


class TradefedRunGate:
    """Space Tradefed run command launches across device worker threads."""

    def __init__(self, interval: float = RUN_COMMAND_START_INTERVAL) -> None:
        self.interval = interval
        self._lock = threading.Lock()
        self._last_started_at: Optional[float] = None

    def send(self, command: str, sendline: Callable[[str], Any], suite_name: str) -> None:
        with self._lock:
            if self._last_started_at is not None:
                elapsed = time.monotonic() - self._last_started_at
                delay = self.interval - elapsed
                if delay > 0:
                    LOGGER.info(
                        "Waiting %.1fs before starting next %s Tradefed run command",
                        delay,
                        suite_name.upper(),
                    )
                    time.sleep(delay)
            sendline(command)
            self._last_started_at = time.monotonic()


TRADEFED_RUN_GATES = {suite: TradefedRunGate() for suite in ("cts", "gts")}

try:
    from log_util import logger as PROJECT_LOGGER
except Exception as exc:  # The standalone checkout may not include project utils.
    LOG_SETUP_WARNING = f"Unable to initialize log_util.logger: {exc}"
ERROR_WORDS = re.compile(
    r"(?:\berror\b|\bfailed\b|\bfail\b|unknown command|not found|cannot|can't)",
    re.IGNORECASE,
)
ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
IGNORED_MBOOT_ERROR_LINES = (
    re.compile(r"padding_pss_verify:\s*invalid pss padding", re.IGNORECASE),
    re.compile(r"DEV signature verification failure!\s*This is a rel build\.", re.IGNORECASE),
    re.compile(r"Authentication Fail!!", re.IGNORECASE),
)


def _has_mboot_command_error(output: str) -> bool:
    clean_output = ANSI_ESCAPE.sub("", output)
    checked_lines = [
        line
        for line in clean_output.splitlines()
        if not any(pattern.search(line) for pattern in IGNORED_MBOOT_ERROR_LINES)
    ]
    return ERROR_WORDS.search("\n".join(checked_lines)) is not None


class ProjectLoggerHandler(logging.Handler):
    """Forward standard logging records to the project's Logger wrapper."""

    def emit(self, record: logging.LogRecord) -> None:
        if PROJECT_LOGGER is None:
            return
        message = self.format(record)
        if record.exc_info:
            message = f"{message}\n{self.formatException(record.exc_info)}"
        level_method = {
            logging.DEBUG: PROJECT_LOGGER.debug,
            logging.INFO: PROJECT_LOGGER.info,
            logging.WARNING: PROJECT_LOGGER.warning,
            logging.ERROR: PROJECT_LOGGER.error,
            logging.CRITICAL: PROJECT_LOGGER.critical,
        }.get(record.levelno, PROJECT_LOGGER.info)
        level_method(message)

    def formatException(self, exc_info: Any) -> str:
        return logging.Formatter().formatException(exc_info)


def setup_logging(verbose: bool = False) -> None:
    global RUN_LOG_PATH
    level = logging.DEBUG if verbose else logging.INFO
    LOGGER.setLevel(level)
    LOGGER.propagate = False
    LOGGER.handlers.clear()

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    console_handler = logging.StreamHandler()
    console_handler.setLevel(level)
    console_handler.setFormatter(formatter)
    LOGGER.addHandler(console_handler)

    if PROJECT_LOGGER is not None:
        project_handler = ProjectLoggerHandler()
        project_handler.setLevel(logging.DEBUG)
        project_handler.setFormatter(formatter)
        LOGGER.addHandler(project_handler)

    log_dir = Path(__file__).resolve().parent / "logs"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        timestamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        RUN_LOG_PATH = log_dir / f"xts_single_test_{timestamp}.log"
        file_handler = logging.FileHandler(RUN_LOG_PATH, mode="x", encoding="utf-8")
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(formatter)
        LOGGER.addHandler(file_handler)
    except OSError as exc:
        RUN_LOG_PATH = None
        LOGGER.warning("Unable to create per-run log file in %s: %s", log_dir, exc)

    if LOG_SETUP_WARNING:
        LOGGER.warning("%s; using standalone log output", LOG_SETUP_WARNING)
    LOGGER.info(
        "Logging initialized; project log_util available=%s; run_log=%s",
        PROJECT_LOGGER is not None,
        RUN_LOG_PATH or "unavailable",
    )


@dataclass(frozen=True)
class SuiteConfig:
    name: str
    directory: Path
    console: str
    command: str
    prompt_regex: str
    startup_timeout: float
    command_timeout: float
    wait_for_result: bool = False
    results_dir: Optional[Path] = None
    result_html_name: str = "test_result_failures_suite.html"
    result_zip_glob: str = "*.zip"
    result_timeout: float = 300.0
    result_stability_seconds: float = 2.0


@dataclass(frozen=True)
class ResultArtifact:
    html: Path
    archive: Path
    failed_count: int


@dataclass(frozen=True)
class GtsSession:
    session_id: int
    passed: int
    failed: int
    modules: str
    result_name: str
    command_name: str
    serial_number: str
    whitelist: str


@dataclass(frozen=True)
class GtsRunResult:
    passed: bool
    high_failure_skipped_retry: bool = False
    artifact: Optional[ResultArtifact] = None


class SilentSerialOutputError(TimeoutError):
    """Raised when the device produces no serial output after reboot."""


class TradefedSessionLookupError(RuntimeError):
    """Raised when a started Tradefed run cannot be mapped to its session."""


class ResultArtifactTimeoutError(TimeoutError):
    """Raised when a matching stable result HTML and ZIP are not produced in time."""


class TradefedExecutionTimeoutError(TimeoutError):
    """Raised when the invocation has no confirmed completion."""


def _path(value: str, base: Path) -> Path:
    path = Path(os.path.expanduser(value))
    return path if path.is_absolute() else (base / path).resolve()


def _float(mapping: dict[str, Any], key: str, default: float) -> float:
    value = mapping.get(key, default)
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Configuration value {key!r} must be a number") from exc


def _output_tail(output: str, limit: int = 2000) -> str:
    """Keep logs useful without dumping an entire Tradefed/serial transcript."""
    normalized = output.replace("\x00", "").strip()
    if len(normalized) <= limit:
        return normalized
    return "...<truncated>..." + normalized[-limit:]


def load_config(path: Path) -> dict[str, Any]:
    LOGGER.info("Loading configuration: %s", path)
    with path.open("r", encoding="utf-8") as config_file:
        config = json.load(config_file)
    if not isinstance(config, dict):
        raise ValueError("Configuration root must be a JSON object")

    base = path.parent.resolve()
    for section_name in ("images", "cts", "gts", "run", "archive"):
        section = config.get(section_name, {})
        if not isinstance(section, dict):
            raise ValueError(f"Configuration section {section_name!r} must be an object")
        if section_name == "images" and section.get("directory"):
            section["directory"] = str(_path(section["directory"], base))
        if section_name in {"cts", "gts"}:
            if section.get("directory"):
                section["directory"] = str(_path(section["directory"], base))
            if section.get("results_dir"):
                section["results_dir"] = str(_path(section["results_dir"], base))
            if section_name == "gts" and section.get("r2") is not None:
                r2_section = section["r2"]
                if not isinstance(r2_section, dict):
                    raise ValueError("Configuration section 'gts.r2' must be an object")
                for key in ("directory", "results_dir"):
                    if r2_section.get(key):
                        r2_section[key] = str(_path(r2_section[key], base))
            if section_name == "gts" and section.get("ape_api_key"):
                section["ape_api_key"] = str(_path(section["ape_api_key"], base))
        if section_name == "run" and section.get("failed_images_file"):
            section["failed_images_file"] = str(_path(section["failed_images_file"], base))
        if section_name == "run" and section.get("progress_file"):
            section["progress_file"] = str(_path(section["progress_file"], base))
        if section_name == "archive" and section.get("root"):
            section["root"] = str(_path(section["root"], base))
    # Legacy single-device configs may omit adb_serial, while multi-device
    # configs intentionally keep device settings under each devices entry.
    if "devices" not in config:
        device_section = config.setdefault("device", {})
        if not isinstance(device_section, dict):
            raise ValueError("Configuration section 'device' must be an object")
        if device_section.get("adb_serial") is None:
            device_section["adb_serial"] = ""
    devices = config.get("devices")
    if devices is not None:
        if not isinstance(devices, list) or not devices:
            raise ValueError("Configuration section 'devices' must be a non-empty list")
        for index, device in enumerate(devices, start=1):
            if not isinstance(device, dict):
                raise ValueError(f"devices[{index - 1}] must be an object")
            for section_name in ("cts", "gts"):
                section = device.get(section_name, {})
                if not isinstance(section, dict):
                    raise ValueError(f"devices[{index - 1}].{section_name} must be an object")
                if section.get("results_dir"):
                    section["results_dir"] = str(_path(section["results_dir"], base))
    LOGGER.debug("Configuration sections loaded: %s", ", ".join(sorted(config)))
    return config


def suite_config(config: dict[str, Any], name: str) -> SuiteConfig:
    section = config.get(name)
    if not isinstance(section, dict):
        raise ValueError(f"Missing {name!r} configuration section")
    required = ("directory", "console", "command", "prompt_regex")
    missing = [key for key in required if not section.get(key)]
    if missing:
        raise ValueError(f"Missing {name} configuration values: {', '.join(missing)}")
    results_dir = section.get("results_dir")
    return SuiteConfig(
        name=name,
        directory=Path(section["directory"]),
        console=str(section["console"]),
        command=str(section["command"]),
        prompt_regex=str(section["prompt_regex"]),
        startup_timeout=_float(section, "startup_timeout", 120),
        command_timeout=_float(section, "command_timeout", 86400),
        wait_for_result=bool(section.get("wait_for_result", name == "gts")),
        results_dir=Path(results_dir) if results_dir else None,
        result_html_name=str(section.get("result_html_name", "test_result_failures_suite.html")),
        result_zip_glob=str(section.get("result_zip_glob", "*.zip")),
        result_timeout=_float(section, "result_timeout", 300),
        result_stability_seconds=_float(section, "result_stability_seconds", 2),
    )


def gts_r2_suite_config(config: dict[str, Any]) -> SuiteConfig:
    gts_r2 = config.get("gts", {}).get("r2")
    if not isinstance(gts_r2, dict):
        raise ValueError("Missing GTS R2 configuration section 'gts.r2'")
    missing = [key for key in ("directory", "results_dir") if not gts_r2.get(key)]
    if missing:
        raise ValueError(f"Missing GTS R2 configuration values: {', '.join(missing)}")
    gts_r3 = suite_config(config, "gts")
    return replace(
        gts_r3,
        name="gts",
        directory=Path(gts_r2["directory"]),
        results_dir=Path(gts_r2["results_dir"]),
        console=str(gts_r2.get("console", gts_r3.console)),
        command=str(gts_r2.get("command", gts_r3.command)),
        prompt_regex=str(gts_r2.get("prompt_regex", gts_r3.prompt_regex)),
        startup_timeout=_float(gts_r2, "startup_timeout", gts_r3.startup_timeout),
        command_timeout=_float(gts_r2, "command_timeout", gts_r3.command_timeout),
        result_timeout=_float(gts_r2, "result_timeout", gts_r3.result_timeout),
        result_stability_seconds=_float(
            gts_r2,
            "result_stability_seconds",
            gts_r3.result_stability_seconds,
        ),
    )


def _adb_base(adb_serial: str) -> list[str]:
    return ["adb", "-s", adb_serial] if adb_serial else ["adb"]


def adb_run(args: Iterable[str], adb_serial: str, timeout: float) -> subprocess.CompletedProcess[str]:
    command = _adb_base(adb_serial) + list(args)
    LOGGER.debug("ADB: %s", shlex.join(command))
    result = subprocess.run(
        command,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=timeout,
        check=False,
    )
    LOGGER.debug(
        "ADB returncode=%d output=%s",
        result.returncode,
        _output_tail(result.stdout),
    )
    return result


def wait_for_android(adb_serial: str, timeout: float, poll_interval: float) -> None:
    LOGGER.info("Waiting for Android/ADB (timeout=%.1fs, poll=%.1fs)", timeout, poll_interval)
    deadline = time.monotonic() + timeout
    last_output = ""
    poll_count = 0
    while time.monotonic() < deadline:
        poll_count += 1
        try:
            state = adb_run(["get-state"], adb_serial, min(10, poll_interval + 5))
            boot = adb_run(["shell", "getprop", "sys.boot_completed"], adb_serial, 10)
            last_output = f"get-state={state.stdout.strip()!r}, boot={boot.stdout.strip()!r}"
            if poll_count == 1 or poll_count % 12 == 0:
                LOGGER.debug("Android readiness poll %d: %s", poll_count, last_output)
            if state.returncode == 0 and state.stdout.strip() == "device" and boot.stdout.strip().endswith("1"):
                LOGGER.info("Android is ready (%s)", last_output)
                return
        except (OSError, subprocess.SubprocessError) as exc:
            last_output = str(exc)
        time.sleep(poll_interval)
    raise RuntimeError(f"Timed out waiting for Android/ADB: {last_output}")


def adb_reboot_and_wait_for_android(
    adb_serial: str,
    timeout: float,
    poll_interval: float,
) -> None:
    boot_id_result = adb_run(
        ["shell", "cat", "/proc/sys/kernel/random/boot_id"], adb_serial, 10
    )
    previous_boot_id = boot_id_result.stdout.strip() if boot_id_result.returncode == 0 else ""
    LOGGER.warning("Sending reboot through ADB after silent serial output")
    reboot_result = adb_run(["reboot"], adb_serial, 15)
    reboot_observed = False
    if reboot_result.returncode != 0:
        state = adb_run(["get-state"], adb_serial, min(10, poll_interval + 5))
        if state.returncode == 0 and state.stdout.strip() == "device":
            raise RuntimeError(f"ADB reboot failed: {_output_tail(reboot_result.stdout)}")
        LOGGER.warning("ADB reboot returned an error while the device was offline; waiting for recovery")
        reboot_observed = True

    transition_timeout = min(timeout, 60)
    transition_deadline = time.monotonic() + transition_timeout
    last_state = "unknown"
    while not reboot_observed and time.monotonic() < transition_deadline:
        state = adb_run(["get-state"], adb_serial, min(10, poll_interval + 5))
        last_state = state.stdout.strip()
        if state.returncode != 0 or last_state != "device":
            reboot_observed = True
            break

        if previous_boot_id:
            boot_id = adb_run(
                ["shell", "cat", "/proc/sys/kernel/random/boot_id"], adb_serial, 10
            )
            if boot_id.returncode == 0 and boot_id.stdout.strip() != previous_boot_id:
                reboot_observed = True
                break
        else:
            boot = adb_run(
                ["shell", "getprop", "sys.boot_completed"], adb_serial, 10
            )
            if boot.returncode == 0 and not boot.stdout.strip().endswith("1"):
                reboot_observed = True
                break
        time.sleep(poll_interval)

    if not reboot_observed:
        raise TimeoutError(
            "ADB reboot was sent, but no reboot transition was observed "
            f"within {transition_timeout:.1f}s (last state={last_state!r})"
        )

    LOGGER.info("ADB reboot transition detected; waiting for Android to become ready")
    wait_for_android(adb_serial, timeout, poll_interval)


def wait_for_home_page(config: dict[str, Any], timeout: float, poll_interval: float) -> None:
    if serial is None:
        raise RuntimeError("Missing pyserial; install requirements-linux.txt")

    serial_config = config.get("serial", {})
    device_config = config.get("device", {})
    port = str(serial_config.get("port", "/dev/ttyUSB0"))
    baudrate = int(serial_config.get("baudrate", 115200))
    read_timeout = _float(serial_config, "read_timeout", 0.1)
    home_pages = device_config.get(
        "home_page",
        [
            "com.mediatek.tv.oneworld.tvcenter",
            "com.google.android.apps.tv.launcherx",
            "com.google.android.tvlauncher",
        ],
    )
    if not isinstance(home_pages, list) or not home_pages:
        raise ValueError("device.home_page must be a non-empty list")

    command = "dumpsys window | grep mFocusedWindow="
    start_marker = "cat: 111aaa: No such file or directory"
    end_marker = "cat: 222bbb: No such file or directory"
    deadline = time.monotonic() + timeout
    LOGGER.info(
        "Waiting for home page over serial: port=%s packages=%s timeout=%.1fs poll=%.1fs",
        port,
        ", ".join(str(name) for name in home_pages),
        timeout,
        poll_interval,
    )

    poll_count = 0
    while time.monotonic() < deadline:
        poll_count += 1
        output = ""
        try:
            with serial.Serial(port=port, baudrate=baudrate, timeout=read_timeout) as connection:
                connection.write(f"cat 111aaa;{command};cat 222bbb\r\n".encode("utf-8"))
                command_deadline = min(deadline, time.monotonic() + 10)
                while time.monotonic() < command_deadline:
                    chunk = connection.read(max(connection.in_waiting, 1))
                    if chunk:
                        output += chunk.decode("utf-8", errors="replace")
                    start = output.find(start_marker)
                    end = output.find(end_marker)
                    if start >= 0 and end > start:
                        output = output[start + len(start_marker):end].strip()
                        break

                LOGGER.debug("Home page serial poll %d output: %s", poll_count, _output_tail(output, 500))
                found = next((str(name) for name in home_pages if str(name) in output), None)
                if found:
                    LOGGER.info("Home page detected over serial: %s", found)
                    return
                LOGGER.info("Home page not detected yet (poll=%d)", poll_count)
        except (OSError, serial.SerialException) as exc:
            LOGGER.warning("Serial home page check failed on %s: %s", port, exc)

        time.sleep(min(poll_interval, max(0, deadline - time.monotonic())))

    raise TimeoutError(
        f"Timed out waiting for home page over serial on {port}; expected one of {home_pages}"
    )


def get_serial_fingerprint(config: dict[str, Any]) -> str:
    if serial is None:
        raise RuntimeError("Missing pyserial; install requirements-linux.txt")
    serial_config = config.get("serial", {})
    port = str(serial_config.get("port", "/dev/ttyUSB0"))
    baudrate = int(serial_config.get("baudrate", 115200))
    read_timeout = _float(serial_config, "read_timeout", 0.1)
    timeout = _float(config.get("device", {}), "fingerprint_timeout", 15)
    start_marker = "cat: 111aaa: No such file or directory"
    end_marker = "cat: 222bbb: No such file or directory"
    output = ""
    command = "cat 111aaa;getprop | grep fingerprint;cat 222bbb"
    LOGGER.info("Reading Android build fingerprint over serial port %s", port)
    with serial.Serial(port=port, baudrate=baudrate, timeout=read_timeout) as connection:
        connection.reset_input_buffer()
        connection.write((command + "\r\n").encode("utf-8"))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            chunk = connection.read(max(connection.in_waiting, 1))
            if chunk:
                output += chunk.decode("utf-8", errors="replace")
            start = output.find(start_marker)
            end = output.find(end_marker)
            if start >= 0 and end > start:
                output = output[start + len(start_marker):end]
                match = re.search(
                    r"\[ro\.build\.fingerprint\]\s*:\s*\[([^\]]+)\]",
                    output,
                    re.IGNORECASE,
                )
                if match:
                    fingerprint = match.group(1).strip()
                    LOGGER.info("Device fingerprint read over serial: %s", fingerprint)
                    return fingerprint
                raise ValueError(f"Serial getprop output did not contain ro.build.fingerprint: {_output_tail(output)}")
    raise TimeoutError(f"Timed out reading ro.build.fingerprint from serial port {port}")


def _normalize_fingerprint(value: str) -> str:
    return value.strip().strip("[]").strip()


def _auto_pair_device_adb_serials(
    devices: list[tuple[str, dict[str, Any]]],
) -> list[tuple[str, dict[str, Any]]]:
    """Match each configured serial port to its ADB device by build fingerprint."""
    if len(devices) < 2:
        return devices

    serial_fingerprints: dict[str, str] = {}
    for device_name, settings in devices:
        fingerprint = _normalize_fingerprint(get_serial_fingerprint(settings))
        if not fingerprint:
            raise RuntimeError(f"Serial port for device {device_name} returned an empty fingerprint")
        if fingerprint in serial_fingerprints.values():
            other = next(name for name, value in serial_fingerprints.items() if value == fingerprint)
            raise RuntimeError(
                "Cannot automatically pair devices because serial ports "
                f"{other!r} and {device_name!r} report the same fingerprint: {fingerprint}"
            )
        serial_fingerprints[device_name] = fingerprint
        LOGGER.info("Auto pairing: %s reports fingerprint=%s", device_name, fingerprint)

    adb_fingerprints: dict[str, str] = {}
    for _, settings in devices:
        adb_serial = str(settings.get("device", {}).get("adb_serial", "")).strip()
        result = adb_run(["shell", "getprop", "ro.build.fingerprint"], adb_serial, 20)
        if result.returncode != 0:
            raise RuntimeError(
                f"Unable to read fingerprint from configured ADB device {adb_serial!r}: "
                f"{_output_tail(result.stdout)}"
            )
        fingerprint = _normalize_fingerprint(result.stdout)
        if not fingerprint:
            raise RuntimeError(f"ADB device {adb_serial!r} returned an empty fingerprint")
        if fingerprint in adb_fingerprints.values():
            other = next(serial for serial, value in adb_fingerprints.items() if value == fingerprint)
            raise RuntimeError(
                "Cannot automatically pair devices because ADB devices "
                f"{other!r} and {adb_serial!r} report the same fingerprint: {fingerprint}"
            )
        adb_fingerprints[adb_serial] = fingerprint
        LOGGER.info("Auto pairing: ADB %s reports fingerprint=%s", adb_serial, fingerprint)

    paired: list[tuple[str, dict[str, Any]]] = []
    used_adb_serials: set[str] = set()
    for device_name, settings in devices:
        serial_fingerprint = serial_fingerprints[device_name]
        matches = [serial for serial, fingerprint in adb_fingerprints.items() if fingerprint == serial_fingerprint]
        if len(matches) != 1:
            raise RuntimeError(
                f"Cannot pair serial port for device {device_name!r}. "
                f"Serial fingerprint={serial_fingerprint!r}, matching ADB devices={matches!r}"
            )
        adb_serial = matches[0]
        if adb_serial in used_adb_serials:
            raise RuntimeError(f"ADB device {adb_serial!r} was matched to more than one serial port")
        used_adb_serials.add(adb_serial)
        effective = copy.deepcopy(settings)
        effective.setdefault("device", {})["adb_serial"] = adb_serial
        configured = str(settings.get("device", {}).get("adb_serial", "")).strip()
        if configured != adb_serial:
            LOGGER.warning(
                "Auto pairing corrected %s ADB serial from %s to %s",
                device_name,
                configured or "<empty>",
                adb_serial,
            )
        paired.append((device_name, effective))
    return paired


def get_device_ref(config: dict[str, Any]) -> str:
    device_config = config.get("device", {})
    override = str(device_config.get("ref_override", "")).strip()
    if override:
        if override not in {"Ref2", "Ref3", "Ref5", "Ref5_2K", "Ref5_4K"}:
            raise ValueError(f"Unsupported ref_override: {override}")
        LOGGER.info("Using configured device reference override: %s", override)
        return override

    adb_serial = str(device_config.get("adb_serial", ""))
    result = adb_run(["shell", "getprop", "ro.build.fingerprint"], adb_serial, 20)
    if result.returncode != 0:
        raise RuntimeError(f"Unable to read ro.build.fingerprint: {result.stdout.strip()}")
    fingerprint = result.stdout.strip().strip("[]")
    parts = [part.strip() for part in fingerprint.split("/") if part.strip()]
    product = parts[1] if len(parts) > 1 else fingerprint
    match = re.search(r"ATV([235])(?:[_-][A-Z0-9]+)?$", product, re.IGNORECASE)
    if not match:
        match = re.search(r"ATV([235])", fingerprint, re.IGNORECASE)
    if not match:
        raise RuntimeError(
            f"Cannot identify Ref2/Ref3/Ref5 from fingerprint product {product!r}; "
            "set device.ref_override explicitly (Ref2, Ref3, Ref5_2K, or Ref5_4K)"
        )
    ref = f"Ref{match.group(1)}"
    LOGGER.info("Device fingerprint=%s product=%s, selected %s", fingerprint, product, ref)
    return ref


class MbootSerial:
    def __init__(self, config: dict[str, Any]):
        if serial is None:
            raise RuntimeError("Missing pyserial; install requirements-linux.txt")
        section = config.get("serial", {})
        self.config_section = section
        self.port = str(section.get("port", "/dev/ttyUSB0"))
        self.baudrate = int(section.get("baudrate", 115200))
        self.read_timeout = float(section.get("read_timeout", 0.1))
        self.mboot_timeout = float(section.get("mboot_timeout", 60))
        self.mboot_silent_timeout = _float(section, "mboot_silent_timeout", 30)
        if self.mboot_silent_timeout <= 0:
            raise ValueError("serial.mboot_silent_timeout must be > 0")
        self.enter_interval = float(section.get("enter_interval", 0.05))
        self.prompt_regex = re.compile(
            str(section.get("mboot_prompt_regex", DEFAULT_MBOOT_PROMPT_REGEX))
        )
        flash_section = config.get("flash", {})
        self.ref5_4k_prompt_regex = re.compile(
            str(flash_section.get("ref5_4k_command_prompt_regex", r"(?m)=>\s*$"))
        )
        self.connection: Optional[Any] = None

    def open(self) -> None:
        LOGGER.info("Opening serial port %s at %d baud", self.port, self.baudrate)
        self.connection = serial.Serial(
            port=self.port,
            baudrate=self.baudrate,
            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE,
            timeout=self.read_timeout,
        )
        self.connection.reset_input_buffer()
        self.connection.reset_output_buffer()

    def close(self) -> None:
        if self.connection is not None:
            LOGGER.info("Closing serial port %s", self.port)
            self.connection.close()
            self.connection = None

    def _read(self) -> str:
        if self.connection is None:
            raise RuntimeError("Serial port is not open")
        count = self.connection.in_waiting
        data = self.connection.read(count or 1)
        return data.decode("utf-8", errors="replace")

    @staticmethod
    def _prompt_is_current(output: str, prompt_regex: re.Pattern[str]) -> bool:
        lines = output.replace("\r", "\n").splitlines()
        last_line = next((line.strip() for line in reversed(lines) if line.strip()), "")
        return bool(last_line and prompt_regex.search(last_line))

    def _read_until_prompt(self, timeout: float, prompt_regex: Optional[re.Pattern[str]] = None) -> str:
        output = ""
        deadline = time.monotonic() + timeout
        expected_prompt = prompt_regex or self.prompt_regex
        while time.monotonic() < deadline:
            output += self._read()
            if self._prompt_is_current(output, expected_prompt):
                return output
        tail = _output_tail(output, 1000)
        LOGGER.error("Timed out waiting for MBOOT prompt; output tail: %s", tail)
        raise TimeoutError(f"Timed out waiting for MBOOT prompt; output tail: {tail!r}")

    def enter_mboot(self, ref: str = "") -> str:
        self.open()
        assert self.connection is not None
        expected_prompt = self.ref5_4k_prompt_regex if ref == "Ref5_4K" else self.prompt_regex
        LOGGER.info("Sending reboot over serial and pressing Enter until MBOOT prompt")
        self.connection.write(b"reboot\r\n")
        output = ""
        deadline = time.monotonic() + self.mboot_timeout
        silent_deadline = time.monotonic() + self.mboot_silent_timeout
        while time.monotonic() < deadline:
            self.connection.write(b"\r")
            chunk = self._read()
            output += chunk
            if self._prompt_is_current(output, expected_prompt):
                # A prompt-like line can occur in boot diagnostics. Confirm it
                # by pressing Enter once more and requiring a fresh prompt
                # before allowing flash commands to start.
                try:
                    self.connection.write(b"\r")
                    confirmation_deadline = time.monotonic() + max(2.0, self.read_timeout * 10)
                    confirmation = ""
                    while time.monotonic() < confirmation_deadline:
                        confirmation += self._read()
                        if self._prompt_is_current(confirmation, expected_prompt):
                            output += confirmation
                            LOGGER.info(
                                "MBOOT prompt confirmed for %s on %s; output tail: %s",
                                ref or "default device",
                                self.port,
                                _output_tail(output, 500),
                            )
                            return output
                        time.sleep(self.enter_interval)
                except (OSError, RuntimeError):
                    raise
                LOGGER.debug("Prompt-like output was not confirmed on %s; continuing to press Enter", self.port)
            if not output and time.monotonic() >= silent_deadline:
                LOGGER.error(
                    "No serial output entering MBOOT on %s after %.1f seconds",
                    self.port,
                    self.mboot_silent_timeout,
                )
                raise SilentSerialOutputError(
                    f"No serial output entering MBOOT on {self.port} "
                    f"after {self.mboot_silent_timeout:.1f} seconds"
                )
            time.sleep(self.enter_interval)

        tail = _output_tail(output, 1000)
        LOGGER.error("Timed out entering MBOOT on %s; output tail: %s", self.port, tail)
        raise TimeoutError(f"Timed out entering MBOOT; output tail: {tail!r}")

    def command(self, command: str, timeout: float, settle_seconds: float = 0) -> str:
        return self.command_result(command, timeout, check_errors=True, settle_seconds=settle_seconds)

    def command_result(
        self,
        command: str,
        timeout: float,
        check_errors: bool = True,
        settle_seconds: float = 0,
        prompt_regex: Optional[re.Pattern[str]] = None,
    ) -> str:
        """Send one MBOOT command and return its output."""
        if self.connection is None:
            raise RuntimeError("Serial port is not open")
        LOGGER.info("MBOOT command: %s", command)
        self.connection.write((command + "\r\n").encode("utf-8"))
        output = self._read_until_prompt(timeout, prompt_regex)
        if settle_seconds > 0:
            LOGGER.info(
                "Collecting delayed serial output for %.1f seconds after %r",
                settle_seconds,
                command,
            )
            deadline = time.monotonic() + settle_seconds
            while time.monotonic() < deadline:
                output += self._read()
        LOGGER.debug("MBOOT output for %r: %s", command, _output_tail(output))
        if check_errors and _has_mboot_command_error(output):
            tail = _output_tail(output, 1500)
            LOGGER.error("MBOOT command %r reported an error: %s", command, tail)
            raise RuntimeError(f"MBOOT command failed ({command!r}): {tail}")
        return output

    def reset_and_close(self) -> None:
        if self.connection is None:
            return
        LOGGER.info("MBOOT command: reset")
        self.connection.write(b"reset\r\n")
        LOGGER.info("Reset command sent; closing serial connection after 1 second")
        time.sleep(1)
        self.close()


def flash_image(config: dict[str, Any], image_name: str, ref: str) -> None:
    LOGGER.info("Starting flash: image=%s device_ref=%s", image_name, ref)
    if not re.fullmatch(r"[A-Za-z0-9._/-]+", image_name) or "/" in image_name:
        raise ValueError(f"Unsafe image name for U-Boot: {image_name!r}")

    flash_config = config.get("flash", {})
    if ref == "Ref5_4K":
        usb_ports = flash_config.get("ref5_4k_usb_start_ports", [0, 1, 2, 3])
    else:
        usb_ports = flash_config.get("usb_start_ports", [1, 2, 3])
    if not isinstance(usb_ports, list) or not usb_ports:
        raise ValueError("flash.usb_start_ports must be a non-empty list")
    usb_pattern = str(
        flash_config.get(
            "usb_detection_regex",
            r"(?i)\b1\s+Storage\s+Device\(s\)\s+found\b",
        )
    )
    no_storage_pattern = str(
        flash_config.get(
            "usb_no_storage_detection_regex",
            r"(?i)\b0\s+Storage\s+Device\(s\)\s+found\b",
        )
    )
    usb_device_pattern = str(
        flash_config.get(
            "usb_device_detection_regex",
            r"(?i)\b1\s+USB\s+Device\(s\)\s+found\b",
        )
    )
    try:
        usb_detection = re.compile(usb_pattern)
        no_storage_detection = re.compile(no_storage_pattern)
        usb_device_detection = re.compile(usb_device_pattern)
    except re.error as exc:
        raise ValueError(
            f"Invalid USB detection regex: storage={usb_pattern!r}, device={usb_device_pattern!r}"
        ) from exc

    if ref in {"Ref2", "Ref3", "Ref5_2K"}:
        load_address = str(flash_config.get("ref2_ref3_load_address", "0x30200000"))
        commands = [
            f"fatload usb 0 {load_address} {image_name}",
            "mmc erase.p oem_a",
            "mmc erase.p oem_b",
            "mmc write.p 0x30200000 oem_a 500000 1",
            "mmc write.p 0x30200000 oem_b 500000 1",
            "save",
        ]
    elif ref in {"Ref5", "Ref5_4K"}:
        load_address = str(flash_config.get("ref5_load_address", "0x2F300000"))
        commands = [
            f"fatload usb 0 {load_address} {image_name}",
            "partition erase mmc 0 oem_a",
            "partition erase mmc 0 oem_b",
            "printenv filesize",
            "partition write mmc 0 oem_a 0x2F300000 $(filesize)",
            "addbootargs androidboot.autotest 1",
            "console ws 1",
            "save",
        ]
    else:
        raise ValueError(f"Unsupported device reference: {ref}")

    serial_session = MbootSerial(config)
    try:
        serial_session.enter_mboot(ref)
        ready_wait = float(flash_config.get("mboot_ready_wait_seconds", 5))
        if ready_wait < 0:
            raise ValueError("flash.mboot_ready_wait_seconds must be >= 0")
        if ready_wait:
            LOGGER.info("MBOOT prompt confirmed; waiting %.1f seconds before flash commands", ready_wait)
            time.sleep(ready_wait)
        command_timeout = float(flash_config.get("command_timeout", 120))
        command_interval = float(flash_config.get("command_interval", 5))
        if command_interval < 0:
            raise ValueError("flash.command_interval must be >= 0")
        LOGGER.info("MBOOT command interval: %.1f seconds", command_interval)
        command_prompt_regex = None
        usb_retry_count = 3
        if ref == "Ref5_4K":
            command_prompt_pattern = str(
                flash_config.get("ref5_4k_command_prompt_regex", r"(?m)=>\s*$")
            )
            try:
                command_prompt_regex = re.compile(command_prompt_pattern)
            except re.error as exc:
                raise ValueError(
                    f"Invalid Ref5_4K command prompt regex: {command_prompt_pattern!r}"
                ) from exc
            usb_retry_count = int(flash_config.get("ref5_4k_usb_start_retries", 3))
            if usb_retry_count < 1:
                raise ValueError("flash.ref5_4k_usb_start_retries must be >= 1")

        usb_device_id: Optional[int] = None
        for port in usb_ports:
            try:
                port_number = int(port)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Invalid USB start port: {port!r}") from exc
            if port_number < 0:
                raise ValueError(f"USB start port must be >= 0: {port_number}")
            attempts = usb_retry_count if ref == "Ref5_4K" and port_number == 0 else 1
            for attempt in range(1, attempts + 1):
                output = serial_session.command_result(
                    f"usb start {port_number}",
                    command_timeout,
                    check_errors=False,
                    settle_seconds=command_interval,
                    prompt_regex=command_prompt_regex,
                )
                has_storage = usb_detection.search(output) is not None
                has_usb_device = usb_device_detection.search(output) is not None
                has_no_storage = no_storage_detection.search(output) is not None
                LOGGER.info(
                    "USB scan result for port %d attempt %d/%d: usb_device_found=%s storage_found=%s no_storage=%s",
                    port_number,
                    attempt,
                    attempts,
                    has_usb_device,
                    has_storage,
                    has_no_storage,
                )
                if has_storage and (ref == "Ref5_4K" or has_usb_device):
                    LOGGER.info("USB storage detected with 'usb start %d'", port_number)
                    usb_device_id = port_number
                    break

                LOGGER.warning(
                    "'usb start %d' attempt %d/%d did not detect storage; output tail: %s",
                    port_number,
                    attempt,
                    attempts,
                    output[-300:].replace("\r", " ").replace("\n", " "),
                )
                if (
                    ref == "Ref5_4K"
                    and port_number == 0
                    and has_no_storage
                    and attempt < attempts
                ):
                    serial_session.command_result(
                        "usb stop 0",
                        command_timeout,
                        check_errors=False,
                        settle_seconds=command_interval,
                        prompt_regex=command_prompt_regex,
                    )
                    LOGGER.info(
                        "Restarting USB port 0 after 0 Storage Device(s) found (%d/%d)",
                        attempt,
                        attempts,
                    )
                else:
                    break
            if usb_device_id is not None:
                break
        if usb_device_id is None:
            raise RuntimeError(
                "Unable to detect a USB device with any configured usb start port: "
                + ", ".join(str(port) for port in usb_ports)
            )

        LOGGER.info(
            "USB storage detected with usb start %d; fatload will use fixed USB device id 0",
            usb_device_id,
        )
        for command in commands:
            serial_session.command_result(
                command,
                command_timeout,
                check_errors=True,
                settle_seconds=command_interval,
                prompt_regex=command_prompt_regex,
            )
        LOGGER.info("Flash commands completed for image=%s device_ref=%s", image_name, ref)
        serial_session.reset_and_close()
    except BaseException:
        LOGGER.exception("Flash failed for image=%s device_ref=%s", image_name, ref)
        serial_session.close()
        raise


class TestsFailedParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._cells: list[str] = []
        self._cell_data: list[str] = []
        self._in_td = False
        self.failed_count: Optional[int] = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        if tag.lower() == "td":
            self._in_td = True
            self._cell_data = []

    def handle_data(self, data: str) -> None:
        if self._in_td:
            self._cell_data.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() != "td" or not self._in_td:
            return
        self._cells.append("".join(self._cell_data).strip())
        self._in_td = False
        if len(self._cells) >= 2 and self._cells[0].casefold() == "tests failed":
            match = re.fullmatch(r"\d+", self._cells[1])
            if match:
                self.failed_count = int(self._cells[1])
        if len(self._cells) >= 2:
            self._cells = []


class FingerprintParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._in_cell = False
        self._cell_is_title = False
        self._cell_data: list[str] = []
        self._expect_value = False
        self.fingerprint: Optional[str] = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        if tag.lower() != "td":
            return
        attributes = dict(attrs)
        classes = set((attributes.get("class") or "").split())
        self._in_cell = True
        self._cell_is_title = "rowtitle" in classes
        self._cell_data = []

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._cell_data.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() != "td" or not self._in_cell:
            return
        value = "".join(self._cell_data).strip()
        if self._cell_is_title:
            self._expect_value = value.casefold() == "fingerprint"
        elif self._expect_value:
            self.fingerprint = value
            self._expect_value = False
        self._in_cell = False


def parse_fingerprint(html_path: Path) -> str:
    parser = FingerprintParser()
    parser.feed(html_path.read_text(encoding="utf-8", errors="replace"))
    if not parser.fingerprint:
        raise ValueError(f"Fingerprint field not found in {html_path}")
    return parser.fingerprint


def _fingerprint_matches(html_path: Path, expected_fingerprint: str) -> bool:
    try:
        return parse_fingerprint(html_path) == expected_fingerprint
    except (OSError, ValueError):
        return False


_RESULT_XML_CACHE: dict[Path, tuple[int, Optional[str], Optional[tuple[float, float]]]] = {}


def _result_xml_metadata(
    result_dir: Path,
) -> tuple[Optional[str], Optional[tuple[float, float]]]:
    xml_path = result_dir / "test_result.xml"
    try:
        modified_ns = xml_path.stat().st_mtime_ns
    except OSError:
        return None, None

    cached = _RESULT_XML_CACHE.get(xml_path)
    if cached is None or cached[0] != modified_ns:
        timestamps = None
        try:
            root = ET.parse(xml_path).getroot()
        except (OSError, ET.ParseError):
            result_serial = None
        else:
            device_serials = root.get("devices", "").strip("[]").split(",")
            build = root.find("Build")
            build_serial = build.get("build_serial") if build is not None else None
            if any(device_serials):
                result_serial = device_serials[0].strip() if len(device_serials) == 1 else None
                if build_serial and build_serial != result_serial:
                    result_serial = None
            else:
                result_serial = build_serial
            try:
                start = int(root.get("start", "")) / 1000
                end = int(root.get("end", "")) / 1000
                if 0 < start <= end:
                    timestamps = (start, end)
            except ValueError:
                pass
        cached = (modified_ns, result_serial, timestamps)
        _RESULT_XML_CACHE[xml_path] = cached
    return cached[1], cached[2]


def _result_serial_matches(result_dir: Path, expected_serial: str) -> bool:
    result_serial, _ = _result_xml_metadata(result_dir)
    return result_serial == expected_serial.strip("[]")


def parse_tests_failed(html_path: Path) -> int:
    LOGGER.debug("Parsing Tests Failed from HTML: %s", html_path)
    html = html_path.read_text(encoding="utf-8", errors="replace")
    match = re.search(
        r"<td\b[^>]*class\s*=\s*[\"'][^\"']*rowtitle[^\"']*[\"'][^>]*>\s*"
        r"Tests\s+Failed\s*</td>\s*<td\b[^>]*>\s*(\d+)\s*</td>",
        html,
        re.IGNORECASE | re.DOTALL,
    )
    if match:
        failed_count = int(match.group(1))
        LOGGER.info("Parsed Tests Failed=%d from %s", failed_count, html_path)
        return failed_count

    # Keep a fallback for reports where the class attribute is omitted.
    parser = TestsFailedParser()
    parser.feed(html)
    if parser.failed_count is None:
        LOGGER.error("Tests Failed field not found in %s", html_path)
        raise ValueError(f"Tests Failed field not found in {html_path}")
    LOGGER.info("Parsed Tests Failed=%d from %s", parser.failed_count, html_path)
    return parser.failed_count


def _artifact_candidates(root: Path, zip_glob: str, started_at: float) -> list[Path]:
    return [
        path for path in root.rglob(zip_glob)
        if path.is_file() and path.stat().st_mtime >= started_at
    ]


def _matching_result_artifacts(
    root: Path,
    html_name: str,
    zip_glob: str,
    started_at: float,
    expected_fingerprint: Optional[str] = None,
    expected_serial: Optional[str] = None,
) -> list[tuple[Path, Path, Optional[Path]]]:
    archives = _artifact_candidates(root, zip_glob, started_at)
    matches: list[tuple[Path, Path, Optional[Path]]] = []
    for archive in archives:
        result_dir = archive.with_suffix("")
        if not result_dir.is_dir():
            continue
        if expected_serial is not None and not _result_serial_matches(result_dir, expected_serial):
            continue
        html_files = [
            path for path in result_dir.rglob(html_name)
            if path.is_file()
            and path.stat().st_mtime >= started_at
            and (
                expected_fingerprint is None
                or _fingerprint_matches(path, expected_fingerprint)
            )
        ]
        html_path = max(html_files, key=lambda path: path.stat().st_mtime_ns) if html_files else None
        if expected_fingerprint is not None and html_path is None:
            continue
        matches.append((archive, result_dir, html_path))
    return matches


def wait_for_result_archive(
    suite: SuiteConfig,
    started_at: float,
    on_poll: Optional[Callable[[], None]] = None,
    expected_fingerprint: Optional[str] = None,
) -> Path:
    if suite.results_dir is None:
        raise ValueError(f"{suite.name} results_dir is required")
    root = suite.results_dir
    LOGGER.info(
        "Waiting for %s to create a result directory and matching ZIP (pattern=%s) under %s",
        suite.name.upper(),
        suite.result_zip_glob,
        root,
    )
    deadline = time.monotonic() + suite.result_timeout
    last_state: Optional[tuple[str, int, int, int]] = None
    while time.monotonic() < deadline:
        if on_poll is not None:
            on_poll()
        matches = _matching_result_artifacts(
            root, suite.result_html_name, suite.result_zip_glob, started_at, expected_fingerprint
        ) if root.exists() else []
        if matches:
            archive, result_dir, _ = max(matches, key=lambda item: item[0].stat().st_mtime_ns)
            stat = archive.stat()
            state = (str(result_dir), stat.st_size, stat.st_mtime_ns, result_dir.stat().st_mtime_ns)
            if state == last_state:
                LOGGER.info(
                    "%s completed: result directory=%s matching ZIP=%s (%d bytes)",
                    suite.name.upper(),
                    result_dir,
                    archive,
                    stat.st_size,
                )
                return archive
            last_state = state
            LOGGER.debug("Matching %s result directory/ZIP found; waiting for ZIP stability: %s, %s", suite.name.upper(), result_dir, archive)
        time.sleep(suite.result_stability_seconds)
    LOGGER.error("Timed out waiting for %s result directory and matching ZIP under %s", suite.name.upper(), root)
    raise ResultArtifactTimeoutError(
        f"Timed out waiting for {suite.name} result directory and matching ZIP under {root}"
    )


def wait_for_result_artifact(
    suite: SuiteConfig,
    started_at: float,
    on_poll: Optional[Callable[[], None]] = None,
    expected_fingerprint: Optional[str] = None,
    expected_serial: Optional[str] = None,
    expected_result_dir: Optional[Path] = None,
) -> ResultArtifact:
    if suite.results_dir is None:
        raise ValueError(f"{suite.name} results_dir is required")
    root = suite.results_dir
    LOGGER.info(
        "Waiting for %s result HTML=%s and ZIP pattern=%s under %s fingerprint=%s serial=%s",
        suite.name.upper(),
        suite.result_html_name,
        suite.result_zip_glob,
        root,
        expected_fingerprint or "any",
        expected_serial or "any",
    )
    deadline = time.monotonic() + suite.result_timeout
    last_sizes: Optional[tuple[str, int, int, int, int, int]] = None
    poll_count = 0
    while time.monotonic() < deadline:
        poll_count += 1
        if on_poll is not None:
            on_poll()
        if root.exists():
            matches = _matching_result_artifacts(
                root,
                suite.result_html_name,
                suite.result_zip_glob,
                started_at,
                expected_fingerprint,
                expected_serial,
            )
            matches = [
                item for item in matches
                if item[2] is not None and (expected_result_dir is None or item[1] == expected_result_dir)
            ]
            if matches:
                archive_path, result_dir, html_path = max(matches, key=lambda item: item[0].stat().st_mtime_ns)
                assert html_path is not None
                state = (
                    str(result_dir),
                    html_path.stat().st_size,
                    html_path.stat().st_mtime_ns,
                    archive_path.stat().st_size,
                    archive_path.stat().st_mtime_ns,
                    result_dir.stat().st_mtime_ns,
                )
                if state == last_sizes:
                    failed_count = parse_tests_failed(html_path)
                    LOGGER.info(
                        "%s matching result files are stable: directory=%s HTML=%s (%d bytes), ZIP=%s (%d bytes), Tests Failed=%d",
                        suite.name.upper(),
                        result_dir,
                        html_path,
                        state[1],
                        archive_path,
                        state[3],
                        failed_count,
                    )
                    return ResultArtifact(html_path, archive_path, failed_count)
                last_sizes = state
                LOGGER.debug(
                    "%s matching result files found; waiting for stable sizes: directory=%s HTML=%s (%d bytes), ZIP=%s (%d bytes)",
                    suite.name.upper(),
                    result_dir,
                    html_path,
                    state[1],
                    archive_path,
                    state[3],
                )
        elif poll_count == 1 or poll_count % 30 == 0:
            LOGGER.debug("Results directory does not exist yet: %s", root)
        time.sleep(suite.result_stability_seconds)
    LOGGER.error("Timed out after %.1fs waiting for %s result files under %s", suite.result_timeout, suite.name.upper(), root)
    raise ResultArtifactTimeoutError(
        f"Timed out waiting for matching {suite.name} HTML and ZIP under {root}; "
        f"expected fingerprint={expected_fingerprint or 'any'} serial={expected_serial or 'any'}"
    )


def run_and_wait_for_report(
    console: TradefedConsole,
    suite: SuiteConfig,
    command: str,
    adb_serial: str,
    fingerprint: str,
) -> ResultArtifact:
    if suite.results_dir is None:
        raise ValueError(f"{suite.name} results_dir is required")
    started_at = time.time()
    deadline = time.monotonic() + suite.command_timeout
    try:
        console.command(command)
    except (pexpect.TIMEOUT, pexpect.EOF) as exc:
        raise TradefedExecutionTimeoutError(
            f"{suite.name.upper()} console lost before execution could be confirmed: {command}"
        ) from exc

    LOGGER.info("Waiting for %s execution to finish on %s", suite.name.upper(), adb_serial)
    while True:
        console.drain_output()
        for xml_path in suite.results_dir.glob("*/test_result.xml"):
            if xml_path.parent.is_symlink():
                continue
            try:
                if xml_path.stat().st_mtime < started_at:
                    continue
            except OSError:
                continue
            result_dir = xml_path.parent
            result_serial, timestamps = _result_xml_metadata(result_dir)
            if result_serial == adb_serial and timestamps and timestamps[0] >= started_at:
                LOGGER.info(
                    "%s execution finished on %s (%s); waiting up to %.0fs for HTML and ZIP",
                    suite.name.upper(), adb_serial, result_dir.name, suite.result_timeout,
                )
                return wait_for_result_artifact(
                    suite, started_at, on_poll=console.drain_output,
                    expected_fingerprint=fingerprint, expected_serial=adb_serial,
                    expected_result_dir=result_dir,
                )
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not console.child.isalive():
            raise TradefedExecutionTimeoutError(
                f"Unable to confirm {suite.name.upper()} execution finished on {adb_serial}. "
                "Check the Tradefed invocation before restarting this image."
            )
        time.sleep(min(suite.result_stability_seconds, remaining))


def parse_lr_output(output: str) -> list[GtsSession]:
    sessions: list[GtsSession] = []
    clean_output = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", output)
    row_pattern = re.compile(
        r"^\s*(\d+)\s+(\d+)\s+(\d+)\s+"
        r"(\d+)\s*of\s*(\d+)\s+"
        r"(\S+)\s+(\S+)\s+(\[[^]]*\]|\S+)\s+(\S+)\s+(.+?)\s*$",
        re.IGNORECASE,
    )
    for line in clean_output.splitlines():
        match = row_pattern.match(line)
        if not match:
            continue
        session_id, passed, failed, modules_done, modules_total = match.group(1, 2, 3, 4, 5)
        result_name, command_name, serial_number, _build, whitelist = match.group(6, 7, 8, 9, 10)
        sessions.append(
            GtsSession(
                session_id=int(session_id),
                passed=int(passed),
                failed=int(failed),
                modules=f"{modules_done}of{modules_total}",
                result_name=result_name,
                command_name=command_name,
                serial_number=serial_number,
                whitelist=whitelist.strip(),
            )
        )
    LOGGER.debug("Parsed %d session row(s) from l r output: %s", len(sessions), _output_tail(output))
    return sessions


def session_modules_complete(session: GtsSession) -> bool:
    match = re.fullmatch(r"(\d+)of(\d+)", session.modules)
    return bool(match and int(match.group(1)) == int(match.group(2)))


def archive_report(config: dict[str, Any], image_name: str, archive: Path, include_json: bool = False) -> Path:
    archive_config = config.get("archive", {})
    archive_root = Path(str(archive_config.get("root", ""))).expanduser()
    if not str(archive_config.get("root", "")).strip():
        raise ValueError("archive.root must be configured")
    image_dir_name = Path(image_name).stem
    image_dir = archive_root / image_dir_name
    if not image_dir.is_dir():
        raise FileNotFoundError(f"Archive directory for image does not exist: {image_dir}")

    device_info_json: Optional[Path] = None
    if include_json:
        json_name = str(archive_config.get("device_info_json", "VbmetaDeviceInfo.deviceinfo.json"))
        device_info_json = image_dir / json_name
        if not device_info_json.is_file():
            raise FileNotFoundError(f"Device info JSON does not exist: {device_info_json}")

    destination = image_dir / archive.name
    shutil.copy2(archive, destination)
    LOGGER.info("Archived report ZIP for %s: %s", image_name, destination)

    if include_json:
        assert device_info_json is not None
        zip_root = destination.name.removesuffix(".zip")
        zip_member = f"{zip_root}/device-info-files/{device_info_json.name}"
        with zipfile.ZipFile(destination, mode="a", compression=zipfile.ZIP_DEFLATED) as report_zip:
            if zip_member in report_zip.namelist():
                raise ValueError(f"Device info JSON already exists in report ZIP: {zip_member}")
            report_zip.write(device_info_json, arcname=zip_member)
        LOGGER.info("Added device info JSON to GTS report: %s -> %s", device_info_json, zip_member)

    return destination


class TradefedConsole:
    def __init__(self, suite: SuiteConfig, extra_env: Optional[dict[str, str]] = None):
        if pexpect is None:
            raise RuntimeError("Missing pexpect; install requirements-linux.txt")
        self.suite = suite
        self.extra_env = extra_env or {}
        self.child: Any = None
        self._io_lock = threading.RLock()

    def start(self) -> None:
        argv = shlex.split(self.suite.console)
        if not argv:
            raise ValueError(f"Empty {self.suite.name} console command")
        env = os.environ.copy()
        env.update(self.extra_env)
        LOGGER.info(
            "Starting %s Tradefed: command=%s cwd=%s prompt=%s startup_timeout=%.1fs",
            self.suite.name.upper(),
            shlex.join(argv),
            self.suite.directory,
            self.suite.prompt_regex,
            self.suite.startup_timeout,
        )
        self.child = pexpect.spawn(
            argv[0],
            argv[1:],
            cwd=str(self.suite.directory),
            env=env,
            encoding="utf-8",
            timeout=self.suite.command_timeout,
            echo=False,
        )
        # Tradefed continues printing test progress after accepting `run`.
        # Mirror its PTY output to the invoking terminal so long-running tests
        # can be monitored while the result files are being generated.
        self.child.logfile = sys.stdout
        try:
            self.child.expect(self.suite.prompt_regex, timeout=self.suite.startup_timeout)
        except (pexpect.TIMEOUT, pexpect.EOF):
            output = self.child.before or ""
            LOGGER.exception(
                "%s Tradefed did not reach its prompt; process_output_tail=%s",
                self.suite.name.upper(),
                _output_tail(output),
            )
            raise
        LOGGER.info("%s Tradefed prompt is ready", self.suite.name.upper())

    def command(
        self,
        command: str,
        *,
        accept_output: Optional[Callable[[str], bool]] = None,
    ) -> str:
        with self._io_lock:
            if self.child is None:
                raise RuntimeError(f"{self.suite.name} Tradefed is not started")
            self.drain_output()
            LOGGER.info("%s command: %s", self.suite.name.upper(), command)
            tokens = command.lstrip().split(maxsplit=1)
            if tokens and tokens[0].casefold() == "run":
                TRADEFED_RUN_GATES[self.suite.name].send(command, self.child.sendline, self.suite.name)
            else:
                self.child.sendline(command)
            timeout = self.suite.command_timeout
            if accept_output is not None:
                timeout = min(timeout, 10.0)
            deadline = time.monotonic() + timeout
            output = ""
            while True:
                try:
                    self.child.expect(self.suite.prompt_regex, timeout=max(0, deadline - time.monotonic()))
                except pexpect.TIMEOUT:
                    output += self.child.before or ""
                    if accept_output is not None:
                        break
                    LOGGER.exception("%s command %r timed out: %s", self.suite.name.upper(), command, _output_tail(output))
                    raise
                except pexpect.EOF:
                    LOGGER.exception("%s console closed during %r", self.suite.name.upper(), command)
                    raise
                output += (self.child.before or "") + "\n"
                if accept_output is None or accept_output(output) or time.monotonic() >= deadline:
                    break
            LOGGER.debug("%s output for %r: %s", self.suite.name.upper(), command, _output_tail(output))
            return output

    def drain_output(self) -> None:
        """Read and display pending Tradefed output without waiting for a prompt."""
        with self._io_lock:
            if self.child is None or not self.child.isalive():
                return
            for _ in range(16):
                try:
                    self.child.read_nonblocking(size=4096, timeout=0)
                except (pexpect.TIMEOUT, pexpect.EOF, OSError):
                    return

    def close(self) -> None:
        with self._io_lock:
            if self.child is None:
                return
            try:
                if self.child.isalive():
                    LOGGER.info("Closing %s Tradefed console", self.suite.name.upper())
                    self.child.sendline("exit")
                    self.child.expect(pexpect.EOF, timeout=15)
            except (pexpect.EOF, pexpect.TIMEOUT, OSError):
                LOGGER.warning("Graceful exit failed for %s Tradefed; force-closing console", self.suite.name.upper())
                try:
                    self.child.close(force=True)
                except OSError:
                    pass
            finally:
                self.child = None

    def __enter__(self) -> "TradefedConsole":
        self.start()
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()


def _command_for_device(command: str, adb_serial: str) -> str:
    if not adb_serial:
        raise ValueError("device.adb_serial is required to target CTS/GTS commands")
    tokens = shlex.split(command)
    if not tokens:
        raise ValueError("Tradefed command must not be empty")
    serial_options = [index for index, token in enumerate(tokens) if token == "-s"]
    if serial_options:
        if len(serial_options) != 1:
            raise ValueError("Tradefed command must contain at most one -s device selector")
        index = serial_options[0]
        if index + 1 >= len(tokens):
            raise ValueError("Tradefed command has -s without a device serial")
        if tokens[index + 1] != adb_serial:
            raise ValueError(
                f"Tradefed command targets {tokens[index + 1]!r}, but configured device is {adb_serial!r}"
            )
        return shlex.join(tokens)
    return shlex.join([*tokens, "-s", adb_serial])


def run_cts(
    config: dict[str, Any],
    adb_serial: str,
    expected_fingerprint: str,
) -> ResultArtifact:
    cts = suite_config(config, "cts")
    max_retries = int(config.get("run", {}).get("max_retries", 5))
    command = _command_for_device(cts.command, adb_serial)
    LOGGER.info("Starting CTS test: %s", command)
    # Equivalent to `export USE_ATS=false` before launching cts-tradefed.
    with TradefedConsole(cts, {"USE_ATS": "false"}) as console:
        artifact = run_and_wait_for_report(console, cts, command, adb_serial, expected_fingerprint)
        session = latest_gts_session(console, "initial CTS", adb_serial, artifact.archive.stem)
        _log_result(artifact, session, suite_name="CTS")
        attempt = 0
        while (artifact.failed_count >= 1 or not session_modules_complete(session)) and attempt < max_retries:
            attempt += 1
            LOGGER.warning(
                "CTS is incomplete or has failures (failed=%d modules=%s); retry %d/%d using session %d",
                artifact.failed_count,
                session.modules,
                attempt,
                max_retries,
                session.session_id,
            )
            retry_command = _command_for_device(f"run retry -r {session.session_id}", adb_serial)
            artifact = run_and_wait_for_report(
                console, cts, retry_command, adb_serial, expected_fingerprint,
            )
            session = latest_gts_session(console, "CTS retry", adb_serial, artifact.archive.stem)
            _log_result(artifact, session, suite_name="CTS")
        if artifact.failed_count >= 1 or not session_modules_complete(session):
            raise RuntimeError(
                f"CTS did not pass after {attempt} retry(s): failed={artifact.failed_count}, modules={session.modules}"
            )
    LOGGER.info("CTS completed: failed=%d modules=%s", artifact.failed_count, session.modules)
    return artifact


def run_gts(
    config: dict[str, Any],
    image_name: str,
    expected_fingerprint: str,
) -> GtsRunResult:
    gts_section = config["gts"]
    api_key = str(gts_section.get("ape_api_key", "")).strip()
    if not api_key:
        raise ValueError("gts.ape_api_key is required")
    if not Path(api_key).is_file():
        raise FileNotFoundError(f"GTS APE API key does not exist: {api_key}")

    env = {"USE_ATS": "false", "APE_API_KEY": api_key}
    max_retries = int(config.get("run", {}).get("max_retries", 5))
    adb_serial = str(config.get("device", {}).get("adb_serial", ""))
    r2_suite = gts_r2_suite_config(config)
    r3_suite = suite_config(config, "gts")
    r2_command = _command_for_device(r2_suite.command, adb_serial)
    LOGGER.info(
        "Starting GTS R2 test: %s (max_retries=%d)",
        r2_command,
        max_retries,
    )

    with TradefedConsole(r2_suite, env) as r2_console:
        r2_artifact = run_and_wait_for_report(
            r2_console, r2_suite, r2_command, adb_serial, expected_fingerprint
        )
        r2_session = latest_gts_session(
            r2_console, "initial GTS R2", adb_serial, r2_artifact.archive.stem
        )
        _log_result(r2_artifact, r2_session, suite_name="GTS R2")

        if r2_session.failed >= 31:
            edi_command = str(gts_section.get("edi_command", "run gts -m GtsEdiHostTestCases"))
            LOGGER.warning(
                "Initial GTS R2 session has %d failures (>=31); running EDI suite before retrying",
                r2_session.failed,
            )
            run_and_wait_for_report(
                r2_console,
                r2_suite,
                _command_for_device(edi_command, adb_serial),
                adb_serial,
                expected_fingerprint,
            )
            high_failure_file = Path(__file__).resolve().parent / "logs" / "high_fail_images.txt"
            record_failed_image(high_failure_file, image_name)

        attempt = 0
        while (
            r2_artifact.failed_count >= 1
            or r2_session.failed >= 1
            or not session_modules_complete(r2_session)
        ) and attempt < max_retries:
            attempt += 1
            LOGGER.warning(
                "GTS R2 has failed=%d HTML_failed=%d modules=%s; retry %d/%d using session %d",
                r2_session.failed,
                r2_artifact.failed_count,
                r2_session.modules,
                attempt,
                max_retries,
                r2_session.session_id,
            )
            retry_command = _command_for_device(
                f"run retry -r {r2_session.session_id}", adb_serial
            )
            r2_artifact = run_and_wait_for_report(
                r2_console, r2_suite, retry_command, adb_serial, expected_fingerprint
            )
            r2_session = latest_gts_session(
                r2_console, "GTS R2 retry", adb_serial, r2_artifact.archive.stem
            )
            _log_result(r2_artifact, r2_session, suite_name="GTS R2")

    if (
        r2_artifact.failed_count >= 1
        or r2_session.failed >= 1
        or not session_modules_complete(r2_session)
    ):
        LOGGER.error(
            "GTS R2 did not pass after %d retry(s); skipping R3 retry",
            attempt,
        )
        return GtsRunResult(passed=False)

    if r3_suite.results_dir is None:
        raise ValueError("GTS R3 results_dir is required")
    source_result_dir = r2_artifact.archive.with_suffix("")
    copied_result_dir = r3_suite.results_dir / source_result_dir.name
    if not source_result_dir.is_dir():
        raise FileNotFoundError(f"GTS R2 result directory does not exist: {source_result_dir}")
    if copied_result_dir.exists():
        raise FileExistsError(
            f"Cannot copy GTS R2 results because the R3 result directory already exists: {copied_result_dir}"
        )
    shutil.copytree(source_result_dir, copied_result_dir, copy_function=shutil.copy2)
    LOGGER.info(
        "Copied complete GTS R2 result directory to R3 for metadata refresh: %s -> %s",
        source_result_dir,
        copied_result_dir,
    )

    with TradefedConsole(r3_suite, env) as r3_console:
        copied_session = latest_gts_session(
            r3_console,
            "copied GTS R2 source in R3",
            adb_serial,
            copied_result_dir.name,
        )
        retry_command = _command_for_device(
            f"run retry -r {copied_session.session_id}", adb_serial
        )
        LOGGER.info(
            "Refreshing GTS report metadata with R3 retry: source_session=%d result=%s",
            copied_session.session_id,
            copied_result_dir.name,
        )
        r3_artifact = run_and_wait_for_report(
            r3_console, r3_suite, retry_command, adb_serial, expected_fingerprint
        )
        r3_session = latest_gts_session(
            r3_console, "GTS R3 metadata retry", adb_serial, r3_artifact.archive.stem
        )
        _log_result(r3_artifact, r3_session, suite_name="GTS R3")

    passed = (
        r3_artifact.failed_count == 0
        and r3_session.failed == 0
        and session_modules_complete(r3_session)
    )
    LOGGER.info(
        "GTS R3 metadata retry finished for %s: passed=%s archive=%s",
        image_name,
        passed,
        r3_artifact.archive,
    )
    return GtsRunResult(passed=passed, artifact=r3_artifact)


def latest_gts_session(
    console: TradefedConsole,
    label: str,
    adb_serial: str,
    result_name: str,
    attempts: int = 3,
    retry_interval: float = 1.0,
) -> GtsSession:
    def matching_sessions(output: str) -> list[GtsSession]:
        return [
            session
            for session in parse_lr_output(output)
            if session.serial_number.strip("[]") == adb_serial and session.result_name == result_name
        ]

    last_report = ""
    for attempt in range(1, attempts + 1):
        last_report = console.command("l r", accept_output=matching_sessions)
        matches = matching_sessions(last_report)
        if matches:
            session = max(matches, key=lambda item: item.session_id)
            LOGGER.info(
                "%s session selected for device %s: id=%d failed=%d",
                label,
                adb_serial,
                session.session_id,
                session.failed,
            )
            return session
        if attempt < attempts:
            LOGGER.warning(
                "%s l r did not return a session for device %s (attempt %d/%d); "
                "rechecking without restarting the test: %s",
                label,
                adb_serial,
                attempt,
                attempts,
                _output_tail(last_report, 500),
            )
            time.sleep(retry_interval)

    raise TradefedSessionLookupError(
        f"Unable to find {label} session for device {adb_serial!r}, "
        f"result {result_name!r}, after {attempts} l r checks; "
        f"the running test was not restarted. Last output: {last_report[-1000:]!r}"
    )


def _log_result(artifact: ResultArtifact, session: GtsSession, suite_name: str = "GTS") -> None:
    if artifact.failed_count != session.failed:
        LOGGER.warning(
            "%s HTML Tests Failed=%d but l r reports failed=%d for session %d",
            suite_name,
            artifact.failed_count,
            session.failed,
            session.session_id,
        )
    LOGGER.info(
        "%s session=%d passed=%d failed=%d modules=%s results=%s",
        suite_name,
        session.session_id,
        session.passed,
        session.failed,
        session.modules,
        artifact.html,
    )


def image_names(config: dict[str, Any]) -> list[str]:
    section = config.get("images", {})
    directory = Path(section.get("directory", ""))
    pattern = str(section.get("pattern", "*.img"))
    command_suffix = str(section.get("command_suffix", ".img"))
    if not directory.is_dir():
        raise FileNotFoundError(f"Image directory does not exist: {directory}")
    images = []
    for path in directory.glob(pattern):
        if not path.is_file():
            continue
        name = path.name
        if command_suffix and not name.lower().endswith(command_suffix.lower()):
            name += command_suffix
        images.append(name)
    images.sort()
    if not images:
        raise FileNotFoundError(f"No image files matching {pattern!r} under {directory}")
    return images


def record_failed_image(path: Path, image_name: str) -> None:
    with FAILED_IMAGES_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        existing = set()
        if path.exists():
            existing = {line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()}
        if image_name not in existing:
            with path.open("a", encoding="utf-8") as output:
                output.write(image_name + "\n")
            LOGGER.warning("Recorded failed image: %s -> %s", image_name, path)
        else:
            LOGGER.info("Failed image already recorded: %s", image_name)


def retry_stage(label: str, max_retries: int, operation: Callable[[], Any]) -> Any:
    if max_retries < 0:
        raise ValueError("run.max_retries must be >= 0")
    for attempt in range(1, max_retries + 2):
        try:
            return operation()
        except TradefedExecutionTimeoutError:
            raise
        except TradefedSessionLookupError:
            LOGGER.exception(
                "%s could not identify the started Tradefed session; "
                "refusing to restart the full test stage",
                label,
            )
            raise
        except ResultArtifactTimeoutError:
            LOGGER.exception(
                "%s did not produce matching result artifacts; escalating to the image-level retry",
                label,
            )
            raise
        except Exception:
            if attempt > max_retries:
                LOGGER.exception(
                    "%s failed after %d retry attempt(s); giving up",
                    label,
                    max_retries,
                )
                raise
            LOGGER.exception(
                "%s failed; retrying stage (%d/%d)",
                label,
                attempt,
                max_retries,
            )


def _execute_image(
    config: dict[str, Any],
    image_name: str,
    device_name: str,
    dry_run: bool = False,
) -> tuple[int, str]:
    if dry_run:
        LOGGER.info("DRY RUN: device %s would identify and flash %s", device_name, image_name)
        return 0, ""

    failed_file = Path(config.get("run", {}).get("failed_images_file", "failed_images.txt"))
    operation_retries = int(config.get("run", {}).get("max_retries", 5))
    adb_serial = str(config.get("device", {}).get("adb_serial", ""))
    poll_interval = _float(config.get("device", {}), "boot_poll_interval", 5)
    boot_timeout = _float(config.get("device", {}), "boot_timeout", 300)
    def flash_and_wait_for_boot() -> None:
        try:
            flash_image(config, image_name, ref)
        except SilentSerialOutputError:
            LOGGER.warning(
                "Serial output is silent for %s; recovering with ADB reboot before flashing",
                image_name,
            )
            adb_reboot_and_wait_for_android(adb_serial, boot_timeout, poll_interval)
            LOGGER.info("Android is ready after ADB recovery; retrying serial flash for %s", image_name)
            flash_image(config, image_name, ref)
        wait_for_home_page(
            config,
            _float(config.get("device", {}), "home_page_timeout", 300),
            _float(config.get("device", {}), "home_page_poll_interval", 5),
        )
        wait_for_android(adb_serial, boot_timeout, poll_interval)

    archive_root = Path(str(config.get("archive", {}).get("root", ""))).expanduser()
    archive_dir = archive_root / Path(image_name).stem

    def clear_image_test_archives() -> None:
        if not archive_dir.is_dir():
            return
        for archive in archive_dir.glob("*.zip"):
            if archive.is_file():
                LOGGER.warning("Removing stale test result before image retry: %s", archive)
                archive.unlink()

    def run_tests(fingerprint: str) -> bool:
        had_failure = False
        cts_artifact: Optional[ResultArtifact] = None
        try:
            cts_artifact = retry_stage(
                f"CTS Single test for {image_name}",
                operation_retries,
                lambda: run_cts(config, adb_serial, fingerprint),
            )
        except (ResultArtifactTimeoutError, TradefedSessionLookupError, TradefedExecutionTimeoutError):
            raise
        except Exception:
            LOGGER.exception("CTS stage exhausted retries for %s; continuing to GTS", image_name)
            had_failure = True
        if cts_artifact is not None:
            archive_report(config, image_name, cts_artifact.archive)

        gts_result = retry_stage(
            f"GTS Single test for {image_name}",
            operation_retries,
            lambda: run_gts(config, image_name, fingerprint),
        )
        if gts_result.artifact is not None:
            archive_report(config, image_name, gts_result.artifact.archive, include_json=True)
        if not gts_result.passed:
            had_failure = True
            if not gts_result.high_failure_skipped_retry:
                record_failed_image(failed_file, image_name)
        LOGGER.info(
            "Completed device=%s image=%s gts_passed=%s high_failure_skipped_retry=%s",
            device_name,
            image_name,
            gts_result.passed,
            gts_result.high_failure_skipped_retry,
        )
        return had_failure

    fingerprint = ""
    ref = ""
    for image_attempt in range(1, 3):
        if image_attempt == 2:
            LOGGER.warning(
                "Retrying image %s once after a report or session lookup failure: clearing its archived test ZIPs, "
                "then reflashing and rerunning CTS/GTS",
                image_name,
            )
            clear_image_test_archives()

        try:
            if image_attempt == 1:
                wait_for_android(adb_serial, boot_timeout, poll_interval)
                ref = get_device_ref(config)
            retry_stage(f"Flash and boot check for {image_name}", operation_retries, flash_and_wait_for_boot)
            fingerprint = get_serial_fingerprint(config)
            adb_result = adb_run(["shell", "getprop", "ro.build.fingerprint"], adb_serial, 20)
            adb_fingerprint = adb_result.stdout.strip()
            if adb_result.returncode != 0 or adb_fingerprint != fingerprint:
                raise ValueError(
                    f"Device {device_name}: serial port {config.get('serial', {}).get('port')} "
                    f"reported {fingerprint!r}, but ADB device {adb_serial!r} reported "
                    f"{_output_tail(adb_fingerprint, 300)!r} (exit={adb_result.returncode}). "
                    "Verify the serial port and ADB device pairing before testing."
                )
            LOGGER.info("Device %s image=%s fingerprint=%s", device_name, image_name, fingerprint)
            had_failure = run_tests(fingerprint)
            return (1 if had_failure else 0), fingerprint
        except TradefedExecutionTimeoutError:
            raise
        except (ResultArtifactTimeoutError, TradefedSessionLookupError):
            if image_attempt == 1:
                continue
            LOGGER.exception(
                "Test results or Tradefed session are still unavailable after reflashing %s; moving to the next image",
                image_name,
            )
            record_failed_image(failed_file, image_name)
            return 1, fingerprint
        except Exception:
            if image_attempt == 1:
                raise
            LOGGER.exception(
                "Image retry failed for %s; moving to the next image",
                image_name,
            )
            record_failed_image(failed_file, image_name)
            return 1, fingerprint

    raise AssertionError("unreachable image retry state")


def _run_device_images(
    config: dict[str, Any],
    names: list[str],
    dry_run: bool,
    device_name: str = "single-device",
) -> int:
    LOGGER.info("Device %s: images to process: %s", device_name, ", ".join(names))
    had_failure = False
    for index, image_name in enumerate(names, start=1):
        LOGGER.info("Device %s [%d/%d]: processing %s", device_name, index, len(names), image_name)
        try:
            status, _ = _execute_image(config, image_name, device_name, dry_run)
            had_failure = had_failure or status != 0
        except Exception:
            LOGGER.exception("Fatal automation error for device %s while processing %s; stopping this device", device_name, image_name)
            return 2
    LOGGER.info("Device %s completed all configured images", device_name)
    return 1 if had_failure else 0


def _multi_device_configs(
    config: dict[str, Any]
) -> tuple[list[tuple[str, dict[str, Any]]], list[list[tuple[str, str]]]]:
    devices = config.get("devices")
    if not isinstance(devices, list) or not devices:
        raise ValueError("'devices' must be a non-empty list")
    prepared: list[tuple[str, dict[str, Any]]] = []
    seen_names: set[str] = set()
    seen_ports: set[str] = set()
    seen_serials: set[str] = set()
    seen_archive_names: set[str] = set()
    assigned_image_lists: list[Optional[list[str]]] = []

    for index, entry in enumerate(devices, start=1):
        if not isinstance(entry, dict):
            raise ValueError(f"devices[{index - 1}] must be an object")
        name = str(entry.get("name", f"device-{index}")).strip()
        if not name or name in seen_names:
            raise ValueError(f"Each device must have a unique non-empty name (duplicate: {name!r})")
        seen_names.add(name)

        device_serial_config = entry.get("serial", {})
        device_config = entry.get("device", {})
        if not isinstance(device_serial_config, dict) or not isinstance(device_config, dict):
            raise ValueError(f"devices[{index - 1}].serial and .device must be objects")
        port = str(device_serial_config.get("port", "")).strip()
        adb_serial = str(device_config.get("adb_serial", "")).strip()
        if not port or not adb_serial:
            raise ValueError(f"Device {name!r} requires serial.port and device.adb_serial")
        if port in seen_ports:
            raise ValueError(f"Serial port is assigned to more than one device: {port}")
        if adb_serial in seen_serials:
            raise ValueError(f"ADB serial is assigned to more than one device: {adb_serial}")
        seen_ports.add(port)
        seen_serials.add(adb_serial)

        assigned_images = entry.get("image_names")
        if assigned_images is not None:
            if not isinstance(assigned_images, list) or not assigned_images:
                raise ValueError(f"Device {name!r} image_names must be a non-empty list when provided")
            if any(not isinstance(image, str) for image in assigned_images):
                raise ValueError(f"Device {name!r} image_names must contain only strings")
            if len(set(assigned_images)) != len(assigned_images):
                raise ValueError(f"Device {name!r} image_names contains duplicate image names")
        assigned_image_lists.append(assigned_images)

        effective = copy.deepcopy(config)
        effective.pop("devices", None)
        for section_name in ("serial", "device", "flash", "cts", "gts", "run", "archive"):
            overrides = entry.get(section_name)
            if overrides is not None:
                if not isinstance(overrides, dict):
                    raise ValueError(f"Device {name!r} {section_name} override must be an object")
                effective.setdefault(section_name, {}).update(overrides)

        for suite_name in ("cts", "gts"):
            result_dir = effective.get(suite_name, {}).get("results_dir")
            if not result_dir:
                raise ValueError(f"Device {name!r} requires a {suite_name}.results_dir")
        prepared.append((name, effective))

    images = image_names(config)
    if any(image_list is None for image_list in assigned_image_lists):
        if not all(image_list is None for image_list in assigned_image_lists):
            raise ValueError("Either omit image_names for every device or configure it for every device")
        assignment = [images[index:index + len(prepared)] for index in range(0, len(images), len(prepared))]
        for batch in assignment:
            for image in batch:
                stem = Path(image).stem
                if stem in seen_archive_names:
                    raise ValueError(f"Images share the same archive directory: {stem}")
                seen_archive_names.add(stem)
    else:
        assigned = [image for image_list in assigned_image_lists for image in image_list or []]
        if len(set(assigned)) != len(assigned):
            raise ValueError("Each image may be assigned only once across the device queues")
        missing = sorted(set(images) - set(assigned))
        unknown = sorted(set(assigned) - set(images))
        if missing or unknown:
            raise ValueError(f"Device image queues must cover images.directory exactly once; missing={missing}, unknown={unknown}")
        for image in assigned:
            stem = Path(image).stem
            if stem in seen_archive_names:
                raise ValueError(f"Images share the same archive directory: {stem}")
            seen_archive_names.add(stem)
        max_images = max(len(image_list or []) for image_list in assigned_image_lists)
        assignment = [
            [image_list[round_index] for image_list in assigned_image_lists if round_index < len(image_list or [])]
            for round_index in range(max_images)
        ]

    rounds: list[list[tuple[str, str]]] = []
    for batch in assignment:
        rounds.append([(prepared[index][0], image) for index, image in enumerate(batch)])

    if not rounds:
        raise ValueError("No images are scheduled for the configured devices")
    return prepared, rounds


def _image_signature(config: dict[str, Any], image: str) -> Optional[dict[str, int]]:
    image_dir = Path(config.get("images", {}).get("directory", ""))
    images_config = config.get("images", {})
    image_path = image_dir / image
    if not image_path.exists():
        suffix = str(images_config.get("command_suffix", ".img"))
        if suffix and image.lower().endswith(suffix.lower()):
            image_path = image_dir / image[:-len(suffix)]
    try:
        stat = image_path.stat()
        return {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}
    except OSError:
        return None


def _progress_manifest(
    config: dict[str, Any],
    devices: list[tuple[str, dict[str, Any]]],
    rounds: list[list[tuple[str, str]]],
) -> str:
    image_dir = Path(config.get("images", {}).get("directory", ""))
    images_config = config.get("images", {})
    image_metadata = []
    for image in sorted({image for batch in rounds for _, image in batch}):
        signature = _image_signature(config, image)
        image_metadata.append((image, signature["size"], signature["mtime_ns"]) if signature else (image, None, None))
    payload = {
        "devices": [
            {
                "name": name,
                "serial": settings.get("serial", {}),
                "device": settings.get("device", {}),
                "flash": settings.get("flash", {}),
                "cts": settings.get("cts", {}),
                "gts": settings.get("gts", {}),
                "run": settings.get("run", {}),
                "archive": settings.get("archive", {}),
            }
            for name, settings in devices
        ],
        "run": config.get("run", {}),
        "rounds": rounds,
        "images": image_metadata,
        "images_directory": str(image_dir.resolve()),
        "image_pattern": images_config.get("pattern", "*.img"),
        "command_suffix": images_config.get("command_suffix", ".img"),
        "suites": {
            suite_name: {
                key: config.get(suite_name, {}).get(key)
                for key in ("directory", "console", "command", "results_dir")
            }
            for suite_name in ("cts", "gts")
        },
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _save_progress(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    with temporary_path.open("w", encoding="utf-8") as progress_file:
        json.dump(state, progress_file, indent=2, ensure_ascii=False)
        progress_file.write("\n")
        progress_file.flush()
        os.fsync(progress_file.fileno())
    os.replace(temporary_path, path)


def _load_or_create_progress(
    path: Path,
    manifest: str,
    rounds: list[list[tuple[str, str]]],
    image_signatures: dict[str, Optional[dict[str, int]]],
) -> dict[str, Any]:
    def create_state() -> dict[str, Any]:
        state = {
            "version": 2,
            "manifest": manifest,
            "rounds": [
                [
                    {
                        "device": device_name,
                        "image": image,
                        "status": "pending",
                        "fingerprint": None,
                        "image_signature": image_signatures.get(image),
                    }
                    for device_name, image in batch
                ]
                for batch in rounds
            ],
        }
        _save_progress(path, state)
        return state

    if path.exists():
        with path.open("r", encoding="utf-8") as progress_file:
            state = json.load(progress_file)
        if state.get("manifest") != manifest:
            previous_tasks = {
                (task.get("device"), task.get("image")): task
                for batch in state.get("rounds", [])
                if isinstance(batch, list)
                for task in batch
                if isinstance(task, dict)
            }
            migrated_rounds = []
            preserved = 0
            reset_running = 0
            added = 0
            for batch in rounds:
                migrated_batch = []
                for device_name, image in batch:
                    old_task = previous_tasks.get((device_name, image))
                    task = {
                        "device": device_name,
                        "image": image,
                        "status": "pending",
                        "fingerprint": None,
                        "image_signature": image_signatures.get(image),
                    }
                    if old_task is None:
                        added += 1
                    elif (
                        old_task.get("image_signature") is not None
                        and old_task.get("image_signature") != image_signatures.get(image)
                    ):
                        LOGGER.info(
                            "Image file changed since its previous run; resetting progress: %s",
                            image,
                        )
                        added += 1
                    elif old_task.get("status") in {"completed", "test_failed"}:
                        task["status"] = old_task["status"]
                        task["fingerprint"] = old_task.get("fingerprint")
                        preserved += 1
                    elif old_task.get("status") == "running":
                        reset_running += 1
                    migrated_batch.append(task)
                migrated_rounds.append(migrated_batch)

            migrated_state = {
                "version": 2,
                "manifest": manifest,
                "rounds": migrated_rounds,
            }
            LOGGER.warning(
                "Progress plan changed; preserving %d completed/failed image task(s), "
                "resetting %d interrupted task(s), and adding %d new task(s): %s",
                preserved,
                reset_running,
                added,
                path,
            )
            _save_progress(path, migrated_state)
            return migrated_state
        if len(state.get("rounds", [])) != len(rounds):
            raise ValueError(f"Progress file has an invalid round count: {path}")
        return state

    return create_state()


def _run_multi_device_rounds(
    config: dict[str, Any],
    devices: list[tuple[str, dict[str, Any]]],
    rounds: list[list[tuple[str, str]]],
    dry_run: bool,
    selected_image: Optional[str] = None,
) -> int:
    if dry_run:
        for round_number, batch in enumerate(rounds, start=1):
            selected_batch = [task for task in batch if selected_image is None or task[1] == selected_image]
            if selected_batch:
                LOGGER.info("DRY RUN round %d: %s", round_number, ", ".join(f"{name}={image}" for name, image in selected_batch))
        return 0

    run_config = config.get("run", {})
    default_progress = Path(__file__).resolve().parent / "logs" / "run_progress.json"
    progress_path = Path(run_config.get("progress_file") or default_progress).resolve()
    manifest = _progress_manifest(config, devices, rounds)
    image_signatures = {
        image: _image_signature(config, image)
        for image in {image for batch in rounds for _, image in batch}
    }
    state = _load_or_create_progress(progress_path, manifest, rounds, image_signatures)
    device_configs = {name: settings for name, settings in devices}
    had_test_failure = any(
        task.get("status") == "test_failed"
        and (selected_image is None or task.get("image") == selected_image)
        for round_state in state["rounds"]
        for task in round_state
    )

    device_queues: dict[str, list[tuple[int, dict[str, Any]]]] = {name: [] for name in device_configs}
    for round_index, round_state in enumerate(state["rounds"]):
        for task in round_state:
            if (
                task.get("status") in {"pending", "running"}
                and (selected_image is None or task.get("image") == selected_image)
            ):
                device_queues.setdefault(task["device"], []).append((round_index, task))

    for device_name, queue in device_queues.items():
        if queue:
            LOGGER.info(
                "Queued %d resumable image(s) for device %s: %s",
                len(queue),
                device_name,
                ", ".join(task["image"] for _, task in queue),
            )

    if not any(device_queues.values()):
        LOGGER.info("No pending images for the selected run; Tradefed consoles will not be started")
        return 1 if had_test_failure else 0

    fatal_error = False
    with ThreadPoolExecutor(max_workers=max(1, len(device_configs)), thread_name_prefix="xts-device") as executor:
        active: dict[Any, tuple[str, int, dict[str, Any]]] = {}

        def submit_next(device_name: str) -> None:
            queue = device_queues.get(device_name, [])
            if fatal_error or not queue:
                return
            round_index, task = queue.pop(0)
            task["status"] = "running"
            task.pop("last_error", None)
            _save_progress(progress_path, state)
            LOGGER.info(
                "Starting device task: round=%d device=%s image=%s",
                round_index + 1,
                device_name,
                task["image"],
            )
            future = executor.submit(
                _execute_image,
                device_configs[device_name],
                task["image"],
                device_name,
            )
            active[future] = (device_name, round_index, task)

        for device_name in device_configs:
            submit_next(device_name)

        while active:
            future = next(as_completed(tuple(active)))
            device_name, round_index, task = active.pop(future)
            try:
                status, fingerprint = future.result()
                task["status"] = "completed" if status == 0 else "test_failed"
                task["fingerprint"] = fingerprint
                had_test_failure = had_test_failure or status != 0
                LOGGER.info(
                    "Device task finished: round=%d device=%s image=%s status=%s fingerprint=%s",
                    round_index + 1,
                    device_name,
                    task["image"],
                    task["status"],
                    fingerprint,
                )
            except Exception as exc:
                task["status"] = "pending"
                task["last_error"] = str(exc)
                fatal_error = True
                LOGGER.exception(
                    "Fatal error in round %d for device=%s image=%s; no further tasks will start",
                    round_index + 1,
                    device_name,
                    task["image"],
                )
            _save_progress(progress_path, state)
            submit_next(device_name)

    if fatal_error:
        LOGGER.error("Stopped after fatal error; incomplete tasks remain resumable")
        return 2

    LOGGER.info("All scheduled rounds completed; progress=%s", progress_path)
    return 1 if had_test_failure else 0


def run(config_path: Path, selected_image: Optional[str] = None, dry_run: bool = False) -> int:
    config = load_config(config_path)
    if "devices" not in config:
        names = image_names(config)
        if selected_image:
            if selected_image not in names:
                raise ValueError(f"Selected image is not in configured image directory: {selected_image}")
            names = [selected_image]
        return _run_device_images(config, names, dry_run)

    devices, rounds = _multi_device_configs(config)
    if not dry_run:
        devices = _auto_pair_device_adb_serials(devices)
    if selected_image:
        all_images = {image for batch in rounds for _, image in batch}
        if selected_image not in all_images:
            raise ValueError(f"Selected image is not assigned to any device: {selected_image}")
    return _run_multi_device_rounds(config, devices, rounds, dry_run, selected_image)


def main() -> int:
    parser = argparse.ArgumentParser(description="Flash images and run CTS/GTS Single tests on Linux")
    parser.add_argument("--config", type=Path, default=Path("config.json"), help="JSON configuration path")
    parser.add_argument("--image", help="Run only this image name")
    parser.add_argument("--dry-run", action="store_true", help="List images without touching the device")
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging")
    args = parser.parse_args()
    setup_logging(args.verbose)
    LOGGER.info("Command line: %s", shlex.join(sys.argv))
    try:
        exit_code = run(args.config.resolve(), args.image, args.dry_run)
        LOGGER.info("Automation finished with exit code %d", exit_code)
        return exit_code
    except (OSError, ValueError, RuntimeError, TimeoutError, subprocess.SubprocessError) as exc:
        LOGGER.exception("Automation stopped by fatal error: %s", exc)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
