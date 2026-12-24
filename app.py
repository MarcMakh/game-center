#!/usr/bin/env python3
"""Game Center — local game library & launcher. Stdlib only, no installs.

Two libraries in one window: modern PC games (tracked folders + Steam + Epic,
art / ratings / descriptions from the stores' public APIs, no keys needed) and
emulated games (emu.py — the former standalone Emu Center). Serves the launcher
UI at http://127.0.0.1:8130 (#emu opens straight onto the Emulation tab).
"""
import ctypes
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import winreg
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import emu

if getattr(sys, "frozen", False):
    RES_DIR = Path(sys._MEIPASS)                    # bundled read-only assets
    APP_DIR = Path(sys.executable).resolve().parent  # writable, next to the exe
else:
    RES_DIR = APP_DIR = Path(__file__).resolve().parent
DATA_FILE = APP_DIR / "library.json"
COVERS_DIR = APP_DIR / "covers"
HTML_FILE = RES_DIR / "index.html"
ICON_FILE = RES_DIR / "night-pad.ico"
PORT = 8130
UA = {"User-Agent": "Mozilla/5.0 (GameCenter local library)"}
CREATE_NO_WINDOW = 0x08000000

LOCK = threading.Lock()
DIALOG_LOCK = threading.Lock()  # one native picker dialog at a time
SCAN = {"scanning": False, "stage": "", "done": 0, "total": 0}
STEAM_INFO = {}   # last scan's Steam detection summary, shown in settings
EPIC_INFO = {}    # same for the Epic Games launcher
db = {"folders": [], "games": {}}

# ---------------------------------------------------------------- storage

def load_db():
    global db
    if DATA_FILE.exists():
        try:
            db = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    db.setdefault("folders", [])
    db.setdefault("games", {})
    db.setdefault("steam", {"enabled": True, "api_key": ""})
    db.setdefault("epic", {"enabled": True})
    db.setdefault("tagnames", {})

def save_db():
    tmp = DATA_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(db, indent=1), encoding="utf-8")
    for delay in (0.1, 0.3, 0.6, 1.2):
        try:
            tmp.replace(DATA_FILE)
            return
        except PermissionError:
            time.sleep(delay)  # OneDrive sync briefly locks the file
    tmp.replace(DATA_FILE)

# ---------------------------------------------------------------- scanning

# Definitely-not-the-game executables (installers, redists, crash handlers).
JUNK = re.compile(
    r"unins|vcredist|vc_redist|dxsetup|dxwebsetup|directx|dotnet|redist"
    r"|oalinst|physx|xnafx|prereq|depend|diagnostic|activat|register"
    r"|unitycrash|crashhandler|crashreport|crashpad|crashsender|cefsharp"
    r"|touchup|cleanup|benchmark|quicksfv|^setup|^install|anticheat|battleye",
    re.I,
)
SKIP_DIRS = {
    "redist", "_redist", "_commonredist", "commonredist", "directx",
    "dotnet", "vcredist", "support", "soundtrack", "extras", "bonus",
    "__installer", "installers", "engine", "easyanticheat", "battleye",
}
NOISE = re.compile(
    r"\b(repack|fitgirl|dodi|codex|skidrow|plaza|flt|empress|rune|tenoke"
    r"|elamigos|goldberg|gog|multi\d+|build[ .]?\d+|update[ .]?\d*|hotfix"
    r"|dlcs?|bonus content|selective download)\b",
    re.I,
)

NOISE_TAIL = re.compile(NOISE.pattern + r"[\s\-–+]*$", re.I)

def clean_name(raw):
    s = re.sub(r"\[.*?\]|\(.*?\)", " ", raw)
    s = re.sub(r"\bv?\d+(\.\d+)+[a-z0-9]*\b", " ", s, flags=re.I)  # strip versions while dots intact
    s = s.replace("_", " ").replace(".", " ")
    s = re.sub(r"\s+", " ", s).strip(" -–+")
    # scene tags are suffixes — strip only from the end so titles like "Rune 2" or "DLC Quest" survive
    while True:
        t = NOISE_TAIL.sub("", s).strip(" -–+")
        if t == s:
            break
        s = t
    return s or raw

def norm(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())

def game_id(folder):
    return hashlib.md5(str(folder).lower().encode()).hexdigest()[:12]

# Standalone apps that are not games themselves — torrent clients, store/launcher
# platforms, browsers, and media/chat/dev utilities. Matched on the normalised exe
# stem (norm() strips punctuation/case), so an entry whose boot exe is one of these
# is treated as "not a game" and auto-hidden from the library on scan.
NON_GAME = {norm(x) for x in (
    "qbittorrent", "utorrent", "bittorrent", "deluge", "tixati", "vuze",
    "transmission", "transmission-qt",
    "steam", "steamwebhelper", "steamservice",
    "epicgameslauncher", "epicwebhelper", "galaxyclient", "battle.net",
    "origin", "eadesktop", "ubisoftconnect", "uplay", "upc",
    "riotclientservices", "riotclientux", "leagueclient", "vanguard",
    "playnite", "playnite.desktopapp", "playnite.fullscreenapp",
    "discord", "discordptb", "discordcanary", "slack", "teams", "zoom",
    "spotify", "obs64", "obs32", "obs", "streamlabs",
    "vlc", "mpc-hc64", "mpc-hc", "potplayer", "potplayermini64",
    "chrome", "firefox", "msedge", "brave", "opera",
    "winrar", "7zfm", "7zg", "everything", "sharex", "handbrake",
)}

def is_non_game_exe(path):
    return norm(Path(path).stem) in NON_GAME

def collect_exes(base, maxdepth=4):
    out, base_depth = [], len(Path(base).parts)
    for cur, dirs, files in os.walk(base):
        depth = len(Path(cur).parts) - base_depth
        if depth >= maxdepth:
            dirs[:] = []
        dirs[:] = [d for d in dirs if d.lower() not in SKIP_DIRS]
        for f in files:
            if f.lower().endswith(".exe") and not JUNK.search(f):
                p = Path(cur) / f
                try:
                    size = p.stat().st_size
                except OSError:
                    size = 0
                out.append({"path": str(p), "size": size, "depth": depth})
    return out

def pick_exe(exes, name):
    n = norm(name)
    def score(e):
        stem = norm(Path(e["path"]).stem)
        s = min(e["size"] / 50_000_000, 20) - e["depth"] * 4
        if stem == n:
            s += 100
        elif n and (stem in n or n in stem):
            s += 50
        low = e["path"].lower()
        if "launcher" in stem:
            s -= 8
        if any(k in low for k in ("x64", "win64", "binaries")):
            s += 6
        return s
    return sorted(exes, key=score, reverse=True)

# subdir names that mean "root folder IS the game", not "each subdir is a game"
GENERIC_DIRS = {"binaries", "bin", "game", "data", "win64", "win32", "x64", "x86", "app", "main"}

def find_games():
    found = {}
    def add(folder, exes, name=None, gid=None):
        if not exes:
            return
        name = name or clean_name(folder.name)
        ranked = pick_exe(exes, name)
        gid = gid or game_id(folder)
        found[gid] = {
            "id": gid, "name": name, "folder": str(folder),
            "exe": ranked[0]["path"], "exes": [e["path"] for e in ranked[:30]],
        }
    for root in db["folders"]:
        rp = Path(root)
        if not rp.is_dir():
            continue
        try:
            subs = [d for d in rp.iterdir() if d.is_dir() and d.name.lower() not in SKIP_DIRS]
        except OSError:
            continue
        for d in subs:
            add(d, collect_exes(d))
        # root pointed straight at one game (exe buried in Binaries\Win64 etc.)? collapse
        sub_games = {gid: g for gid, g in found.items() if Path(g["folder"]).parent == rp}
        if rp.name and sub_games and all(Path(g["folder"]).name.lower() in GENERIC_DIRS for g in sub_games.values()):
            for gid in sub_games:
                del found[gid]
            add(rp, collect_exes(rp))
        # each loose exe sitting directly in the root is its own single-file game —
        # unless it's the bootstrap exe of the root game / a subdir game (UE layout: Stray.exe + Stray\Binaries\...)
        sub_names = {norm(x["name"]) for x in found.values() if Path(x["folder"]).parent == rp}
        for e in collect_exes(rp, maxdepth=1):
            if e["depth"] == 0:
                stem = norm(clean_name(Path(e["path"]).stem))
                if stem == norm(clean_name(rp.name)) or stem in sub_names:
                    continue
                add(rp, [e], name=clean_name(Path(e["path"]).stem), gid=game_id(e["path"]))
    return found

# ---------------------------------------------------------------- steam

# Steam "apps" that aren't games: shared runtimes, tools, servers, soundtracks
STEAM_SKIP = re.compile(r"redistributable|proton|steam linux runtime|steamvr|steamworks"
                        r"|soundtrack|dedicated server|\bsdk\b|\bbenchmark\b", re.I)

def parse_vdf(text):
    """Valve KeyValues text -> nested dicts (keys lowercased; Valve treats them case-insensitively)."""
    root, stack, cur, key = {}, [], None, None
    cur = root
    for s, br in re.findall(r'"((?:[^"\\]|\\.)*)"|([{}])', text):
        if br == "{":
            new = {}
            cur[(key or "").lower()] = new
            stack.append(cur)
            cur, key = new, None
        elif br == "}":
            cur, key = (stack.pop() if stack else root), None
        elif key is None:
            key = s
        else:
            cur[key.lower()] = s.replace("\\\\", "\\")
            key = None
    return root

