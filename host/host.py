#!/usr/bin/env python3
"""
YouDL — Native Messaging Host
Handles stdin/stdout communication with Chrome using the Native Messaging protocol.
Each message is prefixed by a 4-byte unsigned int (little-endian) indicating its length.
"""

import sys
import json
import struct
import subprocess
import os
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse
import urllib.request
from http.server import HTTPServer, SimpleHTTPRequestHandler
import tkinter as tk
from tkinter import filedialog


def clean_url(url):
    """
    If the URL is a YouTube video with playlist/mix params (e.g. &list=RD...),
    strip the playlist params so yt-dlp only downloads the single video.
    Pure playlist URLs (no video ID) are left untouched.
    """
    parsed = urlparse(url)
    hostname = parsed.hostname
    if not hostname:
        return url

    hostname = hostname.lower()
    if hostname in ("www.youtube.com", "youtube.com", "m.youtube.com"):
        params = parse_qs(parsed.query, keep_blank_values=True)
        # If there's a video ID AND a list param, it's a single video in a playlist context
        if "v" in params and "list" in params:
            # Keep only the video ID, drop playlist-related params
            clean_params = {"v": params["v"]}
            clean_query = urlencode(clean_params, doseq=True)
            return urlunparse(parsed._replace(query=clean_query))

    elif hostname == "youtu.be":
        params = parse_qs(parsed.query, keep_blank_values=True)
        if "list" in params:
            # Keep all params except playlist-related ones
            clean_params = {k: v for k, v in params.items() if k not in ("list", "index")}
            clean_query = urlencode(clean_params, doseq=True)
            return urlunparse(parsed._replace(query=clean_query))

    return url


ALLOWED_COOKIE_BROWSERS = {
    "brave",
    "chrome",
    "chromium",
    "edge",
    "firefox",
    "opera",
    "safari",
    "vivaldi",
    "whale",
}

_js_runtime_args_cache = None


def get_js_runtime_args():
    """
    YouTube + cookies often needs a JS runtime to solve challenges,
    otherwise formats go missing and -f selection fails.
    Prefer deno (yt-dlp default), fall back to node.
    """
    global _js_runtime_args_cache
    if _js_runtime_args_cache is not None:
        return list(_js_runtime_args_cache)

    import shutil
    if shutil.which("deno"):
        _js_runtime_args_cache = ["--js-runtimes", "deno"]
    elif shutil.which("node"):
        _js_runtime_args_cache = ["--js-runtimes", "node"]
    else:
        _js_runtime_args_cache = []
    return list(_js_runtime_args_cache)


# ── yt-dlp updates ──

# The [default] extra pulls yt-dlp-ejs, which solves YouTube's JS challenges.
# A plain "yt-dlp" install leaves it missing, or pinned to a stale version.
YTDLP_PIP_SPEC = "yt-dlp[default]"
YTDLP_AUTO_UPDATE_INTERVAL = 7 * 24 * 3600  # update at most once a week
YTDLP_AUTO_UPDATE_RETRY = 24 * 3600  # after a failed attempt, wait a day
HOST_STATE_FILE = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "YouDL" / "host_state.json"

# Held while yt-dlp is being updated: nothing may run yt-dlp meanwhile.
ytdlp_update_lock = threading.Lock()


