import os
import sys

# A Windows console may use an encoding (GBK, for example) that cannot show
# every song name. Printing must never be what makes a transcription fail.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except Exception:
        pass
import re
import glob
import shutil
import tempfile
import uuid
import time
import threading
import base64
import json
import subprocess
import urllib.parse
import urllib.request
import difflib
import unicodedata
import math
import hashlib
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional
from contextlib import asynccontextmanager
from fastapi import FastAPI, UploadFile, File, HTTPException, Form, Request, Body
from fastapi.staticfiles import StaticFiles
from fastapi.responses import JSONResponse, FileResponse, StreamingResponse, Response
from pydantic import BaseModel
from bilibili_metadata import bilibili_video_id, fetch_bilibili_metadata
import cloud_store

# mutagen – ID3 tag read/write
try:
    from mutagen.mp3 import MP3, HeaderNotFoundError
    from mutagen.id3 import (
        ID3, ID3NoHeaderError,
        TIT2, TPE1, TALB, TDRC, TCON, APIC
    )
    MUTAGEN_AVAILABLE = True
except ImportError:
    MUTAGEN_AVAILABLE = False
    print("WARNING: mutagen not installed. Tag endpoints will be unavailable.")

# ---------------------------------------------------------------------------
# In-memory temp audio store: token -> {path, created_at}
# ---------------------------------------------------------------------------
_audio_tokens: dict = {}
_tag_tokens: dict = {}
_token_lock = threading.Lock()
TEMP_AUDIO_TTL = 7200  # 2 hours in seconds


def _cleanup_old_tokens():
    """Remove temp audio files older than TEMP_AUDIO_TTL."""
    now = time.time()
    with _token_lock:
        expired = [t for t, v in _audio_tokens.items() if now - v["created_at"] > TEMP_AUDIO_TTL]
        for t in expired:
            try:
                os.remove(_audio_tokens[t]["path"])
            except OSError:
                pass
            del _audio_tokens[t]
        expired_tags = [t for t, v in _tag_tokens.items() if now - v["created_at"] > TEMP_AUDIO_TTL]
        for t in expired_tags:
            try:
                os.remove(_tag_tokens[t]["path"])
            except OSError:
                pass
            del _tag_tokens[t]


@asynccontextmanager
async def lifespan(app_: FastAPI):
    yield
    # On shutdown — clean up all temp audio files
    with _token_lock:
        for v in _audio_tokens.values():
            try:
                os.remove(v["path"])
            except OSError:
                pass
        _audio_tokens.clear()
        for v in _tag_tokens.values():
            try:
                os.remove(v["path"])
            except OSError:
                pass
        _tag_tokens.clear()


IS_CLOUD = bool(os.environ.get("RENDER") or os.environ.get("IS_CLOUD"))
# Which deployment this is: "production", "uat" or "local". Shown in the page
# header (except in production) so testers can tell the sites apart.
APP_ENV = (os.environ.get("APP_ENV") or ("production" if IS_CLOUD else "local")).strip().lower()

# The interactive API pages list every endpoint, so they stay off the public site.
app = FastAPI(
    lifespan=lifespan,
    **({"docs_url": None, "redoc_url": None, "openapi_url": None} if IS_CLOUD else {}),
)
BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

# Mount static files
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# ---------------------------------------------------------------------------
# Dynamic Environment Setup (Local PC vs Cloud)
# ---------------------------------------------------------------------------
if IS_CLOUD:
    MUSIC_DIR = Path(tempfile.gettempdir()) / "music_lrc"
    print(f"Running in CLOUD mode. Using Groq API for transcription. Output: {MUSIC_DIR}")
else:
    # The signed-in Windows user's Music folder unless MUSIC_DIR says otherwise.
    MUSIC_DIR = Path(os.environ.get("MUSIC_DIR") or (Path.home() / "Music"))
    print(f"Running in LOCAL mode. Using local Whisper. Music directory: {MUSIC_DIR}")

MUSIC_DIR.mkdir(parents=True, exist_ok=True)

MAX_UPLOAD_BYTES = 25 * 1024 * 1024


# ---------------------------------------------------------------------------
# Request guards
# ---------------------------------------------------------------------------
def _require_identity(request: Request):
    """Cloud requests must carry a signed-in or guest session; local has no accounts."""
    if IS_CLOUD and cloud_store.ENABLED:
        return cloud_store.identity(request)
    return None


def _local_only() -> None:
    """Endpoints that act on the desktop Music folder do not exist in the cloud."""
    if IS_CLOUD:
        raise HTTPException(status_code=404, detail="Not available in the cloud version.")


def _client_ip(request: Request) -> str:
    """Visitor address. In the cloud the socket peer is the hosting proxy, so the
    address the proxy reports is used instead."""
    if IS_CLOUD:
        direct = request.headers.get("cf-connecting-ip", "").strip()
        if direct:
            return direct
        forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        if forwarded:
            return forwarded
    return request.client.host if request.client else "unknown"


def _local_lrc_path(filename: str) -> Path:
    """Resolve an LRC name inside MUSIC_DIR, refusing anything that points elsewhere."""
    name = Path(filename).name
    if (not name or name != filename or "/" in filename or "\\" in filename
            or ".." in filename or not name.lower().endswith(".lrc")):
        raise HTTPException(status_code=400, detail="Invalid LRC filename.")
    return MUSIC_DIR / name


def _save_upload(upload: UploadFile, max_bytes: Optional[int] = None) -> str:
    """Copy an upload to a temp MP3, stopping as soon as it passes max_bytes."""
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=".mp3") as tmp:
            tmp_path = tmp.name
            written = 0
            while True:
                chunk = upload.file.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if max_bytes is not None and written > max_bytes:
                    raise HTTPException(status_code=413,
                                        detail="MP3 exceeds the 25 MB upload limit.")
                tmp.write(chunk)
        return tmp_path
    except BaseException:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def _probe_duration(path: str) -> int:
    """Whole seconds of audio, rounded up."""
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", path],
        capture_output=True, text=True, timeout=20,
    )
    try:
        if probe.returncode != 0:
            raise ValueError(probe.stderr)
        return max(1, math.ceil(float(probe.stdout.strip())))
    except ValueError:
        raise HTTPException(status_code=400, detail="Could not read the MP3 duration.")


def _refund_reservation(who, usage_id: str, release_nonce: str) -> None:
    """Give the daily allowance back after a failed transcription. Best effort."""
    try:
        cloud_store.release_transcription(who, usage_id, release_nonce)
    except Exception as exc:
        print(f"Could not refund transcription reservation {usage_id}: {exc}")

# ---------------------------------------------------------------------------
# FFmpeg helper
# ---------------------------------------------------------------------------
def setup_ffmpeg():
    if shutil.which("ffmpeg"):
        return
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        return
    search_pattern = os.path.join(
        local_app_data, "Microsoft", "WinGet", "Packages", "*", "*", "bin", "ffmpeg.exe"
    )
    matches = glob.glob(search_pattern)
    if matches:
        ffmpeg_path = os.path.dirname(matches[0])
        print(f"Found ffmpeg at {ffmpeg_path}, adding to PATH")
        os.environ["PATH"] += os.pathsep + ffmpeg_path

setup_ffmpeg()

# ---------------------------------------------------------------------------
# Local Whisper model — lazy loaded only in LOCAL mode
# ---------------------------------------------------------------------------
_model = None
# Desktop transcription model. "small" is quick on a normal PC; "medium" or
# "large-v3" are more accurate but several times slower without a graphics card.
WHISPER_MODELS = ("tiny", "base", "small", "medium", "large-v3", "large-v3-turbo")
_model_size = (os.environ.get("WHISPER_MODEL") or "small").strip()
if _model_size not in WHISPER_MODELS:
    print(f"WARNING: unknown WHISPER_MODEL '{_model_size}', using 'small'.")
    _model_size = "small"
_local_transcribe_lock = threading.Lock()


def get_local_model():
    global _model, _model_size
    if _model is None:
        try:
            import torch
            import whisper as _whisper
            device = "cuda" if torch.cuda.is_available() else "cpu"
            print(f"Loading Whisper model ({_model_size}) on {device}...")
            _model = _whisper.load_model(_model_size, device=device)
            print("Whisper model loaded successfully.")
        except Exception as e:
            print(f"ERROR loading Whisper model: {e}")
            raise HTTPException(status_code=500, detail=f"Could not load AI model: {str(e)}")
    return _model