def read_vdf(path):
    try:
        return parse_vdf(Path(path).read_text(encoding="utf-8", errors="ignore"))
    except OSError:
        return {}

def steam_root():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
            p = Path(winreg.QueryValueEx(k, "SteamPath")[0])
    except OSError:
        return None
    return p if (p / "steamapps").is_dir() else None

def steam_libraries(root):
    """Every library Steam knows about, online or not (an unplugged drive still counts)."""
    libs = [root]
    vdf = read_vdf(root / "steamapps" / "libraryfolders.vdf").get("libraryfolders") or {}
    for v in vdf.values():
        if isinstance(v, dict) and v.get("path"):
            p = Path(v["path"])
            if all(str(p).lower() != str(x).lower() for x in libs):
                libs.append(p)
    return libs

def steam_user(root):
    """(SteamID64, persona) of the most recent login on this PC."""
    users = read_vdf(root / "config" / "loginusers.vdf").get("users") or {}
    users = {k: v for k, v in users.items() if k.isdigit() and isinstance(v, dict)}
    sid = next((k for k, v in users.items() if v.get("mostrecent") == "1"), next(iter(users), None))
    return sid, (users.get(sid) or {}).get("personaname", "")

def steam_local_playtime(root, sid):
    """Per-app playtime minutes + last-played time from Steam's local user config."""
    if not sid:
        return {}
    acct = int(sid) - 76561197960265728
    cfg = read_vdf(root / "userdata" / str(acct) / "config" / "localconfig.vdf")
    node = cfg.get("userlocalconfigstore") or {}
    for k in ("software", "valve", "steam", "apps"):
        node = node.get(k) or {}
    return {int(a): {"minutes": int(v.get("playtime") or 0), "last": int(v.get("lastplayed") or 0)}
            for a, v in node.items() if a.isdigit() and isinstance(v, dict)}

def steam_installed(libs):
    out = {}
    for lib in libs:
        sa = lib / "steamapps"
        if not sa.is_dir():
            continue
        for mf in sa.glob("appmanifest_*.acf"):
            st = read_vdf(mf).get("appstate") or {}
            appid, name, inst = st.get("appid", ""), st.get("name", ""), st.get("installdir")
            if not (appid.isdigit() and inst) or STEAM_SKIP.search(name):
                continue
            if not int(st.get("stateflags") or 0) & 4:   # bit 4 = fully installed (not mid-download)
                continue
            folder = sa / "common" / inst
            if folder.is_dir():
                out[int(appid)] = {"name": name, "folder": str(folder)}
    return out

def steam_owned(key, sid):
    q = urllib.parse.urlencode({"key": key, "steamid": sid, "include_appinfo": 1,
                                "include_played_free_games": 1, "format": "json"})
    d = fetch_json(f"https://api.steampowered.com/IPlayerService/GetOwnedGames/v1/?{q}")
    return {g["appid"]: {"name": g.get("name", ""), "minutes": g.get("playtime_forever", 0),
                         "last": g.get("rtime_last_played", 0)}
            for g in (d.get("response") or {}).get("games", [])}

def under(path, parent):
    p, q = str(path).lower().rstrip("\\/"), str(parent).lower().rstrip("\\/")
    return bool(p) and bool(q) and (p == q or p.startswith(q + "\\") or p.startswith(q + "/"))

def find_steam_games():
    """-> (entries keyed steam_<appid>, offline library paths, ok). ok=False means Steam
    couldn't be read at all, so existing Steam entries should be left untouched."""
    cfg = db["steam"]
    root = steam_root() if cfg.get("enabled", True) else None
    if not root:
        STEAM_INFO.clear()
        STEAM_INFO.update(found=False, enabled=cfg.get("enabled", True))
        return {}, [], False
    libs = steam_libraries(root)
    sid, persona = steam_user(root)
    installed = steam_installed(libs)
    played = steam_local_playtime(root, sid)
    owned, owned_err = {}, ""
    if cfg.get("api_key") and sid:
        try:
            owned = steam_owned(cfg["api_key"], sid)
            if not owned:
                owned_err = "Steam returned no games — set Profile → Privacy → Game details to Public."
        except Exception as e:
            owned_err = f"Couldn't load owned games ({getattr(e, 'code', '') or 'network error'})."
            # keep last scan's not-installed list rather than wiping it on a hiccup
            owned = {g["steam_appid"]: {"name": g["name"]} for g in db["games"].values()
                     if g.get("steam_appid") and g.get("installed") is False}
    out = {}
    for appid, info in installed.items():
        exes = collect_exes(info["folder"])
        ranked = pick_exe(exes, info["name"]) if exes else []
        out[f"steam_{appid}"] = {"name": info["name"], "folder": info["folder"],
                                 "exe": ranked[0]["path"] if ranked else "",
                                 "exes": [e["path"] for e in ranked[:30]], "installed": True}
    for appid, info in owned.items():
        if f"steam_{appid}" not in out and info.get("name") and not STEAM_SKIP.search(info["name"]):
            out[f"steam_{appid}"] = {"name": info["name"], "folder": "", "exe": "", "exes": [],
                                     "installed": False}
    for gid, g in out.items():
        appid = int(gid[6:])
        pt = played.get(appid) or {}
        ow = owned.get(appid) or {}
        g.update(id=gid, steam_appid=appid,
                 steam_minutes=max(pt.get("minutes", 0), ow.get("minutes", 0)),
                 steam_last=max(pt.get("last", 0), ow.get("last", 0)))
    STEAM_INFO.clear()
    STEAM_INFO.update(found=True, enabled=True, root=str(root), user=persona, steamid=sid,
                      libraries=[str(l) for l in libs if (l / "steamapps").is_dir()],
                      installed=len(installed), owned=len(owned), owned_error=owned_err,
                      has_key=bool(cfg.get("api_key")))
    offline = [str(l) for l in libs if not (l / "steamapps").is_dir()]
    return out, offline, True

# ---------------------------------------------------------------- epic

def epic_launcher():
    """Path of EpicGamesLauncher.exe from its registered URL handler, or None."""
    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, r"com.epicgames.launcher\shell\open\command") as k:
            cmd = winreg.QueryValueEx(k, "")[0]
    except OSError:
        return None
    m = re.match(r'\s*"([^"]+)"', cmd)
    return m.group(1) if m and Path(m.group(1)).is_file() else None

def epic_manifest_dir():
    return Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "Epic" / "EpicGamesLauncher" / "Data" / "Manifests"

def find_epic_games():
    """Installed Epic games from the launcher's per-install .item manifests (no login needed).
    -> (entries keyed epic_<AppName>, ok). ok=False: Epic unreadable, leave entries alone."""
    if not db["epic"].get("enabled", True):
        EPIC_INFO.clear()
        EPIC_INFO.update(found=False, enabled=False)
        return {}, False
    launcher, mdir = epic_launcher(), epic_manifest_dir()
    if not (launcher or mdir.is_dir()):
        EPIC_INFO.clear()
        EPIC_INFO.update(found=False, enabled=True)
        return {}, False
    out = {}
    for f in mdir.glob("*.item") if mdir.is_dir() else []:
        try:
            d = json.loads(f.read_text(encoding="utf-8", errors="ignore"))
        except (OSError, ValueError):
            continue
        app_name = d.get("AppName") or ""
        if (not app_name or d.get("bIsIncompleteInstall")
                or "games" not in (d.get("AppCategories") or [])
                or (d.get("MainGameAppName") or app_name) != app_name):   # DLC / add-ons
            continue
        folder = Path(d.get("InstallLocation") or "")
        if not str(folder) or not folder.is_dir():
            continue   # the launcher leaves stale manifests behind after some uninstalls
        exes = collect_exes(folder)
        ranked = [e["path"] for e in (pick_exe(exes, d.get("DisplayName", "")) if exes else [])]
        main = folder / (d.get("LaunchExecutable") or "")
        if main.is_file():
            ranked = [str(main)] + [x for x in ranked if x.lower() != str(main).lower()]
        gid = "epic_" + re.sub(r"[^A-Za-z0-9]", "", app_name)[:48]
        out[gid] = {"id": gid, "name": d.get("DisplayName") or app_name, "folder": str(folder),
                    "exe": ranked[0] if ranked else "", "exes": ranked[:30], "installed": True,
                    "epic_app": app_name, "epic_ns": d.get("CatalogNamespace", ""),
                    "epic_item": d.get("CatalogItemId", "")}
    EPIC_INFO.clear()
    EPIC_INFO.update(found=True, enabled=True, launcher=launcher or "", installed=len(out))
    return out, True

EPIC_SEARCH = """query($kw:String!){Catalog{searchStore(keywords:$kw,count:8,country:"US",locale:"en-US",
  category:"games/edition/base|bundles/games|games/edition"){elements{title namespace id productSlug urlSlug
  description seller{name} developerDisplayName releaseDate keyImages{type url} tags{name groupName}
  catalogNs{mappings(pageType:"productHome"){pageSlug}} offerMappings{pageSlug pageType}}}}}"""