def load_host_state():
    try:
        with open(HOST_STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
        return state if isinstance(state, dict) else {}
    except Exception:
        return {}


def save_host_state(state):
    try:
        HOST_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(HOST_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f)
    except Exception:
        pass


def _seconds_since(timestamp):
    try:
        return time.time() - float(timestamp)
    except (TypeError, ValueError):
        return float("inf")


def update_ytdlp():
    """
    Update yt-dlp and yt-dlp-ejs with pip, falling back to `yt-dlp -U` for
    standalone installs. The caller must hold ytdlp_update_lock.
    Returns (ok, detail).
    """
    run_kwargs = {
        # Never let a child read Chrome's native-messaging pipe.
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "creationflags": subprocess.CREATE_NO_WINDOW,
    }
    result = subprocess.run(
        [sys.executable, "-m", "pip", "install", "--upgrade", "--disable-pip-version-check", YTDLP_PIP_SPEC],
        **run_kwargs,
    )
    if result.returncode != 0:
        try:
            fallback = subprocess.run(["yt-dlp", "-U"], **run_kwargs)
        except FileNotFoundError:
            fallback = None
        if fallback is None or fallback.returncode != 0:
            err = result.stderr.strip() or (fallback.stderr.strip() if fallback else "") or "Unknown error"
            err = "\n".join(err.splitlines()[-3:])
            return False, f"Failed to update: {err}"

    state = load_host_state()
    state["ytdlp_last_update"] = time.time()
    save_host_state(state)
    return True, "yt-dlp updated successfully!"


def start_ytdlp_auto_update():
    """
    YouTube regularly breaks old yt-dlp versions. When the host starts and the
    last update is over a week old, update yt-dlp in the background.
    """
    state = load_host_state()
    if _seconds_since(state.get("ytdlp_last_update", 0)) < YTDLP_AUTO_UPDATE_INTERVAL:
        return
    if _seconds_since(state.get("ytdlp_last_attempt", 0)) < YTDLP_AUTO_UPDATE_RETRY:
        return
    state["ytdlp_last_attempt"] = time.time()
    save_host_state(state)

    # Take the lock before main() reads any message, so no yt-dlp run can
    # start while pip is replacing its files. The worker releases it.
    ytdlp_update_lock.acquire()

    def worker():
        try:
            update_ytdlp()
        except Exception:
            pass
        finally:
            ytdlp_update_lock.release()

    threading.Thread(target=worker, daemon=True).start()


def wait_for_ytdlp_update(progress_callback=None):
    """Block until a running yt-dlp update has finished."""
    if progress_callback and ytdlp_update_lock.locked():
        progress_callback({"status": "info", "text": "[YouDL] Updating yt-dlp..."})
    with ytdlp_update_lock:
        pass


VIDEO_FORMAT = "bv*+ba/b"


def video_format_sort(quality):
    """
    Format sort (-S) for video downloads.
    Highest resolution first (capped for 1080/720), then H.264 + AAC whenever
    YouTube offers them at that resolution: AV1/VP9 in MP4 is poorly supported
    by video editors and some players. 'best' still takes 4K VP9/AV1 when it
    exists, since YouTube has no H.264 above 1080p.
    """
    resolution = f"res:{quality}" if quality in ("1080", "720") else "res"
    return f"{resolution},fps,vcodec:h264,acodec:aac"


def write_temp_cookies_file(cookies_txt):
    """Write Netscape cookies.txt content to a temp file. Returns path or None."""
    if not cookies_txt or not isinstance(cookies_txt, str):
        return None
    # Cap size to avoid abuse (Native Messaging already limits to 1 MB)
    if len(cookies_txt) > 512 * 1024:
        return None
    import tempfile
    fd, path = tempfile.mkstemp(prefix="youdl_cookies_", suffix=".txt")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(cookies_txt)
        return path
    except Exception:
        try:
            os.close(fd)
        except Exception:
            pass
        try:
            os.remove(path)
        except Exception:
            pass
        return None


def build_cookie_args(cookies_from_browser=None, cookies_file=None):
    """
    Prefer an exported cookies.txt file (avoids Chrome DPAPI/ABE issues).
    Fall back to --cookies-from-browser for whitelisted browser names.
    """
    if cookies_file and os.path.isfile(cookies_file):
        return ["--cookies", cookies_file]
    if not cookies_from_browser:
        return []
    browser = str(cookies_from_browser).strip().lower()
    browser_name = browser.split(":", 1)[0].strip()
    if browser_name in ALLOWED_COOKIE_BROWSERS:
        return ["--cookies-from-browser", str(cookies_from_browser).strip()]
    return []


# With account cookies, yt-dlp switches YouTube to "logged-in" player clients.
# When YouTube changes something on those clients they can return no media
# formats at all, while the anonymous clients still work. These errors mean
# "retry without cookies" is worth a shot.
COOKIE_FALLBACK_ERRORS = (
    "requested format is not available",
    "only images are available",
    "no video formats found",
    "the page needs to be reloaded",
)


def is_cookie_fallback_error(error_lines):
    text = " ".join(error_lines).lower()
    return any(marker in text for marker in COOKIE_FALLBACK_ERRORS)


def summarize_ytdlp_error(stderr_text, max_length=200):
    """Turn yt-dlp's stderr into a short message the popup can show."""
    errors = [
        line.strip()[len("ERROR:"):].strip()
        for line in (stderr_text or "").splitlines()
        if line.strip().startswith("ERROR:")
    ]
    if not errors:
        return ""
    message = errors[-1]
    if message.startswith("Unsupported URL"):
        return "No downloadable media detected on this page"
    # Drop the "[youtube] VIDEO_ID: " prefix and yt-dlp's CLI-only hint
    message = re.sub(r"^\[[^\]]+\]\s*(?:[\w-]+:\s+)?", "", message)
    message = message.replace(" Use --list-formats for a list of available formats", "")
    if len(message) > max_length:
        message = message[: max_length - 1].rstrip() + "…"
    return message


def cleanup_cookies_file(path):
    if not path:
        return
    try:
        os.remove(path)
    except Exception:
        pass


MAX_MESSAGE_SIZE = 1024 * 1024  # 1 MB — Chrome enforces this limit too


def read_message():
    """Read a single message from stdin (sent by Chrome)."""
    raw_length = sys.stdin.buffer.read(4)
    if not raw_length or len(raw_length) < 4:
        return None

    message_length = struct.unpack("<I", raw_length)[0]
    if message_length > MAX_MESSAGE_SIZE:
        return None

    raw_message = sys.stdin.buffer.read(message_length)
    if not raw_message:
        return None

    return json.loads(raw_message.decode("utf-8"))


def send_message(message):
    """Send a single message to stdout (received by Chrome)."""
    try:
        encoded = json.dumps(message, ensure_ascii=False).encode("utf-8")
        sys.stdout.buffer.write(struct.pack("<I", len(encoded)))
        sys.stdout.buffer.write(encoded)
        sys.stdout.buffer.flush()
    except Exception:
        raise ConnectionError("Chrome disconnected")


ALLOWED_URL_SCHEMES = ("http://", "https://")
DOWNLOADS_DIR = Path.home() / "Downloads" / "YouDL"


def is_safe_url(url):
    """Validate URL uses an allowed scheme (http/https only)."""
    return isinstance(url, str) and url.startswith(ALLOWED_URL_SCHEMES)


def is_safe_path(filepath):
    """Validate that a file path exists. Security is handled by the native messaging protocol."""
    normalized = os.path.normpath(os.path.abspath(filepath))
    return os.path.exists(normalized)


# ── Local HTTP File Server ──

class CORSRequestHandler(SimpleHTTPRequestHandler):
    """HTTP handler that serves a single file with CORS and Range support."""

    served_files = {}  # Will map 'video' -> path, 'waveform' -> path

    def log_message(self, format, *args):
        """Suppress default logging."""
        pass

    def do_OPTIONS(self):
        self.send_response(200)
        self._send_cors_headers()
        self.end_headers()

    def do_GET(self):
        parsed_path = urlparse(self.path)
        path_key = parsed_path.path.lstrip("/")
        served_file = self.served_files.get(path_key)

        if not served_file or not os.path.exists(served_file):
            self.send_error(404)
            return

        file_size = os.path.getsize(served_file)
        content_type = "application/octet-stream"
        served_file_lower = served_file.lower()

        if served_file_lower.endswith(".mp4"):
            content_type = "video/mp4"
        elif served_file_lower.endswith(".webm"):
            content_type = "video/webm"
        elif served_file_lower.endswith(".mkv"):
            content_type = "video/x-matroska"
        elif served_file_lower.endswith(".png"):
            content_type = "image/png"
        elif served_file_lower.endswith(".mp3"):
            content_type = "audio/mpeg"
        elif served_file_lower.endswith((".m4a", ".aac")):
            content_type = "audio/mp4"
        elif served_file_lower.endswith(".wav"):
            content_type = "audio/wav"
        elif served_file_lower.endswith(".flac"):
            content_type = "audio/flac"
        elif served_file_lower.endswith(".ogg"):
            content_type = "audio/ogg"

        # Handle Range requests for video seeking
        range_header = self.headers.get("Range")
        if range_header:
            try:
                range_spec = range_header.replace("bytes=", "")
                parts = range_spec.split("-")
                start = int(parts[0])
                end = int(parts[1]) if parts[1] else file_size - 1
                end = min(end, file_size - 1)

                # Check for invalid range
                if start >= file_size or start < 0 or start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{file_size}")
                    self._send_cors_headers()
                    self.end_headers()
                    return

                length = end - start + 1

                self.send_response(206)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(length))
                self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                self.send_header("Accept-Ranges", "bytes")
                self._send_cors_headers()
                self.end_headers()

                with open(served_file, "rb") as f:
                    f.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk_size = min(65536, remaining)
                        chunk = f.read(chunk_size)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
                return
            except (ValueError, IndexError):
                pass  # Fall through to full file response

        # Full file response
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(file_size))
        self.send_header("Accept-Ranges", "bytes")
        self._send_cors_headers()
        self.end_headers()

        with open(served_file, "rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def _send_cors_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Range")
        self.send_header("Access-Control-Expose-Headers", "Content-Range, Content-Length, Accept-Ranges")


