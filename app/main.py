import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import unquote

import yt_dlp
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

DATA = Path(os.environ.get("DATA_DIR", "/data"))
MEDIA = DATA / "media"
COOKIES = Path(os.environ.get("COOKIES_FILE", str(DATA / "cookies.txt")))
VIDEO_EXT = {".mp4", ".webm", ".mkv", ".mov"}
THUMB_EXT = {".jpg", ".jpeg", ".png", ".webp"}
MAX_UPLOAD = int(os.environ.get("MAX_UPLOAD_MB", "500")) * 1024 * 1024
MAX_SIDE = int(os.environ.get("VIDEO_MAX_SIDE", "720"))  # krótszy bok filmu w px, 0 = bez zmniejszania
CRF = os.environ.get("VIDEO_CRF", "28")                   # jakość H.264: wyższa liczba = mniejszy plik
AUDIO_KBPS = os.environ.get("AUDIO_KBPS", "96")

# ---------------------------------------------------------------- database

MEDIA.mkdir(parents=True, exist_ok=True)
_lock = threading.Lock()
DB_FILE = DATA / "nagielbaum-gym.db"
_legacy = DATA / "eddie-brock.db"  # dawna nazwa pliku bazy
if _legacy.exists() and not DB_FILE.exists():
    _legacy.rename(DB_FILE)
db = sqlite3.connect(DB_FILE, check_same_thread=False)
db.row_factory = sqlite3.Row
EXERCISES = """CREATE TABLE IF NOT EXISTS exercises(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    url TEXT NOT NULL,
    source_key TEXT,
    title TEXT NOT NULL DEFAULT '',
    uploader TEXT,
    source_description TEXT,
    status TEXT NOT NULL DEFAULT 'queued',
    error TEXT,
    video TEXT,
    thumb TEXT,
    duration REAL,
    kind TEXT NOT NULL DEFAULT 'reps',
    steps TEXT NOT NULL DEFAULT '[]',
    tags TEXT NOT NULL DEFAULT '[]',
    body TEXT NOT NULL DEFAULT '[]',
    notes TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    UNIQUE(user_id, source_key)
)"""
old_cols = [c["name"] for c in db.execute("PRAGMA table_info(exercises)")]
if old_cols and "user_id" not in old_cols:  # migracja z wersji bez kont
    db.execute("ALTER TABLE exercises RENAME TO exercises_old")
    db.execute(EXERCISES)
    new_cols = {c["name"] for c in db.execute("PRAGMA table_info(exercises)")}
    names = ", ".join(c for c in old_cols if c in new_cols)
    db.execute(f"INSERT INTO exercises({names}) SELECT {names} FROM exercises_old")
    db.execute("DROP TABLE exercises_old")
else:
    db.execute(EXERCISES)
if "body" not in {c["name"] for c in db.execute("PRAGMA table_info(exercises)")}:
    db.execute("ALTER TABLE exercises ADD COLUMN body TEXT NOT NULL DEFAULT '[]'")