EPIC_RATING = """query($ns:String!){RatingsPolls{getProductResult(sandboxId:$ns,locale:"en-US"){averageRating}}}"""
EPIC_HITS = {}   # "ns:id" -> store element from the last art searches (for applying a pick)

def epic_gql(query, variables):
    req = urllib.request.Request("https://store.epicgames.com/graphql",
                                 data=json.dumps({"query": query, "variables": variables}).encode(),
                                 headers={**BROWSER_UA, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=12) as r:
        return json.loads(r.read().decode("utf-8"))

def epic_search(term):
    d = epic_gql(EPIC_SEARCH, {"kw": term})
    els = (((d.get("data") or {}).get("Catalog") or {}).get("searchStore") or {}).get("elements") or []
    for el in els:
        EPIC_HITS[f"{el['namespace']}:{el['id']}"] = el
    return els

def epic_img(el, *types, w=None):
    imgs = {k["type"]: k["url"] for k in el.get("keyImages") or []}
    url = next((imgs[t] for t in types if imgs.get(t)), None)
    # Epic's CDN resizes on request — full 1200x1600 art is overkill for a grid tile
    return f"{url}?w={w}&resize=1&quality=high" if url and w and "epicgames.com" in url else url

def epic_slug(el):
    maps = ((el.get("catalogNs") or {}).get("mappings") or []) + (el.get("offerMappings") or [])
    return next((m["pageSlug"] for m in maps if m.get("pageSlug")), None) or el.get("productSlug")

def epic_steam_tags(names):
    """Epic tag names -> Steam tag ids, so Epic-only games join tag-based suggestions."""
    by_norm = {norm(n): t for t, n in tag_names().items()}
    return {by_norm[norm(n)]: 100 for n in names if norm(n) in by_norm}

def epic_meta(el):
    ns, title = el["namespace"], el.get("title", "")
    tags = el.get("tags") or []
    slug = epic_slug(el)
    released = ""
    try:
        y, mo, dd = map(int, (el.get("releaseDate") or "")[:10].split("-"))
        if y < 2090:   # Epic uses 2099-01-01 for "coming soon"
            released = time.strftime("%d %b, %Y", (y, mo, dd, 0, 0, 0, 0, 1, -1))
    except ValueError:
        pass
    desc = el.get("description") or ""
    meta = {
        "epic_ns": ns, "epic_name": title,
        "epic_url": f"https://store.epicgames.com/p/{slug}" if slug else None,
        "cover": epic_img(el, "DieselStoreFrontTall", "OfferImageTall", "CodeRedemption_340x440", w=600),
        "header": epic_img(el, "DieselStoreFrontWide", "OfferImageWide", "Thumbnail", w=920),
        "description": desc if norm(desc) != norm(title) else "",
        "genres": [t["name"] for t in tags if t.get("groupName") == "genre"],
        "developers": [x for x in (el.get("developerDisplayName"), (el.get("seller") or {}).get("name")) if x][:1],
        "released": released,
    }
    try:
        meta["tags"] = epic_steam_tags(t["name"] for t in tags
                                       if t.get("groupName") in ("genre", "feature", None))
    except Exception:
        pass
    try:
        r = epic_gql(EPIC_RATING, {"ns": ns})
        avg = (((r.get("data") or {}).get("RatingsPolls") or {}).get("getProductResult") or {}).get("averageRating")
        if avg:
            meta["epic_rating"] = round(avg, 1)
    except Exception:
        pass
    return meta

def epic_lookup(name, ns=None):
    """Epic store metadata for a game: exact catalog match when the namespace is known,
    otherwise the closest title (same rules as the Steam matcher)."""
    els = epic_search(name)
    best = next((e for e in els if ns and e.get("namespace") == ns), None)
    if not best:
        best = max(els, key=lambda e: match_score(name, e.get("title", "")), default=None)
        if not best or match_score(name, best.get("title", "")) < 70:
            return None
    return epic_meta(best)

def is_image_url(url):
    """True when a pasted cover link really serves an image (not e.g. a Google Images page)."""
    try:
        req = urllib.request.Request(url, headers=BROWSER_UA)
        with urllib.request.urlopen(req, timeout=10) as r:
            return (r.headers.get("Content-Type") or "").lower().startswith("image/")
    except Exception:
        return False

# ---------------------------------------------------------------- metadata

def fetch_json(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=12) as r:
        return json.loads(r.read().decode("utf-8"))

def url_ok(url):
    try:
        req = urllib.request.Request(url, method="HEAD", headers=UA)
        with urllib.request.urlopen(req, timeout=8) as r:
            return r.status < 400
    except Exception:
        return False

def storesearch(term):
    q = urllib.parse.quote_plus(term)
    data = fetch_json(f"https://store.steampowered.com/api/storesearch/?term={q}&l=english&cc=US")
    return data.get("items") or []

ROMAN = {"i": "1", "ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7",
         "viii": "8", "ix": "9", "x": "10", "xi": "11", "xii": "12", "xiii": "13"}

def toks(s):
    s = s.replace("™", "").replace("®", "").replace("©", "")  # before NFKD: ™ decomposes to "TM"
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()  # Ragnarök -> Ragnarok
    s = s.replace("'", "").replace("’", "").replace("&", " and ")
    return [ROMAN.get(w, w) for w in re.sub(r"[^a-z0-9 ]", " ", s.lower()).split()]

def match_score(query, candidate):
    """How likely is this Steam result the same game? >=50 counts as a match."""
    qt, ct = toks(query), toks(candidate)
    if not qt or not ct:
        return 0
    if qt == ct:
        return 100
    # prefix match is only safe when the leftover words hold no number — else "Hades" eats "Hades II"
    if ct[:len(qt)] == qt and not any(w.isdigit() for w in ct[len(qt):]):
        return 80               # "Dragon Quest XI" vs "DRAGON QUEST XI S: ... Definitive Edition"
    if qt[:len(ct)] == ct and not any(w.isdigit() for w in qt[len(ct):]):
        return 70               # folder carries an edition suffix Steam doesn't
    qs, cs = set(qt), set(ct)
    if qs <= cs:                # all words present but buried — penalize bloat
        extra = cs - qs
        if not (extra and all(w.isdigit() for w in extra)):  # digit-only extras = a sequel, not an edition
            return 40 + 20 * len(qs) / len(cs)   # rejects "Alan Wake 2" -> Beat Saber DLC
    return 40 * len(qs & cs) / len(qs | cs)

EDITION = re.compile(r"\b(ce|dc|goty|remaster(ed)?|definitive|ultimate|complete|deluxe"
                     r"|enhanced|collectors?|anniversary|directors?|cut|edition)\b", re.I)

def steam_lookup(name):
    # folder names love " - " where Steam uses ":" — try progressively looser terms
    variants = [name]
    flat = re.sub(r"\s*-\s*", " ", name)
    if flat.lower() != name.lower():
        variants.append(flat)
    bare = re.sub(r"\s+", " ", EDITION.sub(" ", flat)).strip()
    if bare and bare.lower() != flat.lower():
        variants.append(bare)
    searches = [(t, False) for t in variants]
    if len(flat.split()) > 2:
        # Steam search can't fuzzy "6" -> "VI"; cast a wider net but judge vs the FULL name only,
        # else "Alan Wake 2" would happily adopt "Alan Wake"
        searches.append((" ".join(flat.split()[:2]), True))
    for term, wide in searches:
        items = storesearch(term)  # network errors propagate: caller leaves meta_done unset for retry
        def sc(it):
            n = it.get("name", "")
            s = match_score(name, n)
            return s if wide else max(s, match_score(term, n))
        best = max(items[:10], key=sc, default=None)
        if best and sc(best) >= 50:
            return app_meta(best["id"], best.get("name", name))
        time.sleep(0.2)
    return None

def app_meta(appid, steam_name=""):
    meta = {
        "appid": appid,
        "steam_name": steam_name,
        "steam_url": f"https://store.steampowered.com/app/{appid}/",
        "cover": f"https://cdn.cloudflare.steamstatic.com/steam/apps/{appid}/library_600x900_2x.jpg",
        "header": f"https://cdn.cloudflare.steamstatic.com/steam/apps/{appid}/header.jpg",
    }
    try:
        d = fetch_json(f"https://store.steampowered.com/api/appdetails?appids={appid}&l=english")
        g = (d.get(str(appid)) or {}).get("data") or {}
        meta.update({
            "steam_name": g.get("name") or steam_name,
            "description": g.get("short_description", ""),
            "genres": [x["description"] for x in g.get("genres", [])],
            "metacritic": (g.get("metacritic") or {}).get("score"),
            "metacritic_url": (g.get("metacritic") or {}).get("url"),
            "website": g.get("website"),
            "developers": g.get("developers") or [],
            "released": (g.get("release_date") or {}).get("date"),
        })
        if g.get("header_image"):
            meta["header"] = g["header_image"]
    except Exception:
        pass
    try:
        r = fetch_json(f"https://store.steampowered.com/appreviews/{appid}?json=1&language=all&purchase_type=all&num_per_page=0")
        s = r.get("query_summary") or {}
        total = s.get("total_reviews") or 0
        if total:
            meta["rating_pct"] = round(100 * s.get("total_positive", 0) / total)
            meta["rating_desc"] = s.get("review_score_desc", "")
            meta["total_reviews"] = total
    except Exception:
        pass
    if not url_ok(meta["cover"]):
        alt = f"https://cdn.cloudflare.steamstatic.com/steam/apps/{appid}/library_600x900.jpg"
        meta["cover"] = alt if url_ok(alt) else None
    return meta

def extract_icon(game):
    """Fallback art: pull the exe's icon via PowerShell into covers/."""
    try:
        out = COVERS_DIR / f"{game['id']}.png"
        exe = game["exe"].replace("'", "''")
        dst = str(out).replace("'", "''")
        ps = ("Add-Type -AssemblyName System.Drawing;"
              f"$i=[System.Drawing.Icon]::ExtractAssociatedIcon('{exe}');"
              f"if($i){{$i.ToBitmap().Save('{dst}')}}")
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                       capture_output=True, timeout=30, creationflags=CREATE_NO_WINDOW)
        return out.exists()
    except Exception:
        return False

