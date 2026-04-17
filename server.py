"""TranscriptPull — Flask backend for YouTube transcript extraction.

Uses yt-dlp with Tor proxy + Chrome cookies to avoid IP bans.
Falls back to youtube-transcript-api for speed when not rate-limited.
"""

import io
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
import zipfile

import scrapetube
import yt_dlp
from flask import Flask, Response, jsonify, request, send_file, stream_with_context
from flask_cors import CORS
from youtube_transcript_api import YouTubeTranscriptApi
from youtube_transcript_api._errors import (
    NoTranscriptFound,
    TranscriptsDisabled,
    VideoUnavailable,
)

app = Flask(__name__)
CORS(app)

logger = logging.getLogger(__name__)

# Ebook generation store: {job_id: {"status", "result", "error"}}
_ebook_jobs = {}
_ebook_files = {}  # {file_id: {"bytes": bytes, "filename": str, "created": float}}

# Ensure deno is on PATH for yt-dlp EJS
DENO_PATH = os.path.expanduser("~/.deno/bin")
if DENO_PATH not in os.environ.get("PATH", ""):
    os.environ["PATH"] = DENO_PATH + ":" + os.environ.get("PATH", "")

TOR_PROXY = "socks5h://127.0.0.1:9050"

VIDEO_ID_PATTERNS = [
    re.compile(r"(?:v=|\/v\/|youtu\.be\/|\/embed\/|\/shorts\/)([a-zA-Z0-9_-]{11})"),
    re.compile(r"^([a-zA-Z0-9_-]{11})$"),
]

CHANNEL_PATTERNS = [
    re.compile(r"youtube\.com\/@([a-zA-Z0-9_.-]+)"),
    re.compile(r"youtube\.com\/channel\/([a-zA-Z0-9_-]+)"),
    re.compile(r"youtube\.com\/c\/([a-zA-Z0-9_.-]+)"),
]

DEFAULT_DELAY = 3
BATCH_SIZE = 10
BATCH_PAUSE = 15  # seconds between batches to avoid rate-limiting


def extract_video_id(url_or_id: str) -> str | None:
    text = url_or_id.strip()
    for pattern in VIDEO_ID_PATTERNS:
        match = pattern.search(text)
        if match:
            return match.group(1)
    return None


def extract_channel_info(url: str) -> tuple[str, str] | None:
    text = url.strip()
    for i, pattern in enumerate(CHANNEL_PATTERNS):
        match = pattern.search(text)
        if match:
            identifier = match.group(1)
            return (identifier, "channel_id" if i == 1 else "username")
    return None


def _is_rate_limited(error: str) -> bool:
    if not error:
        return False
    lower = error.lower()
    return "429" in lower or ("ip" in lower and "block" in lower) or "too many" in lower


# ========== EXTRACTORS ==========

