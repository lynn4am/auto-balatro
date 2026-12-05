"""Platform paths & configuration discovery for auto-balatro."""

from __future__ import annotations

import os
import platform
from dataclasses import dataclass
from pathlib import Path


MOD_FOLDER_NAME = "auto-balatro-bridge"


@dataclass(slots=True)
class AutoBalatroConfig:
    host: str = "127.0.0.1"
    port: int = 12346
    balatro_path: Path | None = None
    lovely_dylib_path: Path | None = None
    mods_dir: Path | None = None

    @property
    def rpc_url(self) -> str:
        return f"http://{self.host}:{self.port}"


def default_lovely_filename(sys_name: str | None = None) -> str:
    os_name = sys_name or platform.system()
    if os_name == "Darwin":
        return "liblovely.dylib"
    if os_name == "Windows":
        return "version.dll"
    return "liblovely.so"


def default_lovely_path(balatro_path: Path | None, sys_name: str | None = None) -> Path:
    os_name = sys_name or platform.system()
    fname = default_lovely_filename(os_name)
    if balatro_path is not None:
        if os_name == "Darwin" and balatro_path.suffix == ".app":
            return balatro_path.parent / fname
        if balatro_path.is_dir():
            return balatro_path / fname
        return balatro_path.parent / fname
    if os_name == "Windows":
        local_app = os.environ.get("LOCALAPPDATA")
        base = Path(local_app) if local_app else (Path.home() / "AppData/Local")
        return base / "auto-balatro" / fname
    return Path.home() / ".local/share/auto-balatro" / fname


def default_mods_dir(sys_name: str | None = None) -> Path:
    os_name = sys_name or platform.system()
    home = Path.home()
    if os_name == "Darwin":
        return home / "Library/Application Support/Balatro/Mods"
    if os_name == "Windows":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return Path(appdata) / "Balatro/Mods"
        return home / "AppData/Roaming/Balatro/Mods"
    # Native Linux Love2D / Steam Proton fallback
    proton_mods = (
        home
        / ".local/share/Steam/steamapps/compatdata/2379780/pfx/drive_c/users/steamuser/AppData/Roaming/Balatro/Mods"
    )
    if proton_mods.parent.exists():
        return proton_mods
    return home / ".local/share/love/Balatro/Mods"


def discover_balatro_path(explicit: str | Path | None = None) -> Path | None:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    env_p = os.environ.get("BALATRO_PATH")
    if env_p:
        candidates.append(Path(env_p).expanduser())

    home = Path.home()
    sys_name = platform.system()
    if sys_name == "Darwin":
        candidates.extend(
            [
                home / "Library/Application Support/Steam/steamapps/common/Balatro/Balatro.app",
                Path("/Applications/Balatro.app"),
                home / "Applications/Balatro.app",
            ]
        )
    elif sys_name == "Windows":
        candidates.extend(
            [
                Path("C:/Program Files (x86)/Steam/steamapps/common/Balatro/Balatro.exe"),
                Path("C:/Program Files/Steam/steamapps/common/Balatro/Balatro.exe"),
            ]
        )
    else:
        candidates.extend(
            [
                home / ".local/share/Steam/steamapps/common/Balatro",
            ]
        )

    for c in candidates:
        if not c.exists():
            continue
        if c.suffix == ".app":
            if (c / "Contents/MacOS/love").exists():
                return c
        else:
            return c
    return None


def locate_mod_source() -> Path:
    """Locate `mods/auto-balatro-bridge` either in repo checkout or bundled wheel."""
    here = Path(__file__).resolve()
    repo_mod = here.parent.parent.parent / "mods" / MOD_FOLDER_NAME
    if (repo_mod / "lovely.toml").exists():
        return repo_mod
    bundled = here.parent / "_bundled_mod"
    if (bundled / "lovely.toml").exists():
        return bundled
    raise FileNotFoundError(f"Could not find {MOD_FOLDER_NAME}/lovely.toml")


def load_config(
    *,
    host: str | None = None,
    port: int | None = None,
    balatro_path: str | Path | None = None,
) -> AutoBalatroConfig:
    resolved_host = host or os.environ.get("AUTO_BALATRO_HOST", "127.0.0.1")
    resolved_port = int(port or os.environ.get("AUTO_BALATRO_PORT", "12346"))
    b_path = discover_balatro_path(balatro_path)

    lovely_env = os.environ.get("LOVELY_PATH")
    if lovely_env:
        l_path: Path | None = Path(lovely_env).expanduser()
    else:
        l_path = default_lovely_path(b_path)

    return AutoBalatroConfig(
        host=resolved_host,
        port=resolved_port,
        balatro_path=b_path,
        lovely_dylib_path=l_path,
        mods_dir=default_mods_dir(),
    )