def fetch_meta(g, force_name=None):
    try:
        name = force_name or g["name"]
        if g.get("steam_appid") and not force_name:
            # Steam told us exactly which app this is — no name guessing
            meta = app_meta(g["steam_appid"], g["name"])
            if "genres" not in meta:
                raise IOError("appdetails unavailable")  # rate-limited: retry next scan
        elif g.get("epic_app") and not force_name:
            # Epic's catalog namespace pins the exact product; if the game is on Steam
            # too (identical title), Steam's richer data (reviews, tags) wins
            meta = epic_lookup(name, g.get("epic_ns"))
            steam = steam_lookup(name)
            if steam and toks(steam.get("steam_name", "")) == toks(name):
                meta = {**{k: v for k, v in (meta or {}).items() if k.startswith("epic_")}, **steam}
        else:
            meta = steam_lookup(name)
            if not meta:   # Epic exclusives (Alan Wake 2, Fortnite…) aren't on Steam
                meta = epic_lookup(name)
                g["epic_tried"] = True
        g["meta_done"] = True  # lookup completed; a network error leaves this unset so the next scan retries
    except Exception:
        meta = None
    if meta:
        g["meta"] = meta
        if g.get("custom_cover") and str(g.get("cover", "")).startswith("http") and not is_image_url(g["cover"]):
            g["custom_cover"] = False   # a pasted web-page link never displayed — use real art
        if not g.get("custom_cover"):
            g["cover"] = meta["cover"] or meta["header"]
    elif not g.get("custom_cover") and not g.get("cover") and g.get("exe"):
        if extract_icon(g):
            g["cover"] = f"/covers/{g['id']}.png"

def store_items(appids):
    """Batch store data (name, user tags, reviews, series) from Steam's public
    StoreBrowse API — no key needed, 50 apps per request."""
    ids, res = [int(a) for a in appids if a], {}
    for i in range(0, len(ids), 50):
        inp = {"ids": [{"appid": a} for a in ids[i:i + 50]],
               "context": {"language": "english", "country_code": "US"},
               "data_request": {"include_basic_info": True, "include_tag_count": 20,
                                "include_reviews": True, "include_assets": True}}
        d = fetch_json("https://api.steampowered.com/IStoreBrowseService/GetItems/v1/?input_json="
                       + urllib.parse.quote(json.dumps(inp)))
        for it in (d.get("response") or {}).get("store_items", []):
            if it.get("success") != 1:
                continue
            rv = (it.get("reviews") or {}).get("summary_filtered") or {}
            bi = it.get("basic_info") or {}
            ast = it.get("assets") or {}
            fmt = ast.get("asset_url_format", "")
            res[it["appid"]] = {
                "header": ("https://shared.cloudflare.steamstatic.com/store_item_assets/"
                           + fmt.replace("${FILENAME}", ast["header"])) if fmt and ast.get("header") else None,
                "name": it.get("name", ""), "type": it.get("type", 0),
                "tags": {str(t["tagid"]): t["weight"] for t in it.get("tags", [])},
                "franchise": [f["name"] for f in bi.get("franchises", [])],
                "description": bi.get("short_description", ""),
                "rating_pct": rv.get("percent_positive"), "rating_desc": rv.get("review_score_label"),
            }
    return res

def tag_names():
    if not db["tagnames"]:
        d = fetch_json("https://api.steampowered.com/IStoreService/GetTagList/v1/?language=english")
        db["tagnames"] = {str(t["tagid"]): t["name"] for t in (d.get("response") or {}).get("tags", [])}
    return db["tagnames"]

def fill_tags(games):
    """Attach Steam user tags + series to each game's meta (drives 'if you like this')."""
    need = [g for g in games if (g.get("meta") or {}).get("appid") and "tags" not in g["meta"]]
    if not need:
        return
    tag_names()
    info = store_items({g["meta"]["appid"] for g in need})
    for g in need:
        it = info.get(g["meta"]["appid"])
        if it:
            g["meta"]["tags"], g["meta"]["franchise"] = it["tags"], it["franchise"]

# ---------------------------------------------------------------- suggestions

STORE_HDR = {**UA, "Cookie": "birthtime=0; lastagecheckage=1-0-1990; wants_mature_content=1"}
ITEM_CACHE = {}  # appid -> store_items() info for games outside the library (session-only)

def morelike(appid):
    """Steam's own 'More like this' list for an app, in Steam's ranking order."""
    req = urllib.request.Request(f"https://store.steampowered.com/recommended/morelike/app/{appid}/",
                                 headers=STORE_HDR)
    with urllib.request.urlopen(req, timeout=15) as r:
        h = r.read().decode("utf-8", "ignore")
    start = max(h.find('id="released"'), 0)       # the "similar released games" grid only —
    end = h.find("recommendation_area_ctn", start + 20)  # later grids are generic top sellers etc.
    ids = []
    for m in re.finditer(r'class="similar_grid_capsule"\s+data-ds-appid="(\d+)"',
                         h[start:end if end > 0 else None]):
        a = int(m.group(1))
        if a != appid and a not in ids:
            ids.append(a)
    return ids

def cosine(a, b):
    dot = sum(w * b[t] for t, w in a.items() if t in b)
    na = sum(w * w for w in a.values()) ** .5
    nb = sum(w * w for w in b.values()) ** .5
    return dot / (na * nb) if na and nb else 0.0

def steam_series_proxy(name):
    """For a game Steam doesn't sell (Epic exclusive), the same series' Steam entry —
    'Alan Wake 2' -> 'Alan Wake' — whose 'more like this' list stands in for it."""
    base = re.split(r"\s*[:\-–]\s+", name)[0]
    base = re.sub(r"\s+(\d+|[ivx]+)$", "", base, flags=re.I).strip()
    if not base or toks(base) == toks(name):
        return None
    best = next((it for it in storesearch(base)[:8] if toks(it.get("name", "")) == toks(base)), None)
    return (best["id"], best["name"]) if best else None

def similar_for(g):
    m = g.get("meta") or {}
    appid = m.get("appid")
    like, via = [], None
    cache = g.get("similar") or {}
    if cache.get("t", 0) > time.time() - 7 * 86400:
        like, via = cache["ids"], cache.get("via")
    elif appid or m.get("epic_ns"):
        target = appid
        if not appid:
            proxy = steam_series_proxy(search_name(g))
            if proxy:
                target, via = proxy
        like = morelike(target) if target else []
        if via and target not in like:
            like.insert(0, target)   # the series entry itself is the first thing to suggest
        with LOCK:
            g["similar"] = {"t": time.time(), "ids": like, "via": via}
    if appid and "tags" not in m:
        fill_tags([g])
    with LOCK:
        save_db()
    try:
        names = tag_names()
    except Exception:
        names = {}
    src = m.get("tags") or {}
    src_fr = set(m.get("franchise") or [])
    # Epic's tags carry no weights, and a flat vector scores lower against Steam's
    # weighted ones for the same closeness — so it gets its own bar
    cut = 47 if src and len(set(src.values())) == 1 else 62
    have = []
    for x in db["games"].values():
        if x["id"] == g["id"] or x.get("hidden"):
            continue
        xm = x.get("meta") or {}
        if (appid and xm.get("appid") == appid) or norm(search_name(x)) == norm(search_name(g)):
            continue  # same game listed twice (e.g. Steam/Epic + a repack folder)
        why, s = [], 0.0
        if src and xm.get("tags"):
            s = 100 * cosine(src, xm["tags"])
            shared = sorted(set(src) & set(xm["tags"]), key=lambda t: -src[t] * xm["tags"][t])
            why = [names[t] for t in shared if t in names][:3]
        elif m.get("genres") and xm.get("genres"):
            a, b = set(m["genres"]), set(xm["genres"])
            s = 70 * len(a & b) / len(a | b)
            why = sorted(a & b)[:3]
        if xm.get("appid") in like:
            s += 25
            why.insert(0, "Steam pick")
        if src_fr & set(xm.get("franchise") or []):
            s += 20
            why.insert(0, "Same series")
        if s >= cut:
            have.append({"id": x["id"], "name": x["name"], "header": xm.get("header"),
                         "cover": x.get("cover"), "installed": x.get("installed", True),
                         "why": why[:3], "score": round(s)})
    have.sort(key=lambda r: -r["score"])
    mine = {(x.get("meta") or {}).get("appid") for x in db["games"].values()} | \
           {x.get("steam_appid") for x in db["games"].values()}
    want = [a for a in like if a not in mine][:14]
    missing = [a for a in want if a not in ITEM_CACHE]
    if missing:
        ITEM_CACHE.update(store_items(missing))
    cdn = "https://cdn.cloudflare.steamstatic.com/steam/apps"
    dont = []
    for a in want:
        it = ITEM_CACHE.get(a)
        if not it or it.get("type") != 0:   # 0 = game (skip DLC/soundtracks)
            continue
        shared = sorted(set(src) & set(it["tags"]), key=lambda t: -src[t] * it["tags"][t])
        dont.append({"appid": a, "name": it["name"], "header": it.get("header") or f"{cdn}/{a}/header.jpg",
                     "url": f"https://store.steampowered.com/app/{a}/",
                     "rating_pct": it.get("rating_pct"), "rating_desc": it.get("rating_desc"),
                     "description": it.get("description", ""),
                     "why": [names[t] for t in shared if t in names][:3]})
    return {"have": have[:10], "dont": dont[:10], "matched": bool(appid or via), "via": via,
            "epic_only": bool(m.get("epic_ns") and not appid)}

