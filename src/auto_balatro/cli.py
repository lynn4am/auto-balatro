"""CLI for installing Lovely + bridge mod, launching Balatro, checking status, and running MCP."""

from __future__ import annotations

import argparse
import io
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import time
import zipfile
from pathlib import Path

import httpx

from auto_balatro.config import MOD_FOLDER_NAME, default_lovely_filename, load_config, locate_mod_source
from auto_balatro.engine.advisor import build_advice_context
from auto_balatro.mcp_server import run_mcp_server
from auto_balatro.models import GameStateModel
from auto_balatro.rpc_client import BalatroBridgeClient


LOVELY_RELEASE_API = "https://api.github.com/repos/ethangreen-dev/lovely-injector/releases/latest"


def _resolve_lovely_asset_spec(
    sys_name: str | None = None,
    machine: str | None = None,
) -> tuple[str, str, str]:
    """Return `(target_triple_substring, archive_ext, binary_filename)` for lovely-injector."""
    os_name = sys_name or platform.system()
    arch = (machine or platform.machine()).lower()
    if os_name == "Darwin":
        triple = "aarch64-apple-darwin" if arch in ("arm64", "aarch64") else "x86_64-apple-darwin"
        return triple, ".tar.gz", "liblovely.dylib"
    if os_name == "Windows":
        return "x86_64-pc-windows-msvc", ".zip", "version.dll"
    if os_name == "Linux":
        triple = "aarch64-unknown-linux-gnu" if arch in ("arm64", "aarch64") else "x86_64-unknown-linux-gnu"
        return triple, ".tar.gz", "liblovely.so"
    raise RuntimeError(f"Unsupported platform for automatic Lovely download: {os_name} ({arch})")


def _download_lovely(
    dest_path: Path,
    *,
    sys_name: str | None = None,
    machine: str | None = None,
) -> Path:
    os_name = sys_name or platform.system()
    triple, archive_ext, bin_name = _resolve_lovely_asset_spec(os_name, machine)

    print(f"[auto-balatro] Fetching latest lovely-injector release for {triple}...")
    with httpx.Client(timeout=30.0, follow_redirects=True) as client:
        rel = client.get(LOVELY_RELEASE_API, headers={"User-Agent": "auto-balatro/0.3.0"})
        rel.raise_for_status()
        data = rel.json()
        tag = data.get("tag_name", "latest")
        asset_url = None
        for asset in data.get("assets", []):
            name = asset.get("name", "")
            if triple in name and name.endswith(archive_ext):
                asset_url = asset.get("browser_download_url")
                break
        if not asset_url:
            raise RuntimeError(f"Could not find {triple} ({archive_ext}) asset in lovely-injector {tag}")

        print(f"[auto-balatro] Downloading {asset_url} ({tag})...")
        archive_resp = client.get(asset_url)
        archive_resp.raise_for_status()

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    if archive_ext == ".zip":
        with zipfile.ZipFile(io.BytesIO(archive_resp.content)) as zf:
            extracted = False
            for info in zf.infolist():
                if info.filename.lower().endswith(bin_name.lower()):
                    dest_path.write_bytes(zf.read(info))
                    extracted = True
                    break
            if not extracted:
                raise RuntimeError(f"Zip archive did not contain {bin_name}")
    else:
        with tarfile.open(fileobj=io.BytesIO(archive_resp.content), mode="r:gz") as tf:
            extracted = False
            for member in tf.getmembers():
                if member.name.endswith(bin_name):
                    fobj = tf.extractfile(member)
                    if fobj is None:
                        continue
                    dest_path.write_bytes(fobj.read())
                    dest_path.chmod(0o755)
                    extracted = True
                    break
            if not extracted:
                raise RuntimeError(f"Archive did not contain {bin_name}")

    # Ensure macOS Gatekeeper quarantine attribute is cleared
    if os_name == "Darwin":
        subprocess.run(["xattr", "-cr", str(dest_path)], check=False, capture_output=True)

    print(f"[auto-balatro] Installed {bin_name} -> {dest_path}")
    return dest_path