def _extract_via_ytdlp(video_id: str, lang: str, use_tor: bool = True) -> dict:
    """Primary extractor: yt-dlp with Tor proxy + Chrome cookies."""
    tmpdir = tempfile.mkdtemp()
    try:
        ydl_opts = {
            "skip_download": True,
            "writesubtitles": True,
            "writeautomaticsub": True,
            "subtitleslangs": [lang],
            "subtitlesformat": "json3",
            "outtmpl": os.path.join(tmpdir, "%(id)s"),
            "quiet": True,
            "no_warnings": True,
            "cookiesfrombrowser": ("chrome",),
            "ignore_no_formats_error": True,
        }
        if use_tor:
            ydl_opts["proxy"] = TOR_PROXY

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([f"https://www.youtube.com/watch?v={video_id}"])

        for fname in os.listdir(tmpdir):
            if fname.endswith(".json3"):
                with open(os.path.join(tmpdir, fname)) as fh:
                    data = json.load(fh)

                entries = []
                for ev in data.get("events", []):
                    segs = ev.get("segs")
                    if not segs:
                        continue
                    text = "".join(s.get("utf8", "") for s in segs).strip()
                    if not text or text == "\n":
                        continue
                    start_ms = ev.get("tStartMs", 0)
                    dur_ms = ev.get("dDurationMs", 0)
                    entries.append({
                        "start": start_ms / 1000,
                        "duration": dur_ms / 1000,
                        "text": text,
                    })

                return {
                    "status": "ok",
                    "text": "\n".join(e["text"] for e in entries),
                    "entries": entries,
                    "source": "auto-generated",
                    "error": None,
                    "method": "yt-dlp+tor" if use_tor else "yt-dlp",
                }

        return {
            "status": "failed",
            "text": None, "entries": None, "source": None,
            "error": f"no '{lang}' subtitle found",
            "method": "yt-dlp",
        }
    except Exception as exc:
        return {
            "status": "failed",
            "text": None, "entries": None, "source": None,
            "error": str(exc)[:150],
            "method": "yt-dlp",
        }
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _extract_via_api(video_id: str, lang: str) -> dict:
    """Fallback extractor: youtube-transcript-api (faster, no Tor)."""
    try:
        api = YouTubeTranscriptApi()
        transcript_list = api.list(video_id)
        source = "manual"
        try:
            found = transcript_list.find_transcript([lang])
        except NoTranscriptFound:
            found = transcript_list.find_generated_transcript([lang])
            source = "auto-generated"

        raw_entries = list(found.fetch())
        entries = [
            {"start": e.start, "duration": e.duration, "text": e.text}
            for e in raw_entries
        ]
        return {
            "status": "ok",
            "text": "\n".join(e["text"] for e in entries),
            "entries": entries,
            "source": source,
            "error": None,
            "method": "api",
        }
    except TranscriptsDisabled:
        return {"status": "failed", "text": None, "entries": None, "source": None, "error": "transcripts disabled", "method": "api"}
    except NoTranscriptFound:
        return {"status": "failed", "text": None, "entries": None, "source": None, "error": f"no '{lang}' transcript", "method": "api"}
    except VideoUnavailable:
        return {"status": "failed", "text": None, "entries": None, "source": None, "error": "video unavailable", "method": "api"}
    except Exception as exc:
        return {"status": "failed", "text": None, "entries": None, "source": None, "error": str(exc)[:150], "method": "api"}


def fetch_transcript(video_id: str, lang: str) -> dict:
    """Try fast API first, fall back to yt-dlp+Tor if rate-limited."""
    # Try the fast path first (no Tor overhead)
    result = _extract_via_api(video_id, lang)
    if result["status"] == "ok":
        return result

    # If rate-limited or unknown error, use yt-dlp with Tor
    if _is_rate_limited(result.get("error", "")) or "error" in (result.get("error") or "").lower():
        tor_result = _extract_via_ytdlp(video_id, lang, use_tor=True)
        if tor_result["status"] == "ok":
            return tor_result

    # If API failed for non-rate reasons (disabled, no transcript), try yt-dlp without Tor
    if result.get("error") not in ("transcripts disabled", "video unavailable"):
        direct_result = _extract_via_ytdlp(video_id, lang, use_tor=False)
        if direct_result["status"] == "ok":
            return direct_result

    return result


def fetch_transcript_tor_only(video_id: str, lang: str) -> dict:
    """Always use Tor — for channel crawling to avoid burning your IP."""
    return _extract_via_ytdlp(video_id, lang, use_tor=True)


def entries_to_srt(entries: list[dict]) -> str:
    srt_lines = []
    for idx, e in enumerate(entries, 1):
        start_s = e["start"]
        end_s = e["start"] + e["duration"]
        h1, r = divmod(start_s, 3600)
        m1, s1 = divmod(r, 60)
        ms1 = int((start_s % 1) * 1000)
        h2, r2 = divmod(end_s, 3600)
        m2, s2 = divmod(r2, 60)
        ms2 = int((end_s % 1) * 1000)
        start_tc = f"{int(h1):02}:{int(m1):02}:{int(s1):02},{ms1:03}"
        end_tc = f"{int(h2):02}:{int(m2):02}:{int(s2):02},{ms2:03}"
        srt_lines.append(f"{idx}\n{start_tc} --> {end_tc}\n{e['text']}\n")
    return "\n".join(srt_lines)


# ========== ROUTES ==========

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))


@app.route("/")
def index():
    return send_file(os.path.join(PROJECT_DIR, "index.html"))


@app.route("/static/<path:filename>")
def static_file(filename):
    return send_file(os.path.join(PROJECT_DIR, filename))