def transcribe_audio(tmp_path: str) -> list:
    """
    Unified transcription dispatcher.
    - CLOUD: uses Groq Whisper API (zero RAM, free, fast, high quality)
    - LOCAL: uses local openai-whisper model
    Returns a list of segment dicts with 'start' and 'text' keys.
    """
    if IS_CLOUD:
        api_key = os.environ.get("GROQ_API_KEY")
        if not api_key:
            raise HTTPException(
                status_code=500,
                detail=(
                    "GROQ_API_KEY environment variable is not set. "
                    "Get a free key at console.groq.com and add it to Render Environment Variables."
                )
            )
        try:
            from groq import Groq
            client = Groq(api_key=api_key)
            print("Sending audio to Groq Whisper API...")
            with open(tmp_path, "rb") as audio_file:
                transcription = client.audio.transcriptions.create(
                    file=(os.path.basename(tmp_path), audio_file),
                    model="whisper-large-v3-turbo",
                    response_format="verbose_json",
                    timestamp_granularities=["word", "segment"]
                )
            if isinstance(transcription, dict):
                segments = transcription.get("segments", [])
                words = transcription.get("words", [])
            else:
                segments = getattr(transcription, "segments", None) or []
                words = getattr(transcription, "words", None) or []
            print(f"Groq transcription complete. Got {len(segments)} segments.")

            def _get_val(obj, key):
                if isinstance(obj, dict):
                    return obj.get(key)
                return getattr(obj, key, None)

            parsed_segments = []
            for s in segments:
                start_val = _get_val(s, "start")
                text_val = _get_val(s, "text")
                if start_val is not None:
                    parsed_segments.append({
                        "start": float(start_val),
                        "end": _get_val(s, "end"),
                        "text": str(text_val or "").strip(),
                        "no_speech_prob": _get_val(s, "no_speech_prob"),
                    })

            word_starts = [float(_get_val(w, "start")) for w in words if _get_val(w, "start") is not None]
            return _start_lines_at_first_word(parsed_segments, word_starts)
        except HTTPException:
            raise
        except Exception as e:
            print(f"Groq API error: {e}")
            raise HTTPException(status_code=500, detail=f"Groq transcription failed: {str(e)}")
    else:
        # Requests run in worker threads; the single local model handles one at a time.
        with _local_transcribe_lock:
            model = get_local_model()
            is_cuda = getattr(model, "device", None) and getattr(model.device, "type", "") == "cuda"
            # Word timing makes each line start where its first word is sung.
            result = model.transcribe(tmp_path, word_timestamps=True, fp16=is_cuda)
        return result.get("segments", [])


def _start_lines_at_first_word(segments: list, word_starts: list) -> list:
    """Move each line's start to where its first word is actually sung.

    The model stamps a line from the start of its listening window, so the
    first line of a song with an instrumental intro lands at 0:00. Word
    timing is tighter. A start only ever moves later, and stays inside its
    own line.
    """
    if not word_starts:
        return segments
    word_starts = sorted(word_starts)
    position = 0
    for index, segment in enumerate(segments):
        start = float(segment["start"])
        end = segment.get("end")
        if end is None:
            end = segments[index + 1]["start"] if index + 1 < len(segments) else float("inf")
        while position < len(word_starts) and word_starts[position] < start - 0.05:
            position += 1
        if position < len(word_starts) and word_starts[position] < float(end):
            if word_starts[position] > start + 0.3:
                segment["start"] = word_starts[position]
        while position < len(word_starts) and word_starts[position] < float(end):
            position += 1
    return segments


# Phrases speech models invent over music or silence where nobody is singing.
_PHANTOM_PHRASES = {
    "thank you", "thanks", "thank you for watching", "thanks for watching",
    "thank you very much", "thank you so much", "please subscribe", "bye", "bye bye",
    "you", "the end", "subtitles by the amara org community",
    "谢谢", "謝謝", "谢谢观看", "謝謝觀看", "谢谢大家", "謝謝大家",
    "请不吝点赞订阅转发打赏支持明镜与点点栏目", "字幕由amara org社区提供",
    "ご視聴ありがとうございました", "시청해주셔서 감사합니다", "감사합니다",
}


# Credits and captions the model copies from video subtitles it was trained on.
# They are never lyrics, so one at the very start or end of a song is dropped.
_PHANTOM_CREDIT = re.compile(
    r"^\s*(?:(?:[作填]?[词詞]|作?曲|[编編]曲|演唱|[监監]制|[制製]作人)[・·/、,，&]*)+\s*[:：\s]"
    r"|字幕|独播|獨播|[剧劇][场場]|[订訂][阅閱]|点赞|點贊|打赏|明镜"
    r"|자막|구독|시청해\s*주셔서"
    r"|ご視聴|チャンネル登録"
    r"|\bsub(?:title|bed)s?\b.*\bby\b|\bcaptions?\s+by\b|\btranscri(?:bed|ption)\s+by\b"
    r"|amara\.org|television series|\bsubscribe\b|www\.|\.com\b",
    re.I,
)


def _drop_phantom_segments(segments: list, duration: Optional[float] = None) -> list:
    """Remove lines the model made up where there is no singing.

    Two kinds go. A stock phrase ("Thank you.") goes if the model itself
    marked the stretch as probably not speech, or it is the very last line
    and starts in the final second of the audio. A credit or subtitle caption
    ("Lyrics: ...", "Subtitles by ...") goes if it is the first or last line,
    or the model marked it as probably not speech. Sung words are kept.
    """
    kept = []
    last = len(segments) - 1
    is_credit = [bool(_PHANTOM_CREDIT.search(str(s.get("text") or ""))) for s in segments]
    # Credits come in runs ("Lyrics: ...", "Music: ..."), so take the whole
    # run at the start and at the end, not just one line.
    edge = set()
    for order in (range(len(segments)), range(last, -1, -1)):
        for index in order:
            if not is_credit[index]:
                break
            edge.add(index)
    for index, segment in enumerate(segments):
        text = str(segment.get("text") or "")
        start = float(segment.get("start") or 0)
        probability = segment.get("no_speech_prob")
        not_speech = isinstance(probability, (int, float)) and probability >= 0.5
        plain = re.sub(r"[\W_]+", " ", text.lower()).strip()
        drop = False
        if plain in _PHANTOM_PHRASES:
            at_the_end = index == last and duration is not None and start >= float(duration) - 1.5
            drop = not_speech or at_the_end
        if not drop and is_credit[index]:
            drop = not_speech or index in edge
        if drop and len(segments) > 1:
            print(f"Dropped a phantom line at {start:.2f}s: {text!r}")
            continue
        kept.append(segment)
    return kept


# ---------------------------------------------------------------------------
# LRC helpers
# ---------------------------------------------------------------------------
def seconds_to_lrc_timestamp(seconds: float) -> str:
    """Convert float seconds → [mm:ss.xx] LRC timestamp."""
    # Round once, in whole centiseconds, so 1.9 s never prints as 01.89.
    total_cs = max(0, round(seconds * 100))
    minutes, rest = divmod(total_cs, 6000)
    return f"[{minutes:02d}:{rest // 100:02d}.{rest % 100:02d}]"


def lrc_timestamp_to_seconds(ts: str) -> float:
    """Parse [mm:ss], [mm:ss.xx] or [mm:ss.xxx] → float seconds."""
    m = re.match(r"\[(\d+):(\d+)(?:[.:](\d+))?\]", ts)
    if not m:
        return 0.0
    # The digits after the separator are a decimal fraction: .5 = .50 = .500
    fraction = float(f"0.{m.group(3)}") if m.group(3) else 0.0
    return int(m.group(1)) * 60 + int(m.group(2)) + fraction


def segments_to_lrc(segments: list) -> str:
    """Convert Whisper segments list to LRC file content string."""
    lines = []
    for seg in segments:
        ts = seconds_to_lrc_timestamp(seg["start"])
        text = seg["text"].strip()
        if text:
            lines.append(f"{ts} {text}")
    return "\n".join(lines)