db.execute(
    """CREATE TABLE IF NOT EXISTS users(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT NOT NULL UNIQUE COLLATE NOCASE,
        pw TEXT NOT NULL,
        is_admin INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL)"""
)
db.execute("CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, expires REAL NOT NULL)")
db.execute(
    """CREATE TABLE IF NOT EXISTS history(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        exercise_id INTEGER,
        title TEXT NOT NULL,
        done_at REAL NOT NULL)"""
)
VIDEOS = """CREATE TABLE IF NOT EXISTS videos(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    series_id INTEGER NOT NULL,
    user_id INTEGER,
    title TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    source_key TEXT,
    status TEXT NOT NULL DEFAULT 'queued',
    error TEXT,
    video TEXT,
    thumb TEXT,
    duration REAL,
    uploader TEXT,
    source_description TEXT,
    created_at REAL NOT NULL
)"""
_had_videos = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='videos'").fetchone()
db.execute(VIDEOS)
if not _had_videos:
    # migracja: dotychczasowy film serii staje się jej pierwszym filmem (id filmu = id serii,
    # więc pliki zostają tam, gdzie są), a wszystkie ćwiczenia wskazują na ten film
    for _r in db.execute("SELECT * FROM exercises WHERE url<>'' AND url NOT LIKE 'blank:%'").fetchall():
        if _r["status"] == "uploading":
            continue
        db.execute(
            """INSERT INTO videos(id, series_id, user_id, title, url, source_key, status, error, video, thumb,
               duration, uploader, source_description, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (_r["id"], _r["id"], _r["user_id"], _r["title"], _r["url"], _r["source_key"], _r["status"], _r["error"],
             _r["video"], _r["thumb"], _r["duration"], _r["uploader"], _r["source_description"], _r["created_at"]),
        )
        _steps = [({**x} if isinstance(x, dict) else {"name": x, "type": "reps", "sets": 1, "value": 10})
                  for x in json.loads(_r["steps"])]
        for _x in _steps:
            _x["video_id"] = _r["id"]
        db.execute("UPDATE exercises SET steps=?, status='ready' WHERE id=?",
                   (json.dumps(_steps, ensure_ascii=False), _r["id"]))
# po restarcie przerwane pobieranie wraca do kolejki
db.execute("UPDATE videos SET status='queued' WHERE status='downloading'")
# przerwane wysyłanie pliku nie zostawia po sobie wpisu
for _r in db.execute("SELECT id FROM videos WHERE status='uploading'").fetchall():
    shutil.rmtree(MEDIA / str(_r["id"]), ignore_errors=True)
db.execute("DELETE FROM videos WHERE status='uploading'")
db.execute("DELETE FROM exercises WHERE status='uploading'")
db.commit()


def rows(sql, args=()):
    with _lock:
        return db.execute(sql, args).fetchall()


def run(sql, args=()):
    with _lock:
        cur = db.execute(sql, args)
        db.commit()
        return cur.lastrowid


def get_row(eid, uid):
    r = rows("SELECT * FROM exercises WHERE id=? AND user_id=?", (eid, uid))
    if not r:
        raise HTTPException(404, "Nie ma takiego ćwiczenia")
    return r[0]


def norm_step(s):
    if isinstance(s, str):  # stary format: sam tekst
        s = {"name": s, "type": "reps", "sets": 1, "value": 10}
    return {"start": None, "end": None, "video_id": None, **s}


def dir_size(p):
    """Suma rozmiarów plików w katalogu filmu (film, miniatura, ewentualny plik tymczasowy)."""
    try:
        return sum(f.stat().st_size for f in p.iterdir() if f.is_file())
    except OSError:
        return 0


def video_out(v):
    d = {k: v[k] for k in ("id", "series_id", "title", "status", "error", "duration", "uploader", "source_description")}
    d["video_url"] = f"/media/{v['video']}" if v["video"] else None
    d["thumb_url"] = f"/media/{v['thumb']}" if v["thumb"] else None
    d["link"] = v["url"] if v["url"].startswith("http") else None
    d["size"] = dir_size(MEDIA / str(v["id"]))
    return d


def series_out(r, vids):
    d = dict(r)
    for k in ("url", "source_key", "uploader", "source_description", "status", "error", "video", "thumb",
              "duration", "kind", "user_id"):
        d.pop(k, None)
    d["steps"] = [norm_step(s) for s in json.loads(d["steps"])]
    d["tags"] = json.loads(d["tags"])
    d["body"] = json.loads(d["body"])
    d["videos"] = [video_out(v) for v in vids]
    return d


def series_list(uid, eid=None):
    ss = rows("SELECT * FROM exercises WHERE user_id=?" + (" AND id=?" if eid else "") + " ORDER BY id DESC",
              (uid, eid) if eid else (uid,))
    by = {}
    for v in rows("SELECT * FROM videos WHERE user_id=? ORDER BY id", (uid,)):
        by.setdefault(v["series_id"], []).append(v)
    return [series_out(s, by.get(s["id"], [])) for s in ss]


def series_one(uid, eid):
    r = series_list(uid, eid)
    if not r:
        raise HTTPException(404, "Nie ma takiej serii")
    return r[0]


def source_key(url):
    for pat in (
        r"instagram\.com/(?:[\w.]+/)?(?:p|reel|reels|tv)/([\w-]+)",
        r"(?:v=|youtu\.be/|shorts/)([\w-]{11})",
    ):
        m = re.search(pat, url)
        if m:
            return m.group(1)
    return url.strip()


def first_sentence(text):
    line = next((l.strip() for l in (text or "").splitlines() if l.strip()), "")
    m = re.match(r"(.+?[.!?])(\s|$)", line)
    return (m.group(1) if m else line)[:80]


def probe_duration(path):
    try:
        o = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=30,
        ).stdout.strip()
        return float(o)
    except Exception:
        return None


# ---------------------------------------------------------------- downloader


def fail(eid, msg):
    run("UPDATE videos SET status='error', error=? WHERE id=?", (msg[-400:], eid))


def download(r):
    """Pobiera film bezpośrednio przez yt-dlp do własnego wolumenu aplikacji."""
    dest = MEDIA / str(r["id"])
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    opts = {
        "outtmpl": str(dest / "video.%(ext)s"),
        "format": "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b",
        "merge_output_format": "mp4",
        "writethumbnail": True,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
    }
    if COOKIES.exists():
        opts["cookiefile"] = str(COOKIES)
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(r["url"], download=True)
    except Exception:
        shutil.rmtree(dest, ignore_errors=True)
        raise

    files = [p for p in dest.iterdir() if p.name.startswith("video.")]
    video = next((p for p in files if p.suffix.lower() in VIDEO_EXT), None)
    thumb = next((p for p in files if p.suffix.lower() in THUMB_EXT), None)
    if not video:
        raise RuntimeError("yt-dlp nie zapisał pliku wideo")
    video = optimize_downloaded(video, dest)

    desc = info.get("description") or ""
    title = r["title"] or first_sentence(desc) or info.get("uploader") or f"Film {r['id']}"
    run(
        """UPDATE videos SET status='ready', error=NULL, video=?, thumb=?, duration=?, uploader=?,
           source_description=?, title=? WHERE id=?""",
        (
            f"{r['id']}/{video.name}",
            f"{r['id']}/{thumb.name}" if thumb else None,
            info.get("duration") or probe_duration(video),
            info.get("uploader"),
            desc,
            title,
            r["id"],
        ),
    )
    run("UPDATE exercises SET title=? WHERE id=? AND title=''", (title, r["series_id"]))  # seria bez nazwy dostaje nazwę z filmu


def run_ff(cmd, timeout=1800):
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        tail = (p.stderr or "").strip().splitlines()[-1:] or ["nieznany błąd"]
        raise RuntimeError(f"ffmpeg: {tail[0][:200]}")
    return p.stdout


def probe_video(path):
    """Zwraca kodek, wymiary i długość pierwszego strumienia wideo (albo None)."""
    try:
        d = json.loads(run_ff(["ffprobe", "-v", "error", "-print_format", "json",
                               "-show_streams", "-show_format", str(path)], 60))
    except Exception:
        return None
    v = next((x for x in d.get("streams", [])
              if x.get("codec_type") == "video" and not x.get("disposition", {}).get("attached_pic")), None)
    if not v:
        return None
    dur = float(d.get("format", {}).get("duration") or v.get("duration") or 0) or None
    return {"codec": v.get("codec_name"), "w": v.get("width") or 0, "h": v.get("height") or 0, "duration": dur}


def transcode(src, dst):
    """MP4 (H.264 + AAC), krótszy bok maks. MAX_SIDE px (mniejszych filmów nie powiększa)."""
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?", "-sn"]
    if MAX_SIDE > 0:
        cmd += ["-vf", f"scale='if(gt(iw,ih),-2,min({MAX_SIDE},iw))':'if(gt(iw,ih),min({MAX_SIDE},ih),-2)'"]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", CRF, "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", f"{AUDIO_KBPS}k", "-movflags", "+faststart", str(dst)]
    run_ff(cmd)


def optimize_downloaded(video, dest):
    """Film z linku: konwertuje tylko, gdy kodek nie jest H.264 albo film jest większy niż limit."""
    meta = probe_video(video)
    too_big = MAX_SIDE > 0 and meta and min(meta["w"], meta["h"]) > MAX_SIDE
    if not meta or (meta["codec"] == "h264" and not too_big):
        return video
    tmp = dest / "video_opt.mp4"
    try:
        transcode(video, tmp)
    except Exception:
        tmp.unlink(missing_ok=True)
        return video  # zostaw oryginał, jeśli konwersja się nie uda
    video.unlink(missing_ok=True)
    return tmp.rename(dest / "video.mp4")


def process_upload(r):
    """Sprawdza wgrany plik, kompresuje go do MP4 (H.264) i robi miniaturę."""
    dest = MEDIA / str(r["id"])
    src, mp4, thumb = dest / "upload.tmp", dest / "video.mp4", dest / "thumb.jpg"
    meta = probe_video(src)
    if not meta:
        raise RuntimeError("To nie wygląda na plik wideo")
    duration = meta["duration"]
    transcode(src, mp4)
    try:
        run_ff(["ffmpeg", "-y", "-v", "error", "-ss", str(min(1.0, (duration or 2) / 2)), "-i", str(mp4),
                "-frames:v", "1", "-vf", "scale=480:-2", str(thumb)], 120)
        thumb_rel = f"{r['id']}/thumb.jpg"
    except Exception:
        thumb_rel = None
    src.unlink(missing_ok=True)
    run("UPDATE videos SET status='ready', error=NULL, video=?, thumb=?, duration=? WHERE id=?",
        (f"{r['id']}/video.mp4", thumb_rel, duration, r["id"]))


def worker():
    while True:
        try:
            proc = rows("SELECT * FROM videos WHERE status='processing' ORDER BY id LIMIT 1")
            if proc:
                try:
                    process_upload(proc[0])
                except Exception as e:
                    fail(proc[0]["id"], str(e))
                continue
            queued = rows("SELECT * FROM videos WHERE status='queued' ORDER BY id LIMIT 1")
            if not queued:
                time.sleep(3)
                continue
            r = queued[0]
            run("UPDATE videos SET status='downloading', error=NULL WHERE id=?", (r["id"],))
            try:
                download(r)
            except Exception as e:
                fail(r["id"], re.sub(r"\x1b\[[0-9;]*m", "", str(e)))
        except Exception as e:
            print("worker:", e, flush=True)
            time.sleep(5)


@asynccontextmanager
async def lifespan(_):
    threading.Thread(target=worker, daemon=True).start()
    yield


# ---------------------------------------------------------------- konta

SESSION_DAYS = 30
FAILS = {}  # login -> (liczba błędów, czas ostatniego błędu)


def hash_pw(pw):
    salt = os.urandom(16)
    return salt.hex() + ":" + hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1).hex()


def check_pw(pw, stored):
    salt, h = stored.split(":")
    calc = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1).hex()
    return hmac.compare_digest(calc, h)


def sha(token):
    return hashlib.sha256(token.encode()).hexdigest()


def current_user(request: Request):
    tok = request.cookies.get("ng_session")
    if tok:
        r = rows(
            "SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token=? AND s.expires>?",
            (sha(tok), time.time()),
        )
        if r:
            return r[0]
    raise HTTPException(401, "Zaloguj się")


def admin_user(user=Depends(current_user)):
    if not user["is_admin"]:
        raise HTTPException(403, "Tylko dla administratora")
    return user


def start_session(response, uid):
    tok = secrets.token_urlsafe(32)
    run("DELETE FROM sessions WHERE expires<?", (time.time(),))
    run("INSERT INTO sessions(token, user_id, expires) VALUES(?,?,?)",
        (sha(tok), uid, time.time() + SESSION_DAYS * 86400))
    response.set_cookie("ng_session", tok, max_age=SESSION_DAYS * 86400, httponly=True, samesite="lax")


def pub(u):
    return {"id": u["id"], "username": u["username"], "admin": bool(u["is_admin"])}


def valid_password(pw):
    if len(pw) < 8:
        raise HTTPException(400, "Hasło musi mieć co najmniej 8 znaków")


app = FastAPI(title="Nagielbaum Gym", lifespan=lifespan)


class Creds(BaseModel):
    username: str
    password: str


class NewPw(BaseModel):
    new: str


class PwChange(BaseModel):
    old: str
    new: str


@app.get("/api/session")
def session(request: Request):
    try:
        user = pub(current_user(request))
    except HTTPException:
        user = None
    return {"user": user, "needs_setup": not rows("SELECT 1 FROM users LIMIT 1"),
            "max_upload_mb": MAX_UPLOAD // 2**20}


@app.post("/api/setup")
def setup(body: Creds, response: Response):
    if rows("SELECT 1 FROM users LIMIT 1"):
        raise HTTPException(403, "Konto administratora już istnieje")
    name = body.username.strip()
    if not name:
        raise HTTPException(400, "Podaj login")
    valid_password(body.password)
    uid = run("INSERT INTO users(username, pw, is_admin, created_at) VALUES(?,?,1,?)",
              (name, hash_pw(body.password), time.time()))
    run("UPDATE exercises SET user_id=? WHERE user_id IS NULL", (uid,))  # stare wpisy trafiają do admina
    run("UPDATE videos SET user_id=? WHERE user_id IS NULL", (uid,))
    start_session(response, uid)
    return {"status": "ok"}


@app.post("/api/login")
def login(body: Creds, response: Response):
    name = body.username.strip()
    n, t = FAILS.get(name.lower(), (0, 0))
    recent = time.time() - t < 60
    if n >= 5 and recent:
        raise HTTPException(429, "Za dużo prób. Spróbuj za minutę")
    r = rows("SELECT * FROM users WHERE username=?", (name,))
    if not r or not check_pw(body.password, r[0]["pw"]):
        FAILS[name.lower()] = (n + 1 if recent else 1, time.time())
        raise HTTPException(401, "Zły login lub hasło")
    FAILS.pop(name.lower(), None)
    start_session(response, r[0]["id"])
    return {"status": "ok"}


@app.post("/api/logout")
def logout(request: Request, response: Response):
    tok = request.cookies.get("ng_session")
    if tok:
        run("DELETE FROM sessions WHERE token=?", (sha(tok),))
    response.delete_cookie("ng_session")
    return {"status": "ok"}


@app.post("/api/me/password")
def change_password(body: PwChange, user=Depends(current_user)):
    if not check_pw(body.old, user["pw"]):
        raise HTTPException(400, "Obecne hasło jest nieprawidłowe")
    valid_password(body.new)
    run("UPDATE users SET pw=? WHERE id=?", (hash_pw(body.new), user["id"]))
    return {"status": "ok"}


@app.get("/api/users")
def list_users(_=Depends(admin_user)):
    return [pub(u) for u in rows("SELECT * FROM users ORDER BY id")]


@app.post("/api/users")
def add_user(body: Creds, _=Depends(admin_user)):
    name = body.username.strip()
    if not name:
        raise HTTPException(400, "Podaj login")
    valid_password(body.password)
    if rows("SELECT 1 FROM users WHERE username=?", (name,)):
        raise HTTPException(409, "Taki login już istnieje")
    run("INSERT INTO users(username, pw, is_admin, created_at) VALUES(?,?,0,?)",
        (name, hash_pw(body.password), time.time()))
    return {"status": "ok"}


@app.post("/api/users/{uid}/password")
def reset_password(uid: int, body: NewPw, _=Depends(admin_user)):
    valid_password(body.new)
    run("UPDATE users SET pw=? WHERE id=?", (hash_pw(body.new), uid))
    run("DELETE FROM sessions WHERE user_id=?", (uid,))
    return {"status": "ok"}


@app.delete("/api/users/{uid}")
def delete_user(uid: int, admin=Depends(admin_user)):
    if uid == admin["id"]:
        raise HTTPException(400, "Nie możesz usunąć własnego konta")
    for r in rows("SELECT id FROM videos WHERE user_id=?", (uid,)):
        shutil.rmtree(MEDIA / str(r["id"]), ignore_errors=True)
    run("DELETE FROM videos WHERE user_id=?", (uid,))
    run("DELETE FROM exercises WHERE user_id=?", (uid,))
    run("DELETE FROM sessions WHERE user_id=?", (uid,))
    run("DELETE FROM history WHERE user_id=?", (uid,))
    run("DELETE FROM users WHERE id=?", (uid,))
    return {"status": "ok"}


# ---------------------------------------------------------------- serie i filmy

REGIONS = {"neck", "shoulders", "chest", "biceps", "triceps", "forearms", "abs", "hips",
           "upper_back", "lower_back", "glutes", "quads", "hamstrings", "calves"}


class NewExercise(BaseModel):
    url: str
    title: str = ""
    tags: list[str] = Field(default_factory=list)


class Step(BaseModel):
    name: str
    type: Literal["reps", "time"] = "reps"  # powtórzenia albo sekundy
    sets: int = Field(1, ge=1, le=99)
    value: int = Field(10, ge=1, le=9999)
    video_id: int | None = None  # film z tej serii, z którego jest ćwiczenie (albo brak)
    start: float | None = Field(None, ge=0)  # fragment filmu, w sekundach
    end: float | None = Field(None, ge=0)


class Patch(BaseModel):
    title: str | None = None
    steps: list[Step] | None = None
    tags: list[str] | None = None
    body: list[str] | None = None  # partie ciała (klucze z REGIONS)
    notes: str | None = None


class Blank(BaseModel):
    title: str


class AttachLink(BaseModel):
    url: str
    title: str = ""


class VideoPatch(BaseModel):
    title: str


class Done(BaseModel):
    exercise_id: int


def get_video(vid, uid):
    r = rows("SELECT * FROM videos WHERE id=? AND user_id=?", (vid, uid))
    if not r:
        raise HTTPException(404, "Nie ma takiego filmu")
    return r[0]


def file_title(fname, title):
    return (title.strip() or Path(fname).stem.strip() or "Nowy film")[:200]


async def save_body(request, path):
    size = 0
    with open(path, "wb") as f:
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_UPLOAD:
                raise HTTPException(413, f"Plik jest za duży (limit {MAX_UPLOAD // 2**20} MB)")
            f.write(chunk)
    if size == 0:
        raise HTTPException(400, "Plik jest pusty")


def too_big(request):
    if int(request.headers.get("content-length") or 0) > MAX_UPLOAD:
        raise HTTPException(413, f"Plik jest za duży (limit {MAX_UPLOAD // 2**20} MB)")


def add_video_row(sid, uid, title, url, status, key=None):
    return run("INSERT INTO videos(series_id, user_id, title, url, source_key, status, created_at) VALUES(?,?,?,?,?,?,?)",
               (sid, uid, title, url, key, status, time.time()))


def drop_video_refs(sid, vid):
    r = rows("SELECT steps FROM exercises WHERE id=?", (sid,))[0]
    steps = [norm_step(s) for s in json.loads(r["steps"])]
    for s in steps:
        if s.get("video_id") == vid:
            s["video_id"] = s["start"] = s["end"] = None
    run("UPDATE exercises SET steps=? WHERE id=?", (json.dumps(steps, ensure_ascii=False), sid))


# --- serie

@app.post("/api/exercises/blank")
def add_blank(body: Blank, user=Depends(current_user)):
    title = body.title.strip()
    if not title:
        raise HTTPException(400, "Podaj nazwę serii")
    sid = run("INSERT INTO exercises(user_id, url, source_key, title, status, created_at) VALUES(?,?,NULL,?,'ready',?)",
              (user["id"], "", title[:200], time.time()))
    return series_one(user["id"], sid)


@app.post("/api/exercises/upload")
async def upload_exercise(request: Request, title: str = "", user=Depends(current_user)):
    """Nowa seria z jednym wgranym filmem."""
    uid = user["id"]
    too_big(request)
    fname = unquote(request.headers.get("x-filename", ""))
    name = file_title(fname, title)
    sid = run("INSERT INTO exercises(user_id, url, source_key, title, status, created_at) VALUES(?,?,NULL,?,'uploading',?)",
              (uid, "", name, time.time()))
    vid = add_video_row(sid, uid, name, f"upload:{fname[:200]}", "uploading")
    dest = MEDIA / str(vid)
    dest.mkdir(parents=True, exist_ok=True)
    try:
        await save_body(request, dest / "upload.tmp")
    except BaseException:
        run("DELETE FROM videos WHERE id=?", (vid,))
        run("DELETE FROM exercises WHERE id=?", (sid,))
        shutil.rmtree(dest, ignore_errors=True)
        raise
    run("UPDATE videos SET status='processing' WHERE id=?", (vid,))
    run("UPDATE exercises SET status='ready' WHERE id=?", (sid,))
    return series_one(uid, sid)


@app.post("/api/exercises")
def add_exercise(body: NewExercise, user=Depends(current_user)):
    """Nowa seria z jednym filmem pobranym z linku."""
    url = body.url.strip()
    sid = run("INSERT INTO exercises(user_id, url, source_key, title, tags, status, created_at) VALUES(?,?,NULL,?,?,'ready',?)",
              (user["id"], "", body.title.strip()[:200], json.dumps(body.tags, ensure_ascii=False), time.time()))
    add_video_row(sid, user["id"], "", url, "queued", source_key(url))
    return series_one(user["id"], sid)


@app.get("/api/exercises")
def list_exercises(user=Depends(current_user)):
    return series_list(user["id"])


@app.get("/api/exercises/{eid}")
def get_exercise(eid: int, user=Depends(current_user)):
    return series_one(user["id"], eid)


@app.patch("/api/exercises/{eid}")
def patch_exercise(eid: int, body: Patch, user=Depends(current_user)):
    get_row(eid, user["id"])
    data = body.model_dump(exclude_none=True)
    if "steps" in data:
        valid = {v["id"] for v in rows("SELECT id FROM videos WHERE series_id=?", (eid,))}
        steps = []
        for s in data["steps"]:
            if not s["name"].strip():
                continue
            s = {**s, "name": s["name"].strip()}
            if s.get("video_id") not in valid:
                s["video_id"] = s["start"] = s["end"] = None
            steps.append(s)
        data["steps"] = json.dumps(steps, ensure_ascii=False)
    if "body" in data:
        data["body"] = json.dumps(sorted({r for r in data["body"] if r in REGIONS}))
    if "tags" in data:
        data["tags"] = json.dumps([t.strip() for t in data["tags"] if t.strip()], ensure_ascii=False)
    if data:
        sets = ", ".join(f"{k}=?" for k in data)
        run(f"UPDATE exercises SET {sets} WHERE id=?", (*data.values(), eid))
    return series_one(user["id"], eid)


@app.delete("/api/exercises/{eid}")
def delete_exercise(eid: int, user=Depends(current_user)):
    get_row(eid, user["id"])
    for v in rows("SELECT id FROM videos WHERE series_id=?", (eid,)):
        shutil.rmtree(MEDIA / str(v["id"]), ignore_errors=True)
    run("DELETE FROM videos WHERE series_id=?", (eid,))
    run("DELETE FROM exercises WHERE id=?", (eid,))
    return {"status": "ok"}


# --- filmy w serii

@app.post("/api/exercises/{eid}/video")
async def attach_video_upload(eid: int, request: Request, title: str = "", user=Depends(current_user)):
    """Dokłada wgrany film do istniejącej serii."""
    uid = user["id"]
    get_row(eid, uid)
    too_big(request)
    fname = unquote(request.headers.get("x-filename", ""))
    vid = add_video_row(eid, uid, file_title(fname, title), f"upload:{fname[:200]}", "uploading")
    dest = MEDIA / str(vid)
    dest.mkdir(parents=True, exist_ok=True)
    try:
        await save_body(request, dest / "upload.tmp")
    except BaseException:
        run("DELETE FROM videos WHERE id=?", (vid,))
        shutil.rmtree(dest, ignore_errors=True)
        raise
    run("UPDATE videos SET status='processing' WHERE id=?", (vid,))
    return series_one(uid, eid)


@app.post("/api/exercises/{eid}/video-link")
def attach_video_link(eid: int, body: AttachLink, user=Depends(current_user)):
    """Dokłada film pobrany z linku do istniejącej serii."""
    uid = user["id"]
    get_row(eid, uid)
    url = body.url.strip()
    key = source_key(url)
    if rows("SELECT 1 FROM videos WHERE series_id=? AND source_key=?", (eid, key)):
        raise HTTPException(409, "Ten film jest już w tej serii")
    add_video_row(eid, uid, body.title.strip()[:200], url, "queued", key)
    return series_one(uid, eid)


@app.patch("/api/videos/{vid}")
def rename_video(vid: int, body: VideoPatch, user=Depends(current_user)):
    v = get_video(vid, user["id"])
    run("UPDATE videos SET title=? WHERE id=?", (body.title.strip()[:200], vid))
    return series_one(user["id"], v["series_id"])


@app.delete("/api/videos/{vid}")
def delete_video(vid: int, user=Depends(current_user)):
    v = get_video(vid, user["id"])
    drop_video_refs(v["series_id"], vid)
    run("DELETE FROM videos WHERE id=?", (vid,))
    shutil.rmtree(MEDIA / str(vid), ignore_errors=True)
    return series_one(user["id"], v["series_id"])


@app.post("/api/videos/{vid}/retry")
def retry_video(vid: int, user=Depends(current_user)):
    v = get_video(vid, user["id"])
    if v["url"].startswith("upload:"):
        if not (MEDIA / str(vid) / "upload.tmp").exists():
            raise HTTPException(400, "Plik źródłowy nie jest już dostępny. Wgraj film ponownie.")
        run("UPDATE videos SET status='processing', error=NULL WHERE id=?", (vid,))
    else:
        run("UPDATE videos SET status='queued', error=NULL WHERE id=?", (vid,))
    return series_one(user["id"], v["series_id"])


@app.get("/media/{vid}/{name}")
def media(vid: int, name: str, user=Depends(current_user)):
    get_video(vid, user["id"])
    p = MEDIA / str(vid) / name
    if Path(name).name != name or not p.is_file():
        raise HTTPException(404, "Brak pliku")
    return FileResponse(p)


# --- miejsce na dysku

@app.get("/api/storage")
def storage(user=Depends(current_user)):
    """Ile miejsca zajmują filmy: użytkownik widzi swoje, administrator także wszystkich i dysk serwera."""
    vids = rows("SELECT id, user_id FROM videos")
    sizes = {v["id"]: dir_size(MEDIA / str(v["id"])) for v in vids}
    mine = [v for v in vids if v["user_id"] == user["id"]]
    res = {"used": sum(sizes[v["id"]] for v in mine), "videos": len(mine)}
    if user["is_admin"]:
        disk = shutil.disk_usage(MEDIA)
        res["disk"] = {"total": disk.total, "free": disk.free}
        res["users"] = [
            {"username": u["username"],
             "used": sum(sizes[v["id"]] for v in vids if v["user_id"] == u["id"]),
             "videos": sum(1 for v in vids if v["user_id"] == u["id"])}
            for u in rows("SELECT id, username FROM users ORDER BY id")
        ]
        on_disk = sum(dir_size(p) for p in MEDIA.iterdir() if p.is_dir())
        res["other"] = max(0, on_disk - sum(sizes.values()))  # pliki, których nie ma w bazie
    return res


# --- historia

@app.post("/api/history")
def mark_done(body: Done, user=Depends(current_user)):
    ex = get_row(body.exercise_id, user["id"])
    hid = run(
        "INSERT INTO history(user_id, exercise_id, title, done_at) VALUES(?,?,?,?)",
        (user["id"], ex["id"], ex["title"] or f"Seria {ex['id']}", time.time()),
    )
    return {"id": hid}


@app.get("/api/history")
def list_history(user=Depends(current_user)):
    return [
        dict(r) for r in rows(
            "SELECT id, exercise_id, title, done_at FROM history WHERE user_id=? ORDER BY done_at DESC",
            (user["id"],),
        )
    ]


@app.delete("/api/history/{hid}")
def delete_history(hid: int, user=Depends(current_user)):
    if not rows("SELECT 1 FROM history WHERE id=? AND user_id=?", (hid, user["id"])):
        raise HTTPException(404, "Nie ma takiego wpisu")
    run("DELETE FROM history WHERE id=?", (hid,))
    return {"status": "ok"}


app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True), name="ui")