@app.route("/health")
def health():
    return jsonify({"status": "ok"})


@app.route("/transcript")
def transcript():
    url = request.args.get("url", "").strip()
    lang = request.args.get("lang", "en").strip()

    if not url:
        return jsonify({"error": "Missing 'url' parameter"}), 400

    video_id = extract_video_id(url)
    if not video_id:
        return jsonify({"error": "Could not extract video ID from URL"}), 400

    result = fetch_transcript(video_id, lang)
    if result["status"] == "ok":
        return jsonify({
            "video_id": video_id,
            "language": lang,
            "source": result["source"],
            "method": result["method"],
            "entries": result["entries"],
        })
    return jsonify({"error": result["error"]}), 404


@app.route("/languages")
def languages():
    url = request.args.get("url", "").strip()
    if not url:
        return jsonify({"error": "Missing 'url' parameter"}), 400

    video_id = extract_video_id(url)
    if not video_id:
        return jsonify({"error": "Could not extract video ID from URL"}), 400

    try:
        api = YouTubeTranscriptApi()
        transcript_list = api.list(video_id)
        langs = [
            {"code": t.language_code, "name": t.language, "is_generated": t.is_generated}
            for t in transcript_list
        ]
        return jsonify({"video_id": video_id, "languages": langs})
    except Exception:
        # Fallback: use yt-dlp via Tor
        try:
            ydl_opts = {
                "skip_download": True,
                "quiet": True,
                "no_warnings": True,
                "cookiesfrombrowser": ("chrome",),
                "ignore_no_formats_error": True,
                "proxy": TOR_PROXY,
            }
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)

            langs = []
            for code in (info.get("subtitles") or {}):
                langs.append({"code": code, "name": code, "is_generated": False})
            for code in (info.get("automatic_captions") or {}):
                if not any(l["code"] == code for l in langs):
                    langs.append({"code": code, "name": code, "is_generated": True})
            return jsonify({"video_id": video_id, "languages": langs})
        except Exception as exc:
            return jsonify({"error": str(exc)[:150]}), 500


@app.route("/channel/videos")
def channel_videos():
    url = request.args.get("url", "").strip()
    limit = request.args.get("limit", "0").strip()

    if not url:
        return jsonify({"error": "Missing 'url' parameter"}), 400

    info = extract_channel_info(url)
    if not info:
        return jsonify({"error": "Could not parse channel URL. Use format: youtube.com/@channel"}), 400

    identifier, _ = info
    try:
        limit_int = int(limit) if limit and int(limit) > 0 else None
    except ValueError:
        limit_int = None

    try:
        kwargs = {"channel_url": url, "limit": limit_int} if limit_int else {"channel_url": url}
        videos = []
        for video in scrapetube.get_channel(**kwargs):
            vid = video.get("videoId", "")
            title = video.get("title", {}).get("runs", [{}])[0].get("text", vid)
            videos.append({"video_id": vid, "title": title})
        return jsonify({"channel": identifier, "count": len(videos), "videos": videos})
    except Exception as exc:
        return jsonify({"error": f"Failed to fetch channel videos: {exc}"}), 500


