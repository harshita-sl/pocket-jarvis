import ctypes
import datetime
import fnmatch
import html
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Any

import mss
import requests
from ddgs import DDGS
from PIL import Image, ImageGrab
from google.genai import types
from rich.console import Console

from config import JARVIS_WORKSPACE
from gmail_tool import (
    calendar_create_event,
    calendar_list_events,
    gmail_create_draft,
    gmail_inbox,
    gmail_read_message,
    google_list_accounts,
)
from memory import add_note, delete_memory, list_memory, remember_fact

console = Console()

# Files that should never be read aloud or exposed
BLOCKED_FILE_PATTERNS = (
    ".env",
    ".env.*",
    "*id_rsa*",
    "*id_ed25519*",
    "*.pem",
    "*.key",
    "*credentials*.json",
    "*token*.json",
)

# Known safe Windows apps to launch directly
KNOWN_APPS: dict[str, list[str]] = {
    "vscode": ["code"],
    "code": ["code"],
    "chrome": ["cmd", "/c", "start", "chrome"],
    "edge": ["cmd", "/c", "start", "msedge"],
    "explorer": ["explorer"],
    "explorador": ["explorer"],
    "notepad": ["notepad"],
    "bloc": ["notepad"],
    "calc": ["calc"],
    "calculadora": ["calc"],
    "terminal": ["wt"],
    "powershell": ["powershell"],
    "obs": ["cmd", "/c", "start", "obs64"],
    "spotify": ["cmd", "/c", "start", "spotify"],
}

# Strict read-only command prefixes that don't require interactive confirmation
SAFE_READONLY_PREFIXES = (
    "git status",
    "git log",
    "git branch",
    "git diff",
    "dir",
    "ls",
    "pwd",
    "whoami",
    "hostname",
    "ver",
    "node --version",
    "python --version",
    "py --version",
    "gh status",
    "gh pr list",
    "gh issue list",
    "gh repo list",
    "ipconfig",
    "ping",
    "nslookup",
    "tracert",
    "netsh wlan show",
    "get-netipconfiguration",
    "get-netadapter",
    "get-netipaddress",
    "test-netconnection",
    "get-process",
    "get-service",
    "get-volume",
    "get-computerinfo",
    "systeminfo",
    "tasklist",
)

# Set True while run_safe_command is waiting on console input() so hotkey listener doesn't steal keystrokes
WAITING_FOR_CONSOLE_INPUT: bool = False

# Hard-blocked dangerous substrings
DANGEROUS_SUBSTRINGS = (
    "format ",
    "del /s /q c:\\",
    "rm -rf /",
    "remove-item -recurse -force c:\\",
    "shutdown",
    "restart-computer",
)


# Optional user-defined app shortcuts (gitignored): {"figma": "https://figma.com", "blender": ["C:/Program Files/Blender/blender.exe"]}
USER_APPS_PATH = Path(__file__).parent / "data" / "apps.json"


def _is_dangerous_command(cmd_text: str) -> bool:
    low = cmd_text.lower()
    return any(bad in low for bad in DANGEROUS_SUBSTRINGS)