def parse_lrc(content: str) -> list:
    """
    Parse LRC content into a list of {timestamp_str, text} dicts.
    Supports both common layouts:
      [00:12.34] lyric text
      [00:12.34]
      lyric text
    """
    result = []
    pending_index = None
    for raw_line in content.splitlines():
        line = raw_line.strip()
        m = re.match(r"(\[\d+:\d+(?:[.:]\d+)?\])(.*)", line)
        if m:
            result.append({
                "timestamp_str": m.group(1),
                "text": m.group(2).strip()
            })
            pending_index = len(result) - 1 if not m.group(2).strip() else None
        elif line and pending_index is not None:
            # Some LRC exporters put the lyric on the line immediately after
            # its timestamp. Attach it to that timestamp instead of discarding it.
            result[pending_index]["text"] = line
            pending_index = None
    return result


def _alignment_tokens(text: str) -> list:
    """Return comparable lyric tokens with their positions in the source text."""
    pattern = re.compile(r"[^\W_]+", re.UNICODE)
    tokens = []
    for match in pattern.finditer(text):
        raw = match.group(0)
        value = unicodedata.normalize("NFKC", raw).casefold()
        # Lyrics in Korean/CJK often contain one-character ASR differences
        # inside an otherwise matching word. Character tokens retain those
        # partial anchors; Latin text remains word-tokenized.
        def is_east_asian(char):
            return (
                "\u3400" <= char <= "\u9fff" or  # CJK
                "\u3040" <= char <= "\u30ff" or  # Hiragana/Katakana
                "\uac00" <= char <= "\ud7af"     # Hangul syllables
            )
        if any(is_east_asian(ch) for ch in value):
            for index, char in enumerate(raw):
                if char.isalnum() or is_east_asian(char):
                    tokens.append({"key": unicodedata.normalize("NFKC", char).casefold(),
                                   "start": match.start() + index, "end": match.start() + index + 1})
        else:
            tokens.append({"key": value, "start": match.start(), "end": match.end()})
    return tokens


def _map_token_boundaries(original_keys: list, reference_keys: list) -> list:
    """Map original token boundaries onto the reference while preserving order."""
    matcher = difflib.SequenceMatcher(None, original_keys, reference_keys, autojunk=False)
    mapped = [None] * (len(original_keys) + 1)
    for _tag, i1, i2, j1, j2 in matcher.get_opcodes():
        width = i2 - i1
        if width == 0:
            continue
        for offset in range(width + 1):
            mapped[i1 + offset] = round(j1 + (j2 - j1) * offset / width)
    mapped[0] = 0
    mapped[-1] = len(reference_keys)
    last = 0
    for index, value in enumerate(mapped):
        value = last if value is None else max(last, min(len(reference_keys), value))
        mapped[index] = value
        last = value
    return mapped


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@app.head("/health")
@app.get("/health")
async def health_check():
    return {"status": "ok", "mode": "cloud" if IS_CLOUD else "local",
            "accounts": cloud_store.ENABLED, "environment": APP_ENV}


@app.get("/api/config")
async def public_config():
    """Browser-safe configuration; never expose server-side secrets here."""
    return {
        "cloud": IS_CLOUD,
        "environment": APP_ENV,
        "accounts_enabled": cloud_store.ENABLED,
        "supabase_url": cloud_store.SUPABASE_URL if cloud_store.ENABLED else "",
        "supabase_key": cloud_store.SUPABASE_KEY if cloud_store.ENABLED else "",
        "limits": {
            "guest": {"daily": 3, "max_minutes": 10, "retention_days": 7},
            "registered": {"daily": 10, "max_minutes": 15, "retention_days": None},
            "max_file_mb": 25,
        },
    }


@app.get("/api/usage")
def usage_status(request: Request):
    """Private per-user quota plus rounded, non-identifying service estimates."""
    if not (IS_CLOUD and cloud_store.ENABLED):
        raise HTTPException(status_code=503, detail="Usage tracking is available in cloud mode.")
    who = cloud_store.identity(request)
    usage = cloud_store.usage_status(who)
    hourly_limit = max(1, int(os.environ.get("GROQ_AUDIO_HOURLY_LIMIT", "7200")))
    daily_limit = max(1, int(os.environ.get("GROQ_AUDIO_DAILY_LIMIT", "28800")))
    hourly_percent = min(100, round(100 * usage.pop("shared_hour_seconds", 0) / hourly_limit))
    daily_percent = min(100, round(100 * usage.pop("shared_day_seconds", 0) / daily_limit))
    highest = max(hourly_percent, daily_percent)
    usage["shared_service"] = {
        "status": "Limit reached" if highest >= 100 else "Busy" if highest >= 85 else "Available",
        "hourly_percent": hourly_percent,
        "daily_percent": daily_percent,
        "estimated": True,
    }
    usage["account_type"] = "guest" if who.is_anonymous else "registered"
    usage["updated_at"] = datetime.now(timezone.utc).isoformat()
    return usage


@app.head("/")
@app.get("/")
async def read_index():
    index_file = STATIC_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail=f"index.html not found at {index_file}")
    # The page names its scripts by version, so it must be re-checked on every
    # visit: otherwise a browser keeps showing the previous release for a while.
    return FileResponse(index_file, headers={"Cache-Control": "no-cache"})


@app.post("/transcribe")
def transcribe(request: Request, audio_file: UploadFile = File(...), replace: str = Form("")):
    """
    Transcribe a single MP3 file with Whisper.
    Saves the resulting LRC to MUSIC_DIR/<stem>.lrc
    Returns {filename, lrc_path, lines_count}.
    """
    if not audio_file.filename.lower().endswith(".mp3"):
        raise HTTPException(status_code=400, detail="Only MP3 files are supported.")

    who = cloud_store.identity(request) if IS_CLOUD and cloud_store.ENABLED else None
    stem = Path(audio_file.filename).stem
    lrc_filename = f"{stem}.lrc"
    lrc_path = MUSIC_DIR / lrc_filename

    # Desktop: the song keeps one LRC file. Never let a new transcription
    # silently replace words and timing the user has already fixed.
    if (not who and not replace and lrc_path.exists()
            and _display_status(lrc_filename, _local_statuses().get(lrc_filename)) != "draft"):
        raise HTTPException(status_code=409, detail=(
            f"{lrc_filename} already has lyrics you corrected. "
            "Transcribing again would replace them."))

    tmp_path = None
    try:
        tmp_path = _save_upload(audio_file, MAX_UPLOAD_BYTES if IS_CLOUD else None)

        usage = None
        reservation = None
        if who:
            duration = _probe_duration(tmp_path)
            salt = os.environ.get("RATE_LIMIT_SALT", cloud_store.SUPABASE_URL)
            request_key = hashlib.sha256(f"{salt}:{_client_ip(request)}".encode()).hexdigest()
            # Only this request knows the nonce, so only it can undo the reservation.
            release_nonce = secrets.token_urlsafe(32)
            usage = cloud_store.reserve_transcription(
                who, duration, request_key,
                hashlib.sha256(release_nonce.encode()).hexdigest(),
            )
            if isinstance(usage, dict) and usage.get("usage_id"):
                reservation = (usage.pop("usage_id"), release_nonce)

        try:
            print(f"Transcribing: {audio_file.filename}")
            segments = transcribe_audio(tmp_path)
            try:
                audio_seconds = MP3(tmp_path).info.length
            except Exception:
                audio_seconds = None
            segments = _drop_phantom_segments(segments, audio_seconds)
            print(f"Got {len(segments)} segments.")

            lrc_content = segments_to_lrc(segments)

            record = None
            if who:
                record = cloud_store.save_lrc(who, lrc_filename, lrc_content)
                print(f"Saved private LRC record: {record['id']}")
            else:
                lrc_path.write_text(lrc_content, encoding="utf-8")
                _forget_local_lyric_state(lrc_filename)
                print(f"Saved: {lrc_path}")
        except BaseException:
            # The user got nothing, so the attempt must not count against today.
            if reservation:
                _refund_reservation(who, *reservation)
            raise

        return JSONResponse(content={
            "filename": lrc_filename,
            "id": record.get("id") if record else None,
            "lines_count": len(segments),
            "usage": usage,
        })

    except HTTPException:
        raise
    except Exception as e:
        import traceback
        print(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e))

    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)


