import copy
import io
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from urllib.parse import urlparse
from fastapi import FastAPI, HTTPException, Query, BackgroundTasks, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field
import yt_dlp

# The Dockerfile sets lower limits for small hosts. 0 means no size limit.
MAX_ACTIVE_DOWNLOADS = int(os.environ.get("MAX_ACTIVE_DOWNLOADS", "3"))
MAX_FILE_MB = int(os.environ.get("MAX_FILE_MB", "0"))
MAX_OPEN_JOBS = 20
INFO_TTL = 10 * 60  # seconds a looked-up link is reused
FILE_TTL = 15 * 60  # seconds a finished file stays on disk


@asynccontextmanager
async def lifespan(_app):
    yield
    for job in list(jobs.values()):
        job.cancelled = True
        if job.state in ("ready", "error"):
            discard_job(job.id)


app = FastAPI(title="InstaVault Fast Media Picker", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition"],
)

ALLOWED_DOMAINS = (
    "instagram.com",
    "www.instagram.com",
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "youtu.be",
)


def classify_url(raw_url: str) -> str:
    parsed = urlparse(raw_url.strip())
    host = parsed.netloc.lower()
    if parsed.scheme not in ("http", "https") or host not in ALLOWED_DOMAINS:
        raise HTTPException(
            status_code=400,
            detail="Please enter a valid Instagram or YouTube URL.",
        )
    return "instagram" if "instagram.com" in host else "youtube"


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/*?:"<>|]+', "", name).strip()
    return cleaned[:90] or "media_download"


def format_bytes(num_bytes):
    if not num_bytes or num_bytes <= 0:
        return None
    for unit in ["B", "KB", "MB", "GB"]:
        if num_bytes < 1024:
            return f"{num_bytes:.1f} {unit}"
        num_bytes /= 1024
    return f"{num_bytes:.1f} TB"


# Set COOKIES_FILE when hosting, to point at a mounted secret file.
COOKIES_FILE = os.environ.get("COOKIES_FILE", "cookies.txt")


def base_ydl_opts(browser: str = "") -> dict:
    opts = {
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "concurrent_fragment_downloads": 8,
        "socket_timeout": 20,
        "retries": 10,
        "fragment_retries": 10,
        "http_chunk_size": 10485760,
    }
    if browser and os.name == "nt":
        opts["cookiesfrombrowser"] = (browser,)
    elif os.path.isfile(COOKIES_FILE):
        # yt-dlp writes cookies back when it closes. An in-memory copy keeps that
        # safe for read-only mounts and for requests running at the same time.
        with open(COOKIES_FILE, "r", encoding="utf-8-sig") as f:
            opts["cookiefile"] = io.StringIO(f.read())
    return opts


@app.get("/", response_class=HTMLResponse)
async def serve_ui():
    with open("index.html", "r", encoding="utf-8") as f:
        return f.read()


# ---------- Looking up a link ----------

info_cache = {}
info_lock = threading.Lock()


def get_info(url: str, browser: str, fresh: bool = False) -> dict:
    """Look a link up once and reuse the answer, so a download starts at once."""
    key = (url, browser)
    now = time.time()
    with info_lock:
        for old in [k for k, (saved, _) in info_cache.items() if now - saved > INFO_TTL]:
            del info_cache[old]
        if not fresh and key in info_cache:
            return copy.deepcopy(info_cache[key][1])

    with yt_dlp.YoutubeDL(base_ydl_opts(browser)) as ydl:
        info = ydl.extract_info(url, download=False)
        entries = [e for e in info.get("entries") or [] if e]
        if entries:
            info = entries[0]
        info = ydl.sanitize_info(info, remove_private_keys=True)

    with info_lock:
        info_cache[key] = (now, info)
    return copy.deepcopy(info)


def friendly_error(error: Exception) -> HTTPException:
    msg = str(error)
    if "Sign in to confirm" in msg or "not a bot" in msg.lower():
        return HTTPException(429, "YouTube wants proof you're not a bot. Choose a signed-in browser under \"Link needs a login?\", or add cookies.txt on the server.")
    if isinstance(error, yt_dlp.utils.DownloadError):
        return HTTPException(400, msg.splitlines()[-1].replace("ERROR: ", "", 1))
    return HTTPException(500, f"Server error: {msg}")


# ---------- Choosing formats ----------
# In yt-dlp "none" means the track is missing, while None means "not known".
# Instagram often leaves codecs unknown on files that have both tracks.

def is_video(f):
    return f.get("vcodec") != "none" and bool(f.get("height") or f.get("vcodec"))


def is_audio(f):
    return f.get("vcodec") == "none" and f.get("acodec") not in (None, "none")


def size_of(f):
    return f.get("filesize") or f.get("filesize_approx")


def is_direct(f):
    return (f.get("protocol") or "").startswith("http") and bool(size_of(f))


def usable_formats(info):
    formats = info.get("formats") or ([info] if info.get("url") else [])
    return [f for f in formats if f.get("url") and f.get("format_id") and f.get("ext") != "mhtml" and not f.get("has_drm")]


def pick_audio(formats):
    """Best audio track, preferring m4a because it plays in every mp4 player."""
    audio = [f for f in formats if is_audio(f) and not f["format_id"].endswith("-drc")]
    m4a = [f for f in audio if f.get("ext") == "m4a"]
    return (m4a or audio or [None])[-1]


def describe_video(f, audio):
    has_audio = f.get("acodec") != "none"
    size = size_of(f)
    if size and not has_audio and audio:
        size += size_of(audio) or 0
    return {
        "format_id": f["format_id"],
        "size": format_bytes(size),
        "bytes": size,
        "stream_url": f["url"] if has_audio else None,
    }


def too_large(size):
    return bool(MAX_FILE_MB and size and size > MAX_FILE_MB * 1024 * 1024)


def within_limit(videos, audios):
    """Drop files over the size limit. Returns videos, audios and whether any went."""
    kept = []
    for row in videos:
        if row["compatible"] and too_large(row["compatible"]["bytes"]):
            row = {**row, "compatible": None}
        if not too_large(row["small"]["bytes"]):
            kept.append(row)
    kept_audios = [a for a in audios if not too_large(a["bytes"])]
    return kept, kept_audios, len(kept) + len(kept_audios) < len(videos) + len(audios)


def list_videos(formats):
    """One row per resolution: the smallest file, and an H.264 one that plays anywhere."""
    audio = pick_audio(formats)
    groups = {}
    for f in formats:
        if is_video(f):
            sides = [n for n in (f.get("width"), f.get("height")) if n]
            groups.setdefault(min(sides) if sides else 0, []).append(f)

    rows = []
    for side, group in sorted(groups.items(), reverse=True):
        group = [f for f in group if f.get("dynamic_range") in (None, "SDR")] or group
        direct = [f for f in group if is_direct(f)]
        # yt-dlp sorts worst to best, so [-1] is the best of the rest.
        small = min(direct, key=size_of) if direct else group[-1]
        h264 = [f for f in group if (f.get("vcodec") or "avc1").startswith(("avc", "h264"))]
        compatible = ([f for f in h264 if is_direct(f)] or h264 or [None])[-1]
        rows.append({
            "quality": f"{side}p" if side else "Original",
            "fps": round(small.get("fps") or 0),
            "small": describe_video(small, audio),
            "compatible": describe_video(compatible, audio) if compatible else None,
        })
    return rows


def list_audios(formats):
    rows = {}
    for f in formats:
        if is_audio(f) and not f["format_id"].endswith("-drc"):
            abr = round(f.get("abr") or 0)
            rows[(f.get("ext"), abr)] = {
                "format_id": f["format_id"],
                "quality": f"{abr} kbps" if abr else "Audio",
                "abr": abr,
                "ext": f.get("ext") or "m4a",
                "size": format_bytes(size_of(f)),
                "bytes": size_of(f),
                "stream_url": f["url"],
            }
    return sorted(rows.values(), key=lambda a: a["abr"], reverse=True)


# ---------- Downloading ----------

def download_to(folder, url, browser, mode, format_id="", quality="best", on_progress=None, on_merge=None):
    """Download into folder and return (path, download name, media type)."""
    received = {}

    def check_size(d):
        # Sizes aren't always known up front, so count while downloading too.
        received[d.get("filename")] = max(d.get("downloaded_bytes") or 0, d.get("total_bytes") or 0)
        if too_large(sum(received.values())):
            raise HTTPException(413, f"This file is over the {MAX_FILE_MB} MB limit. Choose a lower quality.")

    def attempt(fresh):
        received.clear()
        info = get_info(url, browser, fresh)
        formats = usable_formats(info)
        chosen = next((f for f in formats if f["format_id"] == format_id), None)
        if format_id and not chosen:
            raise HTTPException(400, "That quality is no longer available. Fetch the link again.")

        opts = base_ydl_opts(browser)
        opts["skip_download"] = False
        opts["noprogress"] = True
        opts["outtmpl"] = os.path.join(folder, "%(id)s.%(ext)s")
        opts["progress_hooks"] = [check_size] + ([on_progress] if on_progress else [])
        if on_merge:
            opts["postprocessor_hooks"] = [on_merge]

        if chosen and mode == "video" and chosen.get("acodec") == "none":
            audio = pick_audio(formats)
            opts["format"] = f"{format_id}+{audio['format_id']}" if audio else format_id
        elif chosen:
            opts["format"] = format_id
        elif mode == "audio":
            opts["format"] = "ba/b"
        elif quality == "best":
            opts["format"] = "bv*+ba/b"
        else:
            opts["format"] = f"bv*[height<={quality}]+ba/b[height<={quality}]/b"
        if mode == "video":
            opts["merge_output_format"] = "mp4"

        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.process_ie_result(info, download=True)
        return info

    try:
        info = attempt(fresh=False)
    except yt_dlp.utils.DownloadCancelled:
        raise
    except yt_dlp.utils.DownloadError:
        # Media links expire, so try once more with a new lookup.
        info = attempt(fresh=True)

    files = [f for f in os.listdir(folder) if not f.endswith((".part", ".ytdl"))]
    if not files:
        raise HTTPException(500, "File could not be generated.")
    path = os.path.join(folder, files[0])
    ext = os.path.splitext(path)[1].lstrip(".") or ("mp4" if mode == "video" else "m4a")
    name = f"{sanitize_filename(info.get('title') or 'media')}.{ext}"
    kind = "audio" if mode == "audio" else "video"
    subtype = {"m4a": "mp4", "mp3": "mpeg"}.get(ext, ext)
    return path, name, f"{kind}/{subtype}"


class Job:
    def __init__(self, request):
        self.id = secrets.token_urlsafe(16)
        self.request = request
        self.folder = tempfile.mkdtemp(prefix="instavault_")
        self.state = "queued"  # queued, downloading, merging, ready, error
        self.error = None
        self.result = None
        self.cancelled = False
        self.parts = {}
        self.speed = None

    def on_progress(self, d):
        if self.cancelled:
            raise yt_dlp.utils.DownloadCancelled("Cancelled")
        self.state = "downloading"
        self.parts[d.get("filename")] = d.get("downloaded_bytes") or 0
        self.speed = d.get("speed") or self.speed

    def on_merge(self, d):
        if self.cancelled:
            raise yt_dlp.utils.DownloadCancelled("Cancelled")
        if d.get("status") == "started" and d.get("postprocessor") == "Merger":
            self.state = "merging"

    def run(self):
        r = self.request
        try:
            if self.cancelled:
                return
            self.state = "downloading"
            self.result = download_to(
                self.folder, r.url, r.browser, r.mode, r.format_id,
                on_progress=self.on_progress, on_merge=self.on_merge,
            )
            self.state = "ready"
        except yt_dlp.utils.DownloadCancelled:
            self.cancelled = True
        except Exception as e:
            self.error = (e if isinstance(e, HTTPException) else friendly_error(e)).detail
            self.state = "error"
            shutil.rmtree(self.folder, ignore_errors=True)
        finally:
            if self.cancelled:
                discard_job(self.id)
            else:
                timer = threading.Timer(FILE_TTL, discard_job, [self.id])
                timer.daemon = True
                timer.start()


jobs = {}
workers = ThreadPoolExecutor(max_workers=MAX_ACTIVE_DOWNLOADS)


def discard_job(job_id):
    job = jobs.pop(job_id, None)
    if job:
        shutil.rmtree(job.folder, ignore_errors=True)


def find_job(job_id):
    job = jobs.get(job_id)
    if not job or job.cancelled:
        raise HTTPException(404, "This download has expired. Start it again.")
    return job


class JobRequest(BaseModel):
    url: str
    format_id: str = Field(min_length=1)
    mode: str = Field("video", pattern="^(video|audio)$")
    browser: str = Field("", pattern="^(|chrome|edge|firefox)$")


# ---------- Routes ----------

@app.middleware("http")
async def mark_visitors(request: Request, call_next):
    # Tunnels and hosts add this header; someone on this PC doesn't have it.
    request.state.is_visitor = "x-forwarded-for" in request.headers
    return await call_next(request)


def check_browser_allowed(request: Request, browser: str):
    """Only the person at this PC may use its signed-in browsers."""
    if browser and request.state.is_visitor:
        raise HTTPException(403, "Signed-in browsers only work on the PC running InstaVault.")


# Plain "def" where yt-dlp may run: it blocks, so FastAPI uses worker threads.

@app.get("/inspect")
def inspect_media(
    request: Request,
    url: str = Query(..., description="Instagram or YouTube URL"),
    browser: str = Query("", pattern="^(|chrome|edge|firefox)$"),
):
    platform = classify_url(url)
    check_browser_allowed(request, browser)
    try:
        info = get_info(url.strip(), browser)
    except Exception as e:
        raise friendly_error(e)
    formats = usable_formats(info)
    videos, audios, limited = within_limit(list_videos(formats), list_audios(formats))
    return {
        "platform": platform,
        "title": info.get("title") or f"{platform.title()} Media",
        "thumbnail": info.get("thumbnail"),
        "duration": info.get("duration_string") or "",
        "uploader": info.get("uploader") or info.get("channel") or "",
        "videos": videos,
        "audios": audios,
        "limit_mb": MAX_FILE_MB if limited else None,
    }


@app.post("/jobs")
def start_job(order: JobRequest, request: Request):
    classify_url(order.url)
    check_browser_allowed(request, order.browser)
    order.url = order.url.strip()
    if sum(j.state in ("queued", "downloading", "merging") for j in list(jobs.values())) >= MAX_OPEN_JOBS:
        raise HTTPException(429, "Too many downloads are running. Try again in a minute.")
    job = Job(order)
    jobs[job.id] = job
    workers.submit(job.run)
    return {"id": job.id}


@app.get("/jobs/{job_id}")
def job_status(job_id: str):
    job = find_job(job_id)
    return {
        "state": job.state,
        "error": job.error,
        "downloaded": sum(list(job.parts.values())),
        "speed": job.speed,
        "filename": job.result[1] if job.result else None,
    }


@app.delete("/jobs/{job_id}")
def cancel_job(job_id: str):
    job = find_job(job_id)
    job.cancelled = True
    if job.state in ("ready", "error"):
        discard_job(job_id)
    return {"ok": True}


@app.get("/jobs/{job_id}/file")
def job_file(job_id: str):
    job = find_job(job_id)
    if job.state != "ready":
        raise HTTPException(409, "This download isn't ready yet.")
    path, name, media_type = job.result
    return FileResponse(path=path, media_type=media_type, filename=name)


@app.get("/download")
def download_media(
    request: Request,
    background_tasks: BackgroundTasks,
    url: str = Query(..., description="Instagram or YouTube URL"),
    format_id: str = Query("", description="Specific format_id from /inspect"),
    mode: str = Query("video", pattern="^(video|audio)$"),
    quality: str = Query("best", pattern="^(best|2160|1440|1080|720|480)$"),
    browser: str = Query("", pattern="^(|chrome|edge|firefox)$"),
):
    """One-request download for direct links and scripts. The page uses /jobs."""
    classify_url(url)
    check_browser_allowed(request, browser)
    folder = tempfile.mkdtemp(prefix="instavault_")
    try:
        path, name, media_type = download_to(folder, url.strip(), browser, mode, format_id, quality)
    except Exception as e:
        shutil.rmtree(folder, ignore_errors=True)
        raise e if isinstance(e, HTTPException) else friendly_error(e)
    background_tasks.add_task(shutil.rmtree, folder, True)
    return FileResponse(path=path, media_type=media_type, filename=name)
