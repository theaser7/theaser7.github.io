#!/usr/bin/env python3
"""
The Stash - VPS Media Downloader Backend (Hardened)
Routes outbound traffic via Cloudflare WARP SOCKS5 proxy.
"""

import argparse
import hmac
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 7861
DEFAULT_WARP_PROXY = "socks5://127.0.0.1:40000"
STATE_DIR = Path(os.environ.get("STATE_DIRECTORY", "/var/lib/stash-downloader"))
DOWNLOADS_DIR = STATE_DIR / "downloads"
MAX_JOB_AGE_SECONDS = 3600
MAX_BODY_BYTES = 8192
MAX_URL_LENGTH = 2048
MAX_CONCURRENT_JOBS = 3
MAX_STORED_JOBS = 100
MAX_FILE_SIZE = "500M"
DOWNLOAD_TIMEOUT_SECONDS = 600
ALLOWED_QUALITIES = {"best", "1080", "720", "480", "mp3", "m4a", "audio"}
JOB_ID_RE = re.compile(r"^job_\d+_[0-9a-f]{6}$")
API_TOKEN = os.environ.get("STASH_API_TOKEN", "").strip()

jobs_lock = threading.Lock()
download_jobs = {}


def is_proxy_available(proxy_str: str) -> bool:
    if not proxy_str:
        return False
    try:
        parsed = urllib.parse.urlparse(proxy_str)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 40000
        with socket.create_connection((host, port), timeout=1.5):
            return True
    except Exception:
        return False


def get_ytdlp_cmd() -> list:
    which_cmd = shutil.which("yt-dlp")
    if which_cmd:
        return [which_cmd]
    return [sys.executable, "-m", "yt_dlp"]


# Prefer mp4-native codecs so "mp4" output really stays mp4:
# av01 (mp4) + m4a -> avc1 (mp4) + m4a -> any mp4 -> anything, merged into mp4.
MP4_FORMAT_PREFERENCE = (
    "bv*{cap}[vcodec^=av01]+ba[ext=m4a]"
    "/bv*{cap}[vcodec^=avc1]+ba[ext=m4a]"
    "/b{cap}[ext=mp4]"
    "/bv*{cap}+ba/b{cap}/b"
)


def build_video_format(height_cap=None) -> str:
    cap = f"[height<={height_cap}]" if height_cap else ""
    return MP4_FORMAT_PREFERENCE.format(cap=cap)


def _is_public_ip(ip_obj) -> bool:
    return bool(
        ip_obj.is_global
        and not ip_obj.is_private
        and not ip_obj.is_loopback
        and not ip_obj.is_link_local
        and not ip_obj.is_multicast
        and not ip_obj.is_reserved
        and not ip_obj.is_unspecified
    )


def validate_media_url(raw_url: str) -> str:
    if not isinstance(raw_url, str):
        raise ValueError("URL parameter is required")
    url = raw_url.strip()
    if not url or len(url) > MAX_URL_LENGTH:
        raise ValueError("Invalid URL length")
    if url.startswith("-") or any(ord(ch) <= 32 or ord(ch) == 127 for ch in url):
        raise ValueError("Invalid URL characters")

    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError("Only http and https URLs are allowed")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or host in ("localhost", "ip6-localhost") or host.endswith((".localhost", ".local", ".internal")):
        raise ValueError("Target host is not allowed")

    try:
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    except ValueError as exc:
        raise ValueError("Invalid port") from exc
    if not (1 <= port <= 65535):
        raise ValueError("Invalid port")

    try:
        ip_literal = ipaddress.ip_address(host)
    except ValueError:
        ip_literal = None

    if ip_literal is not None:
        if not _is_public_ip(ip_literal):
            raise ValueError("Private or non-routable IP addresses are not allowed")
        return url

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError("Target hostname could not be resolved") from exc

    if not infos:
        raise ValueError("Target hostname could not be resolved")

    for info in infos:
        addr_str = info[4][0].split("%", 1)[0]
        ip_obj = ipaddress.ip_address(addr_str)
        if not _is_public_ip(ip_obj):
            raise ValueError("Target resolves to a non-public IP address")

    return url


def cleanup_expired_jobs():
    while True:
        time.sleep(300)
        now = time.time()
        with jobs_lock:
            expired_ids = [
                jid for jid, job in download_jobs.items()
                if now - job.get("created_at", now) > MAX_JOB_AGE_SECONDS
            ]
            for jid in expired_ids:
                download_jobs.pop(jid, None)
                shutil.rmtree(DOWNLOADS_DIR / jid, ignore_errors=True)


class HardenedThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 32
    allow_reuse_address = True


class StashDownloaderHandler(BaseHTTPRequestHandler):
    warp_proxy = DEFAULT_WARP_PROXY
    timeout = 30

    def log_message(self, format, *args):
        sys.stdout.write("%s - - [%s] %s\n" % (self.address_string(), self.log_date_time_string(), format % args))
        sys.stdout.flush()

    def _set_cors_headers(self, status=200, content_type="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-API-Key")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()

    def _send_json(self, status: int, payload: dict):
        self._set_cors_headers(status)
        try:
            self.wfile.write(json.dumps(payload).encode("utf-8"))
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass

    def _check_auth(self, query_params=None) -> bool:
        if not API_TOKEN:
            return True
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer ") and hmac.compare_digest(auth[7:].strip(), API_TOKEN):
            return True
        x_key = self.headers.get("X-API-Key", "").strip()
        if x_key and hmac.compare_digest(x_key, API_TOKEN):
            return True
        if query_params:
            q_tok = (query_params.get("token") or [""])[0]
            if q_tok and hmac.compare_digest(q_tok, API_TOKEN):
                return True
        return False

    def _read_json_body(self) -> dict:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            raise ValueError("Missing Content-Length")
        try:
            content_length = int(raw_len)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length") from exc
        if content_length <= 0 or content_length > MAX_BODY_BYTES:
            raise ValueError("Request body size out of allowed range")
        body = self.rfile.read(content_length)
        if len(body) != content_length:
            raise ValueError("Incomplete request body")
        payload = json.loads(body.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("JSON object expected")
        return payload

    def do_OPTIONS(self):
        self._set_cors_headers(204)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if path in ["/health", "/api/health"]:
            proxy_active = is_proxy_available(self.warp_proxy)
            with jobs_lock:
                active_count = sum(1 for j in download_jobs.values() if j.get("status") == "downloading")
            self._send_json(200, {
                "status": "online",
                "service": "stash-vps-downloader",
                "version": "1.1.0",
                "warp_active": proxy_active,
                "active_jobs": active_count,
                "auth_required": bool(API_TOKEN),
            })
            return

        if not self._check_auth(query):
            self._send_json(401, {"error": "Unauthorized"})
            return

        if path.startswith("/api/progress/"):
            job_id = path[len("/api/progress/"):].strip()
            if not JOB_ID_RE.fullmatch(job_id):
                self._send_json(400, {"error": "Invalid job_id"})
                return
            with jobs_lock:
                job = download_jobs.get(job_id)
                snapshot = dict(job) if job else None

            if not snapshot:
                self._send_json(404, {"error": "Job not found", "status": "not_found"})
                return

            self._send_json(200, {
                "job_id": job_id,
                "status": snapshot["status"],
                "progress": snapshot.get("progress", 0),
                "speed": snapshot.get("speed", "0 MB/s"),
                "eta": snapshot.get("eta", "--:--"),
                "filename": snapshot.get("filename", ""),
                "filesize": snapshot.get("filesize", 0),
                "error": snapshot.get("error_msg", ""),
            })
            return

        if path.startswith("/api/stream/"):
            job_id = path[len("/api/stream/"):].strip()
            if not JOB_ID_RE.fullmatch(job_id):
                self._send_json(400, {"error": "Invalid job_id"})
                return
            with jobs_lock:
                job = download_jobs.get(job_id)
                file_path = job.get("file_path") if job else None
                raw_filename = (job.get("filename") if job else None) or ""

            if not file_path or not os.path.isfile(file_path):
                self._send_json(404, {"error": "File not found or expired"})
                return

            resolved = Path(file_path).resolve()
            if DOWNLOADS_DIR.resolve() not in resolved.parents:
                self._send_json(403, {"error": "Forbidden"})
                return

            file_size = resolved.stat().st_size
            raw_filename = raw_filename or resolved.name
            safe_filename = urllib.parse.quote(raw_filename.encode("utf-8"))
            ascii_filename = raw_filename.encode("ascii", "replace").decode("ascii").replace('"', "_")

            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", f'attachment; filename="{ascii_filename}"; filename*=UTF-8\'\'{safe_filename}')
            self.send_header("Content-Length", str(file_size))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()

            if self.command != "HEAD":
                try:
                    with open(resolved, "rb") as f:
                        shutil.copyfileobj(f, self.wfile, length=64 * 1024)
                except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                    pass
            return

        self._send_json(404, {"error": "Endpoint not found"})

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if not self._check_auth():
            self._send_json(401, {"error": "Unauthorized"})
            return

        if path == "/api/extract":
            try:
                payload = self._read_json_body()
                media_url = validate_media_url(payload.get("url", ""))
            except (ValueError, json.JSONDecodeError) as exc:
                self._send_json(400, {"error": str(exc)})
                return

            try:
                print(f"[EXTRACT] Querying metadata for: {media_url}", flush=True)
                cmd = get_ytdlp_cmd() + [
                    "--no-config",
                    "--no-playlist",
                    "--dump-single-json",
                    "--no-warnings",
                    "--skip-download",
                ]
                if self.warp_proxy:
                    cmd.extend(["--proxy", self.warp_proxy])
                cmd.extend(["--", media_url])

                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
                if proc.returncode != 0:
                    print(f"[EXTRACT FAILED] {proc.stderr.strip()}", flush=True)
                    self._send_json(502, {"error": "Failed to extract media metadata"})
                    return

                info = json.loads(proc.stdout)
                formats = []
                for f in info.get("formats", [])[:50]:
                    if f.get("vcodec") != "none" or f.get("acodec") != "none":
                        height = f.get("height") or 0
                        formats.append({
                            "format_id": f.get("format_id"),
                            "ext": f.get("ext"),
                            "resolution": f.get("resolution") or (f"{height}p" if height else "audio"),
                            "filesize": f.get("filesize") or f.get("filesize_approx") or 0,
                            "fps": f.get("fps"),
                            "vcodec": f.get("vcodec"),
                            "acodec": f.get("acodec"),
                        })

                dur_sec = info.get("duration") or 0
                if dur_sec:
                    hours = int(dur_sec // 3600)
                    mins = int((dur_sec % 3600) // 60)
                    secs = int(dur_sec % 60)
                    dur_str = f"{hours}:{mins:02d}:{secs:02d}" if hours > 0 else f"{mins}:{secs:02d}"
                else:
                    dur_str = "Live / Unknown"

                self._send_json(200, {
                    "status": "success",
                    "title": info.get("title") or "Media Stream",
                    "author": info.get("uploader") or info.get("channel") or info.get("extractor") or "Creator",
                    "platform": info.get("extractor_key") or "Web",
                    "duration": dur_str,
                    "thumbnail": info.get("thumbnail") or "",
                    "formats": formats,
                })
            except subprocess.TimeoutExpired:
                self._send_json(504, {"error": "Extraction timed out"})
            except Exception as exc:
                print(f"[EXTRACT ERROR] {exc}", flush=True)
                self._send_json(500, {"error": "Internal extraction error"})
            return

        if path == "/api/download":
            try:
                payload = self._read_json_body()
                media_url = validate_media_url(payload.get("url", ""))
                quality = str(payload.get("quality", "best")).strip().lower()
                if quality not in ALLOWED_QUALITIES:
                    quality = "best"
                is_audio = bool(payload.get("is_audio", False)) or quality in ("mp3", "m4a", "audio")
            except (ValueError, json.JSONDecodeError) as exc:
                self._send_json(400, {"error": str(exc)})
                return

            with jobs_lock:
                active = sum(1 for j in download_jobs.values() if j.get("status") == "downloading")
                if active >= MAX_CONCURRENT_JOBS:
                    self._send_json(429, {"error": "Server busy, too many active downloads. Try again shortly."})
                    return
                if len(download_jobs) >= MAX_STORED_JOBS:
                    oldest_id = min(download_jobs, key=lambda k: download_jobs[k].get("created_at", 0))
                    download_jobs.pop(oldest_id, None)
                    shutil.rmtree(DOWNLOADS_DIR / oldest_id, ignore_errors=True)

                DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
                job_id = f"job_{int(time.time() * 1000)}_{os.urandom(3).hex()}"
                download_jobs[job_id] = {
                    "job_id": job_id,
                    "url": media_url,
                    "status": "downloading",
                    "progress": 0.0,
                    "speed": "0 MB/s",
                    "eta": "--:--",
                    "filename": "",
                    "file_path": None,
                    "filesize": 0,
                    "error_msg": "",
                    "created_at": time.time(),
                }

            def run_download_worker(jid, target_url, target_quality, target_audio, proxy_url):
                job_out_dir = DOWNLOADS_DIR / jid
                job_out_dir.mkdir(parents=True, exist_ok=True)
                out_template = str(job_out_dir / "%(title).80B.%(ext)s")

                if target_audio:
                    format_args = ["-x", "--audio-format", "mp3", "--audio-quality", "0"]
                else:
                    height_cap = target_quality if target_quality in ("1080", "720", "480") else None
                    format_args = ["-f", build_video_format(height_cap), "--merge-output-format", "mp4"]

                cmd = get_ytdlp_cmd() + [
                    "--no-config",
                    "--no-playlist",
                    "--max-filesize", MAX_FILE_SIZE,
                    "--no-warnings",
                    "-o", out_template,
                    "--newline",
                    "--windows-filenames",
                ] + format_args
                if proxy_url:
                    cmd.extend(["--proxy", proxy_url])
                cmd.extend(["--", target_url])

                print(f"[DOWNLOAD WORKER] Job {jid} starting: {target_url} ({target_quality})", flush=True)
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                started_at = time.monotonic()
                timed_out = False
                recent_lines = []

                try:
                    while True:
                        if time.monotonic() - started_at > DOWNLOAD_TIMEOUT_SECONDS:
                            timed_out = True
                            proc.kill()
                            break
                        line = proc.stdout.readline()
                        if not line and proc.poll() is not None:
                            break
                        line_str = line.strip()
                        if not line_str:
                            continue
                        recent_lines.append(line_str)
                        if len(recent_lines) > 10:
                            recent_lines.pop(0)

                        if "[download]" in line_str and "%" in line_str:
                            parts = line_str.split()
                            for idx, part in enumerate(parts):
                                if "%" in part:
                                    try:
                                        pct = float(part.replace("%", ""))
                                        with jobs_lock:
                                            if jid in download_jobs:
                                                download_jobs[jid]["progress"] = pct
                                    except Exception:
                                        pass
                                if part == "at" and idx + 1 < len(parts):
                                    with jobs_lock:
                                        if jid in download_jobs:
                                            download_jobs[jid]["speed"] = parts[idx + 1]
                                if part == "ETA" and idx + 1 < len(parts):
                                    with jobs_lock:
                                        if jid in download_jobs:
                                            download_jobs[jid]["eta"] = parts[idx + 1]
                    proc.wait(timeout=10)
                except Exception as exc:
                    print(f"[DOWNLOAD WORKER ERROR] Job {jid}: {exc}", flush=True)
                    try:
                        proc.kill()
                    except Exception:
                        pass

                with jobs_lock:
                    if jid not in download_jobs:
                        return
                    if timed_out:
                        download_jobs[jid]["status"] = "error"
                        download_jobs[jid]["error_msg"] = "Download timed out"
                    elif proc.returncode == 0:
                        files = [p for p in job_out_dir.glob("*") if p.is_file()]
                        if files:
                            downloaded_file = max(files, key=os.path.getmtime)
                            download_jobs[jid]["status"] = "completed"
                            download_jobs[jid]["progress"] = 100.0
                            download_jobs[jid]["file_path"] = str(downloaded_file)
                            download_jobs[jid]["filename"] = downloaded_file.name
                            download_jobs[jid]["filesize"] = downloaded_file.stat().st_size
                            print(f"[DOWNLOAD SUCCESS] Job {jid} completed: {downloaded_file.name}", flush=True)
                        else:
                            download_jobs[jid]["status"] = "error"
                            download_jobs[jid]["error_msg"] = "No output file produced"
                    else:
                        last_error = ""
                        for line in reversed(recent_lines):
                            if "ERROR: " in line:
                                last_error = line.split("ERROR: ", 1)[1].strip()
                                break
                        download_jobs[jid]["status"] = "error"
                        download_jobs[jid]["error_msg"] = last_error or "Download failed (unsupported URL or size limit exceeded)"
                        print(f"[DOWNLOAD ERROR] Job {jid}: {' | '.join(recent_lines[-3:])}", flush=True)

            threading.Thread(
                target=run_download_worker,
                args=(job_id, media_url, quality, is_audio, self.warp_proxy),
                daemon=True,
            ).start()
            self._send_json(200, {"status": "started", "job_id": job_id})
            return

        self._send_json(404, {"error": "Endpoint not found"})


def main():
    parser = argparse.ArgumentParser(description="The Stash - VPS Media Downloader Service")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--proxy", default=DEFAULT_WARP_PROXY)
    parser.add_argument("--no-proxy", action="store_true")
    args = parser.parse_args()

    chosen_proxy = "" if args.no_proxy else args.proxy
    StashDownloaderHandler.warp_proxy = chosen_proxy
    DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)

    threading.Thread(target=cleanup_expired_jobs, daemon=True).start()
    server = HardenedThreadingHTTPServer((args.host, args.port), StashDownloaderHandler)
    print(f"stash-downloader 1.1.0 listening on {args.host}:{args.port} (proxy={bool(chosen_proxy)}, auth={bool(API_TOKEN)})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.server_close()


if __name__ == "__main__":
    main()