def cmd_install_mod(args: argparse.Namespace) -> int:
    cfg = load_config(balatro_path=args.balatro_path)
    assert cfg.mods_dir is not None
    assert cfg.lovely_dylib_path is not None

    bin_name = default_lovely_filename()
    if not cfg.lovely_dylib_path.exists() or args.force_download_lovely:
        _download_lovely(cfg.lovely_dylib_path)
    else:
        print(f"[auto-balatro] Found existing {bin_name} at {cfg.lovely_dylib_path}")

    mod_src = locate_mod_source()
    cfg.mods_dir.mkdir(parents=True, exist_ok=True)
    target_mod = cfg.mods_dir / MOD_FOLDER_NAME

    if target_mod.is_symlink() or target_mod.exists():
        if target_mod.is_symlink() or target_mod.is_file():
            target_mod.unlink()
        else:
            shutil.rmtree(target_mod)

    use_copy = args.copy
    if not use_copy:
        try:
            target_mod.symlink_to(mod_src, target_is_directory=True)
            print(f"[auto-balatro] Symlinked bridge mod -> {target_mod} -> {mod_src}")
        except OSError:
            # Windows without Developer Mode may disallow directory symlinks; fall back cleanly to copy
            use_copy = True
    if use_copy:
        shutil.copytree(mod_src, target_mod)
        print(f"[auto-balatro] Copied bridge mod -> {target_mod}")

    return 0