# ---------------------------------------------------------------- guides

# Search engines bot-block scrapers, so instead probe the wiki hosts gamers actually
# use (Fextralife, wiki.gg, Fandom) and IGN's guide wikis directly, and verify each
# hit really is about this game before linking it.
BROWSER_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                            "(KHTML, like Gecko) Chrome/130 Safari/537.36"}
SITE_FILLER = {"wiki", "wikia", "fandom", "series", "alpha", "the", "official", "community",
               "encyclopedia", "database", "db", "guide", "ign", "and", "of"}

def get_text(url, limit=300_000):
    req = urllib.request.Request(url, headers=BROWSER_UA)
    with urllib.request.urlopen(req, timeout=8) as r:
        return r.read(limit).decode("utf-8", "ignore")

def search_name(g):
    m = g.get("meta") or {}
    n = m.get("steam_name") or m.get("epic_name") or g["name"]
    return re.sub(r"\s+", " ", re.sub(r"[™®©]", "", n)).strip()

ARABIC = {v: k for k, v in ROMAN.items()}   # "2" -> "ii"

def mc_slugs(name):
    """Metacritic page slugs to try: 'Alan Wake 2' lives at /game/alan-wake-ii/,
    'Kingdom Hearts III' at /game/kingdom-hearts-iii/ — so try both numeral styles."""
    core = re.split(r"\s+\+\s|\s*\(", name)[0]    # "KH III + Re Mind (DLC)" -> "KH III"
    out = []
    for base in (name, edition_free(name), core):
        s = unicodedata.normalize("NFKD", base).encode("ascii", "ignore").decode().lower()
        s = re.sub(r"(?<=\d)\.(?=\d)", "", s)      # "1.5+2.5" -> "15+25", as Metacritic does
        s = re.sub(r"(?<=\b[a-z])\.(?=[a-z]\b)", "", s)   # "r.e.p.o." -> "repo"
        words = re.sub(r"[^a-z0-9]+", " ", re.sub(r"['’]", "", s)).split()
        for variant in (words, [ARABIC.get(w, w) for w in words], [ROMAN.get(w, w) for w in words]):
            slug = "-".join(variant)
            if slug and slug not in out:
                out.append(slug)
    return out[:8]   # a missing page is a cheap 404

def mc_page(slug):
    """The page's schema.org VideoGame record; None when there's no such page."""
    try:
        h = get_text(f"https://www.metacritic.com/game/{slug}/", 400_000)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    for m in re.finditer(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', h, re.S):
        try:
            d = json.loads(m.group(1))
        except ValueError:
            continue
        if d.get("@type") == "VideoGame":
            return d
    return {}

def metacritic_lookup(name):
    """{metacritic, metacritic_url, metacritic_reviews} from metacritic.com, or {}."""
    first = {}
    for slug in mc_slugs(name):
        d = mc_page(slug)
        if not d or match_score(name, d.get("name", "")) < 70:
            continue   # no page, or a different game that happens to own the slug
        url = d.get("url") or f"https://www.metacritic.com/game/{slug}/"
        ar = d.get("aggregateRating") or {}
        if ar.get("ratingValue"):
            return {"metacritic": int(ar["ratingValue"]), "metacritic_url": url,
                    "metacritic_reviews": ar.get("reviewCount")}
        # page but no Metascore yet (e.g. "GTA V Enhanced") — the base game's page may have one
        first = first or {"metacritic_url": url}
    return first

def edition_free(name):
    """'Ghost of Tsushima DIRECTOR'S CUT' -> 'Ghost of Tsushima'."""
    n = re.sub(r"['’]", "", name)
    return re.sub(r"\s+", " ", EDITION.sub(" ", n)).strip(" -–:")

def about_game(site_title, g):
    """Is a wiki titled e.g. 'Halo Alpha' / 'Age of Empires Series Wiki' about this game?
    Every meaningful word of the title must appear in the game's name or series."""
    words = set(toks(search_name(g)))
    for f in (g.get("meta") or {}).get("franchise") or []:
        words |= set(toks(f))
    title = [w for w in toks(site_title) if w not in SITE_FILLER]
    return bool(title) and all(w in words for w in title)

def wiki_slugs(g):
    name = search_name(g)
    base = re.split(r"\s*[:\-–]\s+", name)[0]                 # "Halo: The MCC" -> "Halo"
    bare = edition_free(name)
    cands = [name, bare, *((g.get("meta") or {}).get("franchise") or []), base,
             re.sub(r"\s+(\d+|[ivx]+)$", "", base, flags=re.I)]     # "Helldivers 2" -> "Helldivers"
    out = []
    for c in cands:
        slug = re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKD", c.lower())
                      .encode("ascii", "ignore").decode()) if c else ""
        if len(slug) >= 3 and slug not in out:
            out.append(slug)
    return out[:4]

def probe_wiki(host, kind, g):
    """-> (main url, site title) when the wiki exists and is about this game."""
    try:
        if kind == "fextralife":
            h = get_text(f"https://{host}/")
            m = re.search(r"<title>([^<]+)</title>", h)
            title = html.unescape(m.group(1) if m else "").split("|")[0]
        else:
            d = json.loads(get_text(f"https://{host}/api.php?action=query&meta=siteinfo&format=json"))
            title = d["query"]["general"]["sitename"]
    except Exception:
        return None
    return (f"https://{host}/", title) if about_game(title, g) else None

def wiki_article(host, g):
    """Deep-link the game's own article on a series wiki (e.g. Halo Alpha -> MCC page)."""
    try:
        q = urllib.parse.quote(search_name(g))
        d = json.loads(get_text(f"https://{host}/api.php?action=opensearch&search={q}&limit=5&format=json"))
        best = max(zip(d[1], d[3]), key=lambda t: match_score(search_name(g), t[0]), default=None)
        if best and match_score(search_name(g), best[0]) >= 70:
            return best[1]
    except Exception:
        pass
    return None

def ign_slugs(g):
    out = []
    for c in (search_name(g), edition_free(search_name(g))):
        s = unicodedata.normalize("NFKD", c.lower()).encode("ascii", "ignore").decode()
        s = re.sub(r"[^a-z0-9]+", "-", s.replace("'", "").replace("’", "")).strip("-")
        if s and s not in out:
            out.append(s)
    return out

def probe_ign(slug, g):
    try:
        h = get_text(f"https://www.ign.com/wikis/{slug}", 150_000)
    except Exception:
        return None
    m = re.search(r"<title>([^<]+)</title>", h)
    bare = norm(edition_free(search_name(g)))
    return f"https://www.ign.com/wikis/{slug}" if m and bare and bare in norm(html.unescape(m.group(1))) else None

def guides_for(g, lock=None, save=None):
    """Wiki + walkthrough links for a game; cached on the game record of its own
    library (pass that library's lock/save — defaults to the modern one)."""
    from concurrent.futures import ThreadPoolExecutor
    cache = g.get("guides") or {}
    if cache.get("v") == 2 and cache.get("t", 0) > time.time() - 30 * 86400:
        return cache
    hosts = []
    for slug in wiki_slugs(g):   # most specific name first; within it Fextralife > wiki.gg > Fandom
        hosts += [(f"{slug}.wiki.fextralife.com", "fextralife", "Fextralife wiki"),
                  (f"{slug}.wiki.gg", "wikigg", "wiki.gg"),
                  (f"{slug}.fandom.com", "fandom", "Fandom wiki")]
    with ThreadPoolExecutor(12) as ex:
        wikis = list(ex.map(lambda h: probe_wiki(h[0], h[1], g), hosts))
        igns = list(ex.map(lambda s: probe_ign(s, g), ign_slugs(g)))
    wiki = None
    for (host, kind, label), hit in zip(hosts, wikis):
        if hit:
            url = (wiki_article(host, g) if kind != "fextralife" else None) or hit[0]
            wiki = {"url": url, "label": label, "site": hit[1].strip()}
            break
    ign = next((u for u in igns if u), None)
    res = {"v": 2, "t": time.time(), "wiki": wiki,
           "walkthrough": {"url": ign, "label": "IGN walkthrough"} if ign else None}
    with lock or LOCK:
        g["guides"] = res
        (save or save_db)()
    return res

