"""
Steam Hub backend.

Reads videos from a private Telegram channel with a user session (Pyrogram),
serves thumbnails + metadata, and streams videos (up to 3 GB) with HTTP
Range support so the browser player can seek.

Secrets come ONLY from environment variables. Never put them in the repo:
  API_ID, API_HASH, SESSION_STRING, CHANNEL_ID
Optional:
  SITE_NAME (default "Steam Hub"), SITE_PASSWORD, PORT,
  SYNC_INTERVAL seconds (default 60), MAX_HISTORY (0 = all), DEMO_MODE=1
"""

import asyncio
import io
import os
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

SITE_NAME = os.getenv("SITE_NAME", "Steam Hub")
SITE_PASSWORD = os.getenv("SITE_PASSWORD", "")
DEMO_MODE = os.getenv("DEMO_MODE", "") == "1"
SYNC_INTERVAL = int(os.getenv("SYNC_INTERVAL", "60"))
MAX_HISTORY = int(os.getenv("MAX_HISTORY", "0"))  # 0 = scan full history
CHUNK = 1024 * 1024  # Pyrogram streams in 1 MiB chunks

API_ID = os.getenv("API_ID", "")
API_HASH = os.getenv("API_HASH", "")
SESSION_STRING = os.getenv("SESSION_STRING", "")
CHANNEL_ID_RAW = os.getenv("CHANNEL_ID", "")

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"

videos: dict[int, dict] = {}
thumb_cache: dict[int, bytes] = {}
state = {"ready": False, "scanning": False, "error": "", "last_sync": 0, "demo": DEMO_MODE}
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


async def scan_history(limit: int):
    """Scan channel history (newest first) and index every video."""
    if tg is None or channel_id is None:
        return
    state["scanning"] = True
    try:
        count = 0
        async for message in tg.get_chat_history(channel_id, limit=limit):
            if index_message(message):
                count += 1
        state["ready"] = True
        state["error"] = ""
        state["last_sync"] = int(time.time())
        print(f"[steam-hub] indexed {len(videos)} videos (scan added/updated {count})", flush=True)
    except Exception as exc:  # keep the site up, surface the error on /api/status
        state["error"] = f"{type(exc).__name__}: {exc}"
        print(f"[steam-hub] scan failed: {state['error']}", flush=True)
    finally:
        state["scanning"] = False


async def sync_loop():
    while True:
        await asyncio.sleep(SYNC_INTERVAL)
        await scan_history(limit=50)  # catch new uploads automatically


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


@asynccontextmanager
async def lifespan(app: FastAPI):
    global tg, channel_id
    tasks = []
    if DEMO_MODE:
        for v in DEMO_VIDEOS:
            videos[v["id"]] = v
        state["ready"] = True
        print("[steam-hub] DEMO_MODE on, serving sample data", flush=True)
    elif API_ID and API_HASH and SESSION_STRING and CHANNEL_ID_RAW:
        from pyrogram import Client, filters
        from pyrogram.handlers import MessageHandler

        channel_id = parse_channel_id(CHANNEL_ID_RAW)
        tg = Client(
            "steamhub",
            api_id=int(API_ID),
            api_hash=API_HASH,
            session_string=SESSION_STRING,
            in_memory=True,
        )
        await tg.start()
        me = await tg.get_me()
        print(f"[steam-hub] Telegram session connected as {me.first_name} (id {me.id})", flush=True)

        async def on_new_video(client, message):
            if index_message(message):
                state["last_sync"] = int(time.time())
                print(f"[steam-hub] new video indexed: {message.id}", flush=True)

        tg.add_handler(MessageHandler(on_new_video, filters.chat(channel_id)))
        tasks.append(asyncio.create_task(scan_history(limit=MAX_HISTORY)))
        tasks.append(asyncio.create_task(sync_loop()))
    else:
        state["error"] = "Missing env: API_ID, API_HASH, SESSION_STRING, CHANNEL_ID"
        print(f"[steam-hub] {state['error']}", flush=True)
    yield
    for t in tasks:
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
    return {
        "site_name": SITE_NAME,
        "ready": state["ready"],
        "scanning": state["scanning"],
        "videos": len(videos),
        "demo": state["demo"],
        "error": state["error"],
        "last_sync": state["last_sync"],
    }


@app.get("/api/videos")
async def list_videos(request: Request, q: str = "", limit: int = 60, offset: int = 0):
    check_password(request)
    items = sorted(videos.values(), key=lambda v: v["date"], reverse=True)
    if q.strip():
        needle = q.strip().lower()
        items = [v for v in items if needle in v["title"].lower() or needle in v["caption"].lower()]
    total = len(items)
    page = items[offset: offset + max(1, min(limit, 200))]
    return {"total": total, "videos": page, "scanning": state["scanning"]}


@app.get("/api/videos/{video_id}")
async def get_video(video_id: int, request: Request):
    check_password(request)
    video = videos.get(video_id)
    if not video:
        raise HTTPException(status_code=404, detail="Video not found")
    return video


async def fetch_message(video_id: int):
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

    length = end - start + 1
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(length),
        "Content-Type": video["mime_type"],
        "Content-Disposition": f'inline; filename="{video["file_name"]}"',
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


# Serve the frontend from the backend too, so a single AoiNetwork deploy
# gives the full site. On Vercel the same frontend is served separately.
if FRONTEND.is_dir():
    app.mount("/", StaticFiles(directory=str(FRONTEND), html=True), name="frontend")
else:
    @app.get("/")
    async def root():
        return JSONResponse({"site": SITE_NAME, "api": "/api/videos"})