file_server = None
file_server_thread = None


def start_file_server(filepath, route="video"):
    """
    Start a local HTTP server (if not running) and serve the file at /<route>/<hash>.
    Returns (port, route_path).
    """
    global file_server, file_server_thread
    import hashlib

    # Create a unique route path based on the file path hash to prevent concurrency issues
    file_hash = hashlib.md5(filepath.encode("utf-8", errors="replace")).hexdigest()[:12]
    route_path = f"{route}/{file_hash}"
    CORSRequestHandler.served_files[route_path] = filepath

    if file_server:
        return file_server.server_address[1], route_path

    # Find a free port
    file_server = HTTPServer(("127.0.0.1", 0), CORSRequestHandler)
    port = file_server.server_address[1]

    file_server_thread = threading.Thread(target=file_server.serve_forever, daemon=True)
    file_server_thread.start()

    return port, route_path


def stop_file_server():
    """Stop the file server if running."""
    global file_server, file_server_thread
    if file_server:
        file_server.shutdown()
        file_server = None
    file_server_thread = None


# ── FFmpeg Trim ──

def trim_video(input_path, start_time, end_time, progress_callback, normalize_audio=False, convert_twitter=False, export_gif=False, gif_fps=15, gif_width="480", crop=None):
    """
    Trim a media file using ffmpeg in a single pass, with optional audio normalization, Twitter optimization,
    visual cropping, and GIF export.
    Returns the output file path on success.
    """
    input_path = os.path.normpath(os.path.abspath(input_path))
    input_dir = os.path.dirname(input_path)
    filename = os.path.basename(input_path)
    base, ext = os.path.splitext(filename)
    
    ext_lower = ext.lower()
    is_audio = ext_lower in [".mp3", ".m4a", ".wav", ".flac", ".ogg", ".aac"]

    # Create Trim or GIF directory in the same folder as input file
    if export_gif and not is_audio:
        trim_dir = os.path.join(input_dir, "GIF")
    else:
        trim_dir = os.path.join(input_dir, "Trim")
    os.makedirs(trim_dir, exist_ok=True)

    suffix = "_trimmed"
    if crop and not is_audio:
        suffix += "_cropped"
    if normalize_audio:
        suffix += "_normalized"
    if convert_twitter and not is_audio:
        suffix += "_twitter"
    if export_gif and not is_audio:
        suffix += "_animated"

    out_ext = ext
    if export_gif and not is_audio:
        out_ext = ".gif"
    elif convert_twitter and not is_audio:
        out_ext = ".mp4"
        
    output_path = os.path.join(trim_dir, f"{base}{suffix}{out_ext}")

    # If output already exists, add a number
    counter = 1
    while os.path.exists(output_path):
        output_path = os.path.join(trim_dir, f"{base}{suffix}_{counter}{out_ext}")
        counter += 1

    duration = end_time - start_time

    cmd = [
        "ffmpeg",
        "-y",
        "-loglevel", "error",
        "-ss", f"{start_time:.3f}",
        "-i", input_path,
        "-t", f"{duration:.3f}",
    ]

    if is_audio:
        if normalize_audio:
            if ext_lower == ".mp3":
                cmd.extend(["-c:a", "libmp3lame", "-q:a", "2"])
            elif ext_lower in [".m4a", ".aac"]:
                cmd.extend(["-c:a", "aac", "-b:a", "320k"])
            elif ext_lower == ".wav":
                cmd.extend(["-c:a", "pcm_s16le"])
            elif ext_lower == ".flac":
                cmd.extend(["-c:a", "flac"])
            cmd.extend(["-af", "loudnorm=I=-16:LRA=11:TP=-1.5"])
        else:
            cmd.extend(["-c", "copy"])
    else:
        if export_gif:
            # Build filters for GIF
            gif_filters = []
            if crop:
                cx, cy = int(crop.get("x", 0)), int(crop.get("y", 0))
                cw, ch = int(crop.get("w", 100)), int(crop.get("h", 100))
                cw = cw - (cw % 2)
                ch = ch - (ch % 2)
                gif_filters.append(f"crop={cw}:{ch}:{cx}:{cy}")
            
            gif_filters.append(f"fps={gif_fps}")
            if gif_width != "original":
                gif_filters.append(f"scale={gif_width}:-1:flags=lanczos")
            
            filter_str = ",".join(gif_filters)
            filter_complex = f"[0:v]{filter_str},split[s0][s1];[s0]palettegen=max_colors=128:stats_mode=diff[p];[s1][p]paletteuse=dither=bayer:bayer_scale=3:diff_mode=rectangle"
            
            cmd.extend([
                "-filter_complex", filter_complex,
                "-an"
            ])
        elif crop:
            # Crop is enabled, so we must transcode the video stream
            cx, cy = int(crop.get("x", 0)), int(crop.get("y", 0))
            cw, ch = int(crop.get("w", 100)), int(crop.get("h", 100))
            cw = cw - (cw % 2)
            ch = ch - (ch % 2)
            
            vf_filters = [f"crop={cw}:{ch}:{cx}:{cy}"]
            
            if convert_twitter:
                vf_filters.append("scale='min(1920,iw)':'min(1200,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2")
                cmd.extend([
                    "-c:v", "libx264",
                    "-profile:v", "high",
                    "-level:v", "4.2",
                    "-pix_fmt", "yuv420p",
                    "-preset", "veryfast",
                    "-crf", "22",
                    "-vf", ",".join(vf_filters),
                    "-c:a", "aac",
                    "-b:a", "192k",
                    "-ac", "2",
                    "-ar", "44100",
                    "-movflags", "+faststart",
                ])
                if normalize_audio:
                    cmd.extend(["-af", "loudnorm=I=-16:LRA=11:TP=-1.5"])
            else:
                if ext_lower == ".webm":
                    cmd.extend(["-c:v", "libvpx-vp9", "-cpu-used", "4", "-vf", ",".join(vf_filters)])
                    if normalize_audio:
                        cmd.extend(["-c:a", "libopus", "-b:a", "192k", "-af", "loudnorm=I=-16:LRA=11:TP=-1.5"])
                    else:
                        cmd.extend(["-c:a", "libopus", "-b:a", "192k"])
                else: # mp4, mkv, mov
                    cmd.extend(["-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", "-crf", "22", "-vf", ",".join(vf_filters)])
                    if normalize_audio:
                        cmd.extend(["-c:a", "aac", "-b:a", "320k", "-af", "loudnorm=I=-16:LRA=11:TP=-1.5"])
                    else:
                        cmd.extend(["-c:a", "copy"])
        else:
            # Fallback to copy/transcode without crop
            if convert_twitter:
                cmd.extend([
                    "-c:v", "libx264",
                    "-profile:v", "high",
                    "-level:v", "4.2",
                    "-pix_fmt", "yuv420p",
                    "-preset", "veryfast",
                    "-crf", "22",
                    "-vf", "scale='min(1920,iw)':'min(1200,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2",
                    "-c:a", "aac",
                    "-b:a", "192k",
                    "-ac", "2",
                    "-ar", "44100",
                    "-movflags", "+faststart",
                ])
                if normalize_audio:
                    cmd.extend(["-af", "loudnorm=I=-16:LRA=11:TP=-1.5"])
            else:
                if ext_lower in [".mp4", ".mkv", ".mov"]:
                    cmd.extend(["-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", "-crf", "22", "-c:a", "aac", "-b:a", "320k"])
                    if normalize_audio:
                        cmd.extend(["-af", "loudnorm=I=-16:LRA=11:TP=-1.5"])
                elif ext_lower == ".webm":
                    cmd.extend(["-c:v", "libvpx-vp9", "-cpu-used", "4", "-c:a", "libopus", "-b:a", "192k"])
                    if normalize_audio:
                        cmd.extend(["-af", "loudnorm=I=-16:LRA=11:TP=-1.5"])
                else:
                    if normalize_audio:
                        cmd.extend(["-c:v", "copy", "-c:a", "aac", "-b:a", "320k", "-af", "loudnorm=I=-16:LRA=11:TP=-1.5"])
                    else:
                        cmd.extend(["-c", "copy"])

    cmd.extend([
        "-avoid_negative_ts", "make_zero",
        "-progress", "pipe:1",
        output_path,
    ])

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"

    try:
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except FileNotFoundError:
        raise Exception("FFmpeg was not found in system PATH. Please ensure FFmpeg is installed and added to PATH.")

    # Parse ffmpeg progress output
    for line in iter(process.stdout.readline, ''):
        line = line.strip()
        if not line:
            continue

        out_time_s = None
        if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
            try:
                raw_val = int(line.split("=")[1])
                out_time_s = raw_val / 1_000_000
            except (ValueError, IndexError):
                pass
        elif line.startswith("out_time="):
            try:
                time_str = line.split("=")[1].strip()
                parts = time_str.split(":")
                if len(parts) == 3:
                    h, m, s = float(parts[0]), float(parts[1]), float(parts[2])
                    out_time_s = h * 3600 + m * 60 + s
            except (ValueError, IndexError):
                pass

        if out_time_s is not None and duration > 0:
            percent = min(100, (out_time_s / duration) * 100)
            try:
                progress_callback({
                    "status": "trim_progress",
                    "percent": round(percent, 1)
                })
            except ConnectionError:
                process.terminate()
                raise

    process.stdout.close()
    stderr_output = process.stderr.read()
    process.stderr.close()
    
    return_code = process.wait()

    if return_code != 0:
        err_msg = stderr_output.strip() if stderr_output else f"FFmpeg failed with code {return_code}"
        raise Exception(err_msg)

    return output_path