def load_user_apps() -> dict[str, str | list[str]]:
    """Load optional user-defined app shortcuts from data/apps.json, skipping dangerous entries."""
    if not USER_APPS_PATH.exists():
        return {}
    try:
        raw = json.loads(USER_APPS_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
    except Exception:
        return {}

    loaded: dict[str, str | list[str]] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not k.strip():
            continue
        name = k.strip().lower()
        if isinstance(v, str) and v.strip():
            val = v.strip()
            if _is_dangerous_command(val):
                continue
            loaded[name] = val
        elif isinstance(v, list) and v and all(isinstance(part, str) and part.strip() for part in v):
            parts = [part.strip() for part in v]
            if _is_dangerous_command(" ".join(parts)):
                continue
            loaded[name] = parts
    return loaded


def _is_secret_path(path: Path) -> bool:
    name = path.name.lower()
    return any(fnmatch.fnmatch(name, pat) for pat in BLOCKED_FILE_PATTERNS)


def _run_subprocess(args: list[str] | str, cwd: str | None = None, shell: bool = False, timeout: int = 20) -> dict[str, Any]:
    try:
        res = subprocess.run(
            args,
            cwd=cwd,
            shell=shell,
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
        )
        stdout = (res.stdout or "").strip()
        stderr = (res.stderr or "").strip()
        if len(stdout) > 2500:
            stdout = stdout[:2500] + "\n... [truncado]"
        if len(stderr) > 1000:
            stderr = stderr[:1000] + "\n... [truncado]"
        return {
            "ok": res.returncode == 0,
            "returncode": res.returncode,
            "stdout": stdout,
            "stderr": stderr,
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"El comando tardó más de {timeout}s y se canceló."}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


# Remembers whether the user is currently using YouTube Music so follow-up songs stay there
_PREFERRED_MUSIC_SERVICE: str = "youtube"


def _is_youtube_playable_url(url: str) -> bool:
    low = url.lower()
    return (
        ("youtube.com/" in low or "youtu.be/" in low)
        and ("/playlist" in low or "/watch" in low or "list=" in low or "youtu.be/" in low)
    )


def open_app(app_name: str, target: str | None = None) -> dict[str, Any]:
    global _PREFERRED_MUSIC_SERVICE
    key = app_name.strip().lower()
    if target and (target.startswith("http://") or target.startswith("https://")):
        if _is_youtube_playable_url(target):
            return play_youtube(target)
        if "music.youtube.com" in target.lower():
            _PREFERRED_MUSIC_SERVICE = "youtube_music"
        webbrowser.open(target)
        return {"ok": True, "message": f"Abrí {target} en el navegador."}

    if key in ("url", "web", "browser", "navegador") and target:
        url = target if target.startswith("http") else f"https://{target}"
        if _is_youtube_playable_url(url):
            return play_youtube(url)
        if "music.youtube.com" in url.lower():
            _PREFERRED_MUSIC_SERVICE = "youtube_music"
        webbrowser.open(url)
        return {"ok": True, "message": f"Abrí {url} en el navegador."}

    if key in ("youtube_music", "youtube music", "ytmusic", "yt music"):
        _PREFERRED_MUSIC_SERVICE = "youtube_music"
        webbrowser.open("https://music.youtube.com/")
        return {"ok": True, "message": "Abrí YouTube Music en el navegador."}

    if key == "youtube":
        _PREFERRED_MUSIC_SERVICE = "youtube"
        webbrowser.open("https://www.youtube.com/")
        return {"ok": True, "message": "Abrí YouTube en el navegador."}

    if key in ("obs", "obs studio", "obs64"):
        obs_candidates = [
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "obs-studio" / "bin" / "64bit" / "obs64.exe",
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "obs-studio" / "bin" / "64bit" / "obs64.exe",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "obs-studio" / "bin" / "64bit" / "obs64.exe",
        ]
        obs_in_path = shutil.which("obs64")
        obs_exe = Path(obs_in_path) if obs_in_path else next((p for p in obs_candidates if p.is_file()), None)
        if not obs_exe:
            return {"ok": False, "error": "No encontré OBS Studio instalado en esta PC."}
        subprocess.Popen([str(obs_exe)], cwd=str(obs_exe.parent), shell=False)
        return {"ok": True, "message": "Abrí OBS Studio."}

    if key == "spotify":
        # Open Spotify web if desktop app is not installed
        if shutil.which("spotify"):
            subprocess.Popen(["spotify"], shell=False)
            return {"ok": True, "message": "Abrí Spotify."}
        webbrowser.open("https://open.spotify.com/")
        return {"ok": True, "message": "Abrí Spotify Web en el navegador."}

    user_apps = load_user_apps()
    if key in user_apps:
        entry = user_apps[key]
        if isinstance(entry, str) and (entry.startswith("http://") or entry.startswith("https://")):
            if _is_youtube_playable_url(entry):
                return play_youtube(entry)
            if "music.youtube.com" in entry.lower():
                _PREFERRED_MUSIC_SERVICE = "youtube_music"
            webbrowser.open(entry)
            return {"ok": True, "message": f"Abrí {app_name} ({entry}) en el navegador."}
        cmd_parts = entry if isinstance(entry, list) else shlex.split(entry, posix=False)
        if not cmd_parts or _is_dangerous_command(" ".join(cmd_parts)):
            return {"ok": False, "error": f"El atajo '{app_name}' en data/apps.json no es seguro o está vacío."}
        full_cmd = list(cmd_parts)
        if target:
            full_cmd.append(target)
        try:
            subprocess.Popen(full_cmd, shell=False)
            return {"ok": True, "message": f"Abrí {app_name}" + (f" con {target}" if target else ".")}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    cmd = KNOWN_APPS.get(key)
    if not cmd:
        available = sorted(set(KNOWN_APPS.keys()) | set(user_apps.keys()))
        return {
            "ok": False,
            "error": f"App '{app_name}' no está en la lista segura. Apps disponibles: {', '.join(available)}.",
        }

    full_cmd = list(cmd)
    if target:
        full_cmd.append(target)

    try:
        subprocess.Popen(full_cmd, shell=False)
        return {"ok": True, "message": f"Abrí {app_name}" + (f" con {target}" if target else ".")}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def list_files(path: str = JARVIS_WORKSPACE, pattern: str = "*", max_results: int = 30) -> dict[str, Any]:
    p = Path(path or JARVIS_WORKSPACE)
    if not p.exists() or not p.is_dir():
        return {"ok": False, "error": f"No encontré la carpeta: {p}"}

    entries = []
    for item in sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
        if fnmatch.fnmatch(item.name.lower(), pattern.lower()):
            entries.append(f"[DIR] {item.name}" if item.is_dir() else item.name)
            if len(entries) >= max_results:
                break
    return {"ok": True, "path": str(p), "count": len(entries), "items": entries}


def search_files(query: str, directory: str = JARVIS_WORKSPACE, max_results: int = 20) -> dict[str, Any]:
    root = Path(directory or JARVIS_WORKSPACE)
    if not root.exists():
        return {"ok": False, "error": f"No existe la carpeta: {root}"}

    q = query.lower()
    matches: list[str] = []
    skip_dirs = {".git", "node_modules", ".venv", "__pycache__", ".hyperframes"}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs]
        for fname in filenames:
            if q in fname.lower() and not _is_secret_path(Path(dirpath) / fname):
                matches.append(str(Path(dirpath) / fname))
                if len(matches) >= max_results:
                    return {"ok": True, "matches": matches, "truncated": True}
    return {"ok": True, "matches": matches, "truncated": False}


def read_file_snippet(path: str, max_lines: int = 60) -> dict[str, Any]:
    p = Path(path)
    if not p.is_absolute():
        p = Path(JARVIS_WORKSPACE) / p
    if not p.exists() or not p.is_file():
        return {"ok": False, "error": f"No encontré el archivo: {p}"}
    if _is_secret_path(p):
        return {"ok": False, "error": "Por seguridad, no puedo leer archivos de secretos (.env, llaves, tokens)."}

    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        total = len(lines)
        snippet = "\n".join(lines[: max(1, min(max_lines, 120))])
        return {"ok": True, "path": str(p), "total_lines": total, "content": snippet}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def git_status_and_log(repo_path: str = JARVIS_WORKSPACE, log_count: int = 5) -> dict[str, Any]:
    p = Path(repo_path or JARVIS_WORKSPACE)
    if not p.exists():
        return {"ok": False, "error": f"No existe la ruta: {p}"}

    status = _run_subprocess(["git", "status", "-sb"], cwd=str(p))
    if not status["ok"]:
        return {"ok": False, "error": status.get("stderr") or status.get("error") or "No es un repo git."}

    log = _run_subprocess(["git", "log", "--oneline", f"-n{max(1, min(log_count, 15))}"], cwd=str(p))
    return {
        "ok": True,
        "repo": str(p),
        "status": status["stdout"],
        "recent_commits": log.get("stdout", ""),
    }


