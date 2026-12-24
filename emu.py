"""Emulation library for Game Center (formerly the standalone Emu Center app).

Scans emulator folders for ROMs (Switch, Wii U, GameCube/Wii, N64, SNES, GBA,
DS, 3DS), auto-detects the emulator for each platform, pulls authentic box art
from libretro's public thumbnail library (no key needed) plus descriptions and
ratings from Steam where a match exists, and Nintendo's store for Switch
exclusives. Game Center's server routes `lib: "emu"` requests here; this module
keeps its own library file, lock and scan state so the two libraries never block
each other.
"""
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

UA = {"User-Agent": "Mozilla/5.0 (GameCenter emulation library)"}
CREATE_NO_WINDOW = 0x08000000
COVER_URL = "/emucovers/"   # custom art is served from here (Game Center's own art uses /covers/)

DATA_DIR = DATA_FILE = COVERS_DIR = CACHE_DIR = None   # set by init()
LOCK = threading.Lock()
SCAN = {"scanning": False, "stage": "", "done": 0, "total": 0}
db = {"folders": [], "games": {}, "emus": {}}

DEFAULT_FOLDERS = [r"D:\Emulators", r"R:\Switch", r"R:\Switch 2"]
SEED_VERSION = 2   # bump when DEFAULT_FOLDERS grows so existing libraries pick the new ones up

# ------------------------------------------------------------- platforms

# exts map a ROM file to its platform; emu patterns match the emulator's exe
# stem; args is the launch template ({rom} = full rom path); thumbs are the
# libretro thumbnail folders to try, in order (Switch has none — Steam covers
# the multiplats and Nintendo's store the exclusives).
PLATFORMS = {
    "switch": {"label": "Switch", "exts": {".nsp", ".xci"},
               "emu": ("ryujinx", "yuzu", "suyu", "eden"), "args": ["{rom}"], "thumbs": (),
               "store": "Nintendo Switch"},
    # Switch 2: lichii (an Eden/yuzu descendant) plays .nup packages; yuzu-style `-g <game>`
    "switch2": {"label": "Switch 2", "exts": {".nup"},
                "emu": ("lichii", "eglantine"), "args": ["-g", "{rom}"], "thumbs": (),
                "store": "Nintendo Switch 2"},
    "wiiu":   {"label": "Wii U", "exts": {".rpx", ".wud", ".wux", ".wua"},
               "emu": ("cemu",), "args": ["-g", "{rom}"],
               "thumbs": ("Nintendo - Wii U",)},
    "gcwii":  {"label": "GameCube / Wii", "exts": {".rvz", ".iso", ".gcm", ".wbfs", ".ciso"},
               "emu": ("dolphin",), "args": ["-e", "{rom}"],
               "thumbs": ("Nintendo - GameCube", "Nintendo - Wii")},
    "n64":    {"label": "N64", "exts": {".z64", ".n64", ".v64"},
               "emu": ("project64", "mupen", "simple64", "rmg"), "args": ["{rom}"],
               "thumbs": ("Nintendo - Nintendo 64",)},
    "snes":   {"label": "SNES", "exts": {".sfc", ".smc"},
               "emu": ("snes9x", "bsnes", "mesen"), "args": ["{rom}"],
               "thumbs": ("Nintendo - Super Nintendo Entertainment System",)},
    "gba":    {"label": "GBA", "exts": {".gba"},
               "emu": ("visualboyadvance", "mgba", "vba"), "args": ["{rom}"],
               "thumbs": ("Nintendo - Game Boy Advance",)},
    "ds":     {"label": "DS", "exts": {".nds"},
               "emu": ("desmume", "melonds"), "args": ["{rom}"],
               "thumbs": ("Nintendo - Nintendo DS",)},
    "3ds":    {"label": "3DS", "exts": {".3ds", ".cia"},
               "emu": ("citra", "lime3ds", "azahar"), "args": ["{rom}"],
               "thumbs": ("Nintendo - Nintendo 3DS",)},
}
EXT2PLAT = {e: k for k, v in PLATFORMS.items() for e in v["exts"]}

# ---------------------------------------------------------------- storage

