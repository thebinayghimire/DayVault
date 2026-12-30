"""
dayvault.daemon
~~~~~~~~~~~~~~~
macOS LaunchAgent management for the DayVault background web service.

The generated plist uses the same installed Python interpreter and module
entry point that created it, so virtual-environment dependencies remain
available. No credentials or secrets are ever written to the plist or logs.
"""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from dayvault.security import sanitize_error, sanitize_text

DEFAULT_LABEL = "com.dayvault.web"
DEFAULT_PORT = 8080
DEFAULT_PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / f"{DEFAULT_LABEL}.plist"
DEFAULT_LOG_DIR = Path.home() / ".dayvault" / "logs"
WEB_LOCK_PATH = Path.home() / ".dayvault" / "web.lock"
DASHBOARD_ADDRESS_PATH = WEB_LOCK_PATH.with_name("web-address.json")


class DaemonError(Exception):
    """Raised when a LaunchAgent operation fails."""


def launch_domain() -> str:
    return f"gui/{os.getuid()}"


def build_plist(
    *,
    label: str = DEFAULT_LABEL,
    python_executable: Optional[str] = None,
    working_directory: Optional[str | Path] = None,
    port: int = DEFAULT_PORT,
    log_dir: Optional[str | Path] = None,
    environment: Optional[Dict[str, str]] = None,
    allow_port_fallback: bool = False,
) -> Dict[str, Any]:
    """Return a plist dictionary for the DayVault web service."""
    python = str(python_executable or sys.executable)
    workdir = Path(working_directory or Path(__file__).resolve().parents[1]).expanduser().resolve()
    logs = Path(log_dir or DEFAULT_LOG_DIR).expanduser()

    env = {
        "PYTHONUNBUFFERED": "1",
        "PATH": f"{Path(python).parent}:/usr/bin:/bin:/usr/sbin:/sbin",
    }
    if environment:
        env.update({str(key): str(value) for key, value in environment.items()})

    arguments = [python, "-m", "dayvault", "web", "--daemon", "--port", str(int(port))]
    if allow_port_fallback:
        arguments.append("--port-fallback")
    return {
        "Label": label,
        "ProgramArguments": arguments,
        "WorkingDirectory": str(workdir),
        "EnvironmentVariables": env,
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "ThrottleInterval": 10,
        "Nice": 5,
        "StandardOutPath": str(logs / "web.out.log"),
        "StandardErrorPath": str(logs / "web.err.log"),
    }


def write_plist(
    plist: Dict[str, Any],
    path: Optional[str | Path] = None,
) -> Path:
    """Write the plist atomically with mode 0600 and return its path."""
    target = Path(path or DEFAULT_PLIST_PATH).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(target.parent, 0o700)
    except OSError:
        pass

    temp = target.with_name(f".{target.name}.tmp-{os.getpid()}")
    try:
        with open(temp, "wb") as handle:
            plistlib.dump(plist, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, 0o600)
        os.replace(temp, target)
        os.chmod(target, 0o600)
    except Exception as exc:
        try:
            temp.unlink()
        except OSError:
            pass
        raise DaemonError(f"Could not write LaunchAgent plist: {sanitize_error(exc, 200)}") from exc
    return target