@app.route("/channel/transcripts")
def channel_transcripts_stream():
    url = request.args.get("url", "").strip()
    lang = request.args.get("lang", "en").strip()
    limit = request.args.get("limit", "0").strip()
    delay = request.args.get("delay", str(DEFAULT_DELAY)).strip()
    skip_ids = request.args.get("skip", "").strip()

    if not url:
        return jsonify({"error": "Missing 'url' parameter"}), 400

    info = extract_channel_info(url)
    if not info:
        return jsonify({"error": "Could not parse channel URL"}), 400

    try:
        limit_int = int(limit) if limit and int(limit) > 0 else None
    except ValueError:
        limit_int = None

    try:
        delay_sec = max(1, int(delay))
    except ValueError:
        delay_sec = DEFAULT_DELAY

    already_done = set(skip_ids.split(",")) if skip_ids else set()

    def generate():
        kwargs = {"channel_url": url, "limit": limit_int} if limit_int else {"channel_url": url}

        yield f"data: {json.dumps({'type': 'scanning', 'message': 'Scanning channel for videos...'})}\n\n"

        videos = list(scrapetube.get_channel(**kwargs))
        total = len(videos)

        # Filter out already-extracted videos
        remaining = [(i, v) for i, v in enumerate(videos) if v.get("videoId", "") not in already_done]
        skipped = total - len(remaining)
        total_batches = (len(remaining) + BATCH_SIZE - 1) // BATCH_SIZE if remaining else 0

        yield f"data: {json.dumps({'type': 'total', 'count': total, 'skipped': skipped, 'remaining': len(remaining), 'batches': total_batches, 'batch_size': BATCH_SIZE})}\n\n"

        success = 0
        failed = 0

        for batch_num in range(total_batches):
            batch_start = batch_num * BATCH_SIZE
            batch_end = min(batch_start + BATCH_SIZE, len(remaining))
            batch = remaining[batch_start:batch_end]

            if batch_num > 0:
                yield f"data: {json.dumps({'type': 'batch_pause', 'batch': batch_num + 1, 'total_batches': total_batches, 'pause_seconds': BATCH_PAUSE})}\n\n"
                time.sleep(BATCH_PAUSE)

            yield f"data: {json.dumps({'type': 'batch_start', 'batch': batch_num + 1, 'total_batches': total_batches})}\n\n"

            for j, (orig_index, video) in enumerate(batch):
                vid = video.get("videoId", "")
                title = video.get("title", {}).get("runs", [{}])[0].get("text", vid)
                overall_index = batch_start + j

                if j > 0:
                    time.sleep(delay_sec)

                result = fetch_transcript_tor_only(vid, lang)

                if result["status"] == "ok":
                    success += 1
                else:
                    failed += 1

                evt = {
                    'type': 'progress',
                    'index': overall_index + 1,
                    'total': len(remaining),
                    'batch': batch_num + 1,
                    'total_batches': total_batches,
                    'video_id': vid,
                    'title': title,
                    'status': result['status'],
                    'error': result.get('error'),
                    'source': result.get('source'),
                    'method': result.get('method'),
                }
                if result['status'] == 'ok':
                    evt['text'] = result['text']
                    evt['entries'] = result['entries']

                yield f"data: {json.dumps(evt)}\n\n"

        yield f"data: {json.dumps({'type': 'done', 'success': success, 'failed': failed, 'total': total, 'skipped': skipped, 'remaining': len(remaining)})}\n\n"

    return Response(stream_with_context(generate()), mimetype="text/event-stream")


@app.route("/channel/download")
def channel_download():
    url = request.args.get("url", "").strip()
    lang = request.args.get("lang", "en").strip()
    fmt = request.args.get("format", "txt").strip()
    limit = request.args.get("limit", "0").strip()
    delay = request.args.get("delay", str(DEFAULT_DELAY)).strip()

    if not url:
        return jsonify({"error": "Missing 'url' parameter"}), 400

    info = extract_channel_info(url)
    if not info:
        return jsonify({"error": "Could not parse channel URL"}), 400

    identifier, _ = info

    try:
        limit_int = int(limit) if limit and int(limit) > 0 else None
    except ValueError:
        limit_int = None

    try:
        delay_sec = max(1, int(delay))
    except ValueError:
        delay_sec = DEFAULT_DELAY

    try:
        kwargs = {"channel_url": url, "limit": limit_int} if limit_int else {"channel_url": url}
        videos = list(scrapetube.get_channel(**kwargs))
    except Exception as exc:
        return jsonify({"error": f"Failed to fetch channel videos: {exc}"}), 500

    total = len(videos)
    total_batches = (total + BATCH_SIZE - 1) // BATCH_SIZE

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for batch_num in range(total_batches):
            batch_start = batch_num * BATCH_SIZE
            batch_end = min(batch_start + BATCH_SIZE, total)
            batch = videos[batch_start:batch_end]

            if batch_num > 0:
                time.sleep(BATCH_PAUSE)

            for j, video in enumerate(batch):
                vid = video.get("videoId", "")
                title = video.get("title", {}).get("runs", [{}])[0].get("text", vid)
                safe_title = re.sub(r'[^\w\s-]', '', title)[:80].strip()
                filename = f"{safe_title}_{vid}"

                if j > 0:
                    time.sleep(delay_sec)

                result = fetch_transcript_tor_only(vid, lang)
                if result["status"] != "ok":
                    continue

                if fmt == "srt" and result["entries"]:
                    content = entries_to_srt(result["entries"])
                    ext = "srt"
                else:
                    content = result["text"]
                    ext = "txt"

                zf.writestr(f"{filename}.{ext}", content)

    buf.seek(0)
    return Response(
        buf.getvalue(),
        mimetype="application/zip",
        headers={"Content-Disposition": f"attachment; filename={identifier}_transcripts.zip"},
    )


