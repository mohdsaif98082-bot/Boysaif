"""
Steam Hub backend.

Reads videos from a private Telegram channel with a user session (Pyrogram),
serves thumbnails + metadata, and streams videos (up to 3 GB) with HTTP
Range support so the browser player can seek.

Secrets come from environment variables OR the /setup page (saved only on
the hosting server, in data/steamhub-config.json). Never put them in the repo:
  API_ID, API_HASH, SESSION_STRING, CHANNEL_ID
Optional:
  SITE_NAME (default "Steam Hub"), SITE_PASSWORD, SETUP_KEY, PORT,
  SYNC_INTERVAL seconds (default 60), MAX_HISTORY (0 = all), DEMO_MODE=1
"""

import asyncio
import hashlib
import io
import json
import os
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

SITE_NAME = os.getenv("SITE_NAME", "Steam Hub")
SITE_PASSWORD = os.getenv("SITE_PASSWORD", "")
DEMO_MODE = os.getenv("DEMO_MODE", "") == "1"
SYNC_INTERVAL = int(os.getenv("SYNC_INTERVAL", "60"))
MAX_HISTORY = int(os.getenv("MAX_HISTORY", "0"))  # 0 = scan full history
CHUNK = 1024 * 1024  # Pyrogram streams in 1 MiB chunks
# Vercel serverless: no always-on process, response body cap 4.5 MB.
# We detect it and adapt: lazy connect + inline scan, stream in 4 MiB
# range pieces (the browser player asks for the next piece itself).
SERVERLESS = bool(os.getenv("VERCEL"))
STREAM_PIECE = 4 * 1024 * 1024

API_ID = os.getenv("API_ID", "")
API_HASH = os.getenv("API_HASH", "")
SESSION_STRING = os.getenv("SESSION_STRING", "")
CHANNEL_ID_RAW = os.getenv("CHANNEL_ID", "")

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"
SETUP_KEY = os.getenv("SETUP_KEY", "")
DATA_DIR = Path(os.getenv("DATA_DIR", "/tmp/steamhub-data" if SERVERLESS else str(ROOT / "data")))
CONFIG_PATH = DATA_DIR / "steamhub-config.json"
bg_tasks: list = []

videos: dict[int, dict] = {}
thumb_cache: dict[int, bytes] = {}
state = {"ready": False, "scanning": False, "error": "", "last_sync": 0, "demo": DEMO_MODE,
         "scan_complete": False, "oldest_id": 0, "db_cache": False,
         "channel_title": ""}
MONGODB_URI = os.getenv("MONGODB_URI", "")
mongo_uri = MONGODB_URI
_mongo_col = None
_mongo_client = None
tg = None  # Pyrogram client
channel_id: int | None = None


def parse_channel_id(raw: str):
    raw = raw.strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return raw  # username like @mychannel also works for public channels


def media_of(message):
    """Return (media_obj, kind) for video/document-video messages, else (None, '')."""
    if getattr(message, "video", None):
        return message.video, "video"
    doc = getattr(message, "document", None)
    if doc and (doc.mime_type or "").startswith("video/"):
        return doc, "document"
    return None, ""


def title_from(message, media) -> str:
    caption = (getattr(message, "caption", "") or "").strip()
    if caption:
        return caption.splitlines()[0][:160]
    if getattr(media, "file_name", None):
        name = media.file_name.rsplit(".", 1)[0]
        return re.sub(r"[._]+", " ", name).strip() or f"Video {message.id}"
    return f"Video {message.id}"


def index_message(message) -> bool:
    media, kind = media_of(message)
    if not media:
        return False
    thumbs = getattr(media, "thumbs", None) or []
    videos[message.id] = {
        "id": message.id,
        "title": title_from(message, media),
        "caption": (getattr(message, "caption", "") or "")[:1000],
        "file_name": getattr(media, "file_name", None) or f"video-{message.id}.mp4",
        "file_size": int(getattr(media, "file_size", 0) or 0),
        "duration": int(getattr(media, "duration", 0) or 0),
        "mime_type": getattr(media, "mime_type", None) or "video/mp4",
        "width": getattr(media, "width", None),
        "height": getattr(media, "height", None),
        "date": int(message.date.timestamp()) if getattr(message, "date", None) else 0,
        "has_thumb": bool(thumbs),
        "kind": kind,
    }
    return True