def _run(
    args: List[str],
    runner=subprocess.run,
    timeout: float = 20.0,
) -> subprocess.CompletedProcess:
    try:
        return runner(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise DaemonError("launchctl is not available on this system.") from exc
    except subprocess.TimeoutExpired as exc:
        raise DaemonError("launchctl timed out.") from exc
    except Exception as exc:
        raise DaemonError(f"launchctl failed: {sanitize_error(exc, 200)}") from exc


def install_agent(
    *,
    plist_path: Optional[str | Path] = None,
    label: str = DEFAULT_LABEL,
    port: int = DEFAULT_PORT,
    python_executable: Optional[str] = None,
    working_directory: Optional[str | Path] = None,
    log_dir: Optional[str | Path] = None,
    runner=subprocess.run,
    force: bool = False,
    take_over_dashboard: bool = False,
) -> Dict[str, Any]:
    """
    Install and load the LaunchAgent.

    The GitHub installer can hand an existing foreground dashboard over to
    launchd before loading the service.
    """
    target = Path(plist_path or DEFAULT_PLIST_PATH).expanduser()
    logs = Path(log_dir or DEFAULT_LOG_DIR).expanduser()
    logs.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(logs, 0o700)
    except OSError:
        pass

    if target.exists() and not force:
        # Reloading an existing agent is the normal upgrade path, so treat it
        # as replaceable but report that it was already present.
        pass

    # Unload an existing instance first to make reinstall deterministic.
    if target.exists():
        _run(["launchctl", "bootout", launch_domain(), str(target)], runner=runner)
    if take_over_dashboard:
        stop_running_dashboard()

    plist = build_plist(
        label=label,
        python_executable=python_executable,
        working_directory=working_directory,
        port=port,
        log_dir=logs,
        allow_port_fallback=take_over_dashboard,
    )
    written = write_plist(plist, target)

    result = _run(
        ["launchctl", "bootstrap", launch_domain(), str(written)],
        runner=runner,
    )
    if getattr(result, "returncode", 1) != 0:
        stderr = sanitize_text(getattr(result, "stderr", "") or "", 300)
        try:
            written.unlink()
        except OSError:
            pass
        raise DaemonError(
            "launchctl could not load the LaunchAgent."
            + (f" {stderr}" if stderr else "")
        )

    return {
        "installed": True,
        "label": label,
        "plist": str(written),
        "domain": launch_domain(),
        "logs": str(logs),
    }


def uninstall_agent(
    *,
    plist_path: Optional[str | Path] = None,
    label: str = DEFAULT_LABEL,
    runner=subprocess.run,
) -> Dict[str, Any]:
    """Unload and remove the LaunchAgent."""
    target = Path(plist_path or DEFAULT_PLIST_PATH).expanduser()
    _run(
        ["launchctl", "bootout", f"{launch_domain()}/{label}"],
        runner=runner,
    )
    removed = False
    if target.exists():
        try:
            target.unlink()
            removed = True
        except OSError as exc:
            raise DaemonError(
                f"Could not remove LaunchAgent plist: {sanitize_error(exc, 200)}"
            ) from exc
    return {"installed": False, "removed": removed, "label": label, "plist": str(target)}


def parse_launchctl_status(output: str) -> Dict[str, Any]:
    """Parse ``launchctl print`` output for the fields the dashboard needs.

    ``launchctl print`` nests dictionaries, and nested coalition blocks also
    contain ``state = active`` lines. Only the job's own top-level fields are
    authoritative, so braces are tracked to skip nested values.
    """
    info: Dict[str, Any] = {
        "loaded": False,
        "running": False,
        "pid": None,
        "last_exit_status": None,
    }
    if not output:
        return info

    depth = 0
    for raw_line in output.splitlines():
        line = raw_line.strip()
        top_level = depth <= 1
        if top_level and line.startswith("state = "):
            state = line.split("=", 1)[1].strip()
            info["loaded"] = True
            info["running"] = state == "running"
            info["state"] = state
        elif top_level and line.startswith("pid = "):
            try:
                info["pid"] = int(line.split("=", 1)[1].strip())
            except ValueError:
                pass
        elif top_level and line.startswith("last exit code = "):
            try:
                info["last_exit_status"] = int(line.split("=", 1)[1].strip())
            except ValueError:
                pass
        depth = max(0, depth + line.count("{") - line.count("}"))
    return info


def agent_status(
    *,
    plist_path: Optional[str | Path] = None,
    label: str = DEFAULT_LABEL,
    runner=subprocess.run,
) -> Dict[str, Any]:
    """Return installation and run state without changing anything."""
    target = Path(plist_path or DEFAULT_PLIST_PATH).expanduser()
    status: Dict[str, Any] = {
        "label": label,
        "plist": str(target),
        "installed": target.exists(),
        "loaded": False,
        "running": False,
        "pid": None,
        "last_exit_status": None,
        "error": None,
    }
    try:
        result = _run(
            ["launchctl", "print", f"{launch_domain()}/{label}"],
            runner=runner,
        )
    except DaemonError as exc:
        status["error"] = str(exc)
        return status

    if getattr(result, "returncode", 1) != 0:
        # An unloaded-but-installed agent is a normal state.
        status["error"] = sanitize_text(getattr(result, "stderr", "") or "", 200) or None
        return status

    parsed = parse_launchctl_status(getattr(result, "stdout", "") or "")
    status.update(parsed)
    status["loaded"] = True
    return status


def executable_available() -> bool:
    """Return True when launchctl exists on this Mac."""
    return shutil.which("launchctl") is not None


def publish_dashboard_address(port: int) -> None:
    """Publish the actual listener address while the web server owns its lock."""
    path = DASHBOARD_ADDRESS_PATH
    temporary = path.with_name(f".{path.name}.{os.getpid()}")
    try:
        temporary.write_text(json.dumps({"pid": os.getpid(), "port": port}), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def managed_dashboard_url(*, label: str = DEFAULT_LABEL) -> Optional[str]:
    """Return the dashboard URL when the current LaunchAgent has opened its listener."""
    try:
        address = json.loads(DASHBOARD_ADDRESS_PATH.read_text(encoding="utf-8"))
        pid, port = address["pid"], address["port"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if type(pid) is not int or pid <= 0 or type(port) is not int or not 1 <= port <= 65535:
        return None
    status = agent_status(label=label)
    if not status["running"] or status["pid"] != pid:
        return None
    return f"http://127.0.0.1:{port}"


def wait_for_managed_dashboard(timeout: float = 45) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        url = managed_dashboard_url()
        if url:
            return url
        time.sleep(0.25)
    raise DaemonError(f"DayVault did not become ready. Check {DEFAULT_LOG_DIR / 'web.err.log'}.")


def reopen_managed_dashboard() -> Optional[str]:
    if url := managed_dashboard_url():
        return url
    if not DEFAULT_PLIST_PATH.exists():
        return None
    status = agent_status()
    if not status["loaded"]:
        return None
    if not status["running"]:
        _run(["launchctl", "kickstart", f"{launch_domain()}/{DEFAULT_LABEL}"])
    return wait_for_managed_dashboard()


def stop_running_dashboard(timeout: float = 45) -> None:
    """Stop a dashboard that still has its web lock open, including older installs."""
    try:
        pid = int(WEB_LOCK_PATH.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return
    if pid <= 0 or _run(
        ["/usr/sbin/lsof", "-a", "-p", str(pid), "-t", str(WEB_LOCK_PATH)]
    ).returncode:
        return
    try:
        os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.25)
    except ProcessLookupError:
        return
    except OSError as exc:
        raise DaemonError(f"Could not stop the running dashboard: {sanitize_error(exc, 200)}") from exc
    raise DaemonError("DayVault is still shutting down. Run the installer again once it has stopped.")