def cmd_launch(args: argparse.Namespace) -> int:
    cfg = load_config(port=args.port, balatro_path=args.balatro_path)
    if cfg.balatro_path is None:
        print(
            "[auto-balatro] ERROR: Could not find Balatro installation. "
            "Install via Steam or pass `--balatro-path /path/to/Balatro.app` (or set BALATRO_PATH).",
            file=sys.stderr,
        )
        return 1

    assert cfg.lovely_dylib_path is not None
    assert cfg.mods_dir is not None

    client = BalatroBridgeClient(cfg)
    try:
        existing = client.health_sync(timeout=0.8)
        print(f"[auto-balatro] Balatro bridge is already running at {cfg.rpc_url}: {json.dumps(existing)}")
        return 0
    except Exception:
        pass

    # Auto-install mod & lovely if missing
    if not cfg.lovely_dylib_path.exists() or not (cfg.mods_dir / MOD_FOLDER_NAME).exists():
        install_ns = argparse.Namespace(
            balatro_path=str(cfg.balatro_path),
            force_download_lovely=False,
            copy=False,
        )
        cmd_install_mod(install_ns)

    env = os.environ.copy()
    env["AUTO_BALATRO_HOST"] = cfg.host
    env["AUTO_BALATRO_PORT"] = str(cfg.port)

    sys_name = platform.system()
    if sys_name == "Darwin" and cfg.balatro_path.suffix == ".app":
        love_bin = cfg.balatro_path / "Contents/MacOS/love"
        env["DYLD_INSERT_LIBRARIES"] = str(cfg.lovely_dylib_path)
        # Do NOT wrap `love_bin` inside `/usr/bin/caffeinate` directly: macOS SIP strips
        # DYLD_INSERT_LIBRARIES from SIP-protected Apple binaries. Attach `caffeinate -di -w <pid>` after spawn instead!
        cmd = [str(love_bin)]
        cwd = str(cfg.balatro_path.parent)
    elif sys_name == "Linux":
        prev_preload = env.get("LD_PRELOAD", "")
        env["LD_PRELOAD"] = (
            f"{cfg.lovely_dylib_path}:{prev_preload}" if prev_preload else str(cfg.lovely_dylib_path)
        )
        if cfg.balatro_path.is_dir():
            love_file = cfg.balatro_path / "Balatro.love"
            exe_file = cfg.balatro_path / "Balatro"
            cmd = ["love", str(love_file)] if love_file.exists() else [str(exe_file)]
            cwd = str(cfg.balatro_path)
        else:
            cmd = [str(cfg.balatro_path)]
            cwd = str(cfg.balatro_path.parent)
    else:
        # Windows (`version.dll` sits alongside `Balatro.exe`) or custom executable
        cmd = [str(cfg.balatro_path)]
        cwd = str(cfg.balatro_path.parent)

    print(f"[auto-balatro] Launching Balatro with Lovely bridge on {cfg.rpc_url}...")
    popen_kwargs: dict[str, object] = {
        "cwd": cwd,
        "env": env,
        "stdout": subprocess.DEVNULL if args.background else None,
        "stderr": subprocess.DEVNULL if args.background else None,
    }
    if args.background:
        if sys_name == "Windows":
            popen_kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "DETACHED_PROCESS", 0)
            )
        else:
            popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **popen_kwargs)  # type: ignore[arg-type]

    # On macOS, attach a lightweight `caffeinate -di -w <pid>` watcher that exits automatically with Balatro
    if sys_name == "Darwin":
        caff = shutil.which("caffeinate")
        if caff:
            subprocess.Popen(
                [caff, "-di", "-w", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )

    if args.wait_ready or args.background:
        deadline = time.time() + 20.0
        while time.time() < deadline:
            if proc.poll() is not None:
                print(f"[auto-balatro] Balatro exited early with code {proc.returncode}", file=sys.stderr)
                return 1
            try:
                h = client.health_sync(timeout=1.0)
                print(f"[auto-balatro] Connected! Bridge health: {json.dumps(h)}")
                break
            except Exception:
                time.sleep(0.4)
        else:
            print("[auto-balatro] Warning: Timed out waiting for JSON-RPC bridge health check.", file=sys.stderr)
            return 1

    if args.background:
        print(f"[auto-balatro] Balatro is running in background (PID {proc.pid}).")
        return 0

    return proc.wait()


def cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config(port=args.port, balatro_path=args.balatro_path)
    client = BalatroBridgeClient(cfg)
    try:
        h = client.health_sync(timeout=2.0)
    except Exception as exc:
        print(json.dumps({"connected": False, "rpc_url": cfg.rpc_url, "error": str(exc)}, indent=2))
        return 1

    if args.advice:
        import asyncio

        state: GameStateModel = asyncio.run(client.get_state(include_hidden=False))
        adv = build_advice_context(state, top_k=5)
        print(json.dumps(adv, indent=2, ensure_ascii=False))
    else:
        print(json.dumps({"connected": True, "rpc_url": cfg.rpc_url, "health": h}, indent=2))
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="auto-balatro",
        description="Advisor-first AI Co-pilot & MCP server for Balatro",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_inst = sub.add_parser("install-mod", help="Download Lovely (macOS/Windows/Linux) and link auto-balatro-bridge mod")
    p_inst.add_argument("--balatro-path", help="Custom path to Balatro.app or executable")
    p_inst.add_argument("--force-download-lovely", action="store_true", help="Re-download Lovely injector binary")
    p_inst.add_argument("--copy", action="store_true", help="Copy mod files instead of symlinking")

    p_launch = sub.add_parser("launch", help="Launch Balatro with Lovely bridge injected")
    p_launch.add_argument("--balatro-path", help="Custom path to Balatro.app")
    p_launch.add_argument("--port", type=int, default=None, help="JSON-RPC port (default 12346)")
    p_launch.add_argument("--background", action="store_true", help="Run detached and return once bridge is ready")
    p_launch.add_argument("--wait-ready", action="store_true", help="Wait for bridge health check")

    p_status = sub.add_parser("status", help="Check live connection and optionally dump tactical advice")
    p_status.add_argument("--balatro-path", help="Custom path to Balatro.app")
    p_status.add_argument("--port", type=int, default=None)
    p_status.add_argument("--advice", action="store_true", help="Print full pre-calculated advice context")

    sub.add_parser("mcp", help="Run standard stdio MCP server")

    args = parser.parse_args()
    if args.subcommand == "install-mod":
        sys.exit(cmd_install_mod(args))
    elif args.subcommand == "launch":
        sys.exit(cmd_launch(args))
    elif args.subcommand == "status":
        sys.exit(cmd_status(args))
    elif args.subcommand == "mcp":
        run_mcp_server()


if __name__ == "__main__":
    main()