def _mongo_db():
    global _mongo_client
    if _mongo_client is not None:
        return _mongo_client["steamhub"]
    if not mongo_uri:
        return None
    try:
        from pymongo import MongoClient
        _mongo_client = MongoClient(mongo_uri, serverSelectionTimeoutMS=5000)
        state["db_cache"] = True
        # Explicit db name: Atlas URIs often have no default database,
        # and get_default_database() raises (500) for those.
        return _mongo_client["steamhub"]
    except Exception as exc:
        print(f"[steam-hub] MongoDB connect failed: {exc}", flush=True)
        return None


def _mongo():
    """MongoDB collection for the video index cache, or None."""
    global _mongo_col
    if _mongo_col is not None:
        return _mongo_col
    db = _mongo_db()
    if db is None:
        return None
    _mongo_col = db["steamhub_videos"]
    return _mongo_col


def _config_col():
    db = _mongo_db()
    return db["steamhub_config"] if db is not None else None


def save_index_cache():
    """Persist indexed videos + scan progress (MongoDB if set, else file)."""
    meta = {"_id": "__meta__", "scan_complete": state["scan_complete"],
            "oldest_id": state["oldest_id"], "last_sync": state["last_sync"]}
    col = _mongo()
    if col is not None:
        try:
            from pymongo import UpdateOne
            ops = [UpdateOne({"_id": v["id"]}, {"$set": v}, upsert=True)
                   for v in videos.values()]
            ops.append(UpdateOne({"_id": "__meta__"}, {"$set": meta}, upsert=True))
            if ops:
                col.bulk_write(ops, ordered=False)
            return
        except Exception as exc:
            print(f"[steam-hub] MongoDB save failed: {exc}", flush=True)
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        (DATA_DIR / "index-cache.json").write_text(
            json.dumps({"meta": meta, "videos": list(videos.values())}))
    except Exception as exc:
        print(f"[steam-hub] index cache save failed: {exc}", flush=True)


def load_index_cache():
    """Load previously indexed videos so the site opens instantly."""
    col = _mongo()
    try:
        if col is not None:
            for doc in col.find({}):
                if doc.get("_id") == "__meta__":
                    state["scan_complete"] = bool(doc.get("scan_complete"))
                    state["oldest_id"] = int(doc.get("oldest_id") or 0)
                    state["last_sync"] = int(doc.get("last_sync") or 0)
                else:
                    doc.pop("_id", None)
                    videos[doc["id"]] = doc
        else:
            path = DATA_DIR / "index-cache.json"
            if path.is_file():
                data = json.loads(path.read_text())
                meta = data.get("meta", {})
                state["scan_complete"] = bool(meta.get("scan_complete"))
                state["oldest_id"] = int(meta.get("oldest_id") or 0)
                state["last_sync"] = int(meta.get("last_sync") or 0)
                for v in data.get("videos", []):
                    videos[v["id"]] = v
        if videos:
            state["ready"] = True
            print(f"[steam-hub] loaded {len(videos)} videos from cache "
                  f"(scan_complete={state['scan_complete']})", flush=True)
    except Exception as exc:
        print(f"[steam-hub] index cache load failed: {exc}", flush=True)


async def scan_batch(batch: int = 300):
    """Scan the next chunk of older channel history and save progress.

    Resumable: oldest_id remembers where we stopped, so even on Vercel
    (where one request cannot scan a huge channel) every page load /
    status poll moves the scan forward until ALL old videos are in."""
    if tg is None or channel_id is None or state["scanning"]:
        return
    if state["scan_complete"]:
        return
    state["scanning"] = True
    try:
        seen = 0
        async for message in tg.get_chat_history(
                channel_id, limit=batch, offset_id=state["oldest_id"]):
            seen += 1
            state["oldest_id"] = message.id
            index_message(message)
        if seen < batch:
            state["scan_complete"] = True
        state["ready"] = True
        state["error"] = ""
        state["last_sync"] = int(time.time())
        save_index_cache()
        print(f"[steam-hub] scan batch: +{seen} messages, {len(videos)} videos, "
              f"complete={state['scan_complete']}", flush=True)
    except Exception as exc:
        state["error"] = f"{type(exc).__name__}: {exc}"
        print(f"[steam-hub] scan failed: {state['error']}", flush=True)
    finally:
        state["scanning"] = False