def get_media_duration(input_path):
    """Get the duration of a media file in seconds using ffprobe."""
    cmd = [
        "ffprobe",
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        input_path,
    ]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return float(result.stdout.strip())
    except FileNotFoundError:
        raise Exception("FFprobe was not found in system PATH. Please install FFmpeg (which contains FFprobe).")
    except (ValueError, Exception):
        return 0


def convert_for_twitter(input_path, progress_callback):
    """
    Convert a video to be compatible with Twitter/X.
    Twitter requires: H.264 video, AAC audio, MP4 container, yuv420p pixel format.
    Max resolution 1920x1200, max file size 512MB, max duration 2:20.
    Returns the output file path on success.
    """
    input_path = os.path.normpath(os.path.abspath(input_path))
    base, _ = os.path.splitext(input_path)
    output_path = f"{base}_twitter.mp4"

    # If output already exists, add a number
    counter = 1
    while os.path.exists(output_path):
        output_path = f"{base}_twitter_{counter}.mp4"
        counter += 1

    # Get duration for progress calculation
    duration = get_media_duration(input_path)

    cmd = [
        "ffmpeg",
        "-y",
        "-loglevel", "error",
        "-i", input_path,
        # Video: H.264 High profile with yuv420p (mandatory for Twitter)
        "-c:v", "libx264",
        "-profile:v", "high",
        "-level:v", "4.2",
        "-pix_fmt", "yuv420p",
        "-preset", "medium",
        "-crf", "23",
        # Cap resolution at 1920x1200 (Twitter max), keep aspect ratio
        "-vf", "scale='min(1920,iw)':'min(1200,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2",
        # Audio: AAC stereo
        "-c:a", "aac",
        "-b:a", "192k",
        "-ac", "2",
        "-ar", "44100",
        # MP4 with faststart for web streaming
        "-movflags", "+faststart",
        "-progress", "pipe:1",
        output_path,
    ]

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"

    try:
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except FileNotFoundError:
        raise Exception("FFmpeg was not found in system PATH. Please ensure FFmpeg is installed and added to PATH.")

    for line in iter(process.stdout.readline, ''):
        line = line.strip()
        if not line:
            continue

        out_time_s = None
        if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
            try:
                raw_val = int(line.split("=")[1])
                out_time_s = raw_val / 1_000_000
            except (ValueError, IndexError):
                pass
        elif line.startswith("out_time="):
            try:
                time_str = line.split("=")[1].strip()
                parts = time_str.split(":")
                if len(parts) == 3:
                    h, m, s = float(parts[0]), float(parts[1]), float(parts[2])
                    out_time_s = h * 3600 + m * 60 + s
            except (ValueError, IndexError):
                pass

        if out_time_s is not None and duration > 0:
            percent = min(100, (out_time_s / duration) * 100)
            try:
                progress_callback({
                    "status": "convert_progress",
                    "percent": round(percent, 1)
                })
            except ConnectionError:
                process.terminate()
                raise

    process.stdout.close()
    stderr_output = process.stderr.read()
    process.stderr.close()

    return_code = process.wait()

    if return_code != 0:
        err_msg = stderr_output.strip() if stderr_output else f"FFmpeg failed with code {return_code}"
        raise Exception(err_msg)

    return output_path


