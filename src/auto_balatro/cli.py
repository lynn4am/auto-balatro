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
from pathlib import Path

import httpx

from auto_balatro.config import MOD_FOLDER_NAME, load_config, locate_mod_source
from auto_balatro.engine.advisor import build_advice_context
from auto_balatro.mcp_server import run_mcp_server
from auto_balatro.models import GameStateModel
from auto_balatro.rpc_client import BalatroBridgeClient


LOVELY_RELEASE_API = "https://api.github.com/repos/ethangreen-dev/lovely-injector/releases/latest"


def _download_lovely_macos(dest_dylib: Path) -> Path:
    machine = platform.machine().lower()
    arch_tag = "aarch64-apple-darwin" if machine in ("arm64", "aarch64") else "x86_64-apple-darwin"

    print(f"[auto-balatro] Fetching latest lovely-injector release for {arch_tag}...")
    with httpx.Client(timeout=30.0, follow_redirects=True) as client:
        rel = client.get(LOVELY_RELEASE_API, headers={"User-Agent": "auto-balatro/0.1.0"})
        rel.raise_for_status()
        data = rel.json()
        tag = data.get("tag_name", "latest")
        asset_url = None
        for asset in data.get("assets", []):
            name = asset.get("name", "")
            if arch_tag in name and name.endswith(".tar.gz"):
                asset_url = asset.get("browser_download_url")
                break
        if not asset_url:
            raise RuntimeError(f"Could not find {arch_tag} asset in lovely-injector {tag}")

        print(f"[auto-balatro] Downloading {asset_url} ({tag})...")
        archive_resp = client.get(asset_url)
        archive_resp.raise_for_status()

    dest_dylib.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(archive_resp.content), mode="r:gz") as tf:
        extracted = False
        for member in tf.getmembers():
            if member.name.endswith("liblovely.dylib"):
                fobj = tf.extractfile(member)
                if fobj is None:
                    continue
                dest_dylib.write_bytes(fobj.read())
                dest_dylib.chmod(0o755)
                extracted = True
                break
        if not extracted:
            raise RuntimeError("Archive did not contain liblovely.dylib")

    # Ensure macOS Gatekeeper quarantine attribute is cleared
    if platform.system() == "Darwin":
        subprocess.run(["xattr", "-cr", str(dest_dylib)], check=False, capture_output=True)

    print(f"[auto-balatro] Installed liblovely.dylib -> {dest_dylib}")
    return dest_dylib


def cmd_install_mod(args: argparse.Namespace) -> int:
    cfg = load_config(balatro_path=args.balatro_path)
    assert cfg.mods_dir is not None
    assert cfg.lovely_dylib_path is not None

    if not cfg.lovely_dylib_path.exists() or args.force_download_lovely:
        if platform.system() != "Darwin":
            print(
                f"[auto-balatro] Please install lovely-injector manually at {cfg.lovely_dylib_path} "
                "(auto-download currently supports macOS)."
            )
        else:
            _download_lovely_macos(cfg.lovely_dylib_path)
    else:
        print(f"[auto-balatro] Found existing liblovely.dylib at {cfg.lovely_dylib_path}")

    mod_src = locate_mod_source()
    cfg.mods_dir.mkdir(parents=True, exist_ok=True)
    target_mod = cfg.mods_dir / MOD_FOLDER_NAME

    if target_mod.is_symlink() or target_mod.exists():
        if target_mod.is_symlink() or target_mod.is_file():
            target_mod.unlink()
        else:
            shutil.rmtree(target_mod)

    if args.copy:
        shutil.copytree(mod_src, target_mod)
        print(f"[auto-balatro] Copied bridge mod -> {target_mod}")
    else:
        target_mod.symlink_to(mod_src, target_is_directory=True)
        print(f"[auto-balatro] Symlinked bridge mod -> {target_mod} -> {mod_src}")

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

    if platform.system() == "Darwin" and cfg.balatro_path.suffix == ".app":
        love_bin = cfg.balatro_path / "Contents/MacOS/love"
        env["DYLD_INSERT_LIBRARIES"] = str(cfg.lovely_dylib_path)
        cmd = [str(love_bin)]
        cwd = str(cfg.balatro_path.parent)
    else:
        cmd = [str(cfg.balatro_path)]
        cwd = str(cfg.balatro_path.parent)

    print(f"[auto-balatro] Launching Balatro with Lovely bridge on {cfg.rpc_url}...")
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        stdout=subprocess.DEVNULL if args.background else None,
        stderr=subprocess.DEVNULL if args.background else None,
        start_new_session=args.background,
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

    p_inst = sub.add_parser("install-mod", help="Download Lovely (macOS) and link auto-balatro-bridge mod")
    p_inst.add_argument("--balatro-path", help="Custom path to Balatro.app or executable")
    p_inst.add_argument("--force-download-lovely", action="store_true", help="Re-download liblovely.dylib")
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