async def scan_latest(limit: int = 50):
    """Pick up new uploads (newest messages) after the full scan is done."""
    if tg is None or channel_id is None or state["scanning"]:
        return
    state["scanning"] = True
    try:
        async for message in tg.get_chat_history(channel_id, limit=limit):
            index_message(message)
        state["ready"] = True
        state["error"] = ""
        state["last_sync"] = int(time.time())
        save_index_cache()
    except Exception as exc:
        state["error"] = f"{type(exc).__name__}: {exc}"
        print(f"[steam-hub] sync failed: {state['error']}", flush=True)
    finally:
        state["scanning"] = False


async def scan_history(limit: int):
    """Full scan (background server): batch until done or limit hit."""
    scanned = 0
    while not state["scan_complete"]:
        await scan_batch(batch=300)
        scanned += 300
        if limit and scanned >= limit:
            break


async def sync_loop():
    while True:
        await asyncio.sleep(SYNC_INTERVAL)
        if state["scan_complete"]:
            await scan_latest(limit=50)
        else:
            await scan_batch(batch=300)


DEMO_VIDEOS = [
    {"id": 3, "title": "Demo Video Three", "caption": "Demo mode sample", "file_name": "demo3.mp4",
     "file_size": 2_900_000_000, "duration": 5420, "mime_type": "video/mp4", "width": 1920,
     "height": 1080, "date": 1766100000, "has_thumb": False, "kind": "video"},
    {"id": 2, "title": "Demo Video Two", "caption": "Demo mode sample", "file_name": "demo2.mp4",
     "file_size": 850_000_000, "duration": 2740, "mime_type": "video/mp4", "width": 1280,
     "height": 720, "date": 1766000000, "has_thumb": False, "kind": "video"},
    {"id": 1, "title": "Demo Video One", "caption": "Demo mode sample", "file_name": "demo1.mp4",
     "file_size": 120_000_000, "duration": 930, "mime_type": "video/mp4", "width": 1280,
     "height": 720, "date": 1765900000, "has_thumb": False, "kind": "video"},
]



def load_saved_config() -> dict:
    """Saved setup values: MongoDB first (survives rehost/redeploy),
    then the local file. Needs MONGODB_URI in hosting env once so the
    server can find the database after a redeploy."""
    col = _config_col()
    if col is not None:
        try:
            doc = col.find_one({"_id": "config"})
            if doc and doc.get("cfg"):
                return doc["cfg"]
        except Exception as exc:
            print(f"[steam-hub] DB config load failed: {exc}", flush=True)
    try:
        if CONFIG_PATH.is_file():
            return json.loads(CONFIG_PATH.read_text())
    except Exception as exc:
        print(f"[steam-hub] saved config unreadable: {exc}", flush=True)
    return {}


def _setup_key_hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest() if key else ""


def save_config(cfg: dict, setup_key: str = ""):
    """Save setup values to MongoDB (permanent) + local file.
    The setup PIN is stored only as a hash; changing setup later
    through /setup requires that PIN."""
    global mongo_uri, _mongo_client, _mongo_col
    if cfg.get("mongodb_uri") and cfg["mongodb_uri"] != mongo_uri:
        mongo_uri = cfg["mongodb_uri"]
        _mongo_client = None
        _mongo_col = None
    col = _config_col()
    if col is not None:
        try:
            doc = {"cfg": cfg}
            if setup_key:
                doc["setup_key_hash"] = _setup_key_hash(setup_key)
            col.update_one({"_id": "config"}, {"$set": doc}, upsert=True)
            print("[steam-hub] config saved to MongoDB (rehost-safe)", flush=True)
        except Exception as exc:
            print(f"[steam-hub] DB config save failed: {exc}", flush=True)
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(json.dumps(cfg))
        CONFIG_PATH.chmod(0o600)
    except Exception as exc:
        print(f"[steam-hub] config file save failed: {exc}", flush=True)


def stored_setup_key_hash() -> str:
    col = _config_col()
    if col is not None:
        try:
            doc = col.find_one({"_id": "config"}) or {}
            return doc.get("setup_key_hash", "")
        except Exception:
            return ""
    return ""


def env_config() -> dict:
    if API_ID and API_HASH and SESSION_STRING and CHANNEL_ID_RAW:
        return {"api_id": API_ID, "api_hash": API_HASH,
                "session_string": SESSION_STRING, "channel_id": CHANNEL_ID_RAW,
                "site_name": SITE_NAME, "mongodb_uri": MONGODB_URI}
    return {}