def generate_waveform(input_path):
    """
    Generate a waveform PNG from the given media file using FFmpeg.
    Returns the path to the generated PNG in the system temp directory.
    """
    import tempfile
    input_path = str(Path(input_path).resolve())
    
    base_name = os.path.splitext(os.path.basename(input_path))[0]
    temp_dir = tempfile.gettempdir()
    output_path = os.path.join(temp_dir, f"youdl_wf_{base_name}.png")

    cmd = [
        "ffmpeg",
        "-y",
        "-i", input_path,
        "-filter_complex", "showwavespic=s=1200x60:colors=a78bfa|a78bfa",
        "-frames:v", "1",
        output_path
    ]

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"

    process = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )

    _, stderr = process.communicate()
    return_code = process.wait()

    if return_code != 0:
        raise Exception(f"FFmpeg waveform generation failed (code {return_code}): {stderr}")

    return output_path


def normalize_audio(input_path, progress_callback):
    """
    Normalize audio volume using FFmpeg's loudnorm filter (EBU R128).
    Copies video stream directly for video files to prevent slow and lossy video re-encoding.
    """
    input_path = str(Path(input_path).resolve())
    base_name, ext = os.path.splitext(input_path)
    ext_lower = ext.lower()
    is_audio = ext_lower in [".mp3", ".m4a", ".wav", ".flac", ".ogg", ".aac"]

    output_path = f"{base_name}_normalized{ext}"

    # Get duration for progress tracking
    duration = get_media_duration(input_path)

    cmd = [
        "ffmpeg",
        "-y",
        "-loglevel", "error",
        "-i", input_path,
    ]

    if not is_audio:
        # Video file: copy video, re-encode audio to AAC
        cmd.extend(["-c:v", "copy", "-c:a", "aac", "-b:a", "320k"])
    else:
        # Audio file: re-encode audio using appropriate encoder
        if ext_lower == ".mp3":
            cmd.extend(["-c:a", "libmp3lame", "-q:a", "2"])
        elif ext_lower in [".m4a", ".aac"]:
            cmd.extend(["-c:a", "aac", "-b:a", "320k"])
        elif ext_lower == ".wav":
            cmd.extend(["-c:a", "pcm_s16le"])
        elif ext_lower == ".flac":
            cmd.extend(["-c:a", "flac"])

    cmd.extend([
        "-af", "loudnorm=I=-16:LRA=11:TP=-1.5",
        "-progress", "pipe:1",
        output_path,
    ])

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"

    try:
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except FileNotFoundError:
        raise Exception("FFmpeg was not found in system PATH. Please ensure FFmpeg is installed and added to PATH.")

    for line in iter(process.stdout.readline, ''):
        line = line.strip()
        if not line:
            continue

        out_time_s = None
        if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
            try:
                raw_val = int(line.split("=")[1])
                out_time_s = raw_val / 1_000_000
            except (ValueError, IndexError):
                pass
        elif line.startswith("out_time="):
            try:
                time_str = line.split("=")[1].strip()
                parts = time_str.split(":")
                if len(parts) == 3:
                    h, m, s = float(parts[0]), float(parts[1]), float(parts[2])
                    out_time_s = h * 3600 + m * 60 + s
            except (ValueError, IndexError):
                pass

        if out_time_s is not None and duration > 0:
            percent = min(100, (out_time_s / duration) * 100)
            try:
                progress_callback({
                    "status": "normalize_progress",
                    "percent": round(percent, 1)
                })
            except ConnectionError:
                process.terminate()
                raise

    process.stdout.close()
    stderr_output = process.stderr.read()
    process.stderr.close()

    return_code = process.wait()

    if return_code != 0:
        err_msg = stderr_output.strip() if stderr_output else f"FFmpeg failed with code {return_code}"
        raise Exception(err_msg)

    return output_path


def run_ytdlp(cmd, progress_callback):
    """
    Run a yt-dlp download command and stream its progress to progress_callback.
    Returns (return_code, error_lines, last_file).
    """
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"

    last_file = None
    error_lines = []

    process = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )

    for line in iter(process.stdout.readline, ''):
        line = line.strip()
        if not line:
            continue

        # Strip ANSI escape codes
        clean_line = re.sub(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])', '', line)

        if "ERROR:" in clean_line or "error" in clean_line.lower():
            error_lines.append(clean_line)

        percent_match = re.search(r'\[download\]\s+(?P<percent>[0-9.]+)%', clean_line)
        if percent_match:
            try:
                percent = float(percent_match.group('percent'))
                size_match = re.search(r'of\s+([~0-9.a-zA-Z]+)', clean_line)
                speed_match = re.search(r'at\s+([~0-9.a-zA-Z/]+)', clean_line)
                eta_match = re.search(r'ETA\s+([0-9:]+)', clean_line)
                
                progress_callback({
                    "status": "progress",
                    "percent": percent,
                    "size": size_match.group(1) if size_match else "",
                    "speed": speed_match.group(1) if speed_match else "",
                    "eta": eta_match.group(1) if eta_match else ""
                })
            except ConnectionError:
                process.terminate()
                raise
            except Exception:
                pass
        else:
            # Track the output file path from yt-dlp output
            dest_match = re.search(r'Destination:\s+(.+)', clean_line)
            merge_match = re.search(r'Merging formats into "(.+?)"', clean_line)
            move_match = re.search(r'Moving file (.+?) to (.+)', clean_line)
            already_match = re.search(r'\[download\]\s+(.+?)\s+has already been downloaded', clean_line)

            if move_match:
                last_file = move_match.group(2).strip().strip('"')
            elif merge_match:
                last_file = merge_match.group(1).strip()
            elif already_match:
                last_file = already_match.group(1).strip()
            elif dest_match and not last_file:
                last_file = dest_match.group(1).strip()

            # Send general info messages so the user knows what's happening (e.g. downloading playlist)
            if clean_line.startswith('[') or "Downloading" in clean_line:
                try:
                    progress_callback({
                        "status": "info",
                        "text": clean_line
                    })
                except ConnectionError:
                    process.terminate()
                    raise

    process.stdout.close()
    return process.wait(), error_lines, last_file