@app.get("/list_lrc")
def list_lrc(request: Request):
    """
    Return filenames of all .lrc files in the Music folder
    that do NOT have '_modified' in their name.
    """
    if IS_CLOUD and cloud_store.ENABLED:
        who = cloud_store.identity(request)
        records = cloud_store.list_lrc(who, "original")
        return JSONResponse(content={"records": records, "files": [r["filename"] for r in records]})
    files = [
        f.name for f in MUSIC_DIR.glob("*.lrc")
        if "_modified" not in f.name
    ]
    files.sort()
    return JSONResponse(content={"files": files})


@app.get("/get_lrc/{filename}")
def get_lrc(filename: str, request: Request):
    """
    Return parsed lines ({timestamp_str, text}) for a given LRC filename.
    Only allows files without '_modified' in the name.
    """
    if IS_CLOUD and cloud_store.ENABLED:
        who = cloud_store.identity(request)
        record = cloud_store.get_lrc(who, filename)
        return JSONResponse(content={"id": record["id"], "filename": record["filename"],
                                     "lines": parse_lrc(record["lrc_content"])})
    if "_modified" in filename:
        raise HTTPException(status_code=400, detail="Cannot load a _modified file.")
    lrc_path = _local_lrc_path(filename)
    if not lrc_path.exists():
        raise HTTPException(status_code=404, detail="File not found.")
    content = lrc_path.read_text(encoding="utf-8")
    lines = parse_lrc(content)
    return JSONResponse(content={"filename": filename, "lines": lines})


@app.get("/api/lrc/{record_id}/download")
def download_private_lrc(record_id: str, request: Request):
    if IS_CLOUD and cloud_store.ENABLED:
        who = cloud_store.identity(request)
        record = cloud_store.get_lrc(who, record_id)
        safe_name = Path(record["filename"]).name.replace('"', "")
        content = record["lrc_content"]
    else:
        safe_name = Path(record_id).name
        if not safe_name.lower().endswith(".lrc"):
            raise HTTPException(status_code=400, detail="Only LRC files are allowed.")
        lrc_path = MUSIC_DIR / safe_name
        if not lrc_path.exists():
            raise HTTPException(status_code=404, detail="LRC file not found.")
        content = lrc_path.read_text(encoding="utf-8")
    encoded_name = urllib.parse.quote(safe_name)
    return Response(
        content, media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition":
                 f'attachment; filename="lyrics.lrc"; filename*=UTF-8\'\'{encoded_name}'},
    )


@app.delete("/api/lrc/{record_id}")
def delete_private_lrc(record_id: str, request: Request):
    who = cloud_store.identity(request)
    cloud_store.delete_lrc(who, record_id)
    return Response(status_code=204)


@app.post("/save_modified")
def save_modified(
    request: Request,
    filename: str = Form(...),
    corrected_lyrics: str = Form(...)
):
    """
    Merge correct lyrics (one line per \n) with timestamps from the original
    LRC file, save as <stem>_modified.lrc, then delete the original.
    """
    if IS_CLOUD and cloud_store.ENABLED:
        who = cloud_store.identity(request)
        record = cloud_store.get_lrc(who, filename)
        original_lines = parse_lrc(record["lrc_content"])
        correct_lines = [line.strip() for line in corrected_lyrics.split("\n")]
        if len(correct_lines) != len(original_lines):
            raise HTTPException(status_code=400, detail="Line count mismatch.")
        modified_content = "\n".join(
            f"{original['timestamp_str']} {text}"
            for original, text in zip(original_lines, correct_lines)
        )
        modified_name = f"{Path(record['filename']).stem}_modified.lrc"
        updated = cloud_store.update_lrc(
            who, record["id"], {"filename": modified_name,
                                "lrc_content": modified_content, "status": "modified"},
        )
        return JSONResponse(content={"saved_as": updated["filename"], "id": updated["id"]})
    lrc_path = _local_lrc_path(filename)
    if not lrc_path.exists():
        raise HTTPException(status_code=404, detail="Original file not found.")

    # Parse original timestamps
    original_content = lrc_path.read_text(encoding="utf-8")
    original_lines = parse_lrc(original_content)

    # Split user's corrected lyrics
    correct_lines = [l.strip() for l in corrected_lyrics.split("\n")]

    if len(correct_lines) != len(original_lines):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Line count mismatch: LRC has {len(original_lines)} lines, "
                f"but you provided {len(correct_lines)} lines."
            )
        )

    # Build modified LRC
    lrc_lines = [
        f"{orig['timestamp_str']} {new_text}"
        for orig, new_text in zip(original_lines, correct_lines)
    ]
    modified_content = "\n".join(lrc_lines)

    # Save as _modified
    stem = Path(filename).stem
    modified_filename = f"{stem}_modified.lrc"
    modified_path = MUSIC_DIR / modified_filename
    modified_path.write_text(modified_content, encoding="utf-8")

    # Delete original
    lrc_path.unlink()
    print(f"Saved {modified_path}, deleted {lrc_path}")

    return JSONResponse(content={"saved_as": modified_filename})


@app.post("/align_lyrics")
def align_lyrics(request: Request, filename: str = Form(...), reference_lyrics: str = Form(...)):
    """Return a reviewable alignment proposal without writing or changing timestamps."""
    private_record = IS_CLOUD and cloud_store.ENABLED
    if private_record:
        who = cloud_store.identity(request)
        record = cloud_store.get_lrc(who, filename)
        original_content = record["lrc_content"]
    else:
        original_content = None
    safe_name = Path(filename).name
    if not private_record and (not safe_name.lower().endswith(".lrc") or "_modified" in safe_name):
        raise HTTPException(status_code=400, detail="Select an original .lrc file.")
    lrc_path = MUSIC_DIR / safe_name
    if not private_record:
        if not lrc_path.exists():
            raise HTTPException(status_code=404, detail="LRC file not found.")
        original_content = lrc_path.read_text(encoding="utf-8")
    return JSONResponse(content=_align_proposal(parse_lrc(original_content), reference_lyrics))


def _align_proposal(original_lines: list, reference_lyrics: str) -> dict:
    """Spread the reference lyrics over the existing lines without touching their times."""
    reference_lyrics = reference_lyrics.strip()
    if not reference_lyrics:
        raise HTTPException(status_code=400, detail="Paste the completed lyrics first.")

    original_tokens = _alignment_tokens("\n".join(line["text"] for line in original_lines))
    reference_tokens = _alignment_tokens(reference_lyrics)
    if not original_lines or not original_tokens or not reference_tokens:
        raise HTTPException(status_code=400, detail="Not enough lyric text to align.")

    counts, running = [0], 0
    for line in original_lines:
        running += len(_alignment_tokens(line["text"]))
        counts.append(running)
    boundary_map = _map_token_boundaries(
        [token["key"] for token in original_tokens],
        [token["key"] for token in reference_tokens],
    )
    boundaries = [boundary_map[min(count, len(original_tokens))] for count in counts]

    proposal = []
    for index, line in enumerate(original_lines):
        start_token, end_token = boundaries[index], boundaries[index + 1]
        if start_token >= len(reference_tokens) or end_token <= start_token:
            # Never erase a timestamp row when the reference has no confident
            # span for it. Keep the transcription and flag it for review.
            proposed = line["text"]
            forced_low_confidence = True
        else:
            start_char = reference_tokens[start_token]["start"]
            # Include punctuation following the last matched word, but not the
            # next word. Whitespace is normalized below.
            end_char = (reference_tokens[end_token]["start"]
                        if end_token < len(reference_tokens) else len(reference_lyrics))
            proposed = re.sub(r"\s+", " ", reference_lyrics[start_char:end_char]).strip()
            forced_low_confidence = False
        left = " ".join(t["key"] for t in _alignment_tokens(line["text"]))
        right = " ".join(t["key"] for t in _alignment_tokens(proposed))
        confidence = (0 if forced_low_confidence else round(
            difflib.SequenceMatcher(None, left, right, autojunk=False).ratio() * 100
        ))
        proposal.append({
            "timestamp_str": line["timestamp_str"], "original": line["text"],
            "proposed": proposed, "confidence": confidence,
        })

    overall = round(difflib.SequenceMatcher(
        None, [t["key"] for t in original_tokens], [t["key"] for t in reference_tokens],
        autojunk=False,
    ).ratio() * 100)
    return {"lines": proposal, "overall_confidence": overall}


# ---------------------------------------------------------------------------
# Sync Tester endpoints
# ---------------------------------------------------------------------------