async def resolve_channel(client):
    """Make sure the configured channel is actually readable.

    A private channel given only as a -100... id is unknown to a fresh
    Pyrogram session until its access hash is cached, so get_chat /
    get_chat_history can fail with PeerIdInvalid even though the
    account is a member. Walking the dialog list once caches the peer.
    Raises with a clear message when the channel still cannot be read,
    instead of silently indexing zero videos."""
    try:
        chat = await client.get_chat(channel_id)
    except Exception:
        chat = None
        if isinstance(channel_id, int):
            async for dialog in client.get_dialogs():
                if getattr(dialog.chat, "id", None) == channel_id:
                    chat = dialog.chat
                    break
        if chat is None:
            raise ValueError(
                "Channel nahi mila: CHANNEL_ID (-100 wala poora number) "
                "check karo, aur session wala Telegram account us private "
                "channel ka member hona chahiye")
        # Peer is cached now; fetch the full chat object.
        try:
            chat = await client.get_chat(channel_id)
        except Exception:
            pass
    state["channel_title"] = getattr(chat, "title", "") or ""
    print(f"[steam-hub] channel resolved: {state['channel_title']!r} ({channel_id})",
          flush=True)
    return chat


async def start_telegram(cfg: dict, background: bool = True):
    """Connect with the given config, index the channel, keep syncing.

    background=False (Vercel serverless): no sync loop / live handler,
    caller awaits the scan inline instead."""
    global tg, channel_id, SITE_NAME, mongo_uri, _mongo_col, _mongo_client
    from pyrogram import Client, filters
    from pyrogram.handlers import MessageHandler

    channel_id = parse_channel_id(str(cfg["channel_id"]))
    client = Client(
        "steamhub",
        api_id=int(cfg["api_id"]),
        api_hash=cfg["api_hash"],
        session_string=cfg["session_string"],
        in_memory=True,
    )
    await client.start()
    try:
        me = await client.get_me()
        print(f"[steam-hub] Telegram session connected as {me.first_name} (id {me.id})", flush=True)
        await resolve_channel(client)
    except Exception:
        try:
            await client.stop()
        except Exception:
            pass
        raise
    if cfg.get("site_name"):
        SITE_NAME = cfg["site_name"]
    if cfg.get("mongodb_uri") and cfg["mongodb_uri"] != mongo_uri:
        mongo_uri = cfg["mongodb_uri"]
        _mongo_col = None
        _mongo_client = None
    load_index_cache()

    async def on_new_video(_client, message):
        if index_message(message):
            state["last_sync"] = int(time.time())
            print(f"[steam-hub] new video indexed: {message.id}", flush=True)

    if background:
        client.add_handler(MessageHandler(on_new_video, filters.chat(channel_id)))
    tg = client
    state["error"] = ""
    if background:
        bg_tasks.append(asyncio.create_task(scan_history(limit=MAX_HISTORY)))
        bg_tasks.append(asyncio.create_task(sync_loop()))


_connect_lock = asyncio.Lock()


async def ensure_ready():
    """Serverless lazy start: connect + scan inline on first request,
    rescan recent messages when the index is older than SYNC_INTERVAL."""
    if DEMO_MODE or not SERVERLESS:
        return
    async with _connect_lock:
        if tg is None:
            cfg = env_config() or load_saved_config()
            if not cfg:
                return
            try:
                await start_telegram(cfg, background=False)
            except Exception as exc:
                state["error"] = f"{type(exc).__name__}: {exc}"
                print(f"[steam-hub] Telegram connect failed: {state['error']}", flush=True)
                return
            await scan_batch(batch=300)
        elif not state["scan_complete"]:
            await scan_batch(batch=300)
        elif not state["scanning"] and time.time() - state["last_sync"] > SYNC_INTERVAL:
            await scan_latest(limit=50)


@asynccontextmanager
async def lifespan(app: FastAPI):
    if DEMO_MODE:
        for v in DEMO_VIDEOS:
            videos[v["id"]] = v
        state["ready"] = True
        state["scan_complete"] = True
        print("[steam-hub] DEMO_MODE on, serving sample data", flush=True)
    elif SERVERLESS:
        # Connect lazily on first request; background tasks freeze here.
        print("[steam-hub] Vercel serverless mode: lazy Telegram connect", flush=True)
    else:
        cfg = env_config() or load_saved_config()
        if cfg:
            try:
                await start_telegram(cfg)
            except Exception as exc:
                state["error"] = f"{type(exc).__name__}: {exc}"
                print(f"[steam-hub] Telegram connect failed: {state['error']}", flush=True)
        else:
            state["error"] = "Setup needed: open /setup and fill your details"
            print("[steam-hub] no config yet - waiting for /setup", flush=True)
    yield
    for t in bg_tasks:
        t.cancel()
    if tg is not None:
        await tg.stop()