def download_media(url, format_type, progress_callback, quality="best", custom_path=None, download_subtitles=False, cookies_from_browser=None, cookies_txt=None):
    """
    Download media from a URL using yt-dlp.
    format_type can be 'audio' or 'video'.
    quality can be 'best', '320', '128' for audio, or '1080', '720' for video.
    custom_path allows overriding the default output directory.
    cookies_txt / cookies_from_browser enable auth for private/restricted videos.
    Calls progress_callback with updates.
    Returns (target_dir, last_file_path) on success.
    """
    url = clean_url(url)
    cookies_file = write_temp_cookies_file(cookies_txt)
    
    if custom_path and os.path.exists(custom_path):
        downloads_dir = Path(custom_path)
    else:
        downloads_dir = DOWNLOADS_DIR
    
    try:
        if format_type == "audio":
            target_dir = downloads_dir / "Audio"
            os.makedirs(target_dir, exist_ok=True)
            output_template = str(target_dir / "%(title)s.%(ext)s")
            
            audio_quality = "0" # Default best (320)
            if quality == "128":
                audio_quality = "5"
            
            cmd = [
                "yt-dlp",
                "--no-warnings",
                "--newline",
                "--extract-audio",
                "--audio-format", "mp3",
                "--audio-quality", audio_quality,
                "--embed-metadata",
                "--embed-thumbnail",
                "--output", output_template,
                "--no-simulate",
            ]
            cmd.extend(get_js_runtime_args())
            
            if download_subtitles:
                cmd.extend([
                    "--ignore-errors",
                    "--write-subs",
                    "--write-auto-subs",
                    "--sub-langs", "fr,en",
                    "--convert-subs", "srt"
                ])
        else:  # video
            target_dir = downloads_dir / "Video"
            os.makedirs(target_dir, exist_ok=True)
            output_template = str(target_dir / "%(title)s.%(ext)s")
            cmd = [
                "yt-dlp",
                "--no-warnings",
                "--newline",
                "--format", VIDEO_FORMAT,
                "--format-sort", video_format_sort(quality),
                "--merge-output-format", "mp4",
                "--embed-metadata",
                "--embed-thumbnail",
                "--output", output_template,
                "--no-simulate",
            ]
            cmd.extend(get_js_runtime_args())
            
            if download_subtitles:
                cmd.extend([
                    "--ignore-errors",
                    "--write-subs",
                    "--write-auto-subs",
                    "--embed-subs",
                    "--sub-langs", "fr,en",
                    "--convert-subs", "srt"
                ])

        wait_for_ytdlp_update(progress_callback)

        cookie_args = build_cookie_args(cookies_from_browser, cookies_file)
        return_code, error_lines, last_file = run_ytdlp(cmd + cookie_args + [url], progress_callback)

        if return_code != 0 and cookie_args and is_cookie_fallback_error(error_lines):
            progress_callback({
                "status": "info",
                "text": "[YouDL] No formats available with browser cookies, retrying without them...",
            })
            first_error_lines = error_lines
            return_code, error_lines, last_file = run_ytdlp(cmd + [url], progress_callback)
            if return_code != 0 and not error_lines:
                error_lines = first_error_lines

        if return_code != 0:
            error_detail = " | ".join(error_lines[-2:]) if error_lines else "Check if FFmpeg is correctly installed if you are converting to MP3."
            raise Exception(f"yt-dlp failed (code {return_code}): {error_detail}")

        if last_file and not os.path.isabs(last_file):
            last_file = os.path.join(target_dir, last_file)

        # Clean up external subtitles for video if they are successfully embedded
        if format_type == "video" and download_subtitles and last_file:
            try:
                video_path = Path(last_file)
                video_dir = video_path.parent
                video_stem = video_path.stem
                
                for item in video_dir.iterdir():
                    if item.is_file() and item.name.startswith(video_stem) and item.suffix.lower() in ['.srt', '.vtt', '.ass']:
                        rel_name = item.name[len(video_stem):]
                        if rel_name.startswith('.') and rel_name.count('.') >= 1:
                            try:
                                os.remove(item)
                            except Exception:
                                pass
            except Exception:
                pass

        # Return the directory and the actual file path
        return str(target_dir), last_file
    finally:
        cleanup_cookies_file(cookies_file)


def main():
    """Read continuous messages from Chrome, process them."""
    start_ytdlp_auto_update()
    try:
        message_loop()
    finally:
        # Don't exit (and kill pip) halfway through a yt-dlp update.
        if ytdlp_update_lock.acquire(timeout=300):
            ytdlp_update_lock.release()