def init(app_dir):
    """Point the library at <app_dir>/emu. The first time, carry over the standalone
    Emu Center's library + caches from its sibling project folder (copied, never moved)."""
    global DATA_DIR, DATA_FILE, COVERS_DIR, CACHE_DIR
    DATA_DIR = Path(app_dir) / "emu"
    DATA_FILE, COVERS_DIR, CACHE_DIR = DATA_DIR / "library.json", DATA_DIR / "covers", DATA_DIR / "cache"
    DATA_DIR.mkdir(exist_ok=True)
    COVERS_DIR.mkdir(exist_ok=True)
    CACHE_DIR.mkdir(exist_ok=True)
    legacy = Path(app_dir).parent / "EmuCenter"
    if not DATA_FILE.exists() and (legacy / "library.json").is_file():
        for sub in ("covers", "cache"):
            if (legacy / sub).is_dir():
                shutil.copytree(legacy / sub, DATA_DIR / sub, dirs_exist_ok=True)
        old = json.loads((legacy / "library.json").read_text(encoding="utf-8"))
        for g in old.get("games", {}).values():   # custom art moves to the emu art route
            if str(g.get("cover") or "").startswith("/covers/"):
                g["cover"] = COVER_URL + g["cover"][len("/covers/"):]
        DATA_FILE.write_text(json.dumps(old, indent=1), encoding="utf-8")
    load_db()

def load_db():
    global db
    if DATA_FILE.exists():
        try:
            db = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    db.setdefault("folders", [])
    db.setdefault("games", {})
    db.setdefault("emus", {})
    # first run (and whenever a new default is added): point at the known emulator homes
    if db.get("seeded") != SEED_VERSION:
        db["seeded"] = SEED_VERSION
        for f in DEFAULT_FOLDERS:
            if Path(f).is_dir() and f not in db["folders"]:
                db["folders"].append(f)

def save_db():
    tmp = DATA_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(db, indent=1), encoding="utf-8")
    for delay in (0.1, 0.3, 0.6, 1.2):
        try:
            tmp.replace(DATA_FILE)
            return
        except PermissionError:
            time.sleep(delay)  # cloud sync can briefly lock the file
    tmp.replace(DATA_FILE)

def library_payload():
    return {"games": list(db["games"].values()), "folders": db["folders"], "scan": SCAN,
            "emus": {PLATFORMS[k]["label"]: v for k, v in db["emus"].items() if k in PLATFORMS},
            "platforms": {k: v["label"] for k, v in PLATFORMS.items()}}

# ---------------------------------------------------------------- scanning

# per-emulator data folders that never hold roms (and can be huge)
SKIP_DIRS = {
    "saves", "save", "states", "battery", "cheats", "screenshots", "config",
    "lang", "languages", "plugin", "plugins", "logs", "log", "textures",
    "texturepacks", "bios", "shaders", "shadercache", "cache", "user", "docs",
    "controllerprofiles", "gameprofiles", "graphicpacks", "firmware", "keys",
    "sys", "usr", "portable", "bis", "nand", "sdcard", "mods", "sfx",
}
# exe stems that look like an emulator but are its helper tools
EMU_JUNK = ("tool", "setup", "install", "updater", "unins", "config", "crash", "cmd")

def norm(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())

def game_id(path):
    return hashlib.md5(str(path).lower().encode()).hexdigest()[:12]

def flip_article(s):
    # "Legend of Zelda, The - ..." -> "The Legend of Zelda - ..." (rom-set style)
    return re.sub(r"^(.*?), (The|A|An)\b", r"\2 \1", s, flags=re.I)

LEAD_IDX = re.compile(r"^\d{4,5}\s*-\s*")            # "0216 - Mario & Luigi ..." (4+ digits: don't eat "007 - Nightfire")
VER_TAG = re.compile(r"\bv\d+([._]\d+)*\b", re.I)     # v2, v1.0.1, v131072
HEX_ID = re.compile(r"\[([0-9A-Fa-f]{16})\]")         # Switch title id
# release-noise suffixes ("BOTW ROMSLAB", "MP4 Switch XCI Base Game", "XC2 Usa") —
# stripped only from the end, in a loop, so titles like "Nintendo Switch Sports" survive
ROM_NOISE_TAIL = re.compile(
    r"[\s\-–+_.]*\b(nsp|xci|switch|roms?lab|eshop|rom|base ?game|updates?( ?\d+)?|upd"
    r"|dlcs?|bonus|usa|japan|jpn|europe|eur|multi\d*)[\s\-–+_.]*$", re.I)