app = FastAPI(title=SITE_NAME, lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "HEAD"],
    allow_headers=["*"],
)


def check_password(request: Request):
    if not SITE_PASSWORD:
        return
    supplied = request.headers.get("x-site-password") or request.query_params.get("key", "")
    if supplied != SITE_PASSWORD:
        raise HTTPException(status_code=401, detail="Password required")


@app.get("/api/status")
async def status():
    await ensure_ready()
    return {
        "site_name": SITE_NAME,
        "ready": state["ready"],
        "scanning": state["scanning"],
        "videos": len(videos),
        "demo": state["demo"],
        "setup_needed": (not DEMO_MODE and tg is None),
        "error": state["error"],
        "last_sync": state["last_sync"],
        "scan_complete": state["scan_complete"],
        "db_cache": state["db_cache"],
        "channel_title": state["channel_title"],
    }


@app.get("/api/videos")
async def list_videos(request: Request, q: str = "", limit: int = 60, offset: int = 0):
    check_password(request)
    await ensure_ready()
    items = sorted(videos.values(), key=lambda v: v["date"], reverse=True)
    if q.strip():
        needle = q.strip().lower()
        items = [v for v in items if needle in v["title"].lower() or needle in v["caption"].lower()]
    total = len(items)
    page = items[offset: offset + max(1, min(limit, 200))]
    return {"total": total, "videos": page, "scanning": state["scanning"],
            "scan_complete": state["scan_complete"]}


@app.get("/api/videos/{video_id}")
async def get_video(video_id: int, request: Request):
    check_password(request)
    await ensure_ready()
    video = videos.get(video_id)
    if not video:
        raise HTTPException(status_code=404, detail="Video not found")
    return video


async def fetch_message(video_id: int):
    await ensure_ready()
    if tg is None or channel_id is None:
        raise HTTPException(status_code=503, detail="Telegram is not connected yet")
    message = await tg.get_messages(channel_id, video_id)
    media, _ = media_of(message) if message else (None, "")
    if not media:
        raise HTTPException(status_code=404, detail="Video not found in channel")
    return message, media


@app.get("/thumb/{video_id}")
async def thumbnail(video_id: int, request: Request):
    check_password(request)
    if video_id in thumb_cache:
        return Response(thumb_cache[video_id], media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=86400"})
    if DEMO_MODE:
        svg = (f"<svg xmlns='http://www.w3.org/2000/svg' width='640' height='360'>"
               f"<rect width='100%' height='100%' fill='#1b2432'/>"
               f"<text x='50%' y='52%' fill='#e8eef7' font-size='34' font-family='sans-serif' "
               f"text-anchor='middle'>▶ {SITE_NAME}</text></svg>")
        return Response(svg, media_type="image/svg+xml")
    message, media = await fetch_message(video_id)
    thumbs = getattr(media, "thumbs", None) or []
    if not thumbs:
        raise HTTPException(status_code=404, detail="No thumbnail for this video")
    # Largest thumbnail = same template image the channel shows.
    thumb = max(thumbs, key=lambda t: (getattr(t, "width", 0) or 0) * (getattr(t, "height", 0) or 0))
    buf = await tg.download_media(thumb.file_id, in_memory=True)
    if isinstance(buf, io.BytesIO):
        data = buf.getvalue()
    elif isinstance(buf, (bytes, bytearray)):
        data = bytes(buf)
    else:
        raise HTTPException(status_code=502, detail="Thumbnail download failed")
    if len(thumb_cache) > 500:
        thumb_cache.clear()
    thumb_cache[video_id] = data
    return Response(data, media_type="image/jpeg",
                    headers={"Cache-Control": "public, max-age=86400"})


@app.api_route("/stream/{video_id}", methods=["GET", "HEAD"])
async def stream(video_id: int, request: Request):
    check_password(request)
    await ensure_ready()
    video = videos.get(video_id)
    if not video:
        raise HTTPException(status_code=404, detail="Video not found")
    if DEMO_MODE:
        raise HTTPException(status_code=503, detail="Demo mode: connect Telegram to play videos")

    file_size = video["file_size"]
    range_header = request.headers.get("range", "")
    start, end = 0, file_size - 1
    status_code = 200
    if range_header:
        match = re.match(r"bytes=(\d*)-(\d*)", range_header)
        if match:
            if match.group(1):
                start = int(match.group(1))
            if match.group(2):
                end = min(int(match.group(2)), file_size - 1)
            if start > end or start >= file_size:
                return Response(status_code=416,
                                headers={"Content-Range": f"bytes */{file_size}"})
            status_code = 206

    if SERVERLESS and end - start + 1 > STREAM_PIECE:
        # Vercel caps response bodies at 4.5 MB; serve 4 MiB pieces and
        # let the player request the next range. Always 206 here.
        end = start + STREAM_PIECE - 1
        status_code = 206
    length = end - start + 1
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(length),
        "Content-Type": video["mime_type"],
        "Content-Disposition": (
            "attachment" if request.query_params.get("download") else "inline"
        ) + f'; filename="{video["file_name"]}"',
        "Cache-Control": "no-store",
    }
    if status_code == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
    if request.method == "HEAD":
        return Response(status_code=status_code, headers=headers)

    message, _media = await fetch_message(video_id)
    first_chunk = start // CHUNK
    skip = start % CHUNK

    async def body():
        remaining = length
        to_skip = skip
        async for chunk in tg.stream_media(message, offset=first_chunk):
            if to_skip:
                chunk = chunk[to_skip:]
                to_skip = 0
            if len(chunk) > remaining:
                chunk = chunk[:remaining]
            if chunk:
                yield chunk
            remaining -= len(chunk)
            if remaining <= 0:
                break

    return StreamingResponse(body(), status_code=status_code, headers=headers)