@app.get("/list_modified_lrc")
def list_modified_lrc(request: Request):
    """
    Return sorted filenames of all *_modified.lrc files in the Music folder.
    """
    if IS_CLOUD and cloud_store.ENABLED:
        who = cloud_store.identity(request)
        records = cloud_store.list_lrc(who, "modified")
        return JSONResponse(content={"records": records, "files": [r["filename"] for r in records]})
    files = [
        f.name for f in MUSIC_DIR.glob("*.lrc")
        if "_modified" in f.name
    ]
    files.sort()
    return JSONResponse(content={"files": files})

@app.get("/list_mp3")
def list_mp3():
    """
    Return sorted filenames of all .mp3 files in the Music folder.
    """
    if IS_CLOUD:
        return JSONResponse(content={"files": []})
    files = [
        f.name for f in MUSIC_DIR.glob("*.mp3")
    ]
    files.sort()
    return JSONResponse(content={"files": files})


@app.get("/get_modified_lrc/{filename}")
def get_modified_lrc(filename: str, request: Request):
    """
    Return parsed lines for a *_modified.lrc file.
    Each line: {timestamp_str, seconds, text}
    """
    if IS_CLOUD and cloud_store.ENABLED:
        who = cloud_store.identity(request)
        record = cloud_store.get_lrc(who, filename)
        parsed = parse_lrc(record["lrc_content"])
        for line in parsed:
            line["seconds"] = lrc_timestamp_to_seconds(line["timestamp_str"])
        return JSONResponse(content={"id": record["id"], "filename": record["filename"], "lines": parsed})
    if "_modified" not in filename:
        raise HTTPException(status_code=400, detail="Only _modified files allowed.")
    lrc_path = _local_lrc_path(filename)
    if not lrc_path.exists():
        raise HTTPException(status_code=404, detail="File not found.")
    content = lrc_path.read_text(encoding="utf-8")
    parsed = parse_lrc(content)
    # Augment each line with its float seconds value
    for line in parsed:
        line["seconds"] = lrc_timestamp_to_seconds(line["timestamp_str"])
    return JSONResponse(content={"filename": filename, "lines": parsed})


def _parse_byte_range(header: str, size: int):
    """(start, end) for a single 'bytes=' range, or None when it cannot be served."""
    m = re.fullmatch(r"\s*bytes=(\d*)-(\d*)\s*", header)
    if not m or (not m.group(1) and not m.group(2)):
        return None
    if not m.group(1):                      # "bytes=-500": the last 500 bytes
        length = int(m.group(2))
        return (max(0, size - length), size - 1) if length and size else None
    start = int(m.group(1))
    end = min(int(m.group(2)) if m.group(2) else size - 1, size - 1)
    return (start, end) if start <= end else None


def _stream_mp3(file_path: Path, request: Request):
    """Send an MP3 with HTTP Range support so the audio player can seek."""
    size = file_path.stat().st_size
    start, end, status = 0, size - 1, 200
    range_header = request.headers.get("range")
    if range_header:
        wanted = _parse_byte_range(range_header, size)
        if wanted is None:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
        start, end = wanted
        status = 206
    length = end - start + 1

    def chunks():
        with open(file_path, "rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                data = f.read(min(1024 * 256, remaining))
                if not data:
                    break
                remaining -= len(data)
                yield data

    headers = {"Accept-Ranges": "bytes", "Content-Length": str(length)}
    if status == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return StreamingResponse(chunks(), status_code=status, media_type="audio/mpeg",
                             headers=headers)


@app.post("/upload_audio")
def upload_audio(request: Request, audio_file: UploadFile = File(...)):
    """
    Accept an MP3 upload for the Sync Tester.
    Saves it to a temp file, returns a token used to stream it back.
    """
    _require_identity(request)
    if not audio_file.filename.lower().endswith(".mp3"):
        raise HTTPException(status_code=400, detail="Only MP3 files are supported.")

    _cleanup_old_tokens()

    token = str(uuid.uuid4())
    tmp_path = _save_upload(audio_file, MAX_UPLOAD_BYTES if IS_CLOUD else None)
    try:
        _validate_tag_mp3(Path(tmp_path))
    except HTTPException as exc:
        os.remove(tmp_path)
        if exc.status_code != 400:
            raise
        raise HTTPException(status_code=400, detail=(
            "This file does not contain valid MP3 audio. It may be another "
            "format renamed to .mp3, or damaged."))

    with _token_lock:
        _audio_tokens[token] = {"path": tmp_path, "created_at": time.time()}

    print(f"Audio token {token} -> {tmp_path}")
    return JSONResponse(content={"token": token})


@app.get("/stream_audio/{token}")
async def stream_audio(token: str, request: Request):
    """
    Stream a temp MP3 by token with HTTP Range support so the
    HTML5 <audio> element can seek anywhere in the file.
    """
    with _token_lock:
        entry = _audio_tokens.get(token)
    if not entry:
        raise HTTPException(status_code=404, detail="Audio token not found or expired.")

    file_path = Path(entry["path"])
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Temp audio file missing.")

    return _stream_mp3(file_path, request)


@app.get("/stream_local_audio/{filename}")
async def stream_local_audio(filename: str, request: Request):
    """
    Stream a local MP3 file from the Music directory.
    """
    _local_only()
    if not filename.lower().endswith(".mp3"):
        raise HTTPException(status_code=400, detail="Only MP3 files are allowed.")
        
    # Prevent directory traversal
    safe_name = Path(filename).name
    file_path = MUSIC_DIR / safe_name
    
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="MP3 file not found.")

    return _stream_mp3(file_path, request)



@app.post("/save_lrc")
def save_lrc(
    request: Request,
    filename: str = Form(...),
    lrc_content: str = Form(...),
):
    """
    Overwrite any .lrc file in the Music folder with new content.
    Accepts both *_modified.lrc files (from the dropdown) and custom
    uploaded LRC files (any .lrc filename).
    Returns {saved_as, lines_count}.
    """
    if IS_CLOUD and cloud_store.ENABLED:
        who = cloud_store.identity(request)
        try:
            record = cloud_store.get_lrc(who, filename)
        except HTTPException as exc:
            if exc.status_code not in (400, 404):
                raise
            record = None
        if record:
            record_name = record["filename"]
            if record_name.lower().endswith("_modified.lrc"):
                safe_name = f"{record_name[:-len('_modified.lrc')]}_saved.lrc"
            else:
                safe_name = record_name
            updated = cloud_store.update_lrc(
                who, record["id"], {"filename": safe_name,
                                    "lrc_content": lrc_content, "status": "original"},
            )
        else:
            safe_name = Path(filename).name
            if not safe_name.lower().endswith(".lrc"):
                raise HTTPException(status_code=400, detail="Only .lrc files are allowed.")
            updated = cloud_store.save_lrc(who, safe_name, lrc_content, "original")
        lines_count = len([line for line in lrc_content.splitlines()
                           if line.strip().startswith("[")])
        return JSONResponse(content={"saved_as": updated["filename"],
                                     "id": updated["id"], "lines_count": lines_count})
    # Safety: only allow .lrc extension, no path traversal
    if not filename.lower().endswith(".lrc"):
        raise HTTPException(status_code=400, detail="Only .lrc files are allowed.")
    safe_name = Path(filename).name  # strip any directory component
    
    # If the user is saving a file that has "_modified" in the name,
    # save it with a "_saved" suffix and remove the old one.
    is_modified_file = False
    original_file_path = MUSIC_DIR / safe_name

    if safe_name.lower().endswith("_modified.lrc"):
        is_modified_file = True
        safe_name = f"{safe_name[:-len('_modified.lrc')]}_saved.lrc"
        
    save_path = MUSIC_DIR / safe_name

    try:
        save_path.write_text(lrc_content, encoding="utf-8")
        
        # Clean up the old _modified.lrc file so it doesn't clutter the directory
        if is_modified_file and original_file_path.exists() and original_file_path != save_path:
            try:
                original_file_path.unlink()
                print(f"Deleted old modified file: {original_file_path}")
            except OSError:
                pass

        lines_count = len([l for l in lrc_content.splitlines() if l.strip().startswith("[")])
        print(f"Saved (overwrite): {save_path}  ({lines_count} lines)")
        return JSONResponse(content={"saved_as": safe_name, "lines_count": lines_count})
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ---------------------------------------------------------------------------
# Lyrics library: one file per song, with a status instead of renamed copies
# ---------------------------------------------------------------------------
LYRIC_STATUSES = ("draft", "corrected", "synced")
MAX_LYRIC_LINES = 3000
MAX_LYRIC_CHARS = 300_000
MAX_LYRIC_SECONDS = 100 * 60 * 60
_LRC_META_RE = re.compile(r"^\[[A-Za-z#][A-Za-z0-9_]*:.*\]$")
_sidecar_lock = threading.Lock()


