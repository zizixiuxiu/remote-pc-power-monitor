#!/usr/bin/env python3
"""Extensible SSH remote management CLI for the ssh-remote skill."""

from __future__ import annotations

import argparse
import base64
import json
import os
import posixpath
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

LOCAL_DIR = Path(__file__).resolve().parent
REGISTRY_PATH = LOCAL_DIR / "hosts.json"
WIN_DRIVE_RE = re.compile(r"^/?([A-Za-z]:)(?:[\\/](.*))?$")


def decode_bytes(data: bytes) -> str:
    """Decode remote command output supporting UTF-8 and Windows GBK/CP936."""
    if not data:
        return ""
    for encoding in ("utf-8", "gbk"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def load_registry() -> dict[str, Any]:
    """Load the host registry from hosts.json."""
    if not REGISTRY_PATH.exists():
        return {"default_host": None, "hosts": {}}
    with REGISTRY_PATH.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    data.setdefault("hosts", {})
    data.setdefault("default_host", next(iter(data["hosts"]), None))
    return data


def save_registry(data: dict[str, Any]) -> None:
    """Persist the host registry to hosts.json."""
    REGISTRY_PATH.parent.mkdir(parents=True, exist_ok=True)
    with REGISTRY_PATH.open("w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")


def find_host_alias(registry: dict[str, Any], target: str | None) -> tuple[str, dict[str, Any]]:
    """Resolve a host alias or IP/hostname from the registry."""
    hosts: dict[str, Any] = registry.get("hosts", {})
    if not hosts:
        raise SystemExit(f"No hosts registered in {REGISTRY_PATH}. Use add-host first.")

    key = target or registry.get("default_host")
    if not key:
        raise SystemExit("No host specified and no default_host configured.")

    if key in hosts:
        return key, hosts[key]

    for alias, entry in hosts.items():
        if entry.get("host") == key:
            return alias, entry

    available = ", ".join(hosts.keys())
    raise SystemExit(f"Unknown host '{key}'. Registered hosts: {available}")


def is_registered_target(registry: dict[str, Any], token: str) -> bool:
    """Return True if token matches a registered host alias or IP/hostname."""
    hosts: dict[str, Any] = registry.get("hosts", {})
    if token in hosts:
        return True
    return any(entry.get("host") == token for entry in hosts.values())


def ssh_common_options(entry: dict[str, Any], connect_timeout: int = 5) -> list[str]:
    """Build shared non-interactive SSH/SCP options."""
    eff_timeout = max(connect_timeout, int(entry.get("connect_timeout") or 0))
    opts = [
        "-o", "BatchMode=yes",
        "-o", f"ConnectTimeout={eff_timeout}",
        "-o", "StrictHostKeyChecking=accept-new",
    ]
    identity = entry.get("identity_file")
    if identity:
        opts.extend(["-i", os.path.expanduser(identity), "-o", "IdentitiesOnly=yes"])
    proxy_cmd = entry.get("proxy_command")
    if proxy_cmd:
        opts.extend(["-o", f"ProxyCommand={proxy_cmd}"])
    return opts


def build_ssh_command(
    entry: dict[str, Any],
    remote_cmd: str,
    user_override: str | None = None,
    connect_timeout: int = 5,
) -> list[str]:
    """Construct the local ssh command invocation."""
    user = user_override or entry["user"]
    port = str(entry.get("port", 22))
    cmd = ["ssh", *ssh_common_options(entry, connect_timeout)]
    if port != "22":
        cmd.extend(["-p", port])
    cmd.extend([f"{user}@{entry['host']}", remote_cmd])
    return cmd


def build_scp_base(
    entry: dict[str, Any],
    connect_timeout: int = 5,
) -> list[str]:
    """Construct the base scp command invocation."""
    port = str(entry.get("port", 22))
    cmd = ["scp", "-r", *ssh_common_options(entry, connect_timeout)]
    if port != "22":
        cmd.extend(["-P", port])
    return cmd


def wrap_powershell_command(script: str) -> str:
    """Wrap a PowerShell snippet in UTF-8 output encoding and EncodedCommand."""
    preamble = (
        "$ProgressPreference = 'SilentlyContinue'\n"
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n"
        "$OutputEncoding = [System.Text.Encoding]::UTF8\n"
    )
    full_script = preamble + script
    encoded = base64.b64encode(full_script.encode("utf-16-le")).decode("ascii")
    return f"powershell -NoProfile -NonInteractive -EncodedCommand {encoded}"


def run_remote(
    entry: dict[str, Any],
    command: str,
    user_override: str | None = None,
    raw: bool = False,
    connect_timeout: int = 5,
) -> subprocess.CompletedProcess[bytes]:
    """Execute a command on the target host and return raw CompletedProcess."""
    os_type = entry.get("os", "linux").lower()
    remote_cmd = wrap_powershell_command(command) if (os_type == "windows" and not raw) else command
    full_cmd = build_ssh_command(entry, remote_cmd, user_override=user_override, connect_timeout=connect_timeout)
    return subprocess.run(full_cmd, capture_output=True)


def print_process_output(proc: subprocess.CompletedProcess[bytes]) -> None:
    """Print decoded stdout and stderr from a CompletedProcess."""
    out = decode_bytes(proc.stdout)
    err = decode_bytes(proc.stderr)
    if out:
        sys.stdout.write(out if out.endswith("\n") else out + "\n")
    if err:
        sys.stderr.write(err if err.endswith("\n") else err + "\n")


def to_windows_native_path(path: str) -> str:
    """Convert a Windows path (e.g. /D:/Mac or D:/Mac) to D:\\Mac."""
    match = WIN_DRIVE_RE.match(path.strip())
    if not match:
        return path.replace("/", "\\")
    drive = match.group(1)
    rest = (match.group(2) or "").replace("/", "\\").strip("\\")
    return f"{drive}\\{rest}" if rest else f"{drive}\\"


def to_scp_remote_path(path: str, os_type: str) -> str:
    """Format a remote path for OpenSSH SFTP-backed scp."""
    cleaned = path.strip().replace("\\", "/")
    if os_type.lower() == "windows":
        match = WIN_DRIVE_RE.match(cleaned)
        if match:
            drive = match.group(1)
            rest = (match.group(2) or "").lstrip("/")
            return f"/{drive}/{rest}" if rest else f"/{drive}/"
    return cleaned


def resolve_remote_dir(entry: dict[str, Any], requested_dir: str | None) -> str:
    """Resolve destination directory from explicit flag or host defaults."""
    target = requested_dir or entry.get("scp_remote_dir") or entry.get("default_remote_dir")
    if not target:
        return "~" if entry.get("os", "linux").lower() != "windows" else "."
    return target


def ensure_remote_dir(entry: dict[str, Any], remote_dir: str, user_override: str | None = None) -> None:
    """Create remote_dir on the target host if it does not yet exist."""
    if remote_dir in ("~", "."):
        return
    os_type = entry.get("os", "linux").lower()
    if os_type == "windows":
        native = to_windows_native_path(remote_dir).replace("'", "''")
        cmd = f"New-Item -ItemType Directory -Force -Path '{native}' | Out-Null"
        proc = run_remote(entry, cmd, user_override=user_override)
    else:
        escaped = remote_dir.replace("'", "'\"'\"'")
        proc = run_remote(entry, f"mkdir -p '{escaped}'", user_override=user_override, raw=True)
    if proc.returncode != 0:
        print_process_output(proc)
        raise SystemExit(proc.returncode)


def diagnose_connectivity(ip: str) -> None:
    """Print local ARP and ICMP diagnostics when SSH fails."""
    sys.stderr.write(f"\n--- Local diagnostics for {ip} ---\n")
    arp_proc = subprocess.run(["arp", "-n", ip], capture_output=True)
    arp_out = decode_bytes(arp_proc.stdout).strip() or decode_bytes(arp_proc.stderr).strip()
    sys.stderr.write(f"arp: {arp_out}\n")

    ping_proc = subprocess.run(["ping", "-c", "1", "-W", "1000", ip], capture_output=True)
    ping_out = decode_bytes(ping_proc.stdout).strip() or decode_bytes(ping_proc.stderr).strip()
    first_lines = " | ".join(ping_out.splitlines()[:3])
    sys.stderr.write(f"ping: {first_lines}\n")


def cmd_list(_args: argparse.Namespace) -> int:
    """List all registered hosts in hosts.json."""
    registry = load_registry()
    default_host = registry.get("default_host")
    hosts = registry.get("hosts", {})
    if not hosts:
        print(f"No hosts registered in {REGISTRY_PATH}")
        return 0

    header = f"{'ALIAS':<14} {'TARGET':<24} {'OS':<9} {'DEFAULT DIR':<14} {'KEY'}"
    print(header)
    print("-" * len(header))
    for alias, entry in hosts.items():
        mark = "*" if alias == default_host else " "
        target = f"{entry['user']}@{entry['host']}:{entry.get('port', 22)}"
        rdir = entry.get("default_remote_dir") or entry.get("scp_remote_dir") or "-"
        key = entry.get("identity_file") or "-"
        print(f"{mark}{alias:<13} {target:<24} {entry.get('os', 'linux'):<9} {rdir:<14} {key}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    """Check non-interactive SSH connectivity and remote default directory."""
    registry = load_registry()
    alias, entry = find_host_alias(registry, args.host)
    os_type = entry.get("os", "linux").lower()
    default_dir = entry.get("default_remote_dir") or entry.get("scp_remote_dir")

    if os_type == "windows":
        dir_check = (
            f"; Test-Path -Path '{to_windows_native_path(default_dir).replace(chr(39), chr(39)*2)}' -PathType Container"
            if default_dir
            else ""
        )
        probe = f"whoami{dir_check}"
    else:
        dir_check = f" && test -d '{default_dir}'" if default_dir else ""
        probe = f"whoami && hostname{dir_check}"

    proc = run_remote(entry, probe, user_override=args.user)
    if proc.returncode != 0:
        sys.stderr.write(f"[{alias}] SSH connection failed ({entry['user']}@{entry['host']}:{entry.get('port', 22)})\n")
        print_process_output(proc)
        diagnose_connectivity(entry["host"])
        return proc.returncode

    lines = [line.strip() for line in decode_bytes(proc.stdout).splitlines() if line.strip()]
    print(f"[{alias}] OK -> {entry['user']}@{entry['host']}:{entry.get('port', 22)} ({entry.get('os', 'linux')})")
    if lines:
        print(f"  whoami: {lines[0]}")
    if default_dir:
        dir_ok = lines[-1] if os_type == "windows" and len(lines) >= 2 else "True"
        print(f"  default_remote_dir ({default_dir}): {dir_ok}")
    return 0


def cmd_exec(args: argparse.Namespace) -> int:
    """Execute a command on a registered host (or default_host)."""
    registry = load_registry()
    tokens = args.args
    if len(tokens) >= 2 and is_registered_target(registry, tokens[0]):
        host_token: str | None = tokens[0]
        command = " ".join(tokens[1:])
    else:
        host_token = None
        command = " ".join(tokens)

    _, entry = find_host_alias(registry, host_token)
    proc = run_remote(entry, command, user_override=args.user, raw=args.raw)
    print_process_output(proc)
    return proc.returncode


def cmd_push(args: argparse.Namespace) -> int:
    """Upload local files or folders to the remote host."""
    registry = load_registry()
    alias, entry = find_host_alias(registry, args.host)
    user = args.user or entry["user"]
    os_type = entry.get("os", "linux").lower()
    remote_dir = resolve_remote_dir(entry, args.to)

    local_items = [Path(p).expanduser() for p in args.paths]
    missing = [str(p) for p in local_items if not p.exists()]
    if missing:
        raise SystemExit(f"Local path(s) not found: {', '.join(missing)}")

    ensure_remote_dir(entry, remote_dir, user_override=args.user)
    scp_dir = to_scp_remote_path(remote_dir, os_type).rstrip("/") + "/"
    dest_spec = f"{user}@{entry['host']}:{scp_dir}"

    scp_cmd = [*build_scp_base(entry), *(str(p) for p in local_items), dest_spec]
    proc = subprocess.run(scp_cmd, capture_output=True)
    if proc.returncode != 0:
        print_process_output(proc)
        return proc.returncode

    # Verify uploaded items exist on remote
    names = [p.name for p in local_items]
    if os_type == "windows":
        native_dir = to_windows_native_path(remote_dir).rstrip("\\")
        checks = "; ".join(
            f"if (-not (Test-Path '{(native_dir + chr(92) + n).replace(chr(39), chr(39)*2)}')) {{ throw 'Missing {n}' }}"
            for n in names
        )
        verify_proc = run_remote(entry, checks, user_override=args.user)
    else:
        checks = " && ".join(f"test -e '{posixpath.join(remote_dir, n)}'" for n in names)
        verify_proc = run_remote(entry, checks, user_override=args.user, raw=True)

    if verify_proc.returncode != 0:
        print_process_output(verify_proc)
        return verify_proc.returncode

    display_dir = to_windows_native_path(remote_dir) if os_type == "windows" else remote_dir
    for name in names:
        print(f"[{alias}] Uploaded {name} -> {display_dir}")
    return 0


def cmd_pull(args: argparse.Namespace) -> int:
    """Download a file or folder from the remote host."""
    registry = load_registry()
    alias, entry = find_host_alias(registry, args.host)
    user = args.user or entry["user"]
    os_type = entry.get("os", "linux").lower()
    raw_remote = args.remote_path.strip()

    is_abs_win = bool(WIN_DRIVE_RE.match(raw_remote))
    is_abs_posix = raw_remote.startswith("/") or raw_remote.startswith("~")
    if not is_abs_win and not is_abs_posix:
        base_dir = resolve_remote_dir(entry, None).replace("\\", "/").rstrip("/")
        raw_remote = f"{base_dir}/{raw_remote.lstrip('/')}"

    scp_path = to_scp_remote_path(raw_remote, os_type)
    local_dest = Path(args.local_dest).expanduser()
    src_spec = f"{user}@{entry['host']}:{scp_path}"

    scp_cmd = [*build_scp_base(entry), src_spec, str(local_dest)]
    proc = subprocess.run(scp_cmd, capture_output=True)
    print_process_output(proc)
    if proc.returncode == 0:
        print(f"[{alias}] Downloaded {raw_remote} -> {local_dest}")
    return proc.returncode


def upsert_ssh_config(alias: str, entry: dict[str, Any]) -> Path:
    """Add or update a Host block in ~/.ssh/config."""
    ssh_dir = Path.home() / ".ssh"
    ssh_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    cfg_path = ssh_dir / "config"
    existing = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else ""

    lines = [
        f"Host {alias}",
        f"  HostName {entry['host']}",
        f"  User {entry['user']}",
    ]
    if int(entry.get("port", 22)) != 22:
        lines.append(f"  Port {entry['port']}")
    if entry.get("identity_file"):
        lines.append(f"  IdentityFile {entry['identity_file']}")
        lines.append("  IdentitiesOnly yes")
    block = "\n".join(lines) + "\n"

    pattern = re.compile(rf"(?ms)^Host\s+{re.escape(alias)}\s*\n(?:[ \t]+.*\n?)*")
    if pattern.search(existing):
        updated = pattern.sub(block, existing, count=1)
    else:
        sep = "" if (not existing or existing.endswith("\n\n")) else ("\n" if existing.endswith("\n") else "\n\n")
        updated = existing + sep + block

    cfg_path.write_text(updated, encoding="utf-8")
    os.chmod(cfg_path, 0o600)
    return cfg_path


def cmd_add_host(args: argparse.Namespace) -> int:
    """Register or update a host entry in hosts.json."""
    registry = load_registry()
    os_type = args.os.lower()
    entry: dict[str, Any] = {
        "host": args.host,
        "port": args.port,
        "user": args.user,
        "os": os_type,
        "identity_file": args.key,
    }
    if args.remote_dir:
        if os_type == "windows":
            entry["default_remote_dir"] = to_windows_native_path(args.remote_dir)
            entry["scp_remote_dir"] = entry["default_remote_dir"].replace("\\", "/")
        else:
            entry["default_remote_dir"] = args.remote_dir
            entry["scp_remote_dir"] = args.remote_dir
    if args.description:
        entry["description"] = args.description

    registry["hosts"][args.alias] = entry
    if args.set_default or not registry.get("default_host"):
        registry["default_host"] = args.alias
    save_registry(registry)
    print(f"Registered host '{args.alias}' -> {args.user}@{args.host}:{args.port} ({os_type})")

    if args.sync_ssh_config:
        cfg_path = upsert_ssh_config(args.alias, entry)
        print(f"Synced Host block to {cfg_path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser."""
    parser = argparse.ArgumentParser(description="Extensible SSH remote control helper.")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_list = sub.add_parser("list", help="List registered hosts.")
    p_list.set_defaults(func=cmd_list)

    p_status = sub.add_parser("status", help="Test SSH connectivity and remote default directory.")
    p_status.add_argument("host", nargs="?", help="Host alias or IP (defaults to default_host).")
    p_status.add_argument("--user", help="Override login username.")
    p_status.set_defaults(func=cmd_status)

    p_exec = sub.add_parser("exec", help="Execute a command on a remote host.")
    p_exec.add_argument("--user", help="Override login username.")
    p_exec.add_argument("--raw", action="store_true", help="Pass command directly without PowerShell base64 wrapping.")
    p_exec.add_argument("args", nargs="+", help="[host] <command>")
    p_exec.set_defaults(func=cmd_exec)

    p_push = sub.add_parser("push", help="Upload local file(s) or folder(s) to a remote host.")
    p_push.add_argument("paths", nargs="+", help="Local file or directory path(s) to upload.")
    p_push.add_argument("--host", help="Target host alias or IP (defaults to default_host).")
    p_push.add_argument("--to", help="Remote destination directory (defaults to host scp_remote_dir).")
    p_push.add_argument("--user", help="Override login username.")
    p_push.set_defaults(func=cmd_push)

    p_pull = sub.add_parser("pull", help="Download a file or folder from a remote host.")
    p_pull.add_argument("remote_path", help="Remote path (relative paths resolve under host scp_remote_dir).")
    p_pull.add_argument("local_dest", nargs="?", default=".", help="Local destination path (defaults to current directory).")
    p_pull.add_argument("--host", help="Source host alias or IP (defaults to default_host).")
    p_pull.add_argument("--user", help="Override login username.")
    p_pull.set_defaults(func=cmd_pull)

    p_add = sub.add_parser("add-host", help="Register a new host in hosts.json.")
    p_add.add_argument("alias", help="Short host alias (e.g. prod, win, nas).")
    p_add.add_argument("--host", required=True, help="IP address or hostname.")
    p_add.add_argument("--user", required=True, help="SSH login username.")
    p_add.add_argument("--os", choices=("windows", "linux", "macos"), default="linux", help="Remote OS type.")
    p_add.add_argument("--port", type=int, default=22, help="SSH port (default: 22).")
    p_add.add_argument("--remote-dir", help="Default remote transfer directory.")
    p_add.add_argument("--key", default="~/.ssh/id_ed25519", help="SSH private key path.")
    p_add.add_argument("--description", help="Optional host note.")
    p_add.add_argument("--set-default", action="store_true", help="Set this host as default_host.")
    p_add.add_argument("--sync-ssh-config", action="store_true", help="Write/update Host block in ~/.ssh/config.")
    p_add.set_defaults(func=cmd_add_host)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