@app.get("/health")
async def health():
    return {"ok": True, "videos": len(videos)}



SETUP_HTML = """<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Steam Hub Setup</title><style>
body{background:#0b0f16;color:#e8eef7;font-family:system-ui,sans-serif;margin:0;padding:24px 16px}
.box{max-width:520px;margin:0 auto;background:#131a26;border:1px solid #22314a;border-radius:16px;padding:24px}
h1{font-size:22px;margin:0 0 6px}.sub{color:#93a4bb;font-size:14px;margin-bottom:18px;line-height:1.5}
label{display:block;font-size:13px;color:#93a4bb;margin:14px 0 6px}
input{width:100%;box-sizing:border-box;padding:12px;border-radius:10px;border:1px solid #2a3850;background:#0b0f16;color:#e8eef7;font-size:15px}
button{width:100%;margin-top:22px;padding:14px;border:0;border-radius:999px;background:#e50914;color:#fff;font-size:16px;font-weight:700;cursor:pointer}
#msg{margin-top:16px;font-size:14px;line-height:1.5;white-space:pre-wrap}
.warn{background:#2a1a1a;border:1px solid #5a2a2a;border-radius:10px;padding:12px;font-size:13px;line-height:1.5;color:#ffb4b4}
</style></head><body><div class="box">
<h1>▶ Steam Hub Setup</h1>
<p class="sub">Yahan apni details khud fill karo. Ye sirf is server par save hongi,
repo/GitHub par nahi jayengi.</p>
<div class="warn">Session string tumhare Telegram account ki chaabi hai.
Ye page sirf tum khud bharo, kisi ko link ke saath session mat bhejo.</div>
<label>API_ID</label><input id="api_id" inputmode="numeric" placeholder="12345678">
<label>API_HASH</label><input type="password" id="api_hash" placeholder="api_hash yahan paste karo">
<label>SESSION_STRING</label><input type="password" id="session_string" placeholder="session string yahan paste karo">
<label>CHANNEL_ID</label><input id="channel_id" placeholder="-1001234567890">
<label>MongoDB URI (setup + video list database me save hogi, rehost par nahi udegi)</label>
<input type="password" id="mongodb_uri" placeholder="mongodb+srv://... (optional)">
<label>Website ka naam</label><input id="site_name" value="Steam Hub">
<label>Apna setup PIN banao (baad me /setup se change karne ke liye yahi lagega)</label><input type="password" id="setup_key" placeholder="koi 4+ akshar ka PIN, yaad rakhna">
<button id="go">Save karke connect karo</button>
<div id="msg"></div></div>
<script>
document.getElementById('go').onclick = async () => {
  const msg = document.getElementById('msg');
  const body = {};
  ['api_id','api_hash','session_string','channel_id','mongodb_uri','site_name','setup_key']
    .forEach(id => body[id] = document.getElementById(id).value.trim());
  msg.textContent = 'Connect ho raha hai, ruko...';
  try {
    const r = await fetch('api/setup', {method:'POST',
      headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)});
    const d = await r.json();
    if (r.ok) { msg.textContent = '✅ Ho gaya! Channel "' + (d.channel_title || '?') +
        '" connect ho gaya, abhi ' + (d.videos || 0) + ' videos mili. Home page khul raha hai...';
      setTimeout(() => location.href = './', 2500); }
    else msg.textContent = '❌ ' + (d.detail || 'Kuch galat hua, values check karo.');
  } catch (e) { msg.textContent = '❌ Server se connect nahi hua: ' + e.message; }
};
</script></body></html>"""