class LyricLine(BaseModel):
    seconds: float = 0.0
    text: str = ""


class LyricsSave(BaseModel):
    lines: List[LyricLine]
    status: str = "corrected"


class LyricsImport(BaseModel):
    name: str
    content: str


class AlignRequest(BaseModel):
    lines: List[LyricLine]
    reference: str


def _cloud_library() -> bool:
    return bool(IS_CLOUD and cloud_store.ENABLED)


def _display_status(name: str, stored: Optional[str]) -> str:
    """Map a stored status, or an old _modified/_saved file name, to a status."""
    if stored in LYRIC_STATUSES:
        return stored
    lowered = name.lower()
    if stored == "modified" or lowered.endswith("_modified.lrc"):
        return "corrected"
    if lowered.endswith("_saved.lrc"):
        return "synced"
    return "draft"


def _sidecar_dir(create: bool = False) -> Path:
    """Hidden folder beside the songs: statuses and original transcriptions."""
    folder = MUSIC_DIR / ".soniscript"
    if create and not folder.exists():
        (folder / "originals").mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            try:
                import ctypes
                ctypes.windll.kernel32.SetFileAttributesW(str(folder), 0x02)
            except Exception:
                pass
    return folder


def _local_statuses() -> dict:
    try:
        data = json.loads((_sidecar_dir() / "status.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _set_local_status(name: str, status: Optional[str]) -> None:
    with _sidecar_lock:
        statuses = _local_statuses()
        if status is None:
            if name not in statuses:
                return
            statuses.pop(name)
        else:
            statuses[name] = status
        (_sidecar_dir(create=True) / "status.json").write_text(
            json.dumps(statuses, ensure_ascii=False, indent=1), encoding="utf-8")


def _local_original_path(name: str) -> Path:
    return _sidecar_dir() / "originals" / name


def _forget_local_lyric_state(name: str) -> None:
    """A fresh transcription replaces the file, so its old status and backup go."""
    try:
        _set_local_status(name, None)
        backup = _local_original_path(name)
        if backup.exists():
            backup.unlink()
    except OSError:
        pass


def _matching_mp3(lrc_name: str) -> Optional[str]:
    """The MP3 in the Music folder that belongs to this LRC, if there is one."""
    stem = Path(lrc_name).stem
    for suffix in ("_modified", "_saved"):
        if stem.lower().endswith(suffix):
            stem = stem[:-len(suffix)]
    candidate = MUSIC_DIR / f"{stem}.mp3"
    return candidate.name if candidate.exists() else None


def _lrc_metadata(content: str) -> list:
    """Header lines such as [ar:Artist] that must survive a save."""
    return [line.strip() for line in content.splitlines()
            if _LRC_META_RE.match(line.strip())]


def _lines_payload(content: str) -> list:
    return [{"seconds": round(lrc_timestamp_to_seconds(line["timestamp_str"]), 2),
             "text": line["text"]} for line in parse_lrc(content)]


def _build_lrc(lines: List[LyricLine], previous_content: str = "") -> str:
    if not lines:
        raise HTTPException(status_code=400, detail="Add at least one lyric line before saving.")
    if len(lines) > MAX_LYRIC_LINES:
        raise HTTPException(status_code=400, detail=f"Too many lines (maximum {MAX_LYRIC_LINES}).")
    out = _lrc_metadata(previous_content)
    for line in lines:
        if not math.isfinite(line.seconds) or not 0 <= line.seconds < MAX_LYRIC_SECONDS:
            raise HTTPException(status_code=400, detail="A line has a time that is not valid.")
        text = re.sub(r"\s+", " ", line.text).strip()
        out.append(f"{seconds_to_lrc_timestamp(line.seconds)} {text}".rstrip())
    content = "\n".join(out)
    if len(content) > MAX_LYRIC_CHARS:
        raise HTTPException(status_code=400, detail="These lyrics are too long to save.")
    return content


def _lyrics_response(file_id: str, name: str, status: str, content: str,
                     has_original: bool, audio: Optional[str] = None) -> dict:
    return {"id": file_id, "name": name, "status": status, "lines": _lines_payload(content),
            "header": _lrc_metadata(content), "has_original": has_original, "audio": audio}


@app.get("/api/lyrics")
def lyrics_list(request: Request):
    """Every LRC file of this user (cloud) or in the Music folder (desktop)."""
    if _cloud_library():
        who = cloud_store.identity(request)
        return {"files": [
            {"id": r["id"], "name": r["filename"],
             "status": _display_status(r["filename"], r.get("status")),
             "updated_at": r.get("updated_at")}
            for r in cloud_store.list_lrc(who)]}
    statuses = _local_statuses()
    files = []
    for path in sorted(MUSIC_DIR.glob("*.lrc"), key=lambda p: p.name.lower()):
        files.append({
            "id": path.name, "name": path.name,
            "status": _display_status(path.name, statuses.get(path.name)),
            "updated_at": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(),
        })
    return {"files": files}


@app.post("/api/lyrics/import")
def lyrics_import(request: Request, body: LyricsImport):
    """Add an existing .lrc file to the library."""
    name = Path(body.name.replace("\\", "/")).name.strip()
    if not name.lower().endswith(".lrc") or len(name) > 255:
        raise HTTPException(status_code=400, detail="Choose a file whose name ends in .lrc.")
    if len(body.content) > MAX_LYRIC_CHARS:
        raise HTTPException(status_code=400, detail="This LRC file is too large.")
    if not parse_lrc(body.content):
        raise HTTPException(status_code=400, detail="No timed lyric lines were found in this file.")
    if _cloud_library():
        who = cloud_store.identity(request)
        record = cloud_store.save_lrc(who, name, body.content)
        return {"id": record["id"], "name": record["filename"], "status": "draft"}
    path = _local_lrc_path(name)
    if path.exists():
        raise HTTPException(status_code=409,
                            detail=f"{name} is already in your Music folder. It was not replaced.")
    path.write_text(body.content, encoding="utf-8")
    return {"id": name, "name": name, "status": "draft"}


@app.post("/api/lyrics/align")
def lyrics_align(request: Request, body: AlignRequest):
    """Propose corrected text for the lines now in the editor; nothing is saved."""
    _require_identity(request)
    lines = [{"timestamp_str": seconds_to_lrc_timestamp(line.seconds), "text": line.text}
             for line in body.lines[:MAX_LYRIC_LINES]]
    if len(body.reference) > MAX_LYRIC_CHARS:
        raise HTTPException(status_code=400, detail="The pasted lyrics are too long.")
    return _align_proposal(lines, body.reference)


@app.get("/api/lyrics/{file_id}")
def lyrics_get(file_id: str, request: Request):
    if _cloud_library():
        who = cloud_store.identity(request)
        record = cloud_store.get_lrc(who, file_id)
        return _lyrics_response(
            record["id"], record["filename"],
            _display_status(record["filename"], record.get("status")),
            record["lrc_content"], bool(record.get("original_content")))
    path = _local_lrc_path(file_id)
    if not path.exists():
        raise HTTPException(status_code=404, detail="LRC file not found.")
    return _lyrics_response(
        path.name, path.name, _display_status(path.name, _local_statuses().get(path.name)),
        path.read_text(encoding="utf-8"), _local_original_path(path.name).exists(),
        _matching_mp3(path.name))


@app.put("/api/lyrics/{file_id}")
def lyrics_save(file_id: str, request: Request, body: LyricsSave):
    """Save the lines under the same file name and record the new status.

    The first save keeps a copy of the transcription as it was, so the user
    can always go back to it.
    """
    if body.status not in LYRIC_STATUSES:
        raise HTTPException(status_code=400, detail="Unknown status.")
    if _cloud_library():
        who = cloud_store.identity(request)
        record = cloud_store.get_lrc(who, file_id)
        values = {"lrc_content": _build_lrc(body.lines, record["lrc_content"]),
                  "status": body.status}
        if not record.get("original_content"):
            values["original_content"] = record["lrc_content"]
        updated = cloud_store.update_lrc(who, record["id"], values)
        return _lyrics_response(updated["id"], updated["filename"], body.status,
                                updated["lrc_content"], True)
    path = _local_lrc_path(file_id)
    if not path.exists():
        raise HTTPException(status_code=404, detail="LRC file not found.")
    previous = path.read_text(encoding="utf-8")
    content = _build_lrc(body.lines, previous)
    backup = _local_original_path(path.name)
    if not backup.exists():
        _sidecar_dir(create=True)
        backup.parent.mkdir(parents=True, exist_ok=True)
        backup.write_text(previous, encoding="utf-8")
    path.write_text(content, encoding="utf-8")
    _set_local_status(path.name, body.status)
    return _lyrics_response(path.name, path.name, body.status, content, True,
                            _matching_mp3(path.name))


@app.post("/api/lyrics/{file_id}/revert")
def lyrics_revert(file_id: str, request: Request):
    """Put back the transcription as it was before the first save."""
    if _cloud_library():
        who = cloud_store.identity(request)
        record = cloud_store.get_lrc(who, file_id)
        if not record.get("original_content"):
            raise HTTPException(status_code=404, detail="No original version is kept for this file.")
        updated = cloud_store.update_lrc(
            who, record["id"], {"lrc_content": record["original_content"], "status": "draft"})
        return _lyrics_response(updated["id"], updated["filename"], "draft",
                                updated["lrc_content"], True)
    path = _local_lrc_path(file_id)
    backup = _local_original_path(path.name)
    if not path.exists() or not backup.exists():
        raise HTTPException(status_code=404, detail="No original version is kept for this file.")
    content = backup.read_text(encoding="utf-8")
    path.write_text(content, encoding="utf-8")
    _set_local_status(path.name, "draft")
    return _lyrics_response(path.name, path.name, "draft", content, True,
                            _matching_mp3(path.name))


# ---------------------------------------------------------------------------
# Tag Manager helpers
# ---------------------------------------------------------------------------

def _read_tags(file_path: Path) -> dict:
    """Read ID3 tags from an MP3 file. Returns a dict with title/artist/album/year/genre/has_cover."""
    tags = {"title": "", "artist": "", "album": "", "year": "", "genre": "", "has_cover": False}
    if not MUTAGEN_AVAILABLE:
        return tags
    try:
        audio = ID3(str(file_path))
        tags["title"]  = str(audio.get("TIT2", "")).strip()
        tags["artist"] = str(audio.get("TPE1", "")).strip()
        tags["album"]  = str(audio.get("TALB", "")).strip()
        tags["year"]   = str(audio.get("TDRC", "")).strip()
        tags["genre"]  = str(audio.get("TCON", "")).strip()
        tags["has_cover"] = any(k.startswith("APIC") for k in audio.keys())
    except ID3NoHeaderError:
        pass  # File has no ID3 header — return empty tags
    except Exception:
        pass
    return tags


def _get_cover_b64(file_path: Path) -> str:
    """Return the first APIC frame as a base64 data-URL, or empty string."""
    if not MUTAGEN_AVAILABLE:
        return ""
    try:
        audio = ID3(str(file_path))
        for key in audio.keys():
            if key.startswith("APIC"):
                apic = audio[key]
                mime = apic.mime or "image/jpeg"
                data_b64 = base64.b64encode(apic.data).decode("utf-8")
                return f"data:{mime};base64,{data_b64}"
    except Exception:
        pass
    return ""


def _validate_tag_mp3(file_path: Path) -> None:
    """Check the audio format before accepting or changing an MP3's tags."""
    if not MUTAGEN_AVAILABLE:
        raise HTTPException(status_code=500, detail="mutagen not installed.")
    try:
        with file_path.open("rb") as stream:
            prefix = stream.read(10)
            if prefix.startswith(b"ID3"):
                tag_size = 10 + sum(byte << shift for byte, shift in zip(prefix[6:10], (21, 14, 7, 0)))
                stream.seek(tag_size)
                prefix = stream.read(12)
            if prefix[4:8] == b"ftyp" or prefix.startswith((b"OggS", b"RIFF", b"fLaC", b"\x1aE\xdf\xa3")):
                raise HeaderNotFoundError("Different media format")
        MP3(str(file_path))
    except HeaderNotFoundError as exc:
        raise HTTPException(status_code=400, detail=(
            "This file does not contain valid MP3 audio. It may be another media "
            "format renamed to .mp3, or damaged. Convert the original audio to "
            "MP3 before editing tags. No changes were saved."
        )) from exc


def _write_tags(file_path: Path, title: str, artist: str, album: str,
                year: str, genre: str, cover_data: Optional[str]) -> None:
    if not MUTAGEN_AVAILABLE:
        raise HTTPException(status_code=500, detail="mutagen not installed.")
    _validate_tag_mp3(file_path)
    year = year.strip()
    if year and not re.fullmatch(r"\d{4}(-\d{2}(-\d{2})?)?", year):
        # Anything else is silently discarded by the tag format.
        raise HTTPException(status_code=400, detail=(
            "Year must be four digits, for example 2024. No changes were saved."))
    try:
        from mutagen.id3 import TPE2
        # Edit ID3 only after verifying that the underlying audio is MP3.
        try:
            audio = ID3(str(file_path))
        except ID3NoHeaderError:
            audio = ID3()
        for key in [k for k in audio.keys() if k.startswith("TXXX") or k.startswith("TSSE")]:
            del audio[key]
        audio["TIT2"] = TIT2(encoding=3, text=title)
        audio["TPE1"] = TPE1(encoding=3, text=artist)
        audio["TPE2"] = TPE2(encoding=3, text=artist)
        audio["TALB"] = TALB(encoding=3, text=album)
        audio["TDRC"] = TDRC(encoding=3, text=year)
        audio["TCON"] = TCON(encoding=3, text=genre)
        if cover_data is not None:
            for key in [k for k in audio.keys() if k.startswith("APIC")]:
                del audio[key]
            if cover_data:
                header, _, encoded = cover_data.partition(",")
                mime = "image/png" if "image/png" in header else "image/webp" if "image/webp" in header else "image/jpeg"
                audio.add(APIC(encoding=3, mime=mime, type=3, desc="Cover",
                               data=base64.b64decode(encoded)))
        audio.save(str(file_path), v2_version=3)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


def _tag_token_record(token: str, who: cloud_store.Identity) -> dict:
    _cleanup_old_tokens()
    with _token_lock:
        record = _tag_tokens.get(token)
    if not record or record["user_id"] != who.id:
        raise HTTPException(status_code=404, detail="Temporary MP3 not found or expired.")
    return record


# ---------------------------------------------------------------------------
# Tag Manager endpoints
# ---------------------------------------------------------------------------

@app.post("/api/tag/upload")
def upload_tag_mp3(request: Request, audio_file: UploadFile = File(...)):
    who = cloud_store.identity(request)
    if not audio_file.filename.lower().endswith(".mp3"):
        raise HTTPException(status_code=400, detail="Only MP3 files are supported.")
    _cleanup_old_tokens()
    token = str(uuid.uuid4())
    path = Path(_save_upload(audio_file, MAX_UPLOAD_BYTES))
    try:
        _validate_tag_mp3(path)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    safe_name = Path(audio_file.filename).name
    with _token_lock:
        _tag_tokens[token] = {"path": str(path), "created_at": time.time(),
                              "user_id": who.id, "filename": safe_name}
    return {"token": token, "filename": safe_name, **_read_tags(path),
            "cover_data": _get_cover_b64(path)}


@app.post("/api/tag/{token}")
def update_uploaded_tags(
    token: str,
    request: Request,
    title: str = Form(""), artist: str = Form(""), album: str = Form(""),
    year: str = Form(""), genre: str = Form(""),
    cover_data: Optional[str] = Form(None),
):
    who = cloud_store.identity(request)
    record = _tag_token_record(token, who)
    _write_tags(Path(record["path"]), title, artist, album, year, genre, cover_data)
    return {"saved": record["filename"]}


@app.get("/api/tag/{token}/download")
def download_tagged_mp3(token: str, request: Request, filename: str = "tagged.mp3"):
    who = cloud_store.identity(request)
    record = _tag_token_record(token, who)
    safe_name = Path(filename).name
    if not safe_name.lower().endswith(".mp3"):
        safe_name += ".mp3"
    return FileResponse(record["path"], media_type="audio/mpeg", filename=safe_name)

@app.get("/list_all_mp3")
def list_all_mp3():
    """
    Return all .mp3 files in Music dir with their basic ID3 tags.
    Response: { files: [{filename, title, artist, album}] }
    """
    if IS_CLOUD:
        return JSONResponse(content={"files": []})
    results = []
    for f in sorted(MUSIC_DIR.glob("*.mp3")):
        tags = _read_tags(f)
        results.append({
            "filename": f.name,
            "title":    tags["title"],
            "artist":   tags["artist"],
            "album":    tags["album"],
        })
    return JSONResponse(content={"files": results})


@app.get("/get_tags/{filename}")
def get_tags(filename: str):
    """Return full ID3 tags + base64 cover art for a single MP3."""
    _local_only()
    safe_name = Path(filename).name
    if not safe_name.lower().endswith(".mp3"):
        raise HTTPException(status_code=400, detail="Only MP3 files allowed.")
    file_path = MUSIC_DIR / safe_name
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found.")

    tags = _read_tags(file_path)
    cover = _get_cover_b64(file_path)
    return JSONResponse(content={
        "filename": safe_name,
        **tags,
        "cover_data": cover,
    })


@app.post("/update_tags")
def update_tags(
    filename:   str = Form(...),
    title:      str = Form(""),
    artist:     str = Form(""),
    album:      str = Form(""),
    year:       str = Form(""),
    genre:      str = Form(""),
    cover_data: Optional[str] = Form(None),   # optional base64 data-URL
):
    """
    Write ID3 tags back to an MP3 in the Music folder.
    cover_data is a base64 data-URL (data:image/...;base64,...), or "" to clear.
    """
    _local_only()
    if not MUTAGEN_AVAILABLE:
        raise HTTPException(status_code=500, detail="mutagen not installed.")
    safe_name = Path(filename).name
    if not safe_name.lower().endswith(".mp3"):
        raise HTTPException(status_code=400, detail="Only MP3 files allowed.")
    file_path = MUSIC_DIR / safe_name
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found.")

    _write_tags(file_path, title, artist, album, year, genre, cover_data)
    return JSONResponse(content={"saved": safe_name})


@app.post("/rename_mp3")
def rename_mp3(
    filename: str = Form(...),
    new_name: str = Form(...),    # just the new basename (no path), e.g. "Artist - Title.mp3"
):
    """
    Rename an MP3 in the Music folder.
    Returns {old_name, new_name}.
    """
    _local_only()
    old_safe = Path(filename).name
    new_safe = Path(new_name).name

    if not old_safe.lower().endswith(".mp3") or not new_safe.lower().endswith(".mp3"):
        raise HTTPException(status_code=400, detail="Only MP3 files allowed.")

    old_path = MUSIC_DIR / old_safe
    new_path = MUSIC_DIR / new_safe

    if not old_path.exists():
        raise HTTPException(status_code=404, detail="Source file not found.")
    if new_path.exists() and old_path != new_path:
        raise HTTPException(status_code=409, detail=f"A file named '{new_safe}' already exists.")

    old_path.rename(new_path)
    print(f"Renamed: {old_safe} → {new_safe}")
    return JSONResponse(content={"old_name": old_safe, "new_name": new_safe})


@app.get("/search_metadata")
def search_metadata(q: str, request: Request):
    """
    Search the iTunes Search API for track candidates matching the query.
    Returns up to 10 results: [{title, artist, album, year, artwork_url}]
    """
    _require_identity(request)
    if not q.strip():
        return JSONResponse(content={"results": []})
    try:
        encoded = urllib.parse.quote(q.strip())
        url = f"https://itunes.apple.com/search?term={encoded}&media=music&entity=song&limit=10"
        req = urllib.request.Request(url, headers={"User-Agent": "SoniScript/1.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            raw = resp.read().decode("utf-8")
        data = json.loads(raw)

        results = []
        for item in data.get("results", []):
            year = ""
            release_date = item.get("releaseDate", "")
            if release_date and len(release_date) >= 4:
                year = release_date[:4]
            artwork = item.get("artworkUrl100", "")
            if artwork:
                # Get a slightly larger thumbnail (300×300)
                artwork = artwork.replace("100x100", "300x300")
            results.append({
                "title":       item.get("trackName", ""),
                "artist":      item.get("artistName", ""),
                "album":       item.get("collectionName", ""),
                "year":        year,
                "artwork_url": artwork,
            })
        return JSONResponse(content={"results": results})
    except Exception as e:
        print(f"search_metadata error: {e}")
        raise HTTPException(status_code=502, detail=f"Metadata search failed: {e}")


def _friendly_video_error(raw: str) -> str:
    """Turn a yt-dlp error line into a sentence a user can act on."""
    text = raw.lower()
    if "certificate_verify_failed" in text or "ssl" in text:
        return ("This computer could not make a secure connection to the video site. "
                "Antivirus or a proxy that inspects web traffic is the usual cause.")
    if "unsupported url" in text or "is not a valid url" in text:
        return "This link is not a video page that can be read. Check the link."
    if "sign in" in text or "confirm you" in text or "login" in text or "private" in text:
        return "The video site refused this request (it may need sign-in, or the video is private)."
    if "unavailable" in text or "not available" in text or "404" in text or "removed" in text:
        return "This video is not available."
    if "getaddrinfo" in text or "timed out" in text or "connection" in text or "network" in text:
        return "The video site could not be reached. Check your internet connection and try again."
    return "The details of this video could not be read. Check the link or fill in the tags by hand."


@app.post("/fetch_youtube_meta")
def fetch_youtube_meta(request: Request, url: str = Form(...)):
    """
    Read Bilibili page metadata directly; use yt-dlp for other video URLs.
    Returns {title, artist, album, channel, thumbnail}.
    """
    _require_identity(request)
    if not url.strip():
        raise HTTPException(status_code=400, detail="URL is required.")
    video_id = bilibili_video_id(url.strip())
    if video_id:
        try:
            info = fetch_bilibili_metadata(video_id, include_cover=True)
            return JSONResponse(content=info)
        except ValueError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
    try:
        import sys
        result = subprocess.run(
            [sys.executable, "-m", "yt_dlp", "--dump-json", "--no-playlist",
             "--no-warnings", url.strip()],
            capture_output=True, text=True, timeout=30
        )
        if result.returncode != 0:
            stderr_lines = result.stderr.strip().splitlines()
            raise HTTPException(status_code=502, detail=_friendly_video_error(
                stderr_lines[-1] if stderr_lines else ""))

        # yt-dlp may output multiple JSON lines; take the last non-empty one
        json_lines = [l for l in result.stdout.splitlines() if l.strip()]
        if not json_lines:
            raise HTTPException(status_code=502, detail="yt-dlp returned no data.")
        info = json.loads(json_lines[-1])

        # YouTube uses 'track'/'artist'; Bilibili uses 'fulltitle'/'uploader'
        # Fall back through the chain so both sites work
        title     = (info.get("track")
                     or info.get("fulltitle")
                     or info.get("title", ""))
        artist    = (info.get("artist")
                     or info.get("creator")
                     or info.get("uploader", ""))
        album     = info.get("album", "")
        channel   = (info.get("channel")
                     or info.get("uploader", ""))
        thumbnail = info.get("thumbnail", "")
        # Extractor name so the frontend can show the source
        extractor = info.get("extractor_key", "")  # e.g. "Youtube", "BiliBili"

        return JSONResponse(content={
            "title":     title,
            "artist":    artist,
            "album":     album,
            "channel":   channel,
            "thumbnail": thumbnail,
            "extractor": extractor,
        })
    except HTTPException:
        raise
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail=(
            "The video site took too long to answer. Check the link and try again."))
    except ModuleNotFoundError:
        raise HTTPException(status_code=500, detail="yt-dlp is not installed. Run: pip install yt-dlp")
    except json.JSONDecodeError as e:
        raise HTTPException(status_code=502, detail=_friendly_video_error(""))
    except Exception as e:
        print(f"Video lookup failed: {e}")
        raise HTTPException(status_code=500, detail=_friendly_video_error(""))