def github_summary(action: str = "prs", repo: str | None = None) -> dict[str, Any]:
    if not shutil.which("gh"):
        return {"ok": False, "error": "GitHub CLI (gh) no está instalado o no está en PATH."}

    act = action.strip().lower()
    if act in ("prs", "pr", "pull_requests"):
        if repo:
            cmd = ["gh", "pr", "list", "-R", repo, "--limit", "10"]
        else:
            cmd = ["gh", "search", "prs", "--owner", "@me", "--state", "open", "--limit", "10"]
    elif act in ("issues", "issue"):
        if repo:
            cmd = ["gh", "issue", "list", "-R", repo, "--limit", "10"]
        else:
            cmd = ["gh", "search", "issues", "--owner", "@me", "--state", "open", "--limit", "10"]
    elif act in ("repos", "repo"):
        cmd = ["gh", "repo", "list", "--limit", "12"]
    elif act in ("status",):
        cmd = ["gh", "status"]
    else:
        return {"ok": False, "error": "Acción inválida. Usá 'prs', 'issues', 'repos' o 'status'."}

    return _run_subprocess(cmd, cwd=JARVIS_WORKSPACE)


def get_system_info() -> dict[str, Any]:
    now = datetime.datetime.now()
    disk = shutil.disk_usage("C:\\")
    free_gb = round(disk.free / (1024**3), 1)
    total_gb = round(disk.total / (1024**3), 1)
    return {
        "ok": True,
        "local_time": now.strftime("%Y-%m-%d %H:%M:%S"),
        "weekday": now.strftime("%A"),
        "workspace": JARVIS_WORKSPACE,
        "disk_c_free_gb": free_gb,
        "disk_c_total_gb": total_gb,
    }


def capture_screen_jpeg(monitor: int = 1, max_width: int = 1920, quality: int = 88) -> tuple[bytes, int, int]:
    """Capture a single monitor frame as a crisp, high-resolution JPEG for Gemini Live."""
    img: Image.Image | None = None
    try:
        with mss.mss() as sct:
            monitors = sct.monitors
            idx = monitor if 1 <= monitor < len(monitors) else 1
            shot = sct.grab(monitors[idx])
            img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
    except Exception:
        img = ImageGrab.grab(all_screens=(monitor == 0)).convert("RGB")

    if img.width > max_width:
        ratio = max_width / img.width
        img = img.resize((max_width, int(img.height * ratio)), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue(), img.width, img.height


def control_media(action: str, steps: int = 5) -> dict[str, Any]:
    """Control Windows system volume and media playback using native virtual key codes."""
    if sys.platform != "win32":
        return {"ok": False, "error": "El control multimedia rápido está disponible en Windows."}

    vk_map = {
        "volume_up": 0xAF,
        "volume_down": 0xAE,
        "mute": 0xAD,
        "play_pause": 0xB3,
        "next_track": 0xB0,
        "prev_track": 0xB1,
    }
    act = action.strip().lower()
    vk = vk_map.get(act)
    if vk is None:
        return {"ok": False, "error": f"Acción desconocida: {action}. Usá: {', '.join(vk_map.keys())}."}

    count = max(1, min(int(steps), 25)) if act in ("volume_up", "volume_down") else 1
    user32 = ctypes.windll.user32
    KEYEVENTF_KEYUP = 0x0002
    for _ in range(count):
        user32.keybd_event(vk, 0, 0, 0)
        user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
    return {"ok": True, "action": act, "steps": count}


def clipboard_read() -> dict[str, Any]:
    """Read current Windows clipboard text."""
    res = _run_subprocess(["powershell", "-NoProfile", "-Command", "Get-Clipboard -Raw"], timeout=5)
    if not res["ok"]:
        return {"ok": False, "error": res.get("stderr") or res.get("error") or "No pude leer el portapapeles."}
    text = res["stdout"]
    if not text:
        return {"ok": True, "empty": True, "text": ""}
    if len(text) > 3000:
        text = text[:3000] + "\n... [truncado]"
    return {"ok": True, "empty": False, "text": text}


def clipboard_write(text: str) -> dict[str, Any]:
    """Copy text directly into the Windows clipboard."""
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "Set-Clipboard -Value ([Console]::In.ReadToEnd())"],
            input=text,
            text=True,
            capture_output=True,
            timeout=5,
            encoding="utf-8",
            errors="replace",
        )
        if res.returncode != 0:
            return {"ok": False, "error": res.stderr.strip() or "No pude escribir en el portapapeles."}
        return {"ok": True, "chars": len(text), "message": "Copiado al portapapeles."}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


WMO_ES = {
    0: "Despejado",
    1: "Mayormente despejado",
    2: "Parcialmente nublado",
    3: "Nublado",
    45: "Niebla",
    48: "Niebla con escarcha",
    51: "Llovizna ligera",
    53: "Llovizna moderada",
    55: "Llovizna intensa",
    61: "Lluvia ligera",
    63: "Lluvia moderada",
    65: "Lluvia fuerte",
    71: "Nieve ligera",
    80: "Chubascos ligeros",
    81: "Chubascos moderados",
    82: "Chubascos fuertes",
    95: "Tormenta eléctrica",
}


def _normalize_text(text: str) -> str:
    import unicodedata

    decomposed = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).lower().strip()


