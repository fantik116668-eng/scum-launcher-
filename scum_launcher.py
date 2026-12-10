#!/usr/bin/env python3
"""SCUM Mod Launcher.

Manages client and server .pak mods for SCUM and starts the game or the
dedicated server with the right start options.

Windows-first. Needs Python 3.8+ with tkinter (included in the normal
Windows installer of Python).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

APP_NAME = "SCUM Mod Launcher"
APP_VERSION = "1.0"

# Paths inside a SCUM game folder / a SCUM server folder.
PAKS_SUBDIR = Path("SCUM/Content/Paks")
MODS_SUBDIR = PAKS_SUBDIR / "~mods"
CLIENT_EXE = Path("SCUM/Binaries/Win64/SCUM.exe")
SERVER_EXE = Path("SCUM/Binaries/Win64/SCUMServer.exe")

MANIFEST_NAME = "_launcher_manifest.json"

# Steam app ids.
SCUM_APP_ID = "513710"
SCUM_SERVER_APP_ID = "3792580"


# --------------------------------------------------------------------------
# Game and Steam discovery
# --------------------------------------------------------------------------
def steam_roots() -> list[Path]:
    """Return possible Steam installation folders."""
    roots: list[Path] = []
    if os.name == "nt":
        try:
            import winreg  # type: ignore

            for hive, key in (
                (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam"),
            ):
                try:
                    with winreg.OpenKey(hive, key) as handle:
                        for value in ("SteamPath", "InstallPath"):
                            try:
                                path, _ = winreg.QueryValueEx(handle, value)
                            except OSError:
                                continue
                            if path:
                                roots.append(Path(path))
                except OSError:
                    pass
        except Exception:
            pass
        for base in (
            os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
            os.environ.get("ProgramFiles", r"C:\Program Files"),
        ):
            if base:
                roots.append(Path(base) / "Steam")
    else:
        home = Path.home()
        roots.extend(
            [
                home / ".steam" / "steam",
                home / ".local" / "share" / "Steam",
                home / "Library" / "Application Support" / "Steam",
            ]
        )
    unique: list[Path] = []
    for root in roots:
        if root not in unique:
            unique.append(root)
    return unique


def _vdf_paths(text: str) -> list[str]:
    """Pull library paths out of libraryfolders.vdf."""
    paths = re.findall(r'"path"\s*"((?:[^"\\]|\\.)*)"', text)
    return [p.replace("\\\\", "\\") for p in paths]


def steam_libraries() -> list[Path]:
    """Return every Steam library folder (including the Steam folder itself)."""
    libraries: list[Path] = []
    for root in steam_roots():
        if not root.exists():
            continue
        if root not in libraries:
            libraries.append(root)
        vdf = root / "steamapps" / "libraryfolders.vdf"
        if vdf.exists():
            try:
                for item in _vdf_paths(vdf.read_text(encoding="utf-8", errors="ignore")):
                    path = Path(item)
                    if path not in libraries:
                        libraries.append(path)
            except OSError:
                pass
    return libraries


def steam_common_dirs() -> list[Path]:
    dirs: list[Path] = []
    for library in steam_libraries():
        common = library / "steamapps" / "common"
        if common.exists() and common not in dirs:
            dirs.append(common)
    return dirs


def _first_with(base_dirs: list[Path], names: list[str], marker: Path) -> Path | None:
    for base in base_dirs:
        for name in names:
            folder = base / name
            if (folder / marker).exists():
                return folder
    return None


def find_client_root() -> Path | None:
    """Find the SCUM game folder (the one that contains the SCUM folder)."""
    found = _first_with(steam_common_dirs(), ["SCUM"], CLIENT_EXE)
    if found:
        return found
    for drive in ("C:", "D:", "E:", "F:", "G:"):
        for base in ("SteamLibrary", "Games", "Program Files (x86)\\Steam\\steamapps"):
            guess = Path(drive + os.sep) / base
            if base.endswith("steamapps"):
                guess = guess / "common" / "SCUM"
            else:
                guess = guess / "steamapps" / "common" / "SCUM"
            if (guess / CLIENT_EXE).exists():
                return guess
    return None


def find_server_root() -> Path | None:
    """Find the SCUM dedicated server folder."""
    names = ["SCUM Server", "SCUM Dedicated Server", "SCUM_Server", "scumserver"]
    found = _first_with(steam_common_dirs(), names, SERVER_EXE)
    if found:
        return found
    for drive in ("C:", "D:", "E:", "F:"):
        for name in ("scumserver", "SCUM Server", "SCUM"):
            guess = Path(drive + os.sep) / name
            if (guess / SERVER_EXE).exists():
                return guess
    return None


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------
def default_data_dir() -> Path:
    if os.name == "nt":
        base = os.environ.get("APPDATA") or str(Path.home())
        return Path(base) / "SCUMLauncher"
    return Path.home() / ".scum_launcher"


# A profile is one named set of mods for the game and for the server.
DEFAULT_PROFILES = {
    "PvE": {"client": [], "server": []},
    "PvP": {"client": [], "server": []},
}

DEFAULT_CONFIG = {
    "client_root": "",
    "server_root": "",
    "enabled_client": [],
    "enabled_server": [],
    "battleye_client": False,
    "battleye_server": True,
    "port": 7777,
    "max_players": 64,
    "extra_client_args": "",
    "extra_server_args": "",
    "profiles": {},
    "last_profile": "PvE",
    "check_sets": True,
}


def ensure_sources(data: dict) -> dict:
    """Guarantee data['mod_sources'] = {kind: {mod name: {url, size, etag, ...}}}."""
    sources = data.get("mod_sources")
    if not isinstance(sources, dict):
        sources = {}
    for kind in ("client", "server"):
        side = sources.get(kind)
        if not isinstance(side, dict):
            side = {}
        clean: dict = {}
        for name, info in side.items():
            if isinstance(info, dict) and str(info.get("url") or "").strip():
                entry = {"url": str(info["url"]).strip()}
                for key in ("size", "last_modified", "etag"):
                    entry[key] = info.get(key) or (0 if key == "size" else "")
                entry["checked"] = info.get("checked") or 0
                clean[str(name)] = entry
        sources[kind] = clean
    data["mod_sources"] = sources
    return sources


def ensure_profiles(data: dict) -> dict:
    """Guarantee that data['profiles'] is a clean {name: {client, server}} map."""
    profiles = data.get("profiles")
    if not isinstance(profiles, dict) or not profiles:
        profiles = {
            name: {kind: list(names) for kind, names in sides.items()}
            for name, sides in DEFAULT_PROFILES.items()
        }
        data["profiles"] = profiles
    for name in list(profiles):
        sides = profiles[name]
        if not isinstance(sides, dict):
            sides = {}
            profiles[name] = sides
        for kind in ("client", "server"):
            value = sides.get(kind)
            sides[kind] = [str(item) for item in value] if isinstance(value, list) else []
    return profiles


class Config:
    def __init__(self, data_dir: Path | None = None) -> None:
        self.data_dir = Path(data_dir) if data_dir else default_data_dir()
        self.path = self.data_dir / "config.json"
        self.data: dict = dict(DEFAULT_CONFIG)
        self.load()

    def load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for key, value in raw.items():
                    self.data[key] = value
        except (OSError, ValueError):
            pass
        ensure_profiles(self.data)
        ensure_sources(self.data)

    def save(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(self.data, indent=2, ensure_ascii=False), encoding="utf-8"
        )

    def library_dir(self, kind: str) -> Path:
        return self.data_dir / "mods" / kind


# --------------------------------------------------------------------------
# Mods
# --------------------------------------------------------------------------
@dataclass
class Mod:
    """One mod in the launcher library: a .pak file or a folder with .paks."""

    name: str
    path: Path
    files: list[Path] = field(default_factory=list)

    def key(self) -> str:
        return f"{self.name}|{self.path}"


def scan_library(root: Path) -> list[Mod]:
    """List mods in a library folder. A mod is a .pak file or a folder of .paks."""
    mods: list[Mod] = []
    if not root.exists():
        return mods
    for entry in sorted(root.iterdir(), key=lambda p: p.name.lower()):
        if entry.name.startswith(".") or entry.name.startswith("_"):
            continue
        if entry.is_file() and entry.suffix.lower() == ".pak":
            mods.append(Mod(entry.stem, entry, [entry]))
        elif entry.is_dir():
            files = sorted(entry.rglob("*.pak"))
            if files:
                mods.append(Mod(entry.name, entry, files))
    return mods


def mod_name_from_url(url: str) -> str:
    """Return the .pak file name from a direct link, or raise ValueError."""
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Ссылка должна начинаться с http:// или https://")
    name = Path(urllib.parse.unquote(parsed.path)).name
    if not name or not name.lower().endswith(".pak"):
        raise ValueError(
            "Ссылка должна сразу вести на файл .pak.\n"
            "Ссылки на страницы сайта не подходят."
        )
    name = name.replace("..", "").strip()
    if not name.lower().endswith(".pak"):
        raise ValueError("Недопустимое имя файла в ссылке.")
    return name


def download_mod(url: str, library: Path, progress=None, timeout: float = 60.0) -> Path:
    """Download a .pak link into the launcher library and return its path."""
    name = mod_name_from_url(url)
    library.mkdir(parents=True, exist_ok=True)
    target = library / name
    part = library / (name + ".part")
    request = urllib.request.Request(
        url.strip(), headers={"User-Agent": f"{APP_NAME}/{APP_VERSION}"}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            try:
                total = int(response.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                total = 0
            got = 0
            with part.open("wb") as handle:
                while True:
                    chunk = response.read(256 * 1024)
                    if not chunk:
                        break
                    handle.write(chunk)
                    got += len(chunk)
                    if progress:
                        progress(got, total)
    except Exception:
        with suppress(OSError):
            part.unlink()
        raise
    if part.stat().st_size == 0:
        with suppress(OSError):
            part.unlink()
        raise ValueError("Сайт отдал пустой файл.")
    os.replace(part, target)
    return target


@dataclass
class UpdateInfo:
    """Result of comparing one installed mod with its download link."""

    name: str
    url: str
    status: str  # new | same | unknown | error
    local_size: int = 0
    remote_size: int = 0
    remote_modified: str = ""
    etag: str = ""
    message: str = ""


def remote_file_info(url: str, timeout: float = 20.0) -> dict:
    """Ask the server for size, date and etag of the file behind a link."""
    request = urllib.request.Request(
        url.strip(),
        method="HEAD",
        headers={"User-Agent": f"{APP_NAME}/{APP_VERSION}"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        headers = response.headers
        try:
            size = int(headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            size = 0
        return {
            "size": size,
            "last_modified": headers.get("Last-Modified") or "",
            "etag": headers.get("ETag") or "",
        }


def check_mod_update(
    url: str,
    local_path: Path | None,
    previous: dict | None = None,
    name: str = "",
    timeout: float = 20.0,
) -> UpdateInfo:
    """Compare an installed .pak with the file at its link."""
    previous = previous or {}
    local_size = 0
    if local_path is not None:
        with suppress(OSError):
            local_size = local_path.stat().st_size
    try:
        info = remote_file_info(url, timeout)
    except Exception as exc:
        return UpdateInfo(name, url, "error", local_size, message=str(exc))

    remote_size = info["size"]
    if not local_size:
        return UpdateInfo(
            name, url, "new", 0, remote_size, info["last_modified"], info["etag"],
            "файла нет в библиотеке",
        )
    if remote_size and remote_size != local_size:
        return UpdateInfo(
            name, url, "new", local_size, remote_size, info["last_modified"],
            info["etag"], "на сайте файл другого размера",
        )
    reasons = []
    if info["etag"] and previous.get("etag") and info["etag"] != previous["etag"]:
        reasons.append("метка файла на сайте изменилась")
    if (
        info["last_modified"]
        and previous.get("last_modified")
        and info["last_modified"] != previous["last_modified"]
    ):
        reasons.append("дата изменения на сайте другая")
    if reasons:
        return UpdateInfo(
            name, url, "new", local_size, remote_size, info["last_modified"],
            info["etag"], reasons[0],
        )
    if not remote_size and not info["etag"] and not info["last_modified"]:
        return UpdateInfo(
            name, url, "unknown", local_size, 0, "", "",
            "сайт не сообщает размер файла",
        )
    return UpdateInfo(
        name, url, "same", local_size, remote_size, info["last_modified"],
        info["etag"], "обновлений нет",
    )


def _read_manifest(target: Path) -> list[str]:
    try:
        raw = json.loads((target / MANIFEST_NAME).read_text(encoding="utf-8"))
        files = raw.get("files", [])
        if isinstance(files, list):
            return [str(f) for f in files]
    except (OSError, ValueError):
        pass
    return []


def _write_manifest(target: Path, files: list[str], sources: dict[str, str]) -> None:
    target.mkdir(parents=True, exist_ok=True)
    (target / MANIFEST_NAME).write_text(
        json.dumps({"files": sorted(files), "sources": sources}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


def _same_file(src: Path, dst: Path) -> bool:
    try:
        a, b = src.stat(), dst.stat()
    except OSError:
        return False
    return a.st_size == b.st_size and int(a.st_mtime) == int(b.st_mtime)


def sync_mods(target: Path, mods: list[Mod], enabled: set[str]) -> dict:
    """Copy the enabled mods into the game's ~mods folder.

    Only files listed in the launcher manifest are removed again, so mods put
    there by hand stay where they are.
    """
    report = {"copied": [], "removed": [], "skipped": [], "conflicts": [], "errors": []}
    target.mkdir(parents=True, exist_ok=True)

    wanted: dict[str, Path] = {}
    sources: dict[str, str] = {}
    for mod in mods:
        if mod.name not in enabled:
            continue
        for src in mod.files:
            name = src.name
            if name in wanted and wanted[name] != src:
                report["conflicts"].append(
                    f"{src.name}: {mod.name} / {sources.get(name, '?')}"
                )
                report["skipped"].append(name)
                continue
            wanted[name] = src
            sources[name] = mod.name

    previous = _read_manifest(target)
    for name, src in wanted.items():
        dst = target / name
        try:
            if _same_file(src, dst):
                continue
            shutil.copy2(src, dst)
            report["copied"].append(name)
        except OSError as exc:
            report["errors"].append(f"{name}: {exc}")

    keep = set(wanted)
    for name in previous:
        if name in keep:
            continue
        path = target / name
        try:
            if path.exists():
                path.unlink()
                report["removed"].append(name)
        except OSError as exc:
            report["errors"].append(f"{name}: {exc}")

    _write_manifest(target, list(wanted), sources)
    return report


@dataclass
class SetIssue:
    """One difference between the client mod set and the server mod set."""

    kind: str  # only_client | only_server | version
    name: str
    detail: str = ""


def _enabled_paks(mods: list[Mod], enabled: set[str]) -> dict[str, dict[str, tuple]]:
    """Map each enabled mod to {pak path inside the mod: (size, modified)}."""
    result: dict[str, dict[str, tuple]] = {}
    for mod in mods:
        if mod.name not in enabled:
            continue
        files: dict[str, tuple] = {}
        for f in mod.files:
            try:
                stat = f.stat()
            except OSError:
                continue
            try:
                rel = f.relative_to(mod.path).as_posix()
            except ValueError:
                rel = f.name
            files[rel] = (stat.st_size, int(stat.st_mtime))
        result[mod.name] = files
    return result


def compare_sets(
    client_mods: list[Mod],
    client_enabled: set[str],
    server_mods: list[Mod],
    server_enabled: set[str],
) -> list[SetIssue]:
    """List the mods that are not the same for the game and the server."""
    client = _enabled_paks(client_mods, client_enabled)
    server = _enabled_paks(server_mods, server_enabled)
    issues: list[SetIssue] = []
    for name in sorted(set(client) - set(server)):
        issues.append(SetIssue("only_client", name))
    for name in sorted(set(server) - set(client)):
        issues.append(SetIssue("only_server", name))
    for name in sorted(set(client) & set(server)):
        a, b = client[name], server[name]
        diffs: list[str] = []
        for rel in sorted(set(a) | set(b)):
            if rel not in a:
                diffs.append(f"{rel}: нет у клиента")
            elif rel not in b:
                diffs.append(f"{rel}: нет у сервера")
            elif a[rel] != b[rel]:
                diffs.append(
                    f"{rel}: разные версии "
                    f"({human_size(a[rel][0])} у клиента, {human_size(b[rel][0])} у сервера)"
                )
        if diffs:
            issues.append(SetIssue("version", name, "; ".join(diffs)))
    return issues


def issues_text(issues: list[SetIssue]) -> str:
    """Make a short readable summary of set differences."""
    only_client = [i.name for i in issues if i.kind == "only_client"]
    only_server = [i.name for i in issues if i.kind == "only_server"]
    lines: list[str] = []
    if only_client:
        lines.append("Только у клиента: " + ", ".join(only_client))
    if only_server:
        lines.append("Только у сервера: " + ", ".join(only_server))
    for issue in issues:
        if issue.kind == "version":
            lines.append(f"Другая версия — {issue.name}: {issue.detail}")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Command lines
# --------------------------------------------------------------------------
def client_command(root: Path, battleye: bool, extra: str = "") -> list[str]:
    exe = root / CLIENT_EXE
    args = [str(exe)]
    if not battleye:
        args.append("-nobattleye")
    args.extend(extra.split())
    return args


def server_command(
    root: Path, battleye: bool, port: int, max_players: int, extra: str = ""
) -> list[str]:
    exe = root / SERVER_EXE
    args = [str(exe), "-log", f"-port={int(port)}", f"-MaxPlayers={int(max_players)}"]
    if not battleye:
        args.append("-nobattleye")
    args.extend(extra.split())
    return args


def launch(args: list[str], workdir: Path) -> None:
    if not Path(args[0]).exists():
        raise FileNotFoundError(f"Не найден файл: {args[0]}")
    kwargs = {"cwd": str(workdir)}
    if os.name == "nt":
        kwargs["creationflags"] = 0x00000008  # DETACHED_PROCESS
    subprocess.Popen(args, **kwargs)


# --------------------------------------------------------------------------
# Оформление окна
# --------------------------------------------------------------------------
BG = "#12161a"  # фон окна
PANEL = "#1b2127"  # панель заголовка
PANEL_2 = "#232b33"  # поля, кнопки, список
ROW = "#1e252b"  # каждая вторая строка списка
BORDER = "#333d47"
FG = "#e8edf2"  # основной текст
MUTED = "#93a1b0"  # подписи
ACCENT = "#f0a02a"  # оранжевый акцент SCUM
ACCENT_HOVER = "#ffb955"
ACCENT_PRESS = "#cc8418"
ACCENT_TEXT = "#14181c"
OK_GREEN = "#5ccf7a"
WARN_ORANGE = "#ffb020"

UI_FONT = ("Segoe UI", 10)
MONO_FONT = ("Consolas", 9)


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------
def human_size(num: int) -> str:
    size = float(num)
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if size < 1024 or unit == "ГБ":
            return f"{size:.0f} {unit}" if unit == "Б" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} ГБ"


class LauncherApp:  # pragma: no cover - needs a display
    def __init__(self, root, config: Config, data_dir: Path | None = None) -> None:
        import tkinter as tk
        from tkinter import messagebox, ttk

        self.tk = tk
        self.ttk = ttk
        self.messagebox = messagebox
        self.cfg = config
        self.window = root
        self.root = root
        self.mods: dict[str, list[Mod]] = {"client": [], "server": []}
        self.enabled: dict[str, set[str]] = {
            "client": set(config.data.get("enabled_client") or []),
            "server": set(config.data.get("enabled_server") or []),
        }

        root.title(f"{APP_NAME} {APP_VERSION}")
        root.geometry("980x700")
        root.minsize(880, 620)
        try:
            root.configure(bg=BG)
        except tk.TclError:
            pass

        self._setup_style()
        self._build_header()

        self.notebook = ttk.Notebook(root)
        self.notebook.pack(fill="both", expand=True, padx=14, pady=(12, 0))

        self.views: dict[str, dict] = {}
        self._build_profile_tab("client", "Клиент (игра)")
        self._build_profile_tab("server", "Сервер")
        self._build_settings_tab()

        log_frame = ttk.LabelFrame(root, text="Сообщения")
        log_frame.pack(fill="both", padx=14, pady=(8, 12))
        self.log = tk.Text(
            log_frame,
            height=6,
            wrap="word",
            state="disabled",
            bg=PANEL_2,
            fg=FG,
            insertbackground=FG,
            selectbackground=BORDER,
            relief="flat",
            borderwidth=0,
            highlightthickness=0,
            font=MONO_FONT,
            padx=8,
            pady=6,
        )
        self.log.pack(fill="both", expand=True, padx=8, pady=8)

        self._autodetect(silent=True)
        self.refresh("client")
        self.refresh("server")

    # -- оформление ------------------------------------------------------
    def _setup_style(self) -> None:
        ttk = self.ttk
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except self.tk.TclError:
            pass

        base = (UI_FONT[0], UI_FONT[1])
        bold = (UI_FONT[0], UI_FONT[1], "bold")
        small = (UI_FONT[0], UI_FONT[1] - 1)

        try:
            style.configure(".", background=BG, foreground=FG, font=base)
            style.configure("TFrame", background=BG)
            style.configure("TLabel", background=BG, foreground=FG)
            style.configure("Header.TLabel", background=BG, foreground=FG, font=(UI_FONT[0], 17, "bold"))
            style.configure("Sub.TLabel", background=BG, foreground=MUTED, font=small)
            style.configure("Hint.TLabel", background=BG, foreground=MUTED, font=small)
            style.configure("Warn.TLabel", background=BG, foreground=WARN_ORANGE, font=small)
            style.configure("Ok.TLabel", background=BG, foreground=OK_GREEN, font=small)

            style.configure(
                "TButton",
                background=PANEL_2,
                foreground=FG,
                font=base,
                padding=(12, 6),
                borderwidth=0,
                relief="flat",
                focusthickness=0,
            )
            style.map(
                "TButton",
                background=[("pressed", "#41505d"), ("active", "#33404b"), ("disabled", PANEL)],
                foreground=[("disabled", MUTED)],
                lightcolor=[("pressed", "#41505d"), ("active", "#33404b")],
                darkcolor=[("pressed", "#41505d"), ("active", "#33404b")],
            )
            style.configure(
                "Accent.TButton",
                background=ACCENT,
                foreground=ACCENT_TEXT,
                font=bold,
                padding=(20, 9),
            )
            style.map(
                "Accent.TButton",
                background=[("pressed", ACCENT_PRESS), ("active", ACCENT_HOVER)],
                foreground=[("disabled", "#6b6255")],
                lightcolor=[("pressed", ACCENT_PRESS), ("active", ACCENT_HOVER)],
                darkcolor=[("pressed", ACCENT_PRESS), ("active", ACCENT_HOVER)],
            )

            style.configure("TNotebook", background=BG, borderwidth=0, tabmargins=(0, 6, 0, 0))
            style.configure(
                "TNotebook.Tab",
                background=PANEL,
                foreground=MUTED,
                font=base,
                padding=(20, 9),
                borderwidth=0,
            )
            style.map(
                "TNotebook.Tab",
                background=[("selected", PANEL_2), ("active", "#2a333c")],
                foreground=[("selected", ACCENT)],
                lightcolor=[("selected", PANEL_2)],
                darkcolor=[("selected", PANEL_2)],
            )

            style.configure(
                "TLabelframe",
                background=BG,
                bordercolor=BORDER,
                borderwidth=1,
                relief="solid",
                padding=2,
            )
            style.configure("TLabelframe.Label", background=BG, foreground=ACCENT, font=bold)

            style.configure(
                "Treeview",
                background=PANEL_2,
                fieldbackground=PANEL_2,
                foreground=FG,
                rowheight=26,
                borderwidth=0,
                font=base,
            )
            style.map(
                "Treeview",
                background=[("selected", "#33404b")],
                foreground=[("selected", FG)],
            )
            style.configure(
                "Treeview.Heading",
                background=PANEL,
                foreground=MUTED,
                font=bold,
                relief="flat",
                padding=(6, 6),
            )
            style.map("Treeview.Heading", background=[("active", "#2a333c")])

            style.configure(
                "TEntry",
                fieldbackground=PANEL_2,
                foreground=FG,
                insertcolor=FG,
                bordercolor=BORDER,
                padding=(6, 5),
            )
            style.map("TEntry", bordercolor=[("focus", ACCENT)])

            style.configure(
                "TCombobox",
                fieldbackground=PANEL_2,
                background=PANEL_2,
                foreground=FG,
                arrowcolor=ACCENT,
                bordercolor=BORDER,
                padding=(6, 5),
            )
            style.map(
                "TCombobox",
                fieldbackground=[("readonly", PANEL_2), ("!disabled", PANEL_2)],
                foreground=[("readonly", FG)],
                selectbackground=[("readonly", PANEL_2)],
                selectforeground=[("readonly", FG)],
                bordercolor=[("focus", ACCENT)],
            )

            style.configure("TCheckbutton", background=BG, foreground=FG, font=base)
            style.map(
                "TCheckbutton",
                background=[("active", BG)],
                indicatorcolor=[("selected", ACCENT), ("!selected", PANEL_2)],
                foreground=[("disabled", MUTED)],
            )

            style.configure(
                "Horizontal.TProgressbar",
                troughcolor=PANEL_2,
                background=ACCENT,
                bordercolor=PANEL_2,
                lightcolor=ACCENT,
                darkcolor=ACCENT,
                thickness=8,
            )
            style.configure(
                "Vertical.TScrollbar",
                background=BORDER,
                troughcolor=BG,
                bordercolor=BG,
                arrowcolor=MUTED,
                borderwidth=0,
            )
            style.map("Vertical.TScrollbar", background=[("active", "#46545f")])
        except self.tk.TclError:
            pass

    def _paint_window(self, win) -> None:
        try:
            win.configure(bg=BG)
        except self.tk.TclError:
            pass

    def _build_header(self) -> None:
        tk = self.tk
        head = tk.Frame(self.window, bg=BG)
        head.pack(fill="x", padx=14, pady=(12, 0))
        left = tk.Frame(head, bg=BG)
        left.pack(side="left")
        tk.Label(
            left,
            text=APP_NAME,
            bg=BG,
            fg=FG,
            font=(UI_FONT[0], 17, "bold"),
        ).pack(anchor="w")
        tk.Label(
            left,
            text="Моды для игры и сервера — один набор на запуск",
            bg=BG,
            fg=MUTED,
            font=(UI_FONT[0], 9),
        ).pack(anchor="w")
        tk.Label(
            head,
            text=f" версия {APP_VERSION} ",
            bg=PANEL_2,
            fg=ACCENT,
            font=(UI_FONT[0], 9, "bold"),
            padx=6,
            pady=3,
        ).pack(side="right")
        tk.Frame(self.window, bg=ACCENT, height=2).pack(fill="x", padx=14, pady=(10, 0))

    # -- helpers ---------------------------------------------------------
    def write_log(self, text: str) -> None:
        self.log.configure(state="normal")
        self.log.insert("end", text.rstrip() + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def root_path(self, kind: str) -> Path | None:
        raw = (self.cfg.data.get(f"{kind}_root") or "").strip()
        if not raw:
            return None
        return Path(raw)

    def _center(self, win) -> None:
        win.update_idletasks()
        width, height = win.winfo_width(), win.winfo_height()
        x = (win.winfo_screenwidth() - width) // 2
        y = (win.winfo_screenheight() - height) // 3
        win.geometry(f"+{max(x, 0)}+{max(y, 0)}")

    # -- tabs ------------------------------------------------------------
    def _build_profile_tab(self, kind: str, title: str) -> None:
        tk, ttk = self.tk, self.ttk
        frame = ttk.Frame(self.notebook, padding=12)
        self.notebook.add(frame, text=title)

        path_row = ttk.Frame(frame)
        path_row.pack(fill="x")
        ttk.Label(path_row, text="Папка игры:").pack(side="left")
        path_var = tk.StringVar(value=self.cfg.data.get(f"{kind}_root") or "")
        entry = ttk.Entry(path_row, textvariable=path_var)
        entry.pack(side="left", fill="x", expand=True, padx=6)
        ttk.Button(path_row, text="Обзор", command=lambda: self._browse(kind)).pack(side="left")
        ttk.Button(path_row, text="Найти", command=lambda: self._autodetect(kind)).pack(
            side="left", padx=(6, 0)
        )

        status = ttk.Label(frame, text="", style="Hint.TLabel")
        status.pack(anchor="w", pady=(6, 0))

        profile_row = ttk.Frame(frame)
        profile_row.pack(fill="x", pady=(8, 0))
        ttk.Label(profile_row, text="Профиль:").pack(side="left")
        profile_names = list(ensure_profiles(self.cfg.data))
        default_profile = self.cfg.data.get("last_profile") or (profile_names[0] if profile_names else "")
        profile_var = tk.StringVar(value=default_profile)
        combo = ttk.Combobox(
            profile_row,
            textvariable=profile_var,
            values=profile_names,
            state="readonly",
            width=22,
        )
        combo.pack(side="left", padx=6)
        combo.bind("<<ComboboxSelected>>", lambda _e, k=kind: self._apply_profile(k))
        ttk.Button(
            profile_row, text="Сохранить набор в профиль", command=lambda: self._save_profile(kind)
        ).pack(side="left")
        ttk.Button(profile_row, text="Новый…", command=lambda: self._new_profile(kind)).pack(
            side="left", padx=6
        )
        ttk.Button(
            profile_row, text="Удалить", command=lambda: self._delete_profile(kind)
        ).pack(side="left")

        list_frame = ttk.LabelFrame(frame, text="Моды в библиотеке лаунчера")
        list_frame.pack(fill="both", expand=True, pady=(10, 0))

        columns = ("on", "files", "size")
        tree = ttk.Treeview(list_frame, columns=columns, show="tree headings", height=9)
        tree.heading("#0", text="Мод")
        tree.heading("on", text="Вкл")
        tree.heading("files", text="Файлы")
        tree.heading("size", text="Размер")
        tree.column("#0", width=380, stretch=True)
        tree.column("on", width=55, anchor="center", stretch=False)
        tree.column("files", width=85, anchor="center", stretch=False)
        tree.column("size", width=90, anchor="e", stretch=False)
        tree.tag_configure("even", background=ROW)
        tree.tag_configure("odd", background=PANEL_2)
        tree.pack(side="left", fill="both", expand=True, padx=(6, 0), pady=6)

        scroll = ttk.Scrollbar(list_frame, orient="vertical", command=tree.yview)
        scroll.pack(side="left", fill="y", pady=6)
        tree.configure(yscrollcommand=scroll.set)
        tree.bind("<Button-1>", lambda event, k=kind: self._on_click(event, k))
        tree.bind("<space>", lambda event, k=kind: self._toggle_selected(k))

        buttons = ttk.Frame(frame)
        buttons.pack(fill="x", pady=(10, 0))
        ttk.Button(
            buttons, text="Добавить .pak…", command=lambda: self._add_pak(kind)
        ).pack(side="left")
        ttk.Button(
            buttons, text="Скачать по ссылке…", command=lambda: self._download_dialog(kind)
        ).pack(side="left", padx=(6, 0))
        ttk.Button(
            buttons, text="Ссылка для обновления…", command=lambda: self._set_mod_link(kind)
        ).pack(side="left", padx=(6, 0))
        ttk.Button(
            buttons, text="Открыть папку библиотеки", command=lambda: self._open_library(kind)
        ).pack(side="left", padx=6)
        ttk.Button(
            buttons, text="Удалить из библиотеки", command=lambda: self._delete_mod(kind)
        ).pack(side="left", padx=(6, 0))

        actions = ttk.Frame(frame)
        actions.pack(fill="x", pady=(6, 0))
        ttk.Button(
            actions,
            text="Проверить обновления модов",
            command=lambda: self._updates_dialog(kind),
        ).pack(side="right")
        ttk.Button(actions, text="Применить моды", command=lambda: self._apply(kind)).pack(
            side="right", padx=(0, 6)
        )

        # Start row.
        start = ttk.LabelFrame(frame, text="Запуск")
        start.pack(fill="x", pady=(10, 0))

        be_var = tk.BooleanVar(value=bool(self.cfg.data.get(f"battleye_{kind}")))
        be_check = ttk.Checkbutton(
            start,
            text="BattlEye (античит)",
            variable=be_var,
            command=lambda: self._save_battleye(kind, be_var.get()),
        )
        be_check.pack(side="left", padx=(6, 12), pady=8)

        port_var = tk.StringVar(value=str(self.cfg.data.get("port", 7777)))
        players_var = tk.StringVar(value=str(self.cfg.data.get("max_players", 64)))
        if kind == "server":
            ttk.Label(start, text="Порт:").pack(side="left")
            port_entry = ttk.Entry(start, textvariable=port_var, width=7)
            port_entry.pack(side="left", padx=(4, 10))
            ttk.Label(start, text="Игроков:").pack(side="left")
            players_entry = ttk.Entry(start, textvariable=players_var, width=5)
            players_entry.pack(side="left", padx=(4, 10))

        launch_btn = ttk.Button(
            start,
            text="▶  Запустить игру" if kind == "client" else "▶  Запустить сервер",
            style="Accent.TButton",
            command=lambda: self._launch(kind),
        )
        launch_btn.pack(side="right", padx=8, pady=8)

        pause_var = tk.BooleanVar(value=False)
        if kind == "server":
            ttk.Checkbutton(
                start, text="Пауза перед закрытием", variable=pause_var
            ).pack(side="right", padx=6)

        self.views[kind] = {
            "path_var": path_var,
            "status": status,
            "tree": tree,
            "profile": profile_var,
            "combo": combo,
            "battleye": be_var,
            "port": port_var,
            "players": players_var,
            "pause": pause_var,
            "frame": frame,
        }
        path_var.trace_add("write", lambda *_: self._on_path_change(kind))

    def _build_settings_tab(self) -> None:
        tk, ttk = self.tk, self.ttk
        frame = ttk.Frame(self.notebook, padding=12)
        self.notebook.add(frame, text="Прочее")

        profiles_frame = ttk.LabelFrame(frame, text="Профили модов")
        profiles_frame.pack(fill="x")
        ttk.Label(
            profiles_frame,
            text=(
                "Профиль — это сохранённый набор модов: свой для игры и свой для сервера.\n"
                "Выберите профиль и нажмите кнопку: оба набора включатся сразу."
            ),
            justify="left",
            style="Hint.TLabel",
        ).pack(anchor="w", padx=8, pady=(8, 6))
        profile_row = ttk.Frame(profiles_frame)
        profile_row.pack(fill="x", padx=8, pady=(0, 8))
        names = self._profile_names()
        self.settings_profile = tk.StringVar(
            value=self.cfg.data.get("last_profile") or (names[0] if names else "")
        )
        self.settings_combo = ttk.Combobox(
            profile_row,
            textvariable=self.settings_profile,
            values=names,
            state="readonly",
            width=22,
        )
        self.settings_combo.pack(side="left")
        ttk.Button(
            profile_row, text="Включить для игры и сервера", command=self._apply_profile_both
        ).pack(side="left", padx=8)

        info = ttk.LabelFrame(frame, text="Как это работает")
        info.pack(fill="x", pady=(10, 0))
        text = (
            "1. Положите .pak файлы в библиотеку лаунчера (или нажмите «Добавить .pak…»).\n"
            "2. Включите нужные моды галочкой и нажмите «Применить моды».\n"
            "3. Нажмите «Запустить». Лаунчер сам запустит игру без BattlEye —\n"
            "   только так SCUM загружает моды, которые не подписаны разработчиком."
        )
        ttk.Label(info, text=text, justify="left", style="Hint.TLabel").pack(
            anchor="w", padx=8, pady=8
        )

        warn = ttk.LabelFrame(frame, text="Важно")
        warn.pack(fill="x", pady=(10, 0))
        warn_text = (
            "• С модами нельзя заходить на официальные и защищённые серверы: игра\n"
            "  запущена без античита. За это можно получить бан.\n"
            "• Мод должен стоять и на сервере, и у всех игроков, иначе часть\n"
            "  изменений не работает.\n"
            "• После обновления SCUM моды надо проверять заново."
        )
        ttk.Label(warn, text=warn_text, justify="left", style="Warn.TLabel").pack(
            anchor="w", padx=8, pady=8
        )

        check_frame = ttk.LabelFrame(frame, text="Проверка перед запуском")
        check_frame.pack(fill="x", pady=(10, 0))
        check_var = tk.BooleanVar(value=bool(self.cfg.data.get("check_sets", True)))
        ttk.Checkbutton(
            check_frame,
            text="Предупреждать, если наборы модов игры и сервера расходятся",
            variable=check_var,
            command=lambda: self._set_config("check_sets", bool(check_var.get())),
        ).pack(anchor="w", padx=8, pady=6)

        extra = ttk.LabelFrame(frame, text="Свои параметры запуска")
        extra.pack(fill="x", pady=(10, 0))
        row1 = ttk.Frame(extra)
        row1.pack(fill="x", padx=8, pady=6)
        ttk.Label(row1, text="Клиент:").pack(side="left")
        cvar = tk.StringVar(value=self.cfg.data.get("extra_client_args", ""))
        ttk.Entry(row1, textvariable=cvar).pack(side="left", fill="x", expand=True, padx=6)
        row2 = ttk.Frame(extra)
        row2.pack(fill="x", padx=8, pady=(0, 8))
        ttk.Label(row2, text="Сервер:").pack(side="left")
        svar = tk.StringVar(value=self.cfg.data.get("extra_server_args", ""))
        ttk.Entry(row2, textvariable=svar).pack(side="left", fill="x", expand=True, padx=6)
        for var, key in ((cvar, "extra_client_args"), (svar, "extra_server_args")):
            var.trace_add(
                "write", lambda *_a, v=var, k=key: self._set_config(k, v.get())
            )

        paths = ttk.LabelFrame(frame, text="Папки лаунчера")
        paths.pack(fill="x", pady=(10, 0))
        ttk.Label(
            paths,
            text=f"Настройки и библиотека модов: {self.cfg.data_dir}",
            style="Hint.TLabel",
        ).pack(anchor="w", padx=8, pady=6)
        ttk.Button(
            paths, text="Открыть папку модов", command=self._open_data_dir
        ).pack(anchor="w", padx=8, pady=(0, 8))

    # -- actions ---------------------------------------------------------
    def _set_config(self, key: str, value) -> None:
        self.cfg.data[key] = value
        self.cfg.save()

    def _save_battleye(self, kind: str, value: bool) -> None:
        self._set_config(f"battleye_{kind}", bool(value))
        self.refresh(kind)

    def _on_path_change(self, kind: str) -> None:
        self._set_config(f"{kind}_root", self.views[kind]["path_var"].get())
        self._update_status(kind)

    def _browse(self, kind: str) -> None:
        from tkinter import filedialog

        chosen = filedialog.askdirectory(title="Выберите папку игры")
        if chosen:
            self.views[kind]["path_var"].set(chosen)
            self.refresh(kind)

    def _autodetect(self, kind: str | None = None, silent: bool = False) -> None:
        kinds = [kind] if kind else ["client", "server"]
        for k in kinds:
            found = find_client_root() if k == "client" else find_server_root()
            if found:
                self.views[k]["path_var"].set(str(found))
                if not silent:
                    self.write_log(f"Найдено: {found}")
            elif not silent:
                self.write_log(
                    "Не удалось найти автоматически. Укажите папку вручную."
                )
        if not silent:
            self.refresh("client")
            self.refresh("server")

    def _open_library(self, kind: str) -> None:
        path = self.cfg.library_dir(kind)
        path.mkdir(parents=True, exist_ok=True)
        self._open_folder(path)

    def _open_data_dir(self) -> None:
        self._open_folder(self.cfg.data_dir)

    def _open_folder(self, path: Path) -> None:
        try:
            if os.name == "nt":
                os.startfile(str(path))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(path)])
            else:
                subprocess.Popen(["xdg-open", str(path)])
        except Exception as exc:
            self.write_log(f"Не удалось открыть папку: {exc}")

    def _add_pak(self, kind: str) -> None:
        from tkinter import filedialog

        files = filedialog.askopenfilenames(
            title="Выберите файлы мода",
            filetypes=[("Pak файлы", "*.pak"), ("Все файлы", "*.*")],
        )
        library = self.cfg.library_dir(kind)
        library.mkdir(parents=True, exist_ok=True)
        added = 0
        for item in files:
            src = Path(item)
            dst = library / src.name
            try:
                if src.parent.resolve() == library.resolve():
                    added += 1
                    continue
                shutil.copy2(src, dst)
                added += 1
            except OSError as exc:
                self.write_log(f"Ошибка копирования {src.name}: {exc}")
        if added:
            self.write_log(f"Добавлено файлов: {added}")
        self.refresh(kind)

    def _download_dialog(self, kind: str) -> None:
        tk, ttk = self.tk, self.ttk
        win = tk.Toplevel(self.root)
        win.title("Скачать мод по ссылке")
        win.geometry("640x300")
        win.transient(self.root)
        self._paint_window(win)

        frame = ttk.Frame(win, padding=12)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="Прямая ссылка на файл .pak:").pack(anchor="w")
        url_var = tk.StringVar()
        entry = ttk.Entry(frame, textvariable=url_var)
        entry.pack(fill="x", pady=(4, 0))
        entry.focus_set()
        ttk.Label(
            frame,
            text=(
                "Нужна ссылка, которая сразу отдаёт файл .pak (например, с файлообменника).\n"
                "Ссылка на страницу скачивания не подойдёт. Файл попадает в библиотеку модов."
            ),
            justify="left",
            style="Hint.TLabel",
        ).pack(anchor="w", pady=(6, 0))
        status = ttk.Label(frame, text="")
        status.pack(anchor="w", pady=(8, 0))
        bar = ttk.Progressbar(frame, mode="determinate", maximum=100)
        bar.pack(fill="x", pady=(4, 8))

        buttons = ttk.Frame(frame)
        buttons.pack(fill="x")
        state: dict = {"text": "", "done": False, "error": "", "path": None, "percent": 0}

        dl_btn = ttk.Button(buttons, text="Скачать")  # command set below
        dl_btn.pack(side="left")
        ttk.Button(buttons, text="Отмена", command=win.destroy).pack(side="right")

        def poll() -> None:
            if state["text"]:
                status.configure(text=state["text"])
            if state["percent"]:
                bar.configure(value=state["percent"])
            if not state["done"]:
                win.after(150, poll)
                return
            if state["error"]:
                status.configure(text="Не удалось скачать.")
                self.write_log(f"Ошибка загрузки: {state['error']}")
                self.messagebox.showerror(
                    APP_NAME, f"Не удалось скачать:\n{state['error']}"
                )
                dl_btn.configure(state="normal")
                return
            path = Path(state["path"])
            bar.configure(value=100)
            status.configure(text=f"Готово: {path.name}")
            self.write_log(f"Скачано: {path}")
            source_info: dict | None = None
            with suppress(Exception):
                source_info = remote_file_info(state["url"])
            self._record_source(kind, path.stem, state["url"], source_info)
            self.enabled[kind].add(path.stem)
            self._save_enabled(kind)
            self.refresh(kind)
            self.write_log(f"Мод «{path.stem}» добавлен и включён.")
            win.after(700, win.destroy)

        def start() -> None:
            url = url_var.get().strip()
            if not url:
                self.messagebox.showwarning(APP_NAME, "Вставьте ссылку на файл .pak.")
                return
            try:
                mod_name_from_url(url)
            except ValueError as exc:
                self.messagebox.showerror(APP_NAME, str(exc))
                return
            dl_btn.configure(state="disabled")
            state.update(
                {
                    "text": "Скачивание…",
                    "done": False,
                    "error": "",
                    "percent": 0,
                    "url": url,
                }
            )
            status.configure(text="Скачивание…")

            def report(got: int, total: int) -> None:
                if total:
                    state["text"] = f"Скачано {human_size(got)} из {human_size(total)}"
                    state["percent"] = int(got * 100 / total)
                else:
                    state["text"] = f"Скачано {human_size(got)}"

            def worker() -> None:
                try:
                    state["path"] = download_mod(
                        url, self.cfg.library_dir(kind), report
                    )
                except Exception as exc:  # network, HTTP, disk
                    state["error"] = str(exc)
                state["done"] = True

            threading.Thread(target=worker, daemon=True).start()
            poll()

        dl_btn.configure(command=start)
        entry.bind("<Return>", lambda _event: start())

    # -- update check ----------------------------------------------------
    def _record_source(
        self, kind: str, name: str, url: str, info: dict | None = None
    ) -> None:
        info = info or {}
        sources = ensure_sources(self.cfg.data)
        sources[kind][name] = {
            "url": url.strip(),
            "size": int(info.get("size") or 0),
            "last_modified": str(info.get("last_modified") or ""),
            "etag": str(info.get("etag") or ""),
            "checked": int(time.time()),
        }
        self.cfg.save()

    def _set_text(self, widget, content: str) -> None:
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", content)
        widget.configure(state="disabled")

    def _set_mod_link(self, kind: str) -> None:
        from tkinter import simpledialog

        name = self._selected_mod(kind)
        if not name:
            self.messagebox.showinfo(APP_NAME, "Сначала выберите мод в списке.")
            return
        sources = ensure_sources(self.cfg.data)
        current = (sources[kind].get(name) or {}).get("url", "")
        url = simpledialog.askstring(
            "Ссылка для обновления",
            f"Прямая ссылка на .pak для мода «{name}»:",
            initialvalue=current,
            parent=self.root,
        )
        if not url or not url.strip():
            return
        url = url.strip()
        try:
            link_name = mod_name_from_url(url)
        except ValueError as exc:
            self.messagebox.showerror(APP_NAME, str(exc))
            return
        local = next((m for m in self.mods[kind] if m.name == name), None)
        local_name = local.files[0].name if local and local.files else ""
        if local_name and link_name != local_name:
            if not self.messagebox.askyesno(
                "Имена файлов разные",
                f"По ссылке файл «{link_name}», а у вас «{local_name}».\n"
                "При обновлении в библиотеке будет два файла.\n\nСохранить ссылку?",
            ):
                return
        self._record_source(kind, name, url)
        self.write_log(f"Ссылка для мода «{name}» сохранена.")

    def _updates_dialog(self, kind: str) -> None:
        tk, ttk = self.tk, self.ttk
        win = tk.Toplevel(self.root)
        win.title("Обновления модов")
        win.geometry("720x480")
        win.transient(self.root)
        self._paint_window(win)

        frame = ttk.Frame(win, padding=12)
        frame.pack(fill="both", expand=True)
        status = ttk.Label(frame, text="Проверяю ссылки…")
        status.pack(anchor="w")
        body = tk.Text(
            frame,
            height=14,
            wrap="word",
            state="disabled",
            bg=PANEL_2,
            fg=FG,
            insertbackground=FG,
            selectbackground=BORDER,
            relief="flat",
            borderwidth=0,
            highlightthickness=0,
            font=MONO_FONT,
            padx=8,
            pady=6,
        )
        body.pack(fill="both", expand=True, pady=(8, 6))
        bar = ttk.Progressbar(frame, mode="determinate", maximum=100)
        bar.pack(fill="x")
        buttons = ttk.Frame(frame)
        buttons.pack(fill="x", pady=(8, 0))
        download_btn = ttk.Button(buttons, text="Скачать обновления")
        download_btn.pack(side="left")
        download_btn.configure(state="disabled")
        ttk.Button(buttons, text="Закрыть", command=win.destroy).pack(side="right")

        sources = ensure_sources(self.cfg.data)[kind]
        pending = [(mod, sources[mod.name]) for mod in self.mods[kind] if mod.name in sources]
        without_link = [mod.name for mod in self.mods[kind] if mod.name not in sources]
        state: dict = {
            "results": [],
            "check_done": False,
            "progress": 0,
            "downloaded": [],
            "failed": [],
            "download_done": False,
            "updates": [],
        }

        def render() -> None:
            lines = []
            for item in state["results"]:
                if item.status == "new":
                    lines.append(
                        f"[новая версия] {item.name} — {item.message}"
                        f" ({human_size(item.local_size)} → {human_size(item.remote_size)})"
                    )
                elif item.status == "same":
                    lines.append(f"[актуально]   {item.name} — обновлений нет")
                elif item.status == "unknown":
                    lines.append(
                        f"[не ясно]     {item.name} — {item.message}.\n"
                        f"              Сравните вручную: {item.url}"
                    )
                else:
                    lines.append(f"[ошибка]      {item.name} — {item.message}")
            if without_link:
                lines.append("")
                lines.append(
                    "Без ссылки (проверить нельзя): " + ", ".join(without_link)
                )
                lines.append(
                    "Выберите такой мод в списке и нажмите «Ссылка для обновления…»."
                )
            if not lines:
                lines.append("Модов со ссылкой нет.")
            self._set_text(body, "\n".join(lines))

        def poll_check() -> None:
            bar.configure(value=state["progress"])
            if not state["check_done"]:
                win.after(200, poll_check)
                return
            render()
            state["updates"] = [r for r in state["results"] if r.status == "new"]
            status.configure(
                text=(
                    f"Проверено модов: {len(state['results'])}. "
                    f"Есть обновления: {len(state['updates'])}."
                )
            )
            bar.configure(value=100)
            if state["updates"]:
                download_btn.configure(state="normal")

        def start_check() -> None:
            if not pending:
                state["check_done"] = True
                status.configure(text="Модов со ссылкой нет.")
                render()
                return

            def worker() -> None:
                results = []
                for index, (mod, info) in enumerate(pending):
                    local = mod.files[0] if mod.files else None
                    results.append(
                        check_mod_update(
                            info.get("url", ""), local, info, name=mod.name
                        )
                    )
                    state["progress"] = int((index + 1) * 100 / len(pending))
                state["results"] = results
                state["check_done"] = True

            threading.Thread(target=worker, daemon=True).start()
            poll_check()

        def poll_download() -> None:
            total = len(state["updates"]) or 1
            bar.configure(value=int(len(state["downloaded"]) * 100 / total))
            status.configure(
                text=f"Скачано обновлений: {len(state['downloaded'])} из {len(state['updates'])}…"
            )
            if not state["download_done"]:
                win.after(200, poll_download)
                return
            touched = set()
            for name, url, info in state["downloaded"]:
                self._record_source(kind, name, url, info)
                touched.add(name)
                self.write_log(f"Обновлён мод «{name}».")
            for line in state["failed"]:
                self.write_log(f"Ошибка обновления: {line}")
            self.refresh(kind)
            if self.enabled[kind] & touched:
                self._apply(kind)
            status.configure(
                text=(
                    f"Готово. Обновлено: {len(state['downloaded'])}. "
                    f"Ошибок: {len(state['failed'])}."
                )
            )
            bar.configure(value=100)
            if state["failed"]:
                download_btn.configure(state="normal")

        def start_download() -> None:
            updates = list(state["updates"])
            if not updates:
                return
            download_btn.configure(state="disabled")
            state.update({"downloaded": [], "failed": [], "download_done": False})

            def worker() -> None:
                for item in updates:
                    try:
                        download_mod(item.url, self.cfg.library_dir(kind))
                        state["downloaded"].append(
                            (
                                item.name,
                                item.url,
                                {
                                    "size": item.remote_size,
                                    "last_modified": item.remote_modified,
                                    "etag": item.etag,
                                },
                            )
                        )
                    except Exception as exc:
                        state["failed"].append(f"{item.name}: {exc}")
                state["download_done"] = True

            threading.Thread(target=worker, daemon=True).start()
            poll_download()

        download_btn.configure(command=start_download)
        start_check()

    def _selected_mod(self, kind: str) -> str | None:
        tree = self.views[kind]["tree"]
        selection = tree.selection()
        if not selection:
            return None
        return str(tree.item(selection[0], "text"))

    def _delete_mod(self, kind: str) -> None:
        name = self._selected_mod(kind)
        if not name:
            return
        mod = next((m for m in self.mods[kind] if m.name == name), None)
        if not mod:
            return
        if not self.messagebox.askyesno("Удалить мод", f"Удалить «{name}» из библиотеки?"):
            return
        try:
            if mod.path.is_dir():
                shutil.rmtree(mod.path)
            else:
                mod.path.unlink()
        except OSError as exc:
            self.write_log(f"Не удалось удалить: {exc}")
        self.enabled[kind].discard(name)
        self._save_enabled(kind)
        sources = ensure_sources(self.cfg.data)
        if sources[kind].pop(name, None) is not None:
            self.cfg.save()
        self.refresh(kind)

    def _on_click(self, event, kind: str) -> None:
        tree = self.views[kind]["tree"]
        if tree.identify_region(event.x, event.y) != "cell":
            return
        if tree.identify_column(event.x) not in ("#1", "#0"):
            return
        item = tree.identify_row(event.y)
        if not item:
            return
        name = str(tree.item(item, "text"))
        if name not in self.enabled[kind]:
            self.enabled[kind].add(name)
        else:
            self.enabled[kind].discard(name)
        self._save_enabled(kind)
        self.refresh(kind)

    def _toggle_selected(self, kind: str) -> None:
        name = self._selected_mod(kind)
        if not name:
            return
        if name in self.enabled[kind]:
            self.enabled[kind].discard(name)
        else:
            self.enabled[kind].add(name)
        self._save_enabled(kind)
        self.refresh(kind)

    def _save_enabled(self, kind: str) -> None:
        self._set_config(f"enabled_{kind}", sorted(self.enabled[kind]))

    # -- profiles --------------------------------------------------------
    def _profile_names(self) -> list[str]:
        return list(ensure_profiles(self.cfg.data))

    def _profile_name(self, kind: str) -> str:
        return str(self.views[kind]["profile"].get() or "").strip()

    def _sync_profile_list(self, name: str | None = None) -> None:
        names = self._profile_names()
        for view in self.views.values():
            combo = view.get("combo")
            if combo is not None:
                combo.configure(values=names)
            current = str(view["profile"].get() or "")
            if name and name in names:
                view["profile"].set(name)
            elif current not in names:
                view["profile"].set(names[0] if names else "")
        combo = getattr(self, "settings_combo", None)
        if combo is not None:
            combo.configure(values=names)
        current = str(self.settings_profile.get() or "")
        if name and name in names:
            self.settings_profile.set(name)
        elif current not in names:
            self.settings_profile.set(names[0] if names else "")

    def _apply_profile(self, kind: str) -> None:
        name = self._profile_name(kind)
        profile = ensure_profiles(self.cfg.data).get(name)
        if not profile:
            return
        wanted = set(profile.get(kind) or [])
        self.enabled[kind] = wanted
        self._save_enabled(kind)
        self._set_config("last_profile", name)
        self.refresh(kind)
        missing = sorted(wanted - {mod.name for mod in self.mods[kind]})
        side = "клиента" if kind == "client" else "сервера"
        text = f"Профиль «{name}» включён для {side}: модов {len(self.enabled[kind])}."
        if missing:
            text += f" Нет в библиотеке: {', '.join(missing)}."
        if not self.cfg.data.get(f"battleye_{kind}"):
            text += " BattlEye выключен, моды загрузятся."
        else:
            text += " BattlEye включён, моды не загрузятся."
        self.write_log(text)
        if self.enabled[kind] and self.root_path(kind) is not None:
            self._apply(kind)

    def _save_profile(self, kind: str) -> None:
        name = self._profile_name(kind)
        if not name:
            self._new_profile(kind)
            return
        profiles = ensure_profiles(self.cfg.data)
        profiles.setdefault(name, {"client": [], "server": []})
        profiles[name][kind] = sorted(self.enabled[kind])
        self.cfg.save()
        self._sync_profile_list()
        self.write_log(
            f"Набор ({len(self.enabled[kind])}) сохранён в профиль «{name}»."
        )

    def _new_profile(self, kind: str) -> None:
        from tkinter import simpledialog

        name = simpledialog.askstring(
            "Новый профиль", "Название профиля:", parent=self.root
        )
        if not name or not name.strip():
            return
        name = name.strip()
        profiles = ensure_profiles(self.cfg.data)
        if name in profiles:
            self.messagebox.showinfo(APP_NAME, f"Профиль «{name}» уже есть.")
            return
        profiles[name] = {"client": [], "server": []}
        profiles[name][kind] = sorted(self.enabled[kind])
        self.cfg.save()
        self._sync_profile_list(name)
        self.write_log(f"Создан профиль «{name}».")

    def _delete_profile(self, kind: str) -> None:
        name = self._profile_name(kind)
        profiles = ensure_profiles(self.cfg.data)
        if not name or name not in profiles:
            return
        if not self.messagebox.askyesno("Удалить профиль", f"Удалить профиль «{name}»?"):
            return
        del profiles[name]
        self.cfg.save()
        self._sync_profile_list()
        self.write_log(f"Профиль «{name}» удалён.")

    def _apply_profile_both(self) -> None:
        name = str(self.settings_profile.get() or "").strip()
        profile = ensure_profiles(self.cfg.data).get(name)
        if not profile:
            return
        for kind in ("client", "server"):
            self.views[kind]["profile"].set(name)
        self.write_log(f"Профиль «{name}» включён для игры и сервера.")
        for kind in ("client", "server"):
            self._apply_profile(kind)

    def refresh(self, kind: str) -> None:
        view = self.views[kind]
        tree = view["tree"]
        self.mods[kind] = scan_library(self.cfg.library_dir(kind))
        names = {m.name for m in self.mods[kind]}
        self.enabled[kind] &= names
        tree.delete(*tree.get_children())
        for index, mod in enumerate(self.mods[kind]):
            total = 0
            for f in mod.files:
                try:
                    total += f.stat().st_size
                except OSError:
                    pass
            on = "☑" if mod.name in self.enabled[kind] else "☐"
            tree.insert(
                "",
                "end",
                text=mod.name,
                values=(on, len(mod.files), human_size(total)),
                tags=("even" if index % 2 else "odd",),
            )
        self._update_status(kind)

    def _update_status(self, kind: str) -> None:
        view = self.views[kind]
        root = self.root_path(kind)
        marker = CLIENT_EXE if kind == "client" else SERVER_EXE
        status: object = view["status"]
        if root is None:
            status.configure(text="Папка игры не выбрана.", style="Warn.TLabel")
            return
        if (root / marker).exists():
            status.configure(text=f"Найдено: {root / marker}", style="Ok.TLabel")
            return
        status.configure(
            text=f"Файл не найден: {root / marker}", style="Warn.TLabel"
        )

    def _apply(self, kind: str) -> bool:
        root = self.root_path(kind)
        if root is None:
            self.messagebox.showwarning(APP_NAME, "Сначала укажите папку игры.")
            return False
        target = root / MODS_SUBDIR
        report = sync_mods(target, self.mods[kind], self.enabled[kind])
        parts = []
        if report["copied"]:
            parts.append(f"скопировано: {len(report['copied'])}")
        if report["removed"]:
            parts.append(f"убрано: {len(report['removed'])}")
        if report["conflicts"]:
            parts.append("конфликты имён: " + ", ".join(report["conflicts"]))
        if report["errors"]:
            parts.append("ошибки: " + "; ".join(report["errors"]))
        summary = ", ".join(parts) if parts else "всё уже на месте"
        self.write_log(f"[{kind}] моды применены в {target} ({summary})")
        return not report["errors"]

    def _launch(self, kind: str) -> None:
        view = self.views[kind]
        root = self.root_path(kind)
        if root is None:
            self.messagebox.showwarning(APP_NAME, "Сначала укажите папку игры.")
            return
        battleye = bool(view["battleye"].get())
        if self.cfg.data.get("check_sets", True):
            issues = compare_sets(
                self.mods["client"],
                self.enabled["client"],
                self.mods["server"],
                self.enabled["server"],
            )
            if issues:
                text = issues_text(issues)
                self.write_log("Наборы модов расходятся:\n" + text)
                if not self.messagebox.askyesno(
                    "Наборы модов расходятся",
                    "Набор модов игры и сервера не совпадает:\n\n"
                    f"{text}\n\n"
                    "Игра может не подключиться к серверу или мод будет работать "
                    "только с одной стороны.\n\nЗапустить всё равно?",
                ):
                    self.notebook.select(self.views[kind]["frame"])
                    return
        if battleye and self.enabled[kind]:
            if not self.messagebox.askyesno(
                "BattlEye включён",
                "BattlEye включён, а моды выбраны.\n"
                "С античитом SCUM не загрузит моды.\n\n"
                "Запустить всё равно?",
            ):
                return
        if not self._apply(kind):
            return
        if kind == "client":
            args = client_command(
                root, battleye, self.cfg.data.get("extra_client_args", "")
            )
        else:
            try:
                port = int(view["port"].get())
                players = int(view["players"].get())
            except ValueError:
                self.messagebox.showerror(APP_NAME, "Порт и число игроков должны быть числами.")
                return
            self._set_config("port", port)
            self._set_config("max_players", players)
            args = server_command(
                root,
                battleye,
                port,
                players,
                self.cfg.data.get("extra_server_args", ""),
            )
        try:
            launch(args, root / "SCUM" / "Binaries" / "Win64")
        except Exception as exc:
            self.messagebox.showerror(APP_NAME, f"Не удалось запустить:\n{exc}")
            self.write_log(f"Ошибка запуска: {exc}")
            return
        self.write_log("Запуск: " + " ".join(args))


def main() -> int:
    import argparse
    import tkinter as tk

    parser = argparse.ArgumentParser(description=APP_NAME)
    parser.add_argument(
        "--data-dir", default=None, help="Где хранить настройки и моды лаунчера"
    )
    args = parser.parse_args()

    data_dir = Path(args.data_dir) if args.data_dir else None
    config = Config(data_dir)
    for kind, finder in (("client", find_client_root), ("server", find_server_root)):
        if not config.data.get(f"{kind}_root"):
            found = finder()
            if found:
                config.data[f"{kind}_root"] = str(found)
    config.save()

    root = tk.Tk()
    LauncherApp(root, config, data_dir)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
