from enum import StrEnum
import os
import tempfile
from typing import Optional
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
import yt_dlp

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

class DownloadMode(StrEnum):
    video = "video"
    audio = "audio"

def cleanup_file(path: str):
    if os.path.exists(path):
        os.remove(path)

@app.get("/")
def serve_frontend():
    return FileResponse("index.html", media_type="text/html")

@app.get("/download")
def download_media(
    url: str = Query(..., description="Instagram Reel, Video, or Story URL"),
    mode: DownloadMode = Query(DownloadMode.video),
    browser: Optional[str] = Query(None, description="Optional browser for cookies (e.g., chrome, edge) needed for Stories")
):
    tmp_dir = tempfile.mkdtemp()
    output_template = os.path.join(tmp_dir, "%(id)s.%(ext)s")

    ydl_opts = {
        "outtmpl": output_template,
        "quiet": True,
        "no_warnings": True,
    }

    if browser:
        ydl_opts["cookiesfrombrowser"] = (browser,)

    if mode == DownloadMode.audio:
        ydl_opts.update({
            "format": "bestaudio/best",
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }],
        })
    else:
        ydl_opts["format"] = "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best"

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            filename = ydl.prepare_filename(info)
            if mode == DownloadMode.audio:
                filename = os.path.splitext(filename)[0] + ".mp3"

        if not os.path.exists(filename):
            raise HTTPException(status_code=404, detail="Media file could not be generated.")

        return FileResponse(
            path=filename,
            filename=os.path.basename(filename),
            media_type="audio/mpeg" if mode == DownloadMode.audio else "video/mp4",
            background=BackgroundTask(cleanup_file, filename)
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