def guides_payload(g, lock=None, save=None):
    res = guides_for(g, lock, save)
    appid = (g.get("meta") or {}).get("appid")
    name = search_name(g)
    return {**res, "name": name,
            "pcgw": (f"https://www.pcgamingwiki.com/api/appid.php?appid={appid}" if appid else
                     "https://www.pcgamingwiki.com/w/index.php?search=" + urllib.parse.quote_plus(name))}

# ---------------------------------------------------------------- shared game edits

def cover_error(cover, prefix):
    """Why a pasted cover can't be used, or None. (Network check — call outside locks.)"""
    if not cover.startswith(("http://", "https://", prefix)):
        return "That isn't a web link to an image."
    if cover.startswith("http") and not is_image_url(cover):
        return ("That link opens a web page, not an image — right-click "
                "the picture and choose “Copy image address”.")
    return None

def edit_game(g, body):
    """Favorite / hidden / boot-file / cover edits from a game's details panel.
    Caller holds the game's library lock and has vetted any cover via cover_error."""
    for k in ("favorite", "hidden"):
        if k in body:
            g[k] = bool(body[k])
    exe = body.get("exe")
    if exe in ("__steam__", "__launcher__") and (g.get("steam_appid") or g.get("epic_app")):
        g["custom_exe"] = False   # back to launching through Steam / Epic
    elif exe and (exe in g["exes"] or
                  (g["folder"] and Path(exe).is_file() and under(exe, g["folder"]))):
        g["exe"], g["custom_exe"] = exe, True
    cover = str(body.get("cover") or "").strip()
    if cover:
        g["cover"], g["custom_cover"] = cover, True

def pick_image_file():
    """Native file picker -> chosen image Path, or None (cancelled / already open)."""
    if not DIALOG_LOCK.acquire(blocking=False):
        return None
    try:
        ps = ("Add-Type -AssemblyName System.Windows.Forms;"
              "$f=New-Object System.Windows.Forms.Form;$f.TopMost=$true;"
              "$d=New-Object System.Windows.Forms.OpenFileDialog;"
              "$d.Filter='Images|*.jpg;*.jpeg;*.png;*.webp;*.bmp';"
              "$d.Title='Pick a cover image';"
              "if($d.ShowDialog($f) -eq 'OK'){Write-Output $d.FileName}")
        try:
            r = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", ps],
                               capture_output=True, text=True, timeout=300,
                               creationflags=CREATE_NO_WINDOW)
        except subprocess.TimeoutExpired:
            return None
    finally:
        DIALOG_LOCK.release()
    src = Path((r.stdout or "").strip())
    return src if str(src) and src.is_file() else None

def set_picked_cover(g, src, covers_dir, url_prefix, lock, save):
    """Copy a picked image into a library's covers folder and point the game at it."""
    dst = covers_dir / f"{g['id']}{src.suffix.lower()}"
    dst.write_bytes(src.read_bytes())
    with lock:
        g["cover"] = f"{url_prefix}{dst.name}?v={int(time.time())}"
        g["custom_cover"] = True
        save()

# ---------------------------------------------------------------- scan job

def run_scan(refetch=False):
    SCAN.update(scanning=True, stage="Scanning folders…", done=0, total=0)
    try:
        while True:
            scan_once(refetch)
            refetch = False
            if not SCAN.pop("queued", False):  # folder added mid-scan -> go again
                break
    finally:
        SCAN.update(scanning=False, stage="", done=0, total=0)

STORE_KEYS = ("folder", "exes", "installed", "steam_appid", "steam_minutes", "steam_last",
              "epic_app", "epic_ns", "epic_item")

def is_store(gid):
    """Entries owned by a launcher (Steam/Epic) rather than found in a tracked folder."""
    return gid.startswith(("steam_", "epic_"))

def scan_once(refetch):
    SCAN.update(stage="Scanning folders…", done=0, total=0)
    found = find_games()
    SCAN.update(stage="Reading Steam & Epic libraries…")
    steam, steam_offline, steam_ok = find_steam_games()
    epic, epic_ok = find_epic_games()
    store = {**steam, **epic}
    # A tracked folder that overlaps a launcher install (a Steam library or Epic game
    # sitting under a game root) — the launcher entry wins, inheriting the folder entry's stats.
    steam_libs = STEAM_INFO.get("libraries", [])
    def store_hit(g):
        return next((s for s in store.values() if s["installed"] and
                     (under(g["folder"], s["folder"]) or under(g.get("exe", ""), s["folder"]))), None)
    def overlaps_store(g):
        return bool(g["folder"]) and (store_hit(g) or any(under(lib, g["folder"]) for lib in steam_libs))
    for gid, g in list(found.items()):
        if overlaps_store(g):
            del found[gid]
    def tidy_art(gid):
        for f in COVERS_DIR.glob(f"{gid}.*"):  # orphaned extracted/custom art
            try:
                f.unlink()
            except OSError:
                pass
    with LOCK:
        migrate, dropped = {}, set()   # launcher id -> saved folder entry it replaces
        for gid, o in db["games"].items():
            if not is_store(gid) and overlaps_store(o):
                dropped.add(gid)
                hit = store_hit(o)
                if hit:
                    migrate.setdefault(hit["id"], gid)
        for gid, g in {**found, **store}.items():
            old = db["games"].get(gid)
            if old:
                old.update({k: g[k] for k in STORE_KEYS if k in g}, missing=False)
                if not old.get("custom_exe") or not old.get("exe") or not Path(old["exe"]).is_file():
                    old["exe"], old["custom_exe"] = g["exe"], False
                if not old.get("custom_name"):
                    old["name"] = g["name"]
                continue
            g.update(added=time.time(), favorite=False, hidden=False,
                     playCount=0, lastPlayed=0, missing=False,
                     meta=None, cover=None, meta_done=False)
            if gid in store:
                donor = db["games"].get(migrate.get(gid, ""))
                if donor:  # stats + hand-picked art only; the store's exact metadata replaces guesses
                    for k in ("favorite", "hidden", "playCount", "lastPlayed", "added"):
                        g[k] = donor.get(k, g[k])
                    if donor.get("custom_cover"):
                        g["cover"], g["custom_cover"] = donor["cover"], True
                db["games"][gid] = g
                continue
            # folder renamed/moved? adopt stats+meta from the missing entry it used to be
            # (missing flag is set later this scan — check the disk for just-renamed folders)
            donor = next((o for o in db["games"].values()
                          if not is_store(o["id"]) and o["folder"]
                          and (o.get("missing") or not Path(o["folder"]).is_dir())
                          and o["id"] not in found and
                          (Path(o["folder"]).name.lower() == Path(g["folder"]).name.lower() or
                           {Path(x).name.lower() for x in o.get("exes", [])} ==
                           {Path(x).name.lower() for x in g["exes"]})), None)
            if donor:
                for k in ("favorite", "hidden", "playCount", "lastPlayed", "added", "meta",
                          "cover", "meta_done", "custom_name", "custom_cover"):
                    if k in donor:
                        g[k] = donor[k]
                if donor.get("custom_name"):
                    g["name"] = donor["name"]
                del db["games"][donor["id"]]
            db["games"][gid] = g
        for gid in dropped:  # folder entries now represented by their launcher entry
            if db["games"].pop(gid, None):
                tidy_art(gid)
        # drop games that live under no tracked folder (folder removed in settings)
        roots = [r.lower().rstrip("\\/") for r in db["folders"]]
        def root_of(f):
            fl = f.lower()
            return next((r for r in roots if fl == r or fl.startswith(r + os.sep) or fl.startswith(r + "/")), None)
        db["games"] = {gid: g for gid, g in db["games"].items() if is_store(gid) or root_of(g["folder"])}
        # Launcher games: uninstalled (and not owned) -> remove, unless their drive is just
        # offline. Launcher unreadable but still enabled -> leave its games be.
        for prefix, ok, cfg, current in (("steam_", steam_ok, db["steam"], steam),
                                         ("epic_", epic_ok, db["epic"], epic)):
            if not (ok or not cfg.get("enabled", True)):
                continue
            for gid in [k for k in db["games"] if k.startswith(prefix) and k not in current]:
                g = db["games"][gid]
                offline = (any(under(g["folder"], l) for l in steam_offline) if prefix == "steam_"
                           else bool(g["folder"]) and not Path(Path(g["folder"]).anchor).exists())
                if ok and g.get("installed") and offline:
                    g["missing"] = True
                else:
                    del db["games"][gid]
                    tidy_art(gid)
        # a game whose folder vanished was uninstalled -> remove it outright
        # (rename adoption already ran above, so just-renamed folders are safe).
        # But if its whole tracked root is unreachable (unplugged drive, offline
        # share), keep it flagged "missing" so stats and custom art survive.
        gone = [gid for gid, g in db["games"].items()
                if gid not in found and not is_store(gid) and not Path(g["folder"]).is_dir()]
        for gid in gone:
            r = root_of(db["games"][gid]["folder"])
            if r and Path(r).is_dir():
                del db["games"][gid]
                tidy_art(gid)
            else:
                db["games"][gid]["missing"] = True
        # auto-hide standalone non-game apps (torrent clients, launchers, browsers…)
        # exactly once: the user can still unhide from the Hidden tab and we won't
        # re-hide it, since the auto_hidden marker stays set thereafter.
        for g in db["games"].values():
            if "auto_hidden" not in g and not is_store(g["id"]) and is_non_game_exe(g["exe"]):
                g["hidden"] = g["auto_hidden"] = True
        save_db()
    # games with no info yet get one more try now that Epic's store is searched too
    needs = lambda g: not g.get("meta_done") or (not g.get("meta") and not g.get("epic_tried"))
    todo = [g for g in db["games"].values() if not g["missing"] and (refetch or needs(g))]
    SCAN["total"] = len(todo)
    for i, g in enumerate(todo):
        if not refetch and not needs(g):
            SCAN["done"] = i + 1
            continue  # user fixed it via the art picker while this scan was running
        SCAN.update(stage=f"Art & info: {g['name']}")
        fetch_meta(g)
        SCAN["done"] = i + 1
        with LOCK:
            save_db()
        time.sleep(0.35)  # be polite to the stores
    SCAN.update(stage="Tags for suggestions…", done=0, total=0)
    try:
        fill_tags(list(db["games"].values()))
    except Exception:
        pass  # network hiccup: the next scan (or opening the game) fills them in
    with LOCK:
        save_db()
    # Steam only carries a Metascore for some games and Epic never does — fill the rest
    # from metacritic.com (re-checked monthly, so unreleased games pick theirs up later)
    need = [g for g in db["games"].values()
            if g.get("meta") and not g["missing"] and not g.get("hidden")
            and not g["meta"].get("metacritic")
            and time.time() - g["meta"].get("mc_checked", 0) > 30 * 86400]
    for i, g in enumerate(need):
        SCAN.update(stage=f"Metacritic: {g['name']}", done=i, total=len(need))
        try:
            mc = metacritic_lookup(search_name(g))
        except Exception:
            continue   # blocked / offline: try again next scan
        with LOCK:
            if g.get("meta"):
                g["meta"].update(mc, mc_checked=time.time())
                save_db()
        time.sleep(0.3)