def _geocode_city(query: str) -> tuple[float, float, str] | None:
    """Resolve a city string (including 'City, Region/Country') via Open-Meteo with Nominatim fallback."""
    parts = [p.strip() for p in re.split(r"[,;/]+", query) if p.strip()]
    primary = parts[0] if parts else query.strip()
    qualifiers = [_normalize_text(p) for p in parts[1:] if p.strip()]

    candidates_to_try = [primary] if qualifiers else [query.strip()]
    if qualifiers and query.strip() not in candidates_to_try:
        candidates_to_try.append(query.strip())

    for name_query in candidates_to_try:
        geo = requests.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": name_query, "count": 10, "language": "es", "format": "json"},
            timeout=6,
        )
        geo.raise_for_status()
        places = geo.json().get("results") or []
        if not places:
            continue

        chosen = places[0]
        if qualifiers:
            best_score = -1
            for place in places:
                haystack = " ".join(
                    _normalize_text(str(place.get(k, "")))
                    for k in ("name", "admin1", "admin2", "admin3", "admin4", "country", "country_code")
                )
                score = sum(1 for qual in qualifiers if qual and qual in haystack)
                if score > best_score:
                    best_score = score
                    chosen = place

        admin = chosen.get("admin1") or chosen.get("admin2") or ""
        country = chosen.get("country") or ""
        label_parts = [chosen["name"]]
        if admin and _normalize_text(admin) != _normalize_text(chosen["name"]):
            label_parts.append(admin)
        if country:
            label_parts.append(country)
        return chosen["latitude"], chosen["longitude"], ", ".join(label_parts)

    # Fallback: OpenStreetMap Nominatim for smaller municipalities or compound names
    nom = requests.get(
        "https://nominatim.openstreetmap.org/search",
        params={"q": query, "format": "json", "limit": 1, "accept-language": "es"},
        headers={"User-Agent": "PocketJarvis/0.1"},
        timeout=6,
    )
    nom.raise_for_status()
    nom_results = nom.json() or []
    if nom_results:
        hit = nom_results[0]
        display = str(hit.get("display_name", query)).split(",")
        short_name = ", ".join(p.strip() for p in display[:3] if p.strip())
        return float(hit["lat"]), float(hit["lon"]), short_name or query

    return None


def get_weather(city: str = "Buenos Aires") -> dict[str, Any]:
    """Fetch current weather + 3-day forecast using Open-Meteo (fast, reliable, no API key)."""
    q = city.strip() or "Buenos Aires"
    try:
        resolved = _geocode_city(q)
        if not resolved:
            return {"ok": False, "error": f"No encontré la ciudad '{q}'."}
        lat, lon, resolved_name = resolved

        fc = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": lat,
                "longitude": lon,
                "current": "temperature_2m,apparent_temperature,relative_humidity_2m,wind_speed_10m,weather_code",
                "daily": "temperature_2m_max,temperature_2m_min,weather_code",
                "timezone": "auto",
                "forecast_days": 3,
            },
            timeout=6,
        )
        fc.raise_for_status()
        data = fc.json()
        cur = data.get("current", {})
        daily = data.get("daily", {})
        dates = daily.get("time", [])
        mins = daily.get("temperature_2m_min", [])
        maxs = daily.get("temperature_2m_max", [])
        codes = daily.get("weather_code", [])

        forecast = []
        for i in range(min(len(dates), 3)):
            forecast.append(
                {
                    "date": dates[i],
                    "min_c": mins[i],
                    "max_c": maxs[i],
                    "condition": WMO_ES.get(codes[i], f"Código {codes[i]}"),
                }
            )

        return {
            "ok": True,
            "city": resolved_name,
            "temp_c": cur.get("temperature_2m"),
            "feels_like_c": cur.get("apparent_temperature"),
            "condition": WMO_ES.get(cur.get("weather_code", 0), "Variable"),
            "humidity_pct": cur.get("relative_humidity_2m"),
            "wind_kmh": cur.get("wind_speed_10m"),
            "forecast": forecast,
        }
    except Exception as exc:
        return {"ok": False, "error": f"No pude consultar el clima: {exc}"}


def _resolve_youtube_video_id(query: str) -> str | None:
    try:
        resp = requests.get(
            "https://www.youtube.com/results",
            params={"search_query": query},
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
            timeout=6,
        )
        if resp.ok:
            m = re.search(r'"videoId":"([A-Za-z0-9_-]{11})"', resp.text)
            if m:
                return m.group(1)
    except Exception:
        pass
    return None