def clean_rom_name(raw):
    s = LEAD_IDX.sub("", raw).replace("_", " ")
    s = re.sub(r"\[.*?\]|\(.*?\)", " ", s)            # dump tags, regions, title ids
    s = VER_TAG.sub(" ", s)
    s = re.sub(r"\b\d+(\.\d+)+\b", " ", s)            # bare dotted versions: "Update 1.0.1"
    s = re.sub(r"\s+", " ", s).strip(" -–+.")
    while True:
        t = ROM_NOISE_TAIL.sub("", s).strip(" -–+.")
        if t == s:
            break
        s = t
    return flip_article(s) or raw

TITLE_ID = re.compile(r"^0[14]00[0-9a-f]{12}$", re.I)   # a ROM named only by its Switch title id

def classify(fname):
    """base / update / dlc — Switch title ids end 000=base, 800=update, else DLC."""
    fname = fname.replace("_", " ")  # underscore names defeat \b word boundaries
    m = HEX_ID.search(fname)
    if m:
        tid = m.group(1).lower()
        return "base" if tid.endswith("000") else "update" if tid.endswith("800") else "dlc"
    if re.search(r"\b(dlcs?|packs?|bonus)\b", fname, re.I):
        return "dlc"
    if re.search(r"\b(update|upd)\b", fname, re.I):
        return "update"
    m = VER_TAG.search(fname)
    if m and int(re.sub(r"[^0-9]", "", m.group(0)) or 0) not in (0, 1, 10, 100, 1000):
        return "update"                               # v1.0.1 / v131072; v0-v1.0.0 count as base
    return "base"