# ---------------------------------------------------------------- server

ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
ALLOWED_ORIGINS = {f"http://{h}" for h in ALLOWED_HOSTS}

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _blocked(self):
        # keep random websites from driving the API (DNS rebinding / CSRF)
        if self.headers.get("Host") not in ALLOWED_HOSTS:
            self._json({"error": "forbidden"}, 403)
            return True
        origin = self.headers.get("Origin")
        if origin and origin not in ALLOWED_ORIGINS:
            self._json({"error": "forbidden"}, 403)
            return True
        return False

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _file(self, path, ctype):
        try:
            body = Path(path).read_bytes()
        except OSError:
            return self._json({"error": "not found"}, 404)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self._blocked():
            return
        p = urllib.parse.urlparse(self.path).path
        if p in ("/", "/index.html"):
            self._file(HTML_FILE, "text/html; charset=utf-8")
        elif p == "/api/library":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            counts = {"pc": sum(1 for g in db["games"].values() if not g.get("hidden")
                                and g.get("installed") is not False),
                      "emu": sum(1 for g in emu.db["games"].values() if not g.get("hidden"))}
            if q.get("lib") == ["emu"]:
                return self._json({**emu.library_payload(), "lib": "emu", "counts": counts})
            self._json({"games": list(db["games"].values()), "lib": "pc", "counts": counts,
                        "folders": db["folders"], "scan": SCAN,
                        "steam": {**STEAM_INFO, "enabled": db["steam"].get("enabled", True),
                                  "has_key": bool(db["steam"].get("api_key"))},
                        "epic": {**EPIC_INFO, "enabled": db["epic"].get("enabled", True)}})
        elif p.startswith(("/covers/", "/emucovers/")):
            name = os.path.basename(p)
            ctypes = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                      ".webp": "image/webp", ".bmp": "image/bmp"}
            f = (emu.COVERS_DIR if p.startswith("/emucovers/") else COVERS_DIR) / name
            if f.suffix.lower() in ctypes and f.is_file():
                self._file(f, ctypes[f.suffix.lower()])
            else:
                self._json({"error": "not found"}, 404)
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        if self._blocked():
            return
        if "application/json" not in (self.headers.get("Content-Type") or ""):
            return self._json({"error": "expected application/json"}, 400)
        try:
            n = int(self.headers.get("Content-Length", 0))
            if n > 1_000_000:
                return self._json({"error": "body too large"}, 413)
            body = json.loads(self.rfile.read(n) or b"{}")
            assert isinstance(body, dict)
        except Exception:
            return self._json({"error": "bad request"}, 400)
        try:
            self._post(urllib.parse.urlparse(self.path).path, body)
        except Exception as e:  # wrong-typed fields etc. -> clean 400, not a dead socket
            self._json({"error": f"bad request: {e}"}, 400)

    def _post(self, p, body):
        if body.get("lib") == "emu" and p not in ("/api/openlink", "/api/pickfolder"):
            return self._post_emu(p, body)
        if p == "/api/folders":
            path, action = body.get("path", "").strip(), body.get("action")
            with LOCK:
                if action == "add":
                    if not Path(path).is_dir():
                        return self._json({"error": "That folder doesn't exist."}, 400)
                    if path not in db["folders"]:
                        db["folders"].append(path)
                elif action == "remove":
                    db["folders"] = [f for f in db["folders"] if f != path]
                save_db()
            return self._json({"ok": True, "folders": db["folders"]})

        if p == "/api/scan":
            if SCAN["scanning"]:
                SCAN["queued"] = True  # picked up by run_scan's loop
            else:
                threading.Thread(target=run_scan,
                                 kwargs={"refetch": bool(body.get("refetch"))},
                                 daemon=True).start()
            return self._json({"ok": True})

        if p == "/api/openlink":
            # external links always go out to Chrome, never inside the app window
            u = str(body.get("url") or "")
            if not u.startswith(("http://", "https://")):
                return self._json({"error": "bad url"}, 400)
            for c in (r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
                      r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
                      r"%LocalAppData%\Google\Chrome\Application\chrome.exe"):
                exe = os.path.expandvars(c)
                if Path(exe).is_file():
                    subprocess.Popen([exe, u])
                    return self._json({"ok": True})
            webbrowser.open(u)
            return self._json({"ok": True})

        if p == "/api/artsearch":
            term = str(body.get("term") or "").strip()
            if not term:
                return self._json({"results": []})
            cdn = "https://cdn.cloudflare.steamstatic.com/steam/apps"
            results, failed = [], 0
            try:
                results += [{"appid": it["id"], "name": it.get("name", ""), "store": "Steam",
                             "cover": f"{cdn}/{it['id']}/library_600x900.jpg",
                             "header": f"{cdn}/{it['id']}/header.jpg"} for it in storesearch(term)[:8]]
            except Exception:
                failed += 1
            try:   # Epic exclusives (Alan Wake 2, Fortnite…) only exist here
                results += [{"epic": f"{el['namespace']}:{el['id']}", "name": el.get("title", ""), "store": "Epic",
                             "cover": epic_img(el, "DieselStoreFrontTall", "OfferImageTall", w=300),
                             "header": epic_img(el, "DieselStoreFrontWide", "OfferImageWide", w=460)}
                            for el in epic_search(term)[:6]]
            except Exception:
                failed += 1
            if failed == 2:
                return self._json({"error": "Couldn't reach Steam or Epic — check your internet and try again."}, 502)
            return self._json({"results": results})

        if p == "/api/steam":
            with LOCK:
                if "enabled" in body:
                    db["steam"]["enabled"] = bool(body["enabled"])
                if "api_key" in body:
                    key = str(body["api_key"] or "").strip()
                    if key and not re.fullmatch(r"[0-9A-Fa-f]{32}", key):
                        return self._json({"error": "A Steam Web API key is 32 letters/numbers (0-9, A-F)."}, 400)
                    db["steam"]["api_key"] = key
                save_db()
            return self._json({"ok": True})

        if p == "/api/epic":
            with LOCK:
                if "enabled" in body:
                    db["epic"]["enabled"] = bool(body["enabled"])
                save_db()
            return self._json({"ok": True})

        if p == "/api/pickfolder":
            if not DIALOG_LOCK.acquire(blocking=False):
                return self._json({"error": "A picker window is already open"}, 409)
            try:
                # native Windows folder-picker dialog
                ps = ("Add-Type -AssemblyName System.Windows.Forms;"
                      "$f=New-Object System.Windows.Forms.Form;$f.TopMost=$true;"
                      "$d=New-Object System.Windows.Forms.FolderBrowserDialog;"
                      "$d.Description='Pick a folder that contains your games';"
                      "if($d.ShowDialog($f) -eq 'OK'){Write-Output $d.SelectedPath}")
                try:
                    r = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", ps],
                                       capture_output=True, text=True, timeout=300,
                                       creationflags=CREATE_NO_WINDOW)
                    path = (r.stdout or "").strip()
                except subprocess.TimeoutExpired:
                    path = ""
            finally:
                DIALOG_LOCK.release()
            return self._json({"path": path or None})

        g = db["games"].get(body.get("id", ""))
        if not g:
            return self._json({"error": "unknown game"}, 404)

        if p == "/api/similar":
            try:
                return self._json(similar_for(g))
            except Exception:
                return self._json({"error": "Couldn't reach Steam for suggestions — try again in a bit."}, 502)

        if p == "/api/guides":
            return self._json(guides_payload(g))

        if p == "/api/launch":
            appid = g.get("steam_appid")
            if appid and g.get("installed") is False:
                os.startfile(f"steam://install/{appid}")  # Steam's own install dialog
                return self._json({"ok": True, "installing": True})
            if appid and not g.get("custom_exe"):
                # through Steam: overlay, cloud saves, DRM and launch options all work
                os.startfile(f"steam://rungameid/{appid}")
                with LOCK:
                    g["playCount"] = g.get("playCount", 0) + 1
                    g["lastPlayed"] = time.time()
                    save_db()
                return self._json({"ok": True})
            if g.get("epic_app") and not g.get("custom_exe"):
                # through the Epic launcher: handles sign-in, updates, cloud saves, EOS overlay
                ids = ":".join(x for x in (g.get("epic_ns"), g.get("epic_item"), g["epic_app"]))
                os.startfile("com.epicgames.launcher://apps/" + urllib.parse.quote(ids, safe="")
                             + "?action=launch&silent=true")
                with LOCK:
                    g["playCount"] = g.get("playCount", 0) + 1
                    g["lastPlayed"] = time.time()
                    save_db()
                return self._json({"ok": True})
            exe = Path(g["exe"])
            if not exe.is_file():
                return self._json({"error": f"Exe not found: {exe}"}, 400)
            try:
                subprocess.Popen([str(exe)], cwd=str(exe.parent),
                                 creationflags=CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)
            except OSError as e:
                if getattr(e, "winerror", 0) == 740:  # exe demands admin — hand to the shell for the UAC prompt
                    try:
                        os.startfile(str(exe), cwd=str(exe.parent))
                    except OSError as e2:
                        return self._json({"error": str(e2)}, 500)
                else:
                    return self._json({"error": str(e)}, 500)
            with LOCK:
                g["playCount"] = g.get("playCount", 0) + 1
                g["lastPlayed"] = time.time()
                save_db()
            return self._json({"ok": True})

        if p == "/api/game":
            err = cover_error(str(body.get("cover") or "").strip(), "/covers/") if body.get("cover") else None
            if err:
                return self._json({"error": err}, 400)
            with LOCK:
                edit_game(g, body)
                save_db()
            return self._json({"ok": True, "game": g})

        if p == "/api/artapply":
            # user clicked a specific Steam result — adopt its art, info, and proper title
            # (name from the search result survives an appdetails hiccup)
            if body.get("epic"):
                el = EPIC_HITS.get(str(body["epic"]))
                if not el:
                    return self._json({"error": "That result expired — search again."}, 400)
                meta = epic_meta(el)
                title = el.get("title", "")
            else:
                meta = app_meta(int(body.get("appid", 0)), str(body.get("name") or ""))
                title = meta.get("steam_name")
            with LOCK:
                g["meta"], g["meta_done"] = meta, True
                g["custom_cover"] = False
                g["cover"] = meta["cover"] or meta["header"]
                g.pop("similar", None)   # different game identity -> fresh suggestions & guides
                g.pop("guides", None)
                if title:
                    g["name"], g["custom_name"] = title, True
                save_db()
            return self._json({"ok": True, "game": g})

        if p == "/api/pickimage":
            src = pick_image_file()
            if not src:
                return self._json({"ok": False})
            set_picked_cover(g, src, COVERS_DIR, "/covers/", LOCK, save_db)
            return self._json({"ok": True, "game": g})

        if p == "/api/refetch":
            name = (body.get("name") or "").strip()
            if name:
                g["name"], g["custom_name"] = name, True
            # explicit refetch: drop whatever was matched before, even if the new lookup finds nothing
            g["custom_cover"] = False
            g["meta"], g["cover"] = None, None
            g.pop("similar", None)
            g.pop("guides", None)
            fetch_meta(g, force_name=name or None)
            with LOCK:
                save_db()
            return self._json({"ok": True, "game": g})

        return self._json({"error": "not found"}, 404)

    def _post_emu(self, p, body):
        """Emulation-library requests (body lib="emu"): the same API over emu.py's library."""
        if p == "/api/folders":
            path, action = str(body.get("path", "")).strip(), body.get("action")
            with emu.LOCK:
                if action == "add":
                    if not Path(path).is_dir():
                        return self._json({"error": "That folder doesn't exist."}, 400)
                    if path not in emu.db["folders"]:
                        emu.db["folders"].append(path)
                elif action == "remove":
                    emu.db["folders"] = [f for f in emu.db["folders"] if f != path]
                emu.save_db()
            return self._json({"ok": True, "folders": emu.db["folders"]})
        if p == "/api/scan":
            emu.start_scan(bool(body.get("refetch")))
            return self._json({"ok": True})
        if p == "/api/artsearch":
            term = str(body.get("term") or "").strip()
            if not term:
                return self._json({"results": []})
            try:
                return self._json({"results": emu.artsearch(term)})
            except Exception:
                return self._json({"error": "Couldn't reach Steam — check your internet and try again."}, 502)

        g = emu.db["games"].get(body.get("id", ""))
        if not g:
            return self._json({"error": "unknown game"}, 404)
        if p == "/api/guides":
            return self._json(guides_payload(g, emu.LOCK, emu.save_db))
        if p == "/api/launch":
            res, code = emu.launch(g)
            return self._json(res, code)
        if p == "/api/game":
            err = cover_error(str(body.get("cover") or "").strip(), emu.COVER_URL) if body.get("cover") else None
            if err:
                return self._json({"error": err}, 400)
            with emu.LOCK:
                edit_game(g, body)
                emu.save_db()
            return self._json({"ok": True, "game": g})
        if p == "/api/artapply":
            emu.artapply(g, body.get("appid", 0), body.get("name"))
            return self._json({"ok": True, "game": g})
        if p == "/api/pickimage":
            src = pick_image_file()
            if not src:
                return self._json({"ok": False})
            set_picked_cover(g, src, emu.COVERS_DIR, emu.COVER_URL, emu.LOCK, emu.save_db)
            return self._json({"ok": True, "game": g})
        if p == "/api/refetch":
            emu.refetch(g, str(body.get("name") or "").strip())
            return self._json({"ok": True, "game": g})
        return self._json({"error": "not found"}, 404)