# ========== EBOOK ROUTES ==========

@app.route("/ebook/status")
def ebook_status():
    """Check if ebook generation is available (API key configured)."""
    available = bool(os.environ.get("ZHIPU_API_KEY"))
    return jsonify({"available": available})


@app.route("/ebook/generate", methods=["POST"])
def ebook_generate():
    """Start ebook generation from transcripts. Returns a job ID for polling."""
    data = request.get_json()
    if not data or not data.get("transcripts"):
        return jsonify({"error": "Missing 'transcripts' in request body"}), 400

    if not os.environ.get("ZHIPU_API_KEY"):
        return jsonify({"error": "ZHIPU_API_KEY not configured on server"}), 503

    transcripts = data["transcripts"]
    if not isinstance(transcripts, list) or len(transcripts) == 0:
        return jsonify({"error": "transcripts must be a non-empty list"}), 400

    # Validate each transcript has title and text
    clean_transcripts = []
    for t in transcripts:
        title = t.get("title", "").strip()
        text = t.get("text", "").strip()
        if title and text:
            clean_transcripts.append({"title": title, "text": text})

    if not clean_transcripts:
        return jsonify({"error": "No valid transcripts with title and text found"}), 400

    job_id = str(uuid.uuid4())
    _ebook_jobs[job_id] = {"status": "started", "progress": "Initializing...", "result": None, "error": None}

    def _run_generation():
        try:
            from ebook_generator import generate_ebook

            def on_progress(stage, detail):
                _ebook_jobs[job_id]["status"] = stage
                _ebook_jobs[job_id]["progress"] = detail

            result = generate_ebook(clean_transcripts, progress_callback=on_progress)

            # Store generated files
            safe_title = re.sub(r'[^\w\s-]', '', result["book_title"])[:60].strip() or "ebook"
            safe_title = safe_title.replace(" ", "_")

            pdf_id = str(uuid.uuid4())
            epub_id = str(uuid.uuid4())

            _ebook_files[pdf_id] = {
                "bytes": result["pdf_bytes"],
                "filename": f"{safe_title}.pdf",
                "content_type": "application/pdf",
                "created": time.time(),
            }
            _ebook_files[epub_id] = {
                "bytes": result["epub_bytes"],
                "filename": f"{safe_title}.epub",
                "content_type": "application/epub+zip",
                "created": time.time(),
            }

            _ebook_jobs[job_id]["status"] = "done"
            _ebook_jobs[job_id]["progress"] = "Complete!"
            _ebook_jobs[job_id]["result"] = {
                "book_title": result["book_title"],
                "subtitle": result["subtitle"],
                "pdf_id": pdf_id,
                "epub_id": epub_id,
            }
        except Exception as exc:
            logger.exception("Ebook generation failed")
            _ebook_jobs[job_id]["status"] = "error"
            _ebook_jobs[job_id]["error"] = str(exc)[:300]

    thread = threading.Thread(target=_run_generation, daemon=True)
    thread.start()

    return jsonify({"job_id": job_id})


@app.route("/ebook/progress/<job_id>")
def ebook_progress(job_id):
    """Poll ebook generation progress."""
    job = _ebook_jobs.get(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    return jsonify(job)


@app.route("/ebook/download/<file_id>")
def ebook_download(file_id):
    """Download a generated ebook file (PDF or EPUB)."""
    entry = _ebook_files.get(file_id)
    if not entry:
        return jsonify({"error": "File not found or expired"}), 404

    return Response(
        entry["bytes"],
        mimetype=entry["content_type"],
        headers={"Content-Disposition": f"attachment; filename={entry['filename']}"},
    )


if __name__ == "__main__":
    app.run(debug=True, port=5055)
