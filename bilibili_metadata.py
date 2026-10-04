"""Read public Bilibili tags without requesting video playback APIs."""

import base64
import gzip
import json
import re
import urllib.error
import urllib.parse
import urllib.request
import zlib


def bilibili_video_id(url):
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or parsed.hostname not in (
        "bilibili.com", "www.bilibili.com", "m.bilibili.com",
    ):
        return None
    match = re.fullmatch(r"/video/(BV[0-9A-Za-z]{10}|av[0-9]+)/?", parsed.path)
    return match.group(1) if match else None


class _NoCoverRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch_bilibili_cover(url):
    """Fetch a bounded raster image from Bilibili's image CDN with its referrer."""
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme != "https" or not re.fullmatch(r"i[0-9]+\.hdslb\.com", parsed.hostname or "")
            or parsed.port not in (None, 443) or parsed.username or parsed.password
            or not parsed.path.startswith("/bfs/")):
        raise ValueError("Unsupported Bilibili cover URL.")
    request = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0",
        "Referer": "https://www.bilibili.com/",
    })
    opener = urllib.request.build_opener(_NoCoverRedirects())
    with opener.open(request, timeout=10) as response:
        mime = response.headers.get_content_type()
        raw = response.read(5 * 1024 * 1024 + 1)
    if len(raw) > 5 * 1024 * 1024:
        raise ValueError("Bilibili cover image is too large.")
    signatures = {
        "image/jpeg": raw.startswith(b"\xff\xd8\xff"),
        "image/png": raw.startswith(b"\x89PNG\r\n\x1a\n"),
        "image/webp": raw.startswith(b"RIFF") and raw[8:12] == b"WEBP",
    }
    if not signatures.get(mime):
        raise ValueError("Bilibili did not return a supported cover image.")
    return f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")


def fetch_bilibili_metadata(video_id, include_cover=False):
    if not re.fullmatch(r"BV[0-9A-Za-z]{10}|av[0-9]+", video_id):
        raise ValueError("Invalid Bilibili video ID.")
    request = urllib.request.Request(
        f"https://www.bilibili.com/video/{video_id}/",
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            "Referer": "https://www.bilibili.com/",
            "Accept-Encoding": "identity",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            raw = response.read()
            encoding = response.headers.get("Content-Encoding", "").lower()
        # Bilibili sometimes sends gzip even when identity was requested.
        if encoding == "gzip" or raw.startswith(b"\x1f\x8b"):
            raw = gzip.decompress(raw)
        elif encoding == "deflate":
            raw = zlib.decompress(raw)
        webpage = raw.decode("utf-8")
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 412, 429):
            raise ValueError(
                "Bilibili blocked the metadata request. Try again later or "
                "enter the tags manually."
            ) from exc
        raise ValueError(f"Bilibili returned HTTP {exc.code}.") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise ValueError("Could not reach Bilibili. Please try again later.") from exc

    match = re.search(r"window\.__INITIAL_STATE__\s*=\s*", webpage)
    if not match:
        raise ValueError(
            "Bilibili did not provide video metadata. The video may be "
            "restricted or the site may require verification."
        )
    try:
        # Decode just the JSON object, ignoring the following JavaScript.
        state, _ = json.JSONDecoder().raw_decode(webpage[match.end():].lstrip())
        video = state.get("videoData") or state.get("videoInfo") or {}
        title = video.get("title")
        if not isinstance(title, str) or not title.strip():
            raise ValueError("No video title")
        owner = video.get("owner") or state.get("upData") or {}
        uploader = owner.get("name", "")
        thumbnail = video.get("pic", "")
        if thumbnail.startswith("//"):
            thumbnail = "https:" + thumbnail
        elif thumbnail.startswith("http://"):
            thumbnail = "https://" + thumbnail[7:]
        tags = {
            "title": title,
            "artist": uploader,
            "album": "",
            "channel": uploader,
            "thumbnail": thumbnail,
            "extractor": "BiliBili",
        }
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValueError(
            "Could not read Bilibili video metadata. The video may be unavailable."
        ) from exc
    if include_cover and thumbnail:
        try:
            tags["cover_data"] = fetch_bilibili_cover(thumbnail)
        except (ValueError, OSError) as exc:
            tags["cover_warning"] = "Cover could not be loaded. Try Fetch again or upload a cover."
    return tags