def open_window(url):
    """Fallback only (pywebview missing): Chrome app-mode window, else default browser."""
    for p in (r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
              r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
              r"%LocalAppData%\Google\Chrome\Application\chrome.exe"):
        exe = os.path.expandvars(p)
        if Path(exe).is_file():
            subprocess.Popen([exe, f"--app={url}", "--window-size=1440,900"])
            return
    webbrowser.open(url)

def _set_window_icon():
    """Stamp the taskbar/titlebar icon onto the pywebview window once it exists."""
    try:
        ico = str(ICON_FILE)
        u32 = ctypes.windll.user32
        hwnd = 0
        for _ in range(40):
            hwnd = u32.FindWindowW(None, "Game Center")
            if hwnd:
                break
            time.sleep(0.25)
        if not hwnd:
            return
        LR_LOADFROMFILE = 0x10
        for big, size in ((0, 16), (1, 32)):
            hicon = u32.LoadImageW(None, ico, 1, size, size, LR_LOADFROMFILE)
            if hicon:
                u32.SendMessageW(hwnd, 0x0080, big, hicon)  # WM_SETICON
    except Exception:
        pass

def main():
    load_db()
    COVERS_DIR.mkdir(exist_ok=True)
    emu.init(APP_DIR)
    # always opens on Modern; `--emu` (JARVIS's Emulators node) opens on Emulation
    url = f"http://127.0.0.1:{PORT}" + ("/#emu" if "--emu" in sys.argv else "")
    # Windows SO_REUSEADDR lets a second instance bind the same port — force the OSError instead
    ThreadingHTTPServer.allow_reuse_address = 0
    srv = None
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        pass  # already running — a new window can attach to the existing server
    headless = "--no-browser" in sys.argv
    try:
        import webview
    except ImportError:
        webview = None
    if webview and not headless:
        # true standalone desktop window (Windows' built-in WebView2 — no Chrome/Edge browser)
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Roy.GameCenter")
        except Exception:
            pass
        if srv:
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            threading.Thread(target=run_scan, daemon=True).start()  # pick up Steam installs/uninstalls
            emu.start_scan()                                         # and new / deleted ROMs
        win = webview.create_window("Game Center", url, width=1440, height=900,
                                    background_color="#07090d")
        try:
            win.events.shown += lambda: threading.Thread(target=_set_window_icon, daemon=True).start()
        except Exception:
            threading.Thread(target=_set_window_icon, daemon=True).start()
        webview.start()  # blocks until the window closes; the daemon server exits with it
        return
    if srv is None:
        if not headless:
            open_window(url)
        return
    threading.Thread(target=run_scan, daemon=True).start()
    emu.start_scan()
    if not headless:
        threading.Timer(0.6, lambda: open_window(url)).start()
    print(f"Game Center running at {url}")
    srv.serve_forever()

if __name__ == "__main__":
    main()