def scan_root(root, emus, roms):
    base_depth = len(Path(root).parts)
    for cur, dirs, files in os.walk(root):
        depth = len(Path(cur).parts) - base_depth
        if depth >= 6:
            dirs[:] = []
        dirs[:] = [d for d in dirs if d.lower() not in SKIP_DIRS]
        for f in files:
            p = Path(cur) / f
            ext = p.suffix.lower()
            if ext == ".exe":
                stem = p.stem.lower()
                if any(j in stem for j in EMU_JUNK):
                    continue
                for plat, cfg in PLATFORMS.items():
                    if any(pat in stem for pat in cfg["emu"]):
                        try:
                            st = p.stat()
                            # newest build wins, so an updated emulator takes over from an
                            # older copy (e.g. a kept "…-old" backup) even when the new build
                            # is a smaller exe. Quantize mtime to the day so same-install files
                            # tie and fall back to biggest (the real emulator over stub/launcher
                            # exes), while a genuinely newer download outranks the old one.
                            rank = (int(st.st_mtime // 86400), st.st_size)
                        except OSError:
                            rank = (0, 0)
                        if rank > emus.get(plat, (None, (-1, -1)))[1]:
                            emus[plat] = (str(p), rank)
            elif ext in EXT2PLAT:
                roms.append((EXT2PLAT[ext], p))

def find_games():
    found, emus, roms = {}, {}, []
    for root in db["folders"]:
        rp = Path(root)
        if rp.is_dir():
            scan_root(rp, emus, roms)
    db["emus"] = {k: v[0] for k, v in emus.items()}
    groups = {}
    for plat, p in roms:
        if p.suffix.lower() == ".rpx":
            # Wii U loadiine layout: "<Game Name> [ID]\code\game.rpx" — the folder is the game
            gfolder = p.parent.parent if p.parent.name.lower() == "code" else p.parent
            if classify(gfolder.name) != "base":
                continue                              # "(UPDATE DATA)" folders etc.
            gid = game_id(gfolder)
            found[gid] = {"id": gid, "name": clean_rom_name(gfolder.name), "platform": plat,
                          "folder": str(gfolder), "exe": str(p), "exes": [str(p)]}
            continue
        # a .nup is one complete packaged game — its "_v131072" is the bundled update, not a patch file
        kind = "base" if p.suffix.lower() == ".nup" else classify(p.stem)
        if kind == "dlc":
            continue
        name = clean_rom_name(p.stem)
        if TITLE_ID.match(name):
            name = f"Switch title {name.upper()}"   # placeholder until the title id resolves (see resolve_names)
        try:
            size = p.stat().st_size
        except OSError:
            size = 0
        groups.setdefault((plat, norm(name)), []).append(
            {"path": p, "kind": kind, "size": size, "name": name})
    # one game per (platform, title): base file boots; updates stay pickable
    for (plat, _), files in groups.items():
        bases = sorted((f for f in files if f["kind"] == "base"), key=lambda f: -f["size"])
        ranked = bases + sorted((f for f in files if f["kind"] != "base"), key=lambda f: -f["size"])
        main = ranked[0]
        gid = game_id(main["path"])
        found[gid] = {"id": gid, "name": main["name"], "platform": plat,
                      "folder": str(main["path"].parent), "exe": str(main["path"]),
                      "exes": [str(f["path"]) for f in ranked[:30]]}
    return found

# ------------------------------------------------- Switch 2 packages + emulator stats

def nup_title_id(path):
    """Title id of a .nup package, read from the game's NPDM (its `META` header with the
    `ACI0` block holding the id) — within the first 64 MB on every package seen so far."""
    try:
        with open(path, "rb") as fh:
            buf = fh.read(64 * 2**20)
    except OSError:
        return None
    for m in re.finditer(rb"META\x00", buf):
        aci = buf.find(b"ACI0", m.start(), m.start() + 0x4000)
        if aci > 0 and aci + 0x18 <= len(buf):
            tid = struct.unpack_from("<Q", buf, aci + 0x10)[0]
            if (tid >> 48) in (0x0100, 0x0400):   # Switch / Switch 2 application ids
                return f"{tid:016X}"
    return None

def is_yuzu_family(exe):
    """yuzu, Eden, Suyu, lichii… share the same portable `user/` layout and stats files."""
    return bool(exe) and any(k in Path(exe).stem.lower() for k in ("yuzu", "eden", "suyu", "lichii", "eglantine"))

def yuzu_user_dir(exe):
    d = Path(exe).parent / "user"
    if not d.is_dir():   # non-portable install keeps it under %APPDATA%
        d = Path(os.environ.get("APPDATA", "")) / Path(exe).stem / "user"
    return d if d.is_dir() else None

def yuzu_stats(exe):
    """{title_id: {name, minutes, last, launches}} from a yuzu-family emulator's own records:
    play_time/playtime.bin (seconds per title), cache/launched.json, and the game names it
    logged when booting (the only place a package's display name is written out)."""
    user = yuzu_user_dir(exe)
    if not user:
        return {}
    out = {}
    def rec(tid):
        return out.setdefault(tid.upper(), {"name": "", "minutes": 0, "last": 0, "launches": 0})
    try:
        b = (user / "play_time" / "playtime.bin").read_bytes()
        for i in range(0, len(b) - 15, 16):
            tid, secs = struct.unpack_from("<QQ", b, i)
            if tid:
                rec(f"{tid:016X}")["minutes"] = secs // 60
    except OSError:
        pass
    try:
        for tid, v in json.loads((user / "cache" / "launched.json").read_text(encoding="utf-8")).items():
            r = rec(tid)
            r["last"], r["launches"] = int(v.get("timestamp") or 0), int(v.get("launch_count") or 0)
    except (OSError, ValueError, AttributeError):
        pass
    for log in sorted((user / "log").glob("*.txt")) if (user / "log").is_dir() else []:
        try:
            txt = log.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for name, tid in re.findall(r"Loading (.+?) \(([0-9A-F]{16})\)", txt):
            rec(tid)["name"] = name.strip()
        for tid, name in re.findall(r"Booting game: ([0-9A-F]{16}) \| ([^|\r\n]+)", txt):
            rec(tid)["name"] = rec(tid)["name"] or re.sub(r"\s*\((?:32|64)-bit\)\s*$", "", name).strip()
    return out

def resolve_names(games):
    """Fill title ids for .nup games (cached per file size+mtime) and swap title-id
    placeholder names for the name the emulator logged; attach emulator play stats."""
    stats = {}
    for plat, exe in db.get("emus", {}).items():
        if is_yuzu_family(exe):
            stats[plat] = yuzu_stats(exe)
    for g in games:
        if g.get("missing"):
            continue
        p = Path(g["exe"])
        if p.suffix.lower() == ".nup":
            try:
                stamp = f"{p.stat().st_size}:{int(p.stat().st_mtime)}"
            except OSError:
                stamp = ""
            if g.get("tid_stamp") != stamp:
                g["title_id"], g["tid_stamp"] = nup_title_id(p), stamp
        st = (stats.get(g.get("platform")) or {}).get((g.get("title_id") or "").upper())
        if st:
            g["emu_minutes"], g["emu_last"], g["emu_launches"] = st["minutes"], st["last"], st["launches"]
            if st["name"] and not g.get("custom_name") and TITLE_ID.match(g["name"].replace("Switch title ", "")):
                g["name"] = st["name"]   # "Switch title 0400…" -> what the emulator calls it
                g["meta_done"] = False   # look the real name up now

# ---------------------------------------------------------------- steam meta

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

ALIAS = {**ROMAN, "plus": "and"}

def toks(s):
    s = s.replace("™", "").replace("®", "").replace("©", "")  # before NFKD: ™ decomposes to "TM"
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()  # Ragnarök -> Ragnarok
    s = s.replace("'", "").replace("’", "").replace("&", " and ").replace("+", " and ")
    out = []
    for w in re.sub(r"[^a-z0-9 ]", " ", s.lower()).split():
        w = ALIAS.get(w, w)
        if len(w) >= 4 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]   # "Luigis"/"Bowsers" == "Luigi"/"Bowser": filenames drop the 's
        out.append(w)
    return out

def match_score(query, candidate):
    """How likely are these the same game? >=50 counts as a match."""
    qt, ct = toks(query), toks(candidate)
    if not qt or not ct:
        return 0
    if qt == ct:
        return 100
    # prefix match is only safe when the leftover words hold no number — else "Hades" eats "Hades II"
    if ct[:len(qt)] == qt and not any(w.isdigit() for w in ct[len(qt):]):
        return 80
    if qt[:len(ct)] == ct and not any(w.isdigit() for w in qt[len(ct):]):
        return 70
    qs, cs = set(qt), set(ct)
    if qs <= cs:                # all words present but buried — penalize bloat
        extra = cs - qs
        if not (extra and all(w.isdigit() for w in extra)):
            return 40 + 20 * len(qs) / len(cs)
    return 40 * len(qs & cs) / len(qs | cs)

EDITION = re.compile(r"\b(ce|dc|goty|remaster(ed)?|definitive|ultimate|complete|deluxe"
                     r"|enhanced|collectors?|anniversary|directors?|cut|edition|hd)\b", re.I)

def steam_lookup(name):
    variants = [name]
    flat = re.sub(r"\s*-\s*", " ", name)
    if flat.lower() != name.lower():
        variants.append(flat)
    bare = re.sub(r"\s+", " ", EDITION.sub(" ", flat)).strip()
    if bare and bare.lower() != flat.lower():
        variants.append(bare)
    searches = [(t, False) for t in variants]
    if len(flat.split()) > 2:
        searches.append((" ".join(flat.split()[:2]), True))
    for term, wide in searches:
        items = storesearch(term)  # network errors propagate: caller retries next scan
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

# ------------------------------------------------------- libretro box art

# libretro's old thumbnail CDN (thumbnails.libretro.com) dropped its per-system
# folders, so box art now comes straight from the canonical GitHub mirror: the
# git tree lists each system's files and raw.githubusercontent serves the images.
THUMB_RAW = "https://raw.githubusercontent.com/libretro-thumbnails"
THUMB_API = "https://api.github.com/repos/libretro-thumbnails"
_thumb_idx = {}   # platform dir -> {normkey: (href, decoded name)}
_thumb_lock = threading.Lock()

def thumb_repo(platdir):
    return platdir.replace(" ", "_")   # "Nintendo - Wii" -> the repo "Nintendo_-_Wii"

def _region_rank(name):
    for pat, r in ((r"\(USA", 3), (r"\(World", 2), (r"\(En[,)]|\(Europe", 1)):
        if re.search(pat, name):
            return r
    return 0

def thumb_key(s):
    # libretro filenames write "&" as "_" ("Mario _ Luigi") — canonicalize by
    # dropping and/&/_ from both sides so all three spellings meet in the middle
    return norm(re.sub(r"\band\b|[&_]", " ", flip_article(s), flags=re.I))

def thumb_index(platdir):
    """Name -> boxart-file index for one libretro platform, cached 30 days on disk."""
    with _thumb_lock:
        if platdir in _thumb_idx:
            return _thumb_idx[platdir]
        cache = CACHE_DIR / f"thumbs2_{norm(platdir)}.json"   # thumbs2_: GitHub-sourced listing
        entries = None
        try:
            c = json.loads(cache.read_text(encoding="utf-8"))
            if time.time() - c["fetched"] < 30 * 86400:
                entries = c["entries"]
        except Exception:
            pass
        if entries is None:
            # GitHub's git tree lists every file in the system's repo in one request
            url = f"{THUMB_API}/{urllib.parse.quote(thumb_repo(platdir))}/git/trees/master?recursive=1"
            req = urllib.request.Request(url, headers={**UA, "Accept": "application/vnd.github+json"})
            tree = None
            for attempt in range(6):
                try:
                    with urllib.request.urlopen(req, timeout=25) as r:
                        tree = json.loads(r.read().decode("utf-8")).get("tree", [])
                    break
                except urllib.error.HTTPError as e:
                    if e.code < 500 or attempt == 5:   # GitHub 5xx on big trees is transient; retry
                        raise
                    time.sleep(2 * (attempt + 1))
            # skip symlinks (mode 120000): raw.githubusercontent serves a symlink's
            # target path as text, not the image, so region/revision aliases would
            # break. Their real target .png is listed too and matches the same key.
            entries = [urllib.parse.quote(t["path"][len("Named_Boxarts/"):])
                       for t in tree if t.get("type") == "blob" and t.get("mode") != "120000"
                       and t["path"].startswith("Named_Boxarts/") and t["path"].endswith(".png")]
            CACHE_DIR.mkdir(exist_ok=True)
            cache.write_text(json.dumps({"fetched": time.time(), "entries": entries}),
                             encoding="utf-8")
        idx = {}
        for href in entries:
            dec = urllib.parse.unquote(href)[:-4]
            bare = re.sub(r"\(.*?\)|\[.*?\]", " ", dec)
            key = thumb_key(re.sub(r"\s+", " ", bare).strip())
            if not key:
                continue
            if key not in idx or _region_rank(dec) > _region_rank(idx[key][1]):
                idx[key] = (href, dec)
        _thumb_idx[platdir] = idx
        return idx

def libretro_lookup(name, platform):
    """Boxart (and title-screen header) URLs from libretro thumbnails, or None."""
    cfg = PLATFORMS.get(platform) or {}
    for platdir in cfg.get("thumbs", ()):
        idx = thumb_index(platdir)   # network errors propagate: retried next scan
        keys = [thumb_key(name)]
        if name.rstrip().endswith(" 1"):
            keys.append(thumb_key(name.rstrip()[:-2]))  # "Donkey Kong Country 1"
        href = next((idx[k][0] for k in keys if k in idx), None)
        if not href:  # fuzzy pass for region/subtitle drift
            best, score = None, 0
            for h, dec in idx.values():
                s = match_score(name, re.sub(r"\(.*?\)|\[.*?\]", " ", dec).strip())
                if s > score:
                    best, score = h, s
            if score >= 60:
                href = best
        if href:
            root = f"{THUMB_RAW}/{urllib.parse.quote(thumb_repo(platdir))}/master"
            art = {"cover": f"{root}/Named_Boxarts/{href}"}
            snap = f"{root}/Named_Snaps/{href}"
            if url_ok(snap):
                art["header"] = snap
            return art
    return None

# Nintendo's own store search (same public Algolia endpoint nintendo.com uses) —
# the only no-key source of box art for Switch exclusives (Zelda, Mario, Metroid…)
NIN_APP, NIN_KEY = "U3B6GR4UA3", "a29c6927638bfd8cee23993e51e721c9"

def nintendo_lookup(name, store_platform="Nintendo Switch"):
    body = json.dumps({"query": name, "hitsPerPage": 12}).encode()
    req = urllib.request.Request(
        f"https://{NIN_APP.lower()}-dsn.algolia.net/1/indexes/store_game_en_us/query",
        data=body, headers={**UA, "Content-Type": "application/json",
                            "x-algolia-application-id": NIN_APP,
                            "x-algolia-api-key": NIN_KEY})
    with urllib.request.urlopen(req, timeout=12) as r:
        hits = json.loads(r.read().decode("utf-8")).get("hits", [])
    hits = [h for h in hits
            if h.get("topLevelCategoryCode") == "GAMES" and h.get("productImage")]
    def sc(h):  # nudge the right console's release above bundles / the other console's edition
        return match_score(name, h.get("title") or "") + (5 if h.get("platform") == store_platform else 0)
    best = max(hits, key=sc, default=None)
    if not best or match_score(name, best.get("title") or "") < 50:
        return None
    img = f"https://assets.nintendo.com/image/upload/f_auto,q_auto,w_600/{best['productImage']}"
    meta = {"cover": img, "header": img,
            "nintendo_name": re.sub(r"\s+", " ", re.sub(r"[™®©]", "", best.get("title") or "")).strip(),
            "nintendo_platform": best.get("platform") or "",
            "description": best.get("description", ""),
            "genres": best.get("genres") or [],
            "released": (best.get("releaseDateDisplay") or str(best.get("releaseDate") or ""))[:10]}
    if best.get("url"):
        meta["website"] = f"https://www.nintendo.com{best['url']}"
    return meta

def fetch_meta(g, force_name=None):
    name = force_name or g["name"]
    plat = g.get("platform")
    cfg = PLATFORMS.get(plat) or {}
    lr = st = nn = None
    err = False
    if plat == "switch2":
        # Nintendo's store first: it's the only source that knows Switch 2 releases, and it
        # gives the official title (file names are often just a title id or a nickname)
        if not TITLE_ID.match(name.replace("Switch title ", "")):
            try:
                nn = nintendo_lookup(name, cfg.get("store", "Nintendo Switch"))
            except Exception:
                err = True
        if nn and nn.get("nintendo_name"):
            name = nn["nintendo_name"]
            if not g.get("custom_name"):
                g["name"] = name
    try:
        lr = libretro_lookup(name, plat)
    except Exception:
        err = True
    try:
        st = steam_lookup(name) if not TITLE_ID.match(name.replace("Switch title ", "")) else None
    except Exception:
        err = True
    if not st and not nn and plat == "switch":
        try:
            nn = nintendo_lookup(name, cfg.get("store", "Nintendo Switch"))
        except Exception:
            err = True
    if not err:
        g["meta_done"] = True  # a network error leaves this unset so the next scan retries
    if nn and st and plat == "switch2":
        # Switch 2: Nintendo's art + description, Steam's ratings for a multiplatform title
        meta = {**{k: v for k, v in st.items() if k not in ("cover", "header")}, **nn}
    else:
        meta = st or nn or {}
    if lr:
        meta["cover"] = lr["cover"]      # authentic box art beats Steam capsule art
        meta.setdefault("header", lr.get("header"))
    if meta:
        g["meta"] = meta
        if not g.get("custom_cover"):
            g["cover"] = meta.get("cover") or meta.get("header")

# ---------------------------------------------------------------- scan job

def run_scan(refetch=False):
    SCAN.update(scanning=True, stage="Scanning emulator folders…", done=0, total=0)
    try:
        while True:
            scan_once(refetch)
            refetch = False
            if not SCAN.pop("queued", False):  # folder added mid-scan -> go again
                break
    finally:
        SCAN.update(scanning=False, stage="", done=0, total=0)

def start_scan(refetch=False):
    if SCAN["scanning"]:
        SCAN["queued"] = True  # picked up by run_scan's loop
    else:
        threading.Thread(target=run_scan, kwargs={"refetch": refetch}, daemon=True).start()

def scan_once(refetch):
    SCAN.update(stage="Scanning emulator folders…", done=0, total=0)
    found = find_games()
    with LOCK:
        for gid, g in found.items():
            old = db["games"].get(gid)
            if old:
                old.update(missing=False, folder=g["folder"], exes=g["exes"],
                           platform=g["platform"])
                if not old.get("custom_exe") or not Path(old["exe"]).exists():
                    old["exe"], old["custom_exe"] = g["exe"], False
                if not old.get("custom_name"):
                    old["name"] = g["name"]
                continue
            g.update(added=time.time(), favorite=False, hidden=False,
                     playCount=0, lastPlayed=0, missing=False,
                     meta=None, cover=None, meta_done=False)
            # renamed/moved rom? adopt stats+meta from the entry it used to be
            donor = next((o for o in db["games"].values()
                          if (o.get("missing") or not Path(o["exe"]).exists())
                          and o["id"] not in found and
                          {Path(x).name.lower() for x in o.get("exes", [])} ==
                          {Path(x).name.lower() for x in g["exes"]}), None)
            if donor:
                for k in ("favorite", "hidden", "playCount", "lastPlayed", "added", "meta",
                          "cover", "meta_done", "custom_name", "custom_cover"):
                    if k in donor:
                        g[k] = donor[k]
                if donor.get("custom_name"):
                    g["name"] = donor["name"]
                del db["games"][donor["id"]]
            db["games"][gid] = g
        # drop games that live under no tracked folder (folder removed in settings)
        roots = [r.lower().rstrip("\\/") for r in db["folders"]]
        def root_of(f):
            fl = f.lower()
            return next((r for r in roots if fl == r or fl.startswith(r + os.sep) or fl.startswith(r + "/")), None)
        db["games"] = {gid: g for gid, g in db["games"].items() if root_of(g["folder"])}
        # a rom that vanished was deleted -> drop its entry outright. But if the
        # whole tracked root is unreachable (unplugged drive) keep it flagged
        # "missing" so stats and custom art survive the drive coming back.
        gone = [gid for gid, g in db["games"].items()
                if gid not in found and not Path(g["exe"]).exists()]
        for gid in gone:
            r = root_of(db["games"][gid]["folder"])
            if r and Path(r).is_dir():
                del db["games"][gid]
                for f in COVERS_DIR.glob(f"{gid}.*"):  # tidy orphaned custom art
                    try:
                        f.unlink()
                    except OSError:
                        pass
            else:
                db["games"][gid]["missing"] = True
        resolve_names(list(db["games"].values()))
        save_db()
    todo = [g for g in db["games"].values()
            if not g["missing"] and (refetch or not g.get("meta_done"))]
    SCAN["total"] = len(todo)
    for i, g in enumerate(todo):
        if not refetch and g.get("meta_done"):
            SCAN["done"] = i + 1
            continue  # user fixed it via the art picker while this scan was running
        SCAN.update(stage=f"Art & info: {g['name']}")
        fetch_meta(g)
        SCAN["done"] = i + 1
        with LOCK:
            save_db()
        time.sleep(0.35)  # be polite to Steam / libretro

# ---------------------------------------------------------------- actions

def launch(g):
    """Boot a ROM through its platform's emulator -> (response, http status)."""
    rom = Path(g["exe"])
    if not rom.exists():
        return {"error": f"ROM not found: {rom}"}, 400
    cfg = PLATFORMS.get(g.get("platform")) or {}
    emu = db.get("emus", {}).get(g.get("platform"))
    if not emu or not Path(emu).is_file():
        return {"error": f"No {cfg.get('label', '?')} emulator found — "
                         "rescan, or add the folder that holds it."}, 400
    args = [emu] + [a.replace("{rom}", str(rom)) for a in cfg.get("args", ["{rom}"])]
    try:
        subprocess.Popen(args, cwd=str(Path(emu).parent),
                         creationflags=CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)
    except OSError as e:
        return {"error": str(e)}, 500
    with LOCK:
        g["playCount"] = g.get("playCount", 0) + 1
        g["lastPlayed"] = time.time()
        save_db()
    return {"ok": True}, 200

def artsearch(term):
    cdn = "https://cdn.cloudflare.steamstatic.com/steam/apps"
    return [{"appid": it["id"], "name": it.get("name", ""), "store": "Steam",
             "cover": f"{cdn}/{it['id']}/library_600x900.jpg",
             "header": f"{cdn}/{it['id']}/header.jpg"} for it in storesearch(term)[:8]]

def artapply(g, appid, name):
    """User clicked a specific Steam result — adopt its art, info, and proper title."""
    meta = app_meta(int(appid), str(name or ""))
    with LOCK:
        g["meta"], g["meta_done"] = meta, True
        g["custom_cover"] = False
        g["cover"] = meta["cover"] or meta["header"]
        g.pop("guides", None)   # different game identity -> fresh guide links
        if meta.get("steam_name"):
            g["name"], g["custom_name"] = meta["steam_name"], True
        save_db()

def refetch(g, name):
    with LOCK:
        if name:
            g["name"], g["custom_name"] = name, True
        # explicit refetch: drop whatever was matched before
        g["custom_cover"] = False
        g["meta"], g["cover"] = None, None
        g.pop("guides", None)
    fetch_meta(g, force_name=name or None)
    with LOCK:
        save_db()