@app.get("/setup", response_class=HTMLResponse)
async def setup_page():
    return SETUP_HTML


def _scrub(text: str) -> str:
    text = re.sub(r"mongodb(\+srv)?://\S+", "mongodb://***", text)
    text = re.sub(r"[A-Za-z0-9_\-]{60,}", "***", text)
    return text[:300]


@app.post("/api/setup")
async def setup_submit(request: Request):
    try:
        return await _setup_submit(request)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400,
                            detail=f"Setup fail ({type(exc).__name__}): {_scrub(str(exc))}")


async def _setup_submit(request: Request):
    if DEMO_MODE:
        raise HTTPException(status_code=400, detail="Demo mode me setup band hai")
    body = await request.json()
    supplied_key = str(body.get("setup_key", "")).strip()
    existing = load_saved_config()
    if existing:
        # Setup pehle se saved hai: change sirf sahi PIN se hoga.
        ok = (SETUP_KEY and supplied_key == SETUP_KEY) or \
            (stored_setup_key_hash() and
             _setup_key_hash(supplied_key) == stored_setup_key_hash())
        if not ok:
            raise HTTPException(status_code=403,
                                detail="Setup pehle se saved hai. Change karne ke liye "
                                       "wahi setup PIN dalo jo pehli baar banaya tha.")
    elif not SETUP_KEY and len(supplied_key) < 4:
        raise HTTPException(status_code=400,
                            detail="Pehli baar setup me apna ek PIN banao (4+ akshar), "
                                   "baad me change karne ke liye wahi lagega.")
    cfg = {k: str(body.get(k, "")).strip()
           for k in ("api_id", "api_hash", "session_string", "channel_id",
                     "mongodb_uri", "site_name")}
    missing = [k for k in ("api_id", "api_hash", "session_string", "channel_id") if not cfg[k]]
    if missing:
        raise HTTPException(status_code=400, detail="Ye fill karna baki hai: " + ", ".join(missing))
    if not cfg["api_id"].isdigit():
        raise HTTPException(status_code=400, detail="API_ID sirf number hona chahiye")
    if existing and existing.get("channel_id") != cfg["channel_id"]:
        videos.clear()
        thumb_cache.clear()
        state["scan_complete"] = False
        state["oldest_id"] = 0
        state["channel_title"] = ""
    if tg is not None:
        try:
            await tg.stop()
        except Exception:
            pass
    try:
        await start_telegram(cfg, background=not SERVERLESS)
    except Exception as exc:
        raise HTTPException(status_code=400,
                            detail=f"Telegram connect nahi hua ({type(exc).__name__}): "
                                   f"{str(exc)[:300]} "
                                   "API_ID/API_HASH/session/CHANNEL_ID check karo.")
    save_config(cfg, setup_key=supplied_key)
    if SERVERLESS:
        await scan_batch(batch=300)
    return {"ok": True, "message": "Connected. Channel scan shuru ho gaya hai.",
            "channel_title": state["channel_title"], "videos": len(videos),
            "error": state["error"]}


# Serve the frontend from the backend too, so a single AoiNetwork deploy
# gives the full site. On Vercel the same frontend is served separately.
if FRONTEND.is_dir():
    app.mount("/", StaticFiles(directory=str(FRONTEND), html=True), name="frontend")
else:
    @app.get("/")
    async def root():
        return JSONResponse({"site": SITE_NAME, "api": "/api/videos"})