def _find_youtube_browser_window() -> int | None:
    """Find a visible Windows browser window currently showing YouTube or YouTube Music."""
    if sys.platform != "win32":
        return None
    user32 = ctypes.windll.user32
    found: list[tuple[int, str]] = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def _cb(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value
        low = title.lower()
        if "youtube" in low and any(
            b in low for b in ("chrome", "edge", "brave", "firefox", "opera", "vivaldi", "arc", "- youtube")
        ):
            found.append((int(hwnd), title))
        return True

    user32.EnumWindows(WNDENUMPROC(_cb), 0)
    if not found:
        return None
    # Prefer YouTube Music window if multiple match
    for hwnd, title in found:
        if "youtube music" in title.lower():
            return hwnd
    return found[0][0]


def _navigate_existing_youtube_window(url: str) -> bool:
    """Reuse an already-open YouTube / YouTube Music browser tab in place (no new window/tab)."""
    if sys.platform != "win32":
        return False
    hwnd = _find_youtube_browser_window()
    if not hwnd:
        return False
    try:
        user32 = ctypes.windll.user32
        SW_RESTORE = 9
        VK_CONTROL = 0x11
        VK_L = 0x4C
        VK_V = 0x56
        VK_RETURN = 0x0D
        KEYEVENTF_KEYUP = 0x0002

        prev_clip = clipboard_read()
        old_text = prev_clip.get("text") if prev_clip.get("ok") and not prev_clip.get("empty") else None
        if not clipboard_write(url).get("ok"):
            return False

        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        user32.SetForegroundWindow(hwnd)
        time.sleep(0.10)

        def _combo(mod: int, key: int) -> None:
            user32.keybd_event(mod, 0, 0, 0)
            user32.keybd_event(key, 0, 0, 0)
            user32.keybd_event(key, 0, KEYEVENTF_KEYUP, 0)
            user32.keybd_event(mod, 0, KEYEVENTF_KEYUP, 0)

        _combo(VK_CONTROL, VK_L)
        time.sleep(0.08)
        _combo(VK_CONTROL, VK_V)
        time.sleep(0.06)
        user32.keybd_event(VK_RETURN, 0, 0, 0)
        user32.keybd_event(VK_RETURN, 0, KEYEVENTF_KEYUP, 0)
        time.sleep(0.12)

        if old_text is not None:
            clipboard_write(old_text)
        return True
    except Exception:
        return False


def _resolve_playlist_first_video_id(list_id: str) -> str | None:
    try:
        resp = requests.get(
            "https://www.youtube.com/playlist",
            params={"list": list_id},
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
            timeout=6,
        )
        if resp.ok:
            m = re.search(r'"videoId":"([A-Za-z0-9_-]{11})"', resp.text)
            if m:
                return m.group(1)
    except Exception:
        pass
    return None


def play_youtube(query: str, service: str = "") -> dict[str, Any]:
    """Find the top song/video and play it in YouTube or YouTube Music, reusing an existing tab when open."""
    global _PREFERRED_MUSIC_SERVICE
    raw_q = query.strip()
    if not raw_q:
        return {"ok": False, "error": "Indicá qué canción o video querés reproducir."}

    # If the user passed a direct YouTube / YouTube Music URL (e.g. a playlist from clipboard),
    # convert /playlist?list=ID into /watch?v=FIRST_VID&list=ID so it starts playing immediately!
    if raw_q.startswith(("http://", "https://")):
        url = raw_q
        use_music = "music.youtube.com" in url.lower() or "music" in (service or "").lower()
        if use_music:
            _PREFERRED_MUSIC_SERVICE = "youtube_music"
        parsed = urllib.parse.urlparse(url)
        qs = urllib.parse.parse_qs(parsed.query)
        list_ids = qs.get("list")
        if list_ids and "/playlist" in parsed.path:
            list_id = list_ids[0]
            first_vid = _resolve_playlist_first_video_id(list_id)
            if first_vid:
                host = "music.youtube.com" if use_music else "www.youtube.com"
                url = f"https://{host}/watch?v={first_vid}&list={list_id}"
        label = "YouTube Music" if use_music else "YouTube"
        reused = _navigate_existing_youtube_window(url)
        if not reused:
            webbrowser.open(url)
        return {
            "ok": True,
            "service": "youtube_music" if use_music else "youtube",
            "reused_window": reused,
            "url": url,
            "message": f"Reproduciendo el enlace directo en {label}.",
        }

    svc = (service or "").strip().lower()
    explicit_music = "music" in svc or bool(re.search(r"\b(youtube\s+music|yt\s*music)\b", raw_q, re.IGNORECASE))
    explicit_yt = (svc == "youtube" or bool(re.search(r"\byoutube\b", raw_q, re.IGNORECASE))) and not explicit_music

    if explicit_music:
        use_music = True
        _PREFERRED_MUSIC_SERVICE = "youtube_music"
    elif explicit_yt:
        use_music = False
        _PREFERRED_MUSIC_SERVICE = "youtube"
    else:
        use_music = _PREFERRED_MUSIC_SERVICE == "youtube_music"

    q = re.sub(r"\b(en\s+)?(youtube\s+music|yt\s*music|youtube)\b", "", raw_q, flags=re.IGNORECASE).strip(" ,.-")
    if not q:
        q = raw_q

    label = "YouTube Music" if use_music else "YouTube"
    vid = _resolve_youtube_video_id(q)
    if vid:
        url = (
            f"https://music.youtube.com/watch?v={vid}"
            if use_music
            else f"https://www.youtube.com/watch?v={vid}&autoplay=1"
        )
    else:
        url = (
            f"https://music.youtube.com/search?q={urllib.parse.quote_plus(q)}"
            if use_music
            else f"https://www.youtube.com/results?search_query={urllib.parse.quote_plus(q)}"
        )

    reused = _navigate_existing_youtube_window(url)
    if not reused:
        webbrowser.open(url)

    action_txt = "Cambié a" if reused else "Reproduciendo"
    return {
        "ok": True,
        "service": "youtube_music" if use_music else "youtube",
        "reused_window": reused,
        "video_id": vid,
        "url": url,
        "message": f"{action_txt} '{q}' en {label}.",
    }


def get_crypto_price(symbol: str = "BTC") -> dict[str, Any]:
    """Fetch real-time cryptocurrency price and 24h change from Binance public API (no API key)."""
    raw = symbol.strip().upper().replace("/", "").replace("-", "")
    aliases = {
        "BITCOIN": "BTC",
        "ETHEREUM": "ETH",
        "ETHER": "ETH",
        "SOLANA": "SOL",
        "DOGECOIN": "DOGE",
        "CARDANO": "ADA",
        "RIPPLE": "XRP",
    }
    base = aliases.get(raw, raw)
    pair = base if base.endswith("USDT") else f"{base}USDT"
    try:
        resp = requests.get(
            "https://api.binance.com/api/v3/ticker/24hr",
            params={"symbol": pair},
            timeout=6,
        )
        resp.raise_for_status()
        d = resp.json()
        return {
            "ok": True,
            "source": "Binance",
            "symbol": pair,
            "price_usd": round(float(d["lastPrice"]), 2),
            "change_24h_pct": round(float(d["priceChangePercent"]), 2),
            "high_24h_usd": round(float(d["highPrice"]), 2),
            "low_24h_usd": round(float(d["lowPrice"]), 2),
        }
    except Exception as exc:
        return {"ok": False, "error": f"No pude consultar {pair} en Binance: {exc}"}


def web_search(query: str, max_results: int = 5) -> dict[str, Any]:
    """Real-time web search using ddgs (no API key required) with Wikipedia fallback."""
    q = query.strip()
    if not q:
        return {"ok": False, "error": "La búsqueda está vacía."}

    results: list[dict[str, str]] = []
    limit = max(1, min(int(max_results), 8))

    try:
        with DDGS(timeout=6) as ddgs:
            for item in ddgs.text(q, max_results=limit):
                results.append(
                    {
                        "title": str(item.get("title", ""))[:120],
                        "snippet": str(item.get("body", ""))[:280],
                        "url": str(item.get("href", "")),
                    }
                )
    except Exception:
        pass

    if not results:
        try:
            wr = requests.get(
                "https://es.wikipedia.org/w/api.php",
                params={
                    "action": "query",
                    "list": "search",
                    "srsearch": q,
                    "srlimit": limit,
                    "format": "json",
                    "utf8": "1",
                },
                headers={"User-Agent": "PocketJarvis/0.1"},
                timeout=6,
            )
            if wr.ok:
                for item in wr.json().get("query", {}).get("search", []):
                    snip = html.unescape(re.sub(r"<[^>]+>", "", item.get("snippet", ""))).strip()
                    title = item.get("title", "")
                    results.append(
                        {
                            "title": title,
                            "snippet": snip[:260],
                            "url": f"https://es.wikipedia.org/wiki/{urllib.parse.quote(title.replace(' ', '_'))}",
                        }
                    )
        except Exception:
            pass

    return {"ok": True, "query": q, "count": len(results), "results": results[:limit]}


def run_safe_command(command: str, cwd: str = JARVIS_WORKSPACE) -> dict[str, Any]:
    global WAITING_FOR_CONSOLE_INPUT
    cmd_clean = command.strip()
    lower = cmd_clean.lower()

    if any(bad in lower for bad in DANGEROUS_SUBSTRINGS):
        return {"ok": False, "error": "Comando bloqueado por política de seguridad."}

    has_chaining = any(tok in cmd_clean for tok in (";", "&&", "||", "|", "`", "$("))
    is_readonly = (not has_chaining) and any(
        lower == p or lower.startswith(p + " ") for p in SAFE_READONLY_PREFIXES
    )
    if not is_readonly:
        console.print(f"\n[bold yellow]⚠ Jarvis quiere ejecutar en PowerShell:[/bold yellow] [white]{cmd_clean}[/white]")
        console.print(f"[dim]Carpeta: {cwd}[/dim]")
        WAITING_FOR_CONSOLE_INPUT = True
        try:
            ans = input("¿Autorizás este comando? [s/N]: ").strip().lower()
        except EOFError:
            ans = "n"
        finally:
            WAITING_FOR_CONSOLE_INPUT = False
        if ans not in ("s", "si", "sí", "y", "yes"):
            return {"ok": False, "cancelled": True, "message": "El usuario rechazó ejecutar este comando."}

    return _run_subprocess(["powershell", "-NoProfile", "-Command", cmd_clean], cwd=cwd or JARVIS_WORKSPACE)


ANTIGRAVITY_INBOX_PATH = Path(__file__).resolve().parent / "data" / "antigravity_inbox.md"


def notify_antigravity(
    message: str,
    title: str = "Aviso de Pocket Jarvis",
    copy_to_clipboard: bool = True,
) -> dict[str, Any]:
    """Send a structured note/summary to Antigravity's local inbox file and optionally the clipboard."""
    body = (message or "").strip()
    if not body:
        return {"ok": False, "error": "El mensaje para Antigravity está vacío."}

    heading = (title or "Aviso de Pocket Jarvis").strip()
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    entry = f"\n## [{now}] {heading}\n\n{body}\n\n---\n"

    try:
        ANTIGRAVITY_INBOX_PATH.parent.mkdir(parents=True, exist_ok=True)
        if not ANTIGRAVITY_INBOX_PATH.exists():
            ANTIGRAVITY_INBOX_PATH.write_text("# Pocket Jarvis → Antigravity Inbox\n", encoding="utf-8")
        with ANTIGRAVITY_INBOX_PATH.open("a", encoding="utf-8") as fh:
            fh.write(entry)
    except Exception as exc:
        return {"ok": False, "error": f"No pude escribir el inbox de Antigravity: {exc}"}

    copied = False
    if copy_to_clipboard:
        clip_text = f"[Pocket Jarvis → Antigravity] {heading}\n{body}"
        copied = bool(clipboard_write(clip_text).get("ok"))

    return {
        "ok": True,
        "inbox_path": str(ANTIGRAVITY_INBOX_PATH),
        "copied_to_clipboard": copied,
        "message": (
            "Mensaje guardado en el inbox de Antigravity y copiado al portapapeles."
            if copied
            else "Mensaje guardado en el inbox de Antigravity."
        ),
    }


TOOL_REGISTRY = {
    "open_app": open_app,
    "list_files": list_files,
    "search_files": search_files,
    "read_file_snippet": read_file_snippet,
    "git_status_and_log": git_status_and_log,
    "github_summary": github_summary,
    "google_list_accounts": google_list_accounts,
    "gmail_inbox": gmail_inbox,
    "gmail_read_message": gmail_read_message,
    "gmail_create_draft": gmail_create_draft,
    "calendar_list_events": calendar_list_events,
    "calendar_create_event": calendar_create_event,
    "get_system_info": get_system_info,
    "control_media": control_media,
    "clipboard_read": clipboard_read,
    "clipboard_write": clipboard_write,
    "get_weather": get_weather,
    "play_youtube": play_youtube,
    "get_crypto_price": get_crypto_price,
    "web_search": web_search,
    "remember_fact": remember_fact,
    "add_note": add_note,
    "list_memory": list_memory,
    "delete_memory": delete_memory,
    "notify_antigravity": notify_antigravity,
    "run_safe_command": run_safe_command,
}


def get_tool_declarations() -> list[types.Tool]:
    declarations = [
        types.FunctionDeclaration(
            name="open_app",
            description="Abre una aplicación conocida en Windows (vscode, chrome, edge, explorer, notepad, calc, terminal, powershell, obs, spotify) o una URL en el navegador.",
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "app_name": {"type": "STRING", "description": "Nombre de la app o 'url' para abrir un sitio web."},
                    "target": {"type": "STRING", "description": "Opcional: ruta de carpeta/archivo o URL a abrir."},
                },
                "required": ["app_name"],
            },
        ),
        types.FunctionDeclaration(
            name="list_files",
            description="Lista archivos y carpetas dentro de un directorio local en Windows.",
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "path": {"type": "STRING", "description": f"Ruta de la carpeta (por defecto {JARVIS_WORKSPACE})."},
                    "pattern": {"type": "STRING", "description": "Patrón glob opcional, ej. '*.py'."},
                },
            },
        ),
        types.FunctionDeclaration(
            name="search_files",
            description="Busca archivos por nombre dentro de una carpeta del disco.",
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "query": {"type": "STRING", "description": "Texto a buscar en el nombre del archivo."},
                    "directory": {"type": "STRING", "description": f"Carpeta base (por defecto {JARVIS_WORKSPACE})."},
                },
                "required": ["query"],
            },
        ),
        types.FunctionDeclaration(
            name="read_file_snippet",
            description="Lee las primeras líneas de un archivo de texto o código (bloquea archivos de secretos).",
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "path": {"type": "STRING", "description": "Ruta del archivo a leer."},
                    "max_lines": {"type": "INTEGER", "description": "Cantidad máxima de líneas (por defecto 60)."},
                },
                "required": ["path"],
            },
        ),
        types.FunctionDeclaration(
            name="git_status_and_log",
            description="Devuelve el git status y los últimos commits de un repositorio local.",
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "repo_path": {"type": "STRING", "description": f"Ruta del repo git (por defecto {JARVIS_WORKSPACE})."},
                    "log_count": {"type": "INTEGER", "description": "Cuántos commits recientes mostrar (por defecto 5)."},
                },
            },
        ),
        types.FunctionDeclaration(
            name="github_summary",
            description="Consulta GitHub usando gh CLI (prs, issues, repos o status).",
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "action": {"type": "STRING", "description": "Qué consultar: 'prs', 'issues', 'repos' o 'status'."},
                    "repo": {"type": "STRING", "description": "Opcional: 'owner/repo'."},
                },
                "required": ["action"],
            },
        ),
        types.FunctionDeclaration(
            name="google_list_accounts",
            description="Lista las cuentas de Google (Gmail y Calendar) conectadas en Pocket Jarvis (ej. 'personal', 'trabajo').",
            behavior="NON_BLOCKING",
            parameters={"type": "OBJECT", "properties": {}},
        ),
        types.FunctionDeclaration(
            name="gmail_inbox",
            description="Lista o busca correos en Gmail en una cuenta específica o en todas ('all').",
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "query": {"type": "STRING", "description": "Filtro de búsqueda de Gmail (por defecto 'is:unread')."},
                    "max_results": {"type": "INTEGER", "description": "Cantidad máxima de correos por cuenta (por defecto 5)."},
                    "account": {"type": "STRING", "description": "Nombre de cuenta (ej. 'personal', 'trabajo') o 'all' para revisar todas."},
                },
            },
        ),
        types.FunctionDeclaration(
            name="gmail_read_message",
            description="Lee el contenido completo de un correo específico de Gmail usando su message_id y cuenta.",
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "message_id": {"type": "STRING", "description": "ID del mensaje devuelto por gmail_inbox."},
                    "account": {"type": "STRING", "description": "Cuenta de origen (ej. 'personal', 'trabajo')."},
                },
                "required": ["message_id"],
            },
        ),
        types.FunctionDeclaration(
            name="gmail_create_draft",
            description="Crea un borrador en Gmail (nunca envía el correo automáticamente por seguridad).",
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "to": {"type": "STRING", "description": "Destinatario (email)."},
                    "subject": {"type": "STRING", "description": "Asunto del correo."},
                    "body": {"type": "STRING", "description": "Cuerpo del mensaje."},
                    "account": {"type": "STRING", "description": "Cuenta donde crear el borrador (ej. 'personal', 'trabajo')."},
                },
                "required": ["to", "subject", "body"],
            },
        ),
        types.FunctionDeclaration(
            name="calendar_list_events",
            description="Lista los próximos eventos de Google Calendar en una cuenta o en todas ('all').",
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "days_ahead": {"type": "INTEGER", "description": "Cuántos días hacia adelante revisar (por defecto 7)."},
                    "max_results": {"type": "INTEGER", "description": "Máximo de eventos por cuenta (por defecto 10)."},
                    "account": {"type": "STRING", "description": "Nombre de cuenta o 'all' para ver todas juntas."},
                },
            },
        ),
        types.FunctionDeclaration(
            name="calendar_create_event",
            description="Agenda un nuevo evento en Google Calendar. Usá formato ISO 8601 (ej. '2026-12-07T09:00:00').",
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "summary": {"type": "STRING", "description": "Título del evento."},
                    "start_iso": {"type": "STRING", "description": "Fecha y hora de inicio en ISO 8601."},
                    "end_iso": {"type": "STRING", "description": "Fecha y hora de fin en ISO 8601."},
                    "description": {"type": "STRING", "description": "Descripción opcional."},
                    "account": {"type": "STRING", "description": "Cuenta donde agendar (ej. 'personal', 'trabajo')."},
                },
                "required": ["summary", "start_iso", "end_iso"],
            },
        ),
        types.FunctionDeclaration(
            name="get_system_info",
            description="Obtiene fecha y hora local, espacio libre en disco C: y carpeta de trabajo.",
            behavior="NON_BLOCKING",
            parameters={"type": "OBJECT", "properties": {}},
        ),
        types.FunctionDeclaration(
            name="look_at_screen",
            description="Captura una imagen instantánea de la pantalla actual del usuario y la envía al modelo para ver errores, código, páginas web o lo que tenga abierto. Usala solo cuando el usuario pida mirar su pantalla o analizar algo visible.",
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "monitor": {"type": "INTEGER", "description": "Número de monitor (1 = principal)."},
                    "reason": {"type": "STRING", "description": "Motivo breve de la captura."},
                },
            },
        ),
        types.FunctionDeclaration(
            name="control_media",
            description="Controla el volumen y la reproducción multimedia actual de Windows sin abrir ventanas nuevas (volume_up, volume_down, mute, play_pause, next_track, prev_track). Usala con 'next_track' o 'prev_track' cuando el usuario pida simplemente cambiar/pasar de canción.",
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "action": {
                        "type": "STRING",
                        "description": "Acción: 'volume_up', 'volume_down', 'mute', 'play_pause', 'next_track' o 'prev_track'.",
                    },
                    "steps": {
                        "type": "INTEGER",
                        "description": "Para volumen: cantidad de pasos (cada paso = 2%, por defecto 5 = 10%).",
                    },
                },
                "required": ["action"],
            },
        ),
        types.FunctionDeclaration(
            name="set_timer",
            description="Programa un temporizador o recordatorio en segundos y avisa por voz cuando se cumple.",
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "seconds": {"type": "INTEGER", "description": "Duración en segundos (ej. 300 para 5 minutos)."},
                    "label": {"type": "STRING", "description": "Motivo del recordatorio, ej. 'sacar el café' o 'revisar el deploy'."},
                },
                "required": ["seconds", "label"],
            },
        ),
        types.FunctionDeclaration(
            name="clipboard_read",
            description="Lee el texto actual del portapapeles de Windows del usuario.",
            behavior="NON_BLOCKING",
            parameters={"type": "OBJECT", "properties": {}},
        ),
        types.FunctionDeclaration(
            name="clipboard_write",
            description="Copia texto (un comando, un resumen, un código) directamente al portapapeles de Windows del usuario.",
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "text": {"type": "STRING", "description": "Texto a copiar al portapapeles."},
                },
                "required": ["text"],
            },
        ),
        types.FunctionDeclaration(
            name="get_weather",
            description="Consulta el clima actual y pronóstico del día para una ciudad (sin API key).",
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "city": {"type": "STRING", "description": "Nombre de la ciudad, ej. 'Buenos Aires' o 'Córdoba'."},
                },
            },
        ),
        types.FunctionDeclaration(
            name="play_youtube",
            description="Busca una canción o video específico y lo reproduce en YouTube o YouTube Music, reutilizando la pestaña de YouTube abierta si ya hay una (sin abrir otra ventana). Si el usuario pide YouTube Music, pasá service='youtube_music'. Si solo pide pasar al siguiente tema, usá control_media('next_track').",
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "query": {"type": "STRING", "description": "Nombre de la canción, artista o video, ej. 'Beso Rosalía'."},
                    "service": {"type": "STRING", "description": "'youtube_music' para YouTube Music o 'youtube' para YouTube normal (por defecto 'youtube')."},
                },
                "required": ["query"],
            },
        ),
        types.FunctionDeclaration(
            name="get_crypto_price",
            description="Consulta el precio en tiempo real en dólares y variación 24h de una criptomoneda en Binance (BTC, ETH, SOL, BNB, ADA, XRP, etc.).",
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "symbol": {"type": "STRING", "description": "Símbolo o nombre de la criptomoneda, ej. 'BTC', 'Bitcoin', 'ETH', 'SOL'."},
                },
                "required": ["symbol"],
            },
        ),
        types.FunctionDeclaration(
            name="web_search",
            description="Busca información actualizada en la web (noticias, documentación, precios, respuestas) sin API key.",
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "query": {"type": "STRING", "description": "Consulta de búsqueda."},
                    "max_results": {"type": "INTEGER", "description": "Máximo de resultados (por defecto 5)."},
                },
                "required": ["query"],
            },
        ),
        types.FunctionDeclaration(
            name="remember_fact",
            description="Guarda un dato o preferencia persistente del usuario entre sesiones (ej. nombre, proyecto actual, preferencia).",
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "key": {"type": "STRING", "description": "Nombre corto del dato, ej. 'nombre' o 'proyecto_actual'."},
                    "value": {"type": "STRING", "description": "Valor a recordar."},
                },
                "required": ["key", "value"],
            },
        ),
        types.FunctionDeclaration(
            name="add_note",
            description="Guarda una nota rápida, idea o pendiente en la memoria persistente.",
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "text": {"type": "STRING", "description": "Texto de la nota o pendiente."},
                },
                "required": ["text"],
            },
        ),
        types.FunctionDeclaration(
            name="list_memory",
            description="Lista todos los datos y notas guardados en la memoria persistente.",
            behavior="NON_BLOCKING",
            parameters={"type": "OBJECT", "properties": {}},
        ),
        types.FunctionDeclaration(
            name="delete_memory",
            description="Elimina un dato guardado (por clave) o una nota (por número de índice).",
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "target": {"type": "STRING", "description": "Clave del dato o número de índice de la nota a borrar."},
                },
                "required": ["target"],
            },
        ),
        types.FunctionDeclaration(
            name="notify_antigravity",
            description="Envía un aviso, resumen o tarea para Antigravity (el agente de desarrollo del usuario): lo guarda en el inbox local compartido y lo copia al portapapeles. Usar SIEMPRE que el usuario diga 'avísale a Antigravity', 'mandale esto a Antigravity' o 'pasale esto a Antigravity'.",
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "title": {"type": "STRING", "description": "Título corto del aviso, ej. 'Resumen de emails de GitHub'."},
                    "message": {"type": "STRING", "description": "Detalle completo o resumen que querés transmitirle a Antigravity."},
                    "copy_to_clipboard": {"type": "BOOLEAN", "description": "Si es true (por defecto), también lo copia al portapapeles para pegar directo con Ctrl+V."},
                },
                "required": ["message"],
            },
        ),
        types.FunctionDeclaration(
            name="run_safe_command",
            description="Ejecuta un comando de PowerShell en Windows. Los comandos de solo lectura corren directo; cualquier otro pide confirmación al usuario en consola.",
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "command": {"type": "STRING", "description": "Comando de PowerShell a ejecutar."},
                    "cwd": {"type": "STRING", "description": f"Carpeta de trabajo (por defecto {JARVIS_WORKSPACE})."},
                },
                "required": ["command"],
            },
        ),
    ]
    return [types.Tool(function_declarations=declarations)]


def execute_tool(name: str, args: dict[str, Any] | None) -> dict[str, Any]:
    fn = TOOL_REGISTRY.get(name)
    if not fn:
        return {"ok": False, "error": f"Herramienta desconocida: {name}"}
    try:
        return fn(**(args or {}))
    except Exception as exc:
        return {"ok": False, "error": f"Error ejecutando {name}: {exc}"}