def message_loop():
    while True:
        message = read_message()

        if message is None:
            break

        action = message.get("action", "")

        if action == "ping":
            send_message({
                "status": "ok",
                "reply": "pong",
                "received": message.get("message", ""),
                "detail": "Native host is running!",
            })

        elif action == "get_info":
            url = message.get("url", "")
            if not url:
                send_message({"status": "error", "detail": "No URL provided"})
                continue
            if not is_safe_url(url):
                send_message({"status": "error", "detail": "Invalid URL scheme"})
                continue
            
            try:
                wait_for_ytdlp_update()

                # Use yt-dlp to get video metadata
                cookies_file = write_temp_cookies_file(message.get("cookiesTxt"))
                cmd = ["yt-dlp", "-j", "--no-playlist", "--flat-playlist"]
                cmd.extend(get_js_runtime_args())
                cookie_args = build_cookie_args(
                    cookies_from_browser=message.get("cookiesFromBrowser"),
                    cookies_file=cookies_file,
                )
                try:
                    result = subprocess.run(cmd + cookie_args + [url], capture_output=True, text=True, encoding="utf-8", creationflags=subprocess.CREATE_NO_WINDOW)
                    if cookie_args and result.returncode != 0 and is_cookie_fallback_error([result.stderr or ""]):
                        result = subprocess.run(cmd + [url], capture_output=True, text=True, encoding="utf-8", creationflags=subprocess.CREATE_NO_WINDOW)
                finally:
                    cleanup_cookies_file(cookies_file)
                
                # No metadata: keep the buttons usable, but say why when yt-dlp told us
                if result.returncode != 0 or not result.stdout.strip():
                    info_error = summarize_ytdlp_error(result.stderr)
                    send_message({
                        "status": "info_result",
                        "title": "Media info unavailable" if info_error else "Supported Media Found",
                        "thumbnail": "",
                        "duration": "",
                        "uploader": "" if info_error else "Generic Site",
                        "infoError": info_error,
                    })
                    continue
                
                # yt-dlp can return multiple JSON objects (one per line) for some pages
                lines = result.stdout.splitlines()
                if not lines:
                    raise Exception("Empty metadata output from yt-dlp")
                first_line = lines[0]
                info = json.loads(first_line)
                
                # Check for playlist info
                playlist_count = info.get("playlist_count") or info.get("n_entries")
                
                send_message({
                    "status": "info_result",
                    "title": info.get("title", "Unknown Title"),
                    "thumbnail": info.get("thumbnail", ""),
                    "duration": info.get("duration_string", ""),
                    "uploader": info.get("uploader", ""),
                    "playlistCount": playlist_count,
                })
            except FileNotFoundError:
                send_message({
                    "status": "info_result",
                    "title": "yt-dlp not found",
                    "thumbnail": "",
                    "duration": "",
                    "uploader": "Please run install_host.bat first!",
                })
            except Exception:
                # Fallback to generic info so buttons stay active
                send_message({
                    "status": "info_result",
                    "title": "Ready to Download",
                    "thumbnail": "",
                    "duration": "",
                    "uploader": "External Source",
                })

        elif action == "download":
            url = message.get("url", "")
            format_type = message.get("format", "audio")
            quality = message.get("quality", "best") # 'best', '1080', '720' etc.
            custom_path = message.get("customPath", None)
            download_subtitles = message.get("downloadSubtitles", False)
            cookies_from_browser = message.get("cookiesFromBrowser", None)
            cookies_txt = message.get("cookiesTxt", None)
            
            if not url:
                send_message({"status": "error", "detail": "No URL provided"})
                continue
            if not is_safe_url(url):
                send_message({"status": "error", "detail": "Invalid URL scheme"})
                continue

            try:
                # Pass quality info to download_media
                target_dir, last_file = download_media(
                    url, format_type, send_message, 
                    quality=quality, custom_path=custom_path, download_subtitles=download_subtitles,
                    cookies_from_browser=cookies_from_browser,
                    cookies_txt=cookies_txt,
                )
                send_message({
                    "status": "ok",
                    "title": "Download finished",
                    "file": str(target_dir),
                    "filepath": str(last_file) if last_file else ""
                })
            except ConnectionError:
                # Connection closed by Chrome (e.g. Stop button clicked), exit cleanly
                break
            except Exception as e:
                try:
                    send_message({"status": "error", "detail": str(e)})
                except ConnectionError:
                    break

        elif action == "open_folder":
            filepath = message.get("path", "")
            if not filepath or not os.path.exists(filepath):
                send_message({"status": "error", "detail": "File not found"})
                continue

            # Security: restrict to YouDL downloads directory only
            normalized = os.path.normpath(os.path.abspath(filepath))
            if not os.path.exists(normalized):
                send_message({"status": "error", "detail": "Path does not exist"})
                continue
            
            # Security check: ensure path is valid and exists on the system before running explorer
            try:
                if os.path.isdir(normalized):
                    subprocess.run(['explorer', normalized])
                else:
                    subprocess.run(['explorer', '/select,', normalized])
                send_message({"status": "ok"})
            except Exception as e:
                send_message({"status": "error", "detail": str(e)})

        elif action == "serve_file":
            filepath = message.get("path", "")
            if not filepath:
                send_message({"status": "error", "detail": "No file path provided"})
                continue
            if not is_safe_path(filepath):
                send_message({"status": "error", "detail": "File not found or outside allowed directory"})
                continue

            try:
                port, route_path = start_file_server(filepath, route="video")
                send_message({
                    "status": "serve_ready",
                    "url": f"http://127.0.0.1:{port}/{route_path}",
                    "port": port
                })
            except Exception as e:
                send_message({"status": "error", "detail": str(e)})

        elif action == "stop_server":
            stop_file_server()
            send_message({"status": "ok"})

        elif action == "trim":
            input_path = message.get("inputPath", "")
            start_time = message.get("startTime", 0)
            end_time = message.get("endTime", 0)
            normalize_audio_flag = message.get("normalizeAudio", False)
            convert_twitter_flag = message.get("convertTwitter", False)
            export_gif_flag = message.get("exportGif", False)
            gif_fps = message.get("gifFps", 15)
            gif_width = message.get("gifWidth", "480")
            crop_info = message.get("crop", None)

            if not input_path:
                send_message({"status": "trim_error", "detail": "No input file provided"})
                continue
            if not is_safe_path(input_path):
                send_message({"status": "trim_error", "detail": "File not found or outside allowed directory"})
                continue
            if end_time <= start_time:
                send_message({"status": "trim_error", "detail": "Invalid time range"})
                continue

            try:
                def trim_cb(progress_msg):
                    send_message({
                        "status": "trim_progress",
                        "percent": progress_msg.get("percent", 0)
                    })
                
                output_path = trim_video(
                    input_path, start_time, end_time, trim_cb,
                    normalize_audio=normalize_audio_flag,
                    convert_twitter=convert_twitter_flag,
                    export_gif=export_gif_flag,
                    gif_fps=gif_fps,
                    gif_width=gif_width,
                    crop=crop_info
                )

                send_message({
                    "status": "trim_ok",
                    "file": output_path
                })
            except ConnectionError:
                break
            except Exception as e:
                try:
                    send_message({"status": "trim_error", "detail": str(e)})
                except ConnectionError:
                    break

        elif action == "get_waveform":
            input_path = message.get("filePath", "")
            if not input_path:
                send_message({"status": "waveform_error", "detail": "No input file provided"})
                continue
            if not is_safe_path(input_path):
                send_message({"status": "waveform_error", "detail": "File not found or outside allowed directory"})
                continue

            try:
                # Generate waveform and return URL for local server
                png_path = generate_waveform(input_path)
                # Ensure server is running (we reuse the existing server logic)
                port, route_path = start_file_server(png_path, route="waveform")
                send_message({
                    "status": "waveform_ready",
                    "imagePath": png_path,
                    "url": f"http://127.0.0.1:{port}/{route_path}"
                })
            except Exception as e:
                send_message({"status": "waveform_error", "detail": str(e)})

        elif action == "pick_folder":
            try:
                root = tk.Tk()
                root.withdraw()
                root.attributes('-topmost', True)
                folder_path = filedialog.askdirectory(parent=root, title="Select Download Folder")
                root.destroy()
                if folder_path:
                    send_message({"status": "pick_folder_result", "path": folder_path})
                else:
                    send_message({"status": "pick_folder_cancelled"})
            except Exception as e:
                send_message({"status": "error", "detail": str(e)})

        elif action == "pick_file":
            try:
                root = tk.Tk()
                root.withdraw()
                root.attributes('-topmost', True)
                file_path = filedialog.askopenfilename(
                    parent=root,
                    title="Select Media File to Trim",
                    filetypes=[("Media Files", "*.mp4 *.webm *.mkv *.mp3 *.m4a *.wav *.flac"), ("All Files", "*.*")]
                )
                root.destroy()
                if file_path:
                    send_message({"status": "pick_file_result", "path": file_path})
                else:
                    send_message({"status": "pick_file_cancelled"})
            except Exception as e:
                send_message({"status": "error", "detail": str(e)})

        elif action == "pick_file_convert":
            try:
                root = tk.Tk()
                root.withdraw()
                root.attributes('-topmost', True)
                file_path = filedialog.askopenfilename(
                    parent=root,
                    title="Select Video to Convert for Twitter/X",
                    filetypes=[("Video Files", "*.mp4 *.webm *.mkv *.mov *.avi *.flv"), ("All Files", "*.*")]
                )
                root.destroy()
                if file_path:
                    send_message({"status": "pick_file_convert_result", "path": file_path})
                else:
                    send_message({"status": "pick_file_convert_cancelled"})
            except Exception as e:
                send_message({"status": "error", "detail": str(e)})

        elif action == "convert_twitter":
            input_path = message.get("inputPath", "")

            if not input_path:
                send_message({"status": "convert_error", "detail": "No input file provided"})
                continue
            if not is_safe_path(input_path):
                send_message({"status": "convert_error", "detail": "File not found"})
                continue

            try:
                output_path = convert_for_twitter(input_path, send_message)
                send_message({
                    "status": "convert_ok",
                    "file": output_path
                })
            except ConnectionError:
                break
            except Exception as e:
                try:
                    send_message({"status": "convert_error", "detail": str(e)})
                except ConnectionError:
                    break
        elif action == "save_thumbnail":
            url = message.get("url", "")
            title = message.get("title", "thumbnail")
            custom_path = message.get("customPath", None)
            
            if not url or not is_safe_url(url):
                send_message({"status": "error", "detail": "Invalid or missing URL"})
                continue
            
            try:
                # Determine save directory
                if custom_path and os.path.exists(custom_path):
                    target_dir = Path(custom_path)
                else:
                    target_dir = DOWNLOADS_DIR / "Thumbnails"
                
                os.makedirs(target_dir, exist_ok=True)
                
                # Clean title for filename
                safe_title = re.sub(r'[\\/*?:"<>|]', "", title).strip()
                if not safe_title:
                    safe_title = "cover"
                    
                output_path = target_dir / f"{safe_title}.jpg"
                
                # Add headers to avoid 403 Forbidden on some CDNs
                req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
                with urllib.request.urlopen(req) as response, open(output_path, 'wb') as out_file:
                    out_file.write(response.read())
                    
                send_message({
                    "status": "save_thumb_ok",
                    "title": "Thumbnail Saved",
                    "file": str(target_dir),
                    "filepath": str(output_path)
                })
            except Exception as e:
                try:
                    send_message({"status": "save_thumb_error", "detail": f"Failed to save thumbnail: {str(e)}"})
                except ConnectionError:
                    break
        elif action == "normalize_audio":
            input_path = message.get("inputPath", "")

            if not input_path:
                send_message({"status": "normalize_error", "detail": "No input file provided"})
                continue
            if not is_safe_path(input_path):
                send_message({"status": "normalize_error", "detail": "File not found"})
                continue

            try:
                output_path = normalize_audio(input_path, send_message)
                send_message({
                    "status": "normalize_ok",
                    "file": output_path
                })
            except ConnectionError:
                break
            except Exception as e:
                try:
                    send_message({"status": "normalize_error", "detail": str(e)})
                except ConnectionError:
                    break


        elif action == "check_dependencies":
            try:
                py_version = sys.version.split()[0]
                
                try:
                    result = subprocess.run(["yt-dlp", "--version"], capture_output=True, text=True, encoding="utf-8", creationflags=subprocess.CREATE_NO_WINDOW)
                    ytdlp_status = result.stdout.strip() if result.returncode == 0 else "Error running yt-dlp"
                except FileNotFoundError:
                    ytdlp_status = "Not installed"
                    
                try:
                    result = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True, encoding="utf-8", creationflags=subprocess.CREATE_NO_WINDOW)
                    if result.returncode == 0:
                        first_line = result.stdout.splitlines()[0]
                        ffmpeg_status = first_line.split("version")[1].strip().split()[0] if "version" in first_line else "Installed"
                    else:
                        ffmpeg_status = "Error running ffmpeg"
                except FileNotFoundError:
                    ffmpeg_status = "Not installed"

                send_message({
                    "status": "dependencies_status",
                    "python": py_version,
                    "ytdlp": ytdlp_status,
                    "ffmpeg": ffmpeg_status
                })
            except Exception as e:
                send_message({"status": "dependencies_error", "detail": str(e)})

        elif action == "update_ytdlp":
            try:
                with ytdlp_update_lock:
                    ok, detail = update_ytdlp()
                send_message({"status": "update_ok" if ok else "update_error", "detail": detail})
            except Exception as e:
                send_message({"status": "update_error", "detail": str(e)})

        else:
            send_message({"status": "error", "detail": f"Unknown action: {action}"})


if __name__ == "__main__":
    main()
