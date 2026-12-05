#!/usr/bin/env python3
"""Pixel Slinger - local console + proxy for the fal.ai, BytePlus, Kling, QwenCloud,
Google Gemini, Bria and bfl.ai APIs.

Stdlib only. Serves the UI, hosts drag-dropped files so the providers' servers
can fetch them (via a cloudflared quick tunnel), proxies every API call so the
keys never reach the browser, and streams a full request/response log to the page.

Each provider has its own auth scheme, picked per request by hostname:
  fal.ai    queue.fal.run                     Authorization: Key FAL_KEY
  BytePlus  ark.ap-southeast.bytepluses.com   Authorization: Bearer BYTEPLUS_API_KEY
            (ModelArk is regional - ap-southeast-1 answers on this host alone)
  Kling AI  api-singapore.klingai.com         Authorization: Bearer KLINGAI_API_KEY
            (their open platform takes the api-key-kling-... string as a plain bearer
             token - there is no JWT to sign and no AccessKey/SecretKey pair to hold)
  QwenCloud dashscope-intl.aliyuncs.com       Authorization: Bearer QWENCLOUD_API_KEY
            (qwencloud.com is the international face of Alibaba's Model Studio - an
             sk-ws-... key from there answers on the DashScope-native /api/v1 routes)
"""
import atexit
import base64
import itertools
import json
import math
import mimetypes
import os
import queue
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PureWindowsPath

ROOT = Path(__file__).parent
UPLOADS = ROOT / "uploads"
VIDEO_REFERENCES = ROOT / "video_reference"
OUTPUTS = ROOT / "outputs"
PORT = int(os.environ.get("PORT", "8787"))
AEST = timezone(timedelta(hours=10), "AEST")
# Per-process secret injected into the served page and required on the local-only endpoints
# (/api/blob, /api/save). The old guard trusted the Host header, which a cross-origin page can
# make the browser send verbatim to 127.0.0.1 - so any site could drive those endpoints. A page
# from another origin cannot read our served HTML, so it never learns this token.
LOCAL_TOKEN = secrets.token_urlsafe(24)
MAX_UPLOAD = 200 * 1024 * 1024   # feature videos go to 200 MB on the Kling tabs
STATE = {"public_base": "", "tunnel": "off", "history": []}
PIDFILE = ROOT / ".server.pid"
_clients = []
_clients_lock = threading.Lock()
_tunnel_proc = None
_tunnel_stop = threading.Event()
_tunnel_lock = threading.Lock()
_tunnel_gen = 0


def stop_tunnel():
    """Kill the tunnel so it can't outlive the server and keep uploads/ public."""
    global _tunnel_proc
    _tunnel_stop.set()  # stop the ssh reconnect loop from respawning
    if _tunnel_proc and _tunnel_proc.poll() is None:
        _tunnel_proc.terminate()
        try:
            _tunnel_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _tunnel_proc.kill()
    _tunnel_proc = None
    PIDFILE.unlink(missing_ok=True)


def load_env(path=ROOT / ".env"):
    """Parse KEY=VALUE lines. Ignores blanks, # comments, and wrapping quotes."""
    env = {}
    if not path.exists():
        return env
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


# Reverse SSH tunnel to a VPS that serves uploads/ to the providers over HTTPS - this
# replaces the cloudflared quick tunnel, which Cloudflare blocks from some VPN egress IPs
# (e.g. Mullvad). Config comes from .env (machine-local) or the environment: with
# TUNNEL_SSH_HOST set, the server holds an `ssh -R` to the VPS and hands providers the
# https://<host> URL; left unset, it falls back to the cloudflared quick tunnel, so a
# checkout on a machine that can reach Cloudflare keeps working untouched.
def _tunnel_cfg(key, default=""):
    return (os.environ.get(key) or load_env().get(key, default)).strip()


TUNNEL_SSH_HOST = _tunnel_cfg("TUNNEL_SSH_HOST")
TUNNEL_SSH_USER = _tunnel_cfg("TUNNEL_SSH_USER", "tunnel")
TUNNEL_SSH_KEY = _tunnel_cfg("TUNNEL_SSH_KEY", str(Path.home() / ".ssh" / "vg_tunnel"))
TUNNEL_REMOTE_PORT = int(_tunnel_cfg("TUNNEL_REMOTE_PORT", "8080"))


def fal_key():
    return load_env().get("FAL_KEY", "").strip()


def ark_key():
    return load_env().get("BYTEPLUS_API_KEY", "").strip()


def kling_key():
    return load_env().get("KLINGAI_API_KEY", "").strip()


def qwen_key():
    return load_env().get("QWENCLOUD_API_KEY", "").strip()


def gemini_key():
    return load_env().get("GEMINI_API_KEY", "").strip()


def bria_key():
    return load_env().get("BRIA_API_KEY", "").strip()


def bfl_key():
    return load_env().get("BFL_API_KEY", "").strip()


def freeimage_key():
    return load_env().get("FREEIMAGE_API_KEY", "").strip()


# fal's queue also answers on fal.run for the sync path; both take the same header.
FAL_HOSTS = ("queue.fal.run", "fal.run")


ARK_HOST = "ark.ap-southeast.bytepluses.com"
# api.klingai.com answers too, but this account was issued in Singapore and task ids are
# regional - a task created on one host is not visible from the other.
KLING_HOST = "api-singapore.klingai.com"
# QwenCloud's own model pages name this host. The workspace-scoped
# {id}.ap-southeast-1.maas.aliyuncs.com hosts in Alibaba's docs are the Model Studio
# console's keys, not the sk-ws- ones qwencloud.com issues.
QWEN_HOST = "dashscope-intl.aliyuncs.com"
# Nano Banana (generateContent), Omni (Interactions API), the files polls and the
# auth-gated result downloads all live on this one host.
GEMINI_HOST = "generativelanguage.googleapis.com"
# Bria's v2 image-edit routes and the /v2/status poll, both api_token-authed on this host.
BRIA_HOST = "engine.prod.bria-api.com"
# Black Forest Labs. Submit on api.bfl.ai; the polling_url it returns may be the global host
# or a regional api.<region>.bfl.ai, so is_bfl matches any api* host under bfl.ai. (Result
# images are served from delivery.*.bfl.ai, which need no key and so stay out of this match.)


def _host(url):
    return urllib.parse.urlsplit(url).hostname or ""


def is_fal(url):
    return _host(url) in FAL_HOSTS


def is_ark(url):
    return _host(url) == ARK_HOST


def is_kling(url):
    return _host(url) == KLING_HOST


def is_qwen(url):
    return _host(url) == QWEN_HOST


def is_gemini(url):
    return _host(url) == GEMINI_HOST


def is_bria(url):
    return _host(url) == BRIA_HOST


def is_bfl(url):
    h = _host(url)
    return h.startswith("api") and h.endswith(".bfl.ai")


def download_headers(url):
    """Auth for fetching a result file. Only Gemini gates downloads behind the API key;
    every other provider hands back a public CDN URL that needs no header. The key only
    goes over https, so it is never sent in plaintext even if an http URL reaches here."""
    return ({"x-goog-api-key": gemini_key()}
            if is_gemini(url) and url.startswith("https://") else {})


def key_var(url):
    return ("FAL_KEY" if is_fal(url) else "BYTEPLUS_API_KEY" if is_ark(url)
            else "KLINGAI_API_KEY" if is_kling(url) else "QWENCLOUD_API_KEY" if is_qwen(url)
            else "GEMINI_API_KEY" if is_gemini(url) else "BRIA_API_KEY" if is_bria(url)
            else "BFL_API_KEY" if is_bfl(url) else None)


def auth_for(url):
    """(headers, key, name-of-the-secret-header) for whichever provider owns this URL."""
    if is_fal(url):
        key = fal_key()
        return {"Content-Type": "application/json", "Authorization": f"Key {key}"}, key, "Authorization"
    if is_ark(url):
        key = ark_key()
        return {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}, key, "Authorization"
    if is_kling(url):
        key = kling_key()
        return {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}, key, "Authorization"
    if is_qwen(url):
        key = qwen_key()
        return {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}, key, "Authorization"
    if is_gemini(url):
        key = gemini_key()
        return {"Content-Type": "application/json", "x-goog-api-key": key}, key, "x-goog-api-key"
    if is_bria(url):
        key = bria_key()
        return {"Content-Type": "application/json", "api_token": key}, key, "api_token"
    if is_bfl(url):
        key = bfl_key()
        return {"Content-Type": "application/json", "x-key": key}, key, "x-key"
    # Not a provider host: nothing is sent, so no key can leak to an arbitrary URL.
    return {}, "", None


def redact(s, key):
    return s.replace(key, key[:4] + "..." + key[-4:]) if key and len(key) > 8 else s


def log(kind, text, meta=None):
    ev = {
        "t": datetime.now(AEST).strftime("%H:%M:%S.%f")[:-3],
        "kind": kind,
        "text": text,
        "meta": meta or {},
    }
    with _clients_lock:
        dead = []
        for q in _clients:
            try:
                q.put_nowait(ev)
            except queue.Full:
                dead.append(q)
        for q in dead:
            _clients.remove(q)
    print(f"[{ev['t']}] {kind.upper():8} {text}", flush=True)
    # The terminal always gets full detail - the page's Bodies toggle only filters the page.
    m = ev["meta"]
    if m.get("headers"):
        print("  headers " + json.dumps(m["headers"]), flush=True)
    if m.get("body") is not None:
        b = m["body"]
        print(b if isinstance(b, str) else json.dumps(b, indent=2), flush=True)


# --- tunnel: reverse SSH to a VPS, or cloudflared fallback --------------------

TUNNEL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
TUNNEL_KNOWN_HOSTS = str(ROOT / ".ssh_known_hosts")


def start_tunnel(gen=None):
    """Open the public tunnel: reverse SSH to the VPS when configured, else cloudflared."""
    with _tunnel_lock:
        if gen is not None and gen != _tunnel_gen:
            return
        if gen is None:
            _tunnel_stop.clear()
            gen = _tunnel_gen
    if TUNNEL_SSH_HOST:
        start_ssh_tunnel(gen)
    else:
        start_cloudflared(gen)


def apply_upload_mode(mode):
    """Switch live between 'direct' (no tunnel) and 'tunnel' (cloudflared / SSH)."""
    global _tunnel_gen
    with _tunnel_lock:
        if mode == "direct":
            _tunnel_gen += 1
            stop_tunnel()
            PIDFILE.write_text(json.dumps({"server": os.getpid()}))
            STATE["public_base"] = ""
            STATE["tunnel"] = "direct"
            log("sys", "upload mode: direct (no tunnel)")
        else:
            if STATE["tunnel"] in ("up", "starting"):
                return
            _tunnel_gen += 1
            gen = _tunnel_gen
            _tunnel_stop.clear()
            STATE["public_base"] = ""
            STATE["tunnel"] = "starting"
            threading.Thread(target=start_tunnel, args=(gen,), daemon=True).start()


def start_ssh_tunnel(gen=None):
    """Hold an `ssh -R` to the VPS so it serves uploads/ over HTTPS, reconnecting on drop.

    IdentitiesOnly=yes is load-bearing: without it ssh offers other identities first, the
    VPS rejects them, and the connection resets before our key is ever tried."""
    exe = shutil.which("ssh")
    if not exe:
        STATE["tunnel"] = "missing"
        log("warn", "ssh not found - uploads will not be reachable by providers.")
        return
    if not Path(TUNNEL_SSH_KEY).exists():
        STATE["tunnel"] = "missing"
        log("warn", f"tunnel key not found at {TUNNEL_SSH_KEY} - uploads will not be reachable.")
        return
    base = f"https://{TUNNEL_SSH_HOST}"
    STATE["tunnel"] = "starting"
    log("sys", f"opening ssh tunnel to {TUNNEL_SSH_HOST} ...")
    atexit.register(stop_tunnel)

    def run():
        global _tunnel_proc
        backoff = 2
        while not _tunnel_stop.is_set() and (gen is None or gen == _tunnel_gen):
            proc = subprocess.Popen(
                [exe, "-i", TUNNEL_SSH_KEY,
                 "-o", "IdentitiesOnly=yes",
                 "-o", f"UserKnownHostsFile={TUNNEL_KNOWN_HOSTS}",
                 "-o", "StrictHostKeyChecking=accept-new",
                 "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3",
                 "-o", "ExitOnForwardFailure=yes", "-o", "BatchMode=yes",
                 "-N", "-T",
                 "-R", f"{TUNNEL_REMOTE_PORT}:127.0.0.1:{PORT}",
                 f"{TUNNEL_SSH_USER}@{TUNNEL_SSH_HOST}"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
            )
            with _tunnel_lock:
                if _tunnel_stop.is_set() or (gen is not None and gen != _tunnel_gen):
                    proc.terminate()
                    return
                _tunnel_proc = proc
                PIDFILE.write_text(json.dumps({"server": os.getpid(), "ssh": proc.pid}))

            def mark_up(p=proc):
                # ssh -N is silent on success; call it up once it survives a few seconds.
                if _tunnel_stop.wait(4) or p.poll() is not None:
                    return
                if gen is not None and gen != _tunnel_gen:
                    return
                STATE["public_base"], STATE["tunnel"] = base, "up"
                log("sys", f"tunnel up: {base}")
            threading.Thread(target=mark_up, daemon=True).start()

            started = time.time()
            out = [line.rstrip() for line in proc.stdout]
            proc.wait()
            if _tunnel_stop.is_set() or (gen is not None and gen != _tunnel_gen):
                break
            STATE["tunnel"], STATE["public_base"] = "down", ""
            if time.time() - started > 10:
                backoff = 2  # it was genuinely up for a while; this is a fresh drop
            tail = "; ".join(l for l in out[-3:] if l)
            log("warn", f"ssh tunnel dropped{(' - ' + tail) if tail else ''} - retrying in {backoff}s")
            _tunnel_stop.wait(backoff)
            backoff = min(backoff * 2, 30)

    threading.Thread(target=run, daemon=True).start()


def start_cloudflared(gen=None):
    exe = shutil.which("cloudflared")
    if not exe:
        STATE["tunnel"] = "missing"
        log("warn", "cloudflared not found - uploads will not be reachable by providers. "
                    "Run setup.bat, or: winget install --id Cloudflare.cloudflared")
        return
    STATE["tunnel"] = "starting"
    log("sys", "starting cloudflared quick tunnel...")
    global _tunnel_proc
    proc = subprocess.Popen(
        [exe, "tunnel", "--url", f"http://127.0.0.1:{PORT}", "--no-autoupdate"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", bufsize=1,
    )
    with _tunnel_lock:
        if _tunnel_stop.is_set() or (gen is not None and gen != _tunnel_gen):
            proc.terminate()
            return
        _tunnel_proc = proc
        # Windows does not kill children with the parent. An orphaned tunnel keeps serving
        # uploads/ to the internet after this process is gone, so record the pid for stop.bat
        # and tear it down on any clean exit.
        PIDFILE.write_text(json.dumps({"server": os.getpid(), "cloudflared": proc.pid}))
    atexit.register(stop_tunnel)

    def reader():
        seen = {}
        for line in proc.stdout:
            if gen is not None and gen != _tunnel_gen:
                return
            tunnel_line(line, seen)
        if _tunnel_proc is proc and not _tunnel_stop.is_set() and (gen is None or gen == _tunnel_gen):
            STATE["tunnel"] = "down"
            log("warn", "cloudflared exited")

    threading.Thread(target=reader, daemon=True).start()


def tunnel_line(line, seen):
    """One line of cloudflared output. The hostname is printed before any edge connection
    exists, and Cloudflare answers 530 for it until one registers - so the URL is only
    handed out once cloudflared says it is actually connected."""
    m = TUNNEL_RE.search(line)
    if m and "url" not in seen:
        seen["url"] = m.group(0)
    if "Registered tunnel connection" in line and "url" in seen and not STATE["public_base"]:
        STATE["public_base"] = seen["url"]
        STATE["tunnel"] = "up"
        log("sys", f"tunnel up: {seen['url']}")
    elif ("Failed to dial" in line or "Unable to establish connection" in line) \
            and not STATE["public_base"] and "warned" not in seen:
        seen["warned"] = True
        log("warn", "cloudflared cannot reach the Cloudflare edge (198.41.192.0/20, port 7844) - "
                    "a VPN or firewall is blocking it. Uploads are not reachable until it connects.")


def public_base():
    return STATE["public_base"] or f"http://127.0.0.1:{PORT}"


# A quick tunnel gets a brand new hostname every start, and a page left open across a
# server restart still holds upload URLs from the previous one - the file is still in
# uploads/, only the host is dead. Same for anything uploaded before the tunnel came up,
# which got a 127.0.0.1 URL no provider can reach.
STALE_FILES_RE = re.compile(
    r"https?://(?:[a-z0-9-]+\.trycloudflare\.com|127\.0\.0\.1:\d+|localhost:\d+)/files/")


def retarget_files(body):
    """Point every /files/ URL in an outbound body at the tunnel we have now."""
    if body is None or STATE["tunnel"] != "up":
        return body
    return json.loads(STALE_FILES_RE.sub(
        lambda m: f"{public_base()}/files/", json.dumps(body)))


def local_upload_file(url):
    """If url points at one of our local uploads/ files, return its Path; else None."""
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return None
    try:
        p = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    name = os.path.basename(p.path)
    if p.path.startswith("/files/") and name:
        path = UPLOADS / name
        if path.is_file():
            return path
    return None


def local_files_url(url):
    """Rewrite one of our own /files/ URLs to loopback. The page holds the public tunnel URL
    for a dropped file (that is what providers must fetch), but when *we* read it back - Gemini
    prep inlining bytes, a preview, a save - fetching the public host sends the request out
    through the tunnel and straight back to this server, which 502s whenever the tunnel is
    mid-reconnect. Loopback is both cheaper and immune to tunnel state.

    Scoped to files that actually sit in uploads/: provider CDNs serve results from their own
    /files/ paths too (fal.media is https://v3.fal.media/files/<slug>/<name>), so matching the
    path alone redirected every fal result to a loopback file that was never there and 404'd the
    save. The upload basename is uuid/token-prefixed, so a real provider file cannot collide."""
    path = local_upload_file(url)
    if path is not None:
        return f"http://127.0.0.1:{PORT}/files/{path.name}"
    return url


# --- direct upload mode: provider-native media transport (no tunnel) ----------
# Replaces local /files/<name> URLs in outbound /api/call bodies with whatever each provider
# accepts natively: inline base64 / data: URIs, DashScope temporary OSS (oss://), fal CDN v3
# (v3.fal.media), or optional freeimage.host fallback for URL-only image endpoints.

FAL_CDN_TOKEN_URL = "https://rest.alpha.fal.ai/storage/auth/token?storage_type=fal-cdn-v3"
FAL_MULTIPART_THRESHOLD = 100 * 1024 * 1024
FAL_MULTIPART_CHUNK = 10 * 1024 * 1024
FREEIMAGE_UPLOAD_URL = "https://freeimage.host/api/1/upload"
FREEIMAGE_API_PAGE = "https://freeimage.host/api"
_FREEIMAGE_KEY_RE = re.compile(
    r"API\s*Key.*?value=[\"']([0-9a-fA-F]{16,64})[\"']", re.IGNORECASE | re.DOTALL
)
QWEN_INLINE_MAX = 10 * 1024 * 1024
DIRECT_CACHE_TTL = 1800
FAL_DELETE_URL = "https://rest.fal.ai/storage/files/delete"
# Requested on every upload as a backstop. In a live test (06/12/2026) fal accepted this header
# on a direct REST upload but still served the file past its expiry, so the explicit delete in
# the fal CDN cleanup section is what actually removes inputs.
FAL_LIFECYCLE = json.dumps({"expiration_duration_seconds": 24 * 3600})

_fal_token_lock = threading.Lock()
_fal_token = {"key": "", "token": "", "token_type": "", "base_url": "", "expires": 0.0}
_direct_cache_lock = threading.Lock()
_direct_cache = {}  # (slot, fname, size, mtime_ns) -> (resolved_url, expires_ts)


def _sniff_mime(path, head=b""):
    """MIME type from filename, falling back to magic bytes for common media types."""
    mime = mimetypes.guess_type(path.name)[0]
    if mime:
        return mime
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return "video/mp4"
    return "application/octet-stream"


def _cache_get(slot, path):
    st = path.stat()
    ckey = (slot, path.name, st.st_size, st.st_mtime_ns)
    with _direct_cache_lock:
        hit = _direct_cache.get(ckey)
        if hit and hit[1] > time.time():
            return hit[0]
    return None


def _cache_put(slot, path, value):
    try:
        st = path.stat()
    except OSError:
        return value
    ckey = (slot, path.name, st.st_size, st.st_mtime_ns)
    with _direct_cache_lock:
        if len(_direct_cache) >= 256:
            now = time.time()
            for k in [k for k, v in _direct_cache.items() if v[1] <= now]:
                del _direct_cache[k]
            if len(_direct_cache) >= 256:
                _direct_cache.clear()
        _direct_cache[ckey] = (value, time.time() + DIRECT_CACHE_TTL)
    return value


def _data_uri(path, mime):
    raw = path.read_bytes()
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


def _raw_b64(path):
    return base64.b64encode(path.read_bytes()).decode("ascii")


class _AuthError(ValueError):
    """Provider auth failure (401/403) that must surface rather than fall back to a third party."""


def _fal_cdn_token(key, force=False):
    """Fetch or return a cached fal CDN v3 upload token (serialized to avoid thundering herd)."""
    with _fal_token_lock:
        if (not force and _fal_token["key"] == key and _fal_token["token"]
                and _fal_token["expires"] > time.time() + 60):
            return dict(_fal_token)
        req = urllib.request.Request(
            FAL_CDN_TOKEN_URL, data=b"{}", method="POST",
            headers={"Authorization": f"Key {key}", "Accept": "application/json",
                     "Content-Type": "application/json", "User-Agent": "pixel-slinger"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            detail = redact(e.read().decode("utf-8", "replace")[:300], key)
            cls = _AuthError if e.code in (401, 403) else ValueError
            raise cls(f"fal CDN auth failed (HTTP {e.code}): {detail}") from e
        except Exception as e:
            raise ValueError(f"fal CDN auth failed: {redact(str(e), key)}") from e
        token = data.get("token", "")
        base_url = (data.get("base_url") or "https://v3.fal.media").rstrip("/")
        token_type = data.get("token_type") or "Bearer"
        if not token:
            raise ValueError("fal CDN auth returned no token")
        exp_raw = str(data.get("expires_at") or "")
        try:
            exp = datetime.fromisoformat(exp_raw.replace("Z", "+00:00")).timestamp()
        except ValueError:
            exp = time.time() + 300
        info = {"key": key, "token": token, "token_type": token_type, "base_url": base_url, "expires": exp}
        _fal_token.update(info)
        return dict(info)


def _upload_fal_cdn(path, mime):
    """Upload a local file to fal's CDN v3 using FAL_KEY. Streams multipart chunks >100 MB."""
    key = fal_key()
    if not key:
        raise ValueError("FAL_KEY missing from .env")
    cached = _cache_get("fal", path)
    if cached and fal_reserve(cached):  # one being deleted is uploaded afresh instead
        return cached
    size = path.stat().st_size
    for attempt in range(2):
        tok = _fal_cdn_token(key, force=(attempt > 0))
        auth = f"{tok['token_type']} {tok['token']}"
        try:
            if size > FAL_MULTIPART_THRESHOLD:
                init_req = urllib.request.Request(
                    f"{tok['base_url']}/files/upload/multipart", data=b"", method="POST",
                    headers={"Authorization": auth, "Accept": "application/json",
                             "Content-Type": mime, "X-Fal-File-Name": path.name,
                             "X-Fal-Object-Lifecycle-Preference": FAL_LIFECYCLE,
                             "User-Agent": "pixel-slinger"},
                )
                with urllib.request.urlopen(init_req, timeout=60) as r:
                    init = json.loads(r.read().decode("utf-8", "replace"))
                access_url = init["access_url"]
                upload_id = init["uploadId"]
                parts = []
                with open(path, "rb") as fh:
                    idx = 1
                    while True:
                        chunk = fh.read(FAL_MULTIPART_CHUNK)
                        if not chunk:
                            break
                        preq = urllib.request.Request(
                            f"{access_url}/multipart/{upload_id}/{idx}", data=chunk, method="PUT",
                            headers={"Authorization": auth, "Content-Type": mime,
                                     "Accept-Encoding": "identity", "User-Agent": "pixel-slinger"},
                        )
                        with urllib.request.urlopen(preq, timeout=180) as pr:
                            pr.read()
                            parts.append({"partNumber": idx, "etag": pr.headers.get("etag", "")})
                        idx += 1
                creq = urllib.request.Request(
                    f"{access_url}/multipart/{upload_id}/complete",
                    data=json.dumps({"parts": parts}).encode(), method="POST",
                    headers={"Authorization": auth, "Content-Type": "application/json",
                             "User-Agent": "pixel-slinger"},
                )
                with urllib.request.urlopen(creq, timeout=60) as cr:
                    cr.read()
                url = access_url
            else:
                req = urllib.request.Request(
                    f"{tok['base_url']}/files/upload", data=path.read_bytes(), method="POST",
                    headers={"Authorization": auth, "Accept": "application/json",
                             "Content-Type": mime, "X-Fal-File-Name": path.name,
                             "X-Fal-Object-Lifecycle-Preference": FAL_LIFECYCLE,
                             "User-Agent": "pixel-slinger"},
                )
                with urllib.request.urlopen(req, timeout=180) as r:
                    res = json.loads(r.read().decode("utf-8", "replace"))
                url = res.get("access_url", "")
            if not url:
                raise ValueError("fal CDN upload returned no access_url")
            log("sys", f"uploaded {path.name} -> fal CDN")
            fal_track_upload(url)
            return _cache_put("fal", path, url)
        except urllib.error.HTTPError as e:
            if e.code == 401 and attempt == 0:
                continue
            detail = redact(redact(e.read().decode("utf-8", "replace")[:300], key), tok["token"])
            cls = _AuthError if e.code in (401, 403) else ValueError
            raise cls(f"fal CDN upload failed (HTTP {e.code}): {detail}") from e
        except Exception as e:
            msg = redact(redact(str(e), key), tok["token"])
            raise ValueError(f"fal CDN upload failed: {msg}") from e


def _multipart_body(fields, file_field, filename, mime, raw):
    """Build a multipart/form-data body using stdlib only. File part goes last (OSS requires it)."""
    boundary = f"----PixelSlinger{uuid.uuid4().hex}"
    chunks = []
    for k, v in fields:
        chunks.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
    safe_name = filename.replace('"', "_").replace("\r", "").replace("\n", "")
    chunks.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"{file_field}\"; "
        f"filename=\"{safe_name}\"\r\nContent-Type: {mime}\r\n\r\n".encode()
    )
    chunks.append(raw)
    chunks.append(f"\r\n--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _upload_dashscope_oss(path, mime, model):
    """Upload a local image or video to DashScope's temporary OSS storage (48h TTL)."""
    key = qwen_key()
    if not key:
        raise ValueError("QWENCLOUD_API_KEY missing from .env")
    model = str(model or "").strip()
    if not model:
        raise ValueError("QwenCloud OSS upload requires a model name in the request body")
    cached = _cache_get(("oss", model), path)
    if cached:
        return cached
    pol_url = f"https://{QWEN_HOST}/api/v1/uploads?action=getPolicy&model={urllib.parse.quote(model)}"
    req = urllib.request.Request(pol_url, headers={"Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            pol = (json.loads(r.read().decode("utf-8", "replace")) or {}).get("data") or {}
    except urllib.error.HTTPError as e:
        detail = redact(e.read().decode("utf-8", "replace")[:300], key)
        raise ValueError(f"QwenCloud upload policy failed (HTTP {e.code}): {detail}") from e
    except Exception as e:
        raise ValueError(f"QwenCloud upload policy failed: {redact(str(e), key)}") from e
    host, up_dir = pol.get("upload_host", ""), pol.get("upload_dir", "")
    ak, sig, policy_b64 = str(pol.get("oss_access_key_id", "")), str(pol.get("signature", "")), str(pol.get("policy", ""))
    missing = [k for k, v in (("upload_host", host), ("upload_dir", up_dir),
                              ("oss_access_key_id", ak), ("signature", sig), ("policy", policy_b64)) if not v]
    if missing:
        raise ValueError(f"QwenCloud upload policy missing required fields: {', '.join(missing)}")
    unique = f"{uuid.uuid4().hex[:8]}_{path.name}"
    obj_key = f"{str(up_dir).rstrip('/')}/{unique}"
    fields = [
        ("OSSAccessKeyId", ak),
        ("Signature", sig),
        ("policy", policy_b64),
        ("x-oss-object-acl", str(pol.get("x_oss_object_acl", "private"))),
        ("x-oss-forbid-overwrite", str(pol.get("x_oss_forbid_overwrite", "true")).lower()),
        ("key", obj_key),
        ("success_action_status", "200"),
    ]
    body, ctype = _multipart_body(fields, "file", unique, mime, path.read_bytes())
    up_req = urllib.request.Request(host, data=body, method="POST",
                                    headers={"Content-Type": ctype})
    try:
        with urllib.request.urlopen(up_req, timeout=180) as r:
            r.read()
    except urllib.error.HTTPError as e:
        detail = redact(redact(e.read().decode("utf-8", "replace")[:300], key), sig)
        raise ValueError(f"QwenCloud OSS upload failed (HTTP {e.code}): {detail}") from e
    except Exception as e:
        raise ValueError(f"QwenCloud OSS upload failed: {redact(redact(str(e), key), sig)}") from e
    oss_url = f"oss://{obj_key}"
    log("sys", f"uploaded {path.name} -> DashScope OSS")
    return _cache_put(("oss", model), path, oss_url)


def _save_env_key(name, value, path=None):
    """Set or uncomment NAME=value in .env atomically, preserving all other lines."""
    env_path = path or (ROOT / ".env")
    with _cfg_lock:
        text = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
        line_re = re.compile(rf"^(?:#\s*)?{re.escape(name)}\s*=.*$", re.MULTILINE)
        new_line = f"{name}={value}"
        if line_re.search(text):
            updated = line_re.sub(new_line, text, count=1)
        else:
            sep = "" if (not text or text.endswith("\n")) else "\n"
            updated = f"{text}{sep}{new_line}\n"
        tmp = env_path.with_name(env_path.name + ".tmp")
        tmp.write_bytes(updated.encode("utf-8"))
        os.replace(tmp, env_path)


def fetch_freeimage_key(env_path=None):
    """Fetch the public guest API key from freeimage.host/api once and save it to .env."""
    req = urllib.request.Request(FREEIMAGE_API_PAGE, headers={"User-Agent": "pixel-slinger"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            html = r.read().decode("utf-8", "replace")
    except Exception as e:
        raise ValueError(f"could not reach {FREEIMAGE_API_PAGE}: {e}") from e
    m = _FREEIMAGE_KEY_RE.search(html)
    if not m:
        raise ValueError(f"could not find API key on {FREEIMAGE_API_PAGE}")
    key = m.group(1).strip()
    _save_env_key("FREEIMAGE_API_KEY", key, env_path)
    log("sys", f"saved FREEIMAGE_API_KEY ({redact(key, key)}) to .env from {FREEIMAGE_API_PAGE}")
    return key


def _ensure_freeimage_key():
    key = freeimage_key()
    if key:
        return key
    try:
        return fetch_freeimage_key()
    except (OSError, ValueError) as e:
        log("warn", f"auto-fetch freeimage.host key failed: {e}")
        return ""


def _upload_freeimage(path, mime, key=None):
    """Upload a local image to freeimage.host using FREEIMAGE_API_KEY (images only)."""
    key = (key or freeimage_key()).strip()
    if not key:
        raise ValueError("FREEIMAGE_API_KEY missing from .env")
    if not mime.startswith("image/"):
        raise ValueError("freeimage.host supports images only")
    cached = _cache_get("freeimage", path)
    if cached:
        return cached
    form = urllib.parse.urlencode({
        "key": key,
        "action": "upload",
        "source": _raw_b64(path),
        "format": "json",
    }).encode("utf-8")
    req = urllib.request.Request(
        FREEIMAGE_UPLOAD_URL, data=form, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "pixel-slinger"},
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            res = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        detail = redact(e.read().decode("utf-8", "replace")[:300], key)
        raise ValueError(f"freeimage.host upload failed (HTTP {e.code}): {detail}") from e
    except Exception as e:
        raise ValueError(f"freeimage.host upload failed: {redact(str(e), key)}") from e
    url = ((res.get("image") or {}).get("url") or "").strip() if isinstance(res, dict) else ""
    if not url or res.get("status_code") != 200:
        detail = redact(str(res.get("status_txt") or res.get("error") or res)[:300], key)
        raise ValueError(f"freeimage.host upload failed: {detail}")
    log("sys", f"uploaded {path.name} -> freeimage.host")
    return _cache_put("freeimage", path, url)


def _upload_public_image_or_media(path, mime, label):
    """Host a local file on fal CDN (if FAL_KEY is set), falling back to freeimage.host for images
    when fal CDN has a transient/server error (never on 401/403 auth errors). If FREEIMAGE_API_KEY
    is not yet in .env, fetches the public guest key from freeimage.host/api once and saves it."""
    if fal_key():
        try:
            return _upload_fal_cdn(path, mime)
        except _AuthError:
            raise
        except ValueError as e:
            if mime.startswith("image/"):
                fi_key = _ensure_freeimage_key()
                if fi_key:
                    log("warn", f"fal CDN failed ({e}) - falling back to freeimage.host")
                    return _upload_freeimage(path, mime, key=fi_key)
            raise
    if mime.startswith("image/"):
        fi_key = _ensure_freeimage_key()
        if fi_key:
            return _upload_freeimage(path, mime, key=fi_key)
    need = ("FAL_KEY or FREEIMAGE_API_KEY (free key: https://freeimage.host/api)"
            if mime.startswith("image/") else "FAL_KEY")
    raise ValueError(
        f"{label} require a public URL in Direct mode. Add {need} to .env, "
        f"or switch Upload mode to Tunnel on the Configuration tab."
    )


# --- fal CDN cleanup: delete uploaded inputs once their jobs are over ---------
# Every fal CDN upload is recorded in .fal_uploads.json with the job ids that use it. While an
# /api/call is in flight, the uploads its body carries are reserved, so a sibling job finishing
# meanwhile cannot delete them, and an upload being deleted is never handed out from the cache.
# A job's inputs are deleted when /api/call sees it reach a terminal state, or at once when the
# provider definitively rejects the submit or answers synchronously. Anything a crash, closed
# tab or ambiguous submit left behind is swept by age. The record is a file so a restart does
# not forget what to delete.

FAL_UPLOADS_FILE = ROOT / ".fal_uploads.json"
FAL_ORPHAN_AGE = 6 * 3600     # an upload no job ever claimed
FAL_JOB_MAX_AGE = 24 * 3600   # an upload whose job never reported an end (matches FAL_LIFECYCLE)
# fal COMPLETED, Kling succeed/failed, BytePlus succeeded/failed/cancelled/expired,
# QwenCloud SUCCEEDED/FAILED/CANCELED/UNKNOWN.
TERMINAL_STATES = {"completed", "succeed", "succeeded", "success", "failed", "fail", "error",
                   "cancelled", "canceled", "expired", "unknown"}

_fal_files_lock = threading.Lock()
# url -> {"ts": upload time, "jobs": [job id, ...], "inflight": live calls, "deleting": bool};
# inflight and deleting are runtime-only and reset on load.
_fal_files = None
_fal_reserved = threading.local()  # .urls: uploads the current /api/call request reserved


def _fal_files_load():
    """The upload record (caller holds _fal_files_lock). A corrupt file is set aside, not lost."""
    global _fal_files
    if _fal_files is None:
        _fal_files = {}
        try:
            raw = json.loads(FAL_UPLOADS_FILE.read_text(encoding="utf-8"))
            for u, e in raw.items():
                _fal_files[u] = {"ts": float(e.get("ts", 0)), "inflight": 0, "deleting": False,
                                 "jobs": [str(j) for j in e.get("jobs", [])]}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, AttributeError, TypeError) as e:
            bad = FAL_UPLOADS_FILE.with_name(FAL_UPLOADS_FILE.name + ".corrupt")
            try:
                os.replace(FAL_UPLOADS_FILE, bad)
            except OSError:
                pass
            log("warn", f"{FAL_UPLOADS_FILE.name} unreadable ({e}); moved to {bad.name}, "
                        "its fal CDN files will expire on fal's side or need deleting by hand")
            _fal_files = {}
    return _fal_files


def _fal_files_save():
    """Write the record atomically (caller holds _fal_files_lock)."""
    tmp = FAL_UPLOADS_FILE.with_name(FAL_UPLOADS_FILE.name + ".tmp")
    try:
        tmp.write_text(json.dumps({u: {"ts": e["ts"], "jobs": e["jobs"]}
                                   for u, e in _fal_files.items()}), encoding="utf-8")
        os.replace(tmp, FAL_UPLOADS_FILE)
    except OSError as e:
        log("warn", f"{FAL_UPLOADS_FILE.name} not written: {e}")


def _cache_forget(url):
    """Drop a resolved URL from the direct cache so a re-run uploads afresh, not a dead link."""
    with _direct_cache_lock:
        for k in [k for k, v in _direct_cache.items() if v[0] == url]:
            del _direct_cache[k]


def _fal_delete(url, key):
    """Delete one file from fal's CDN. True when it is gone (a 404 counts)."""
    req = urllib.request.Request(
        FAL_DELETE_URL, data=json.dumps({"file_url": url}).encode(), method="POST",
        headers={"Authorization": f"Key {key}", "Content-Type": "application/json",
                 "User-Agent": "pixel-slinger"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            r.read()
        return True
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return True
        log("warn", f"fal CDN delete failed (HTTP {e.code}); the age sweep retries it")
    except Exception as e:
        log("warn", f"fal CDN delete failed: {redact(str(e), key)}; the age sweep retries it")
    return False


def fal_reserve(url):
    """Claim a cached or fresh upload for the current /api/call. False if it is being deleted
    (or was), in which case the caller uploads afresh. Outside a request this is a no-op."""
    with _fal_files_lock:
        e = _fal_files_load().get(url)
        if e is None or e["deleting"]:
            return False
        urls = getattr(_fal_reserved, "urls", None)
        if urls is not None:
            e["inflight"] += 1
            urls.append(url)
    return True


def _fal_release(urls, force=False):
    """Delete the given uploads off-thread. Without force, only those no live job or in-flight
    call still holds. Each is claimed under the lock first, so it is deleted once."""
    with _fal_files_lock:
        files = _fal_files_load()
        claimed = []
        for u in dict.fromkeys(urls):
            e = files.get(u)
            if e and not e["deleting"] and not e["inflight"] and (force or not e["jobs"]):
                e["deleting"] = True
                claimed.append(u)
    if not claimed:
        return
    for u in claimed:
        _cache_forget(u)

    def run():
        key = fal_key()
        gone = [u for u in claimed if key and _fal_delete(u, key)]
        if not key:
            log("warn", "FAL_KEY missing - fal CDN inputs not deleted")
        with _fal_files_lock:
            files = _fal_files_load()
            for u in claimed:
                if u in gone:
                    files.pop(u, None)
                elif u in files:
                    files[u]["deleting"] = False  # left for the age sweep to retry
            _fal_files_save()
        if gone:
            log("sys", f"deleted {len(gone)} input file(s) from fal CDN")
    threading.Thread(target=run, daemon=True).start()


def fal_sweep_orphans():
    """Delete uploads no job claimed within FAL_ORPHAN_AGE, and any older than FAL_JOB_MAX_AGE
    whatever jobs they still name (a job that never reported an end)."""
    now = time.time()
    with _fal_files_lock:
        old = [u for u, e in _fal_files_load().items()
               if now - e["ts"] > (FAL_JOB_MAX_AGE if e["jobs"] else FAL_ORPHAN_AGE)]
    _fal_release(old, force=True)


def fal_track_upload(url):
    with _fal_files_lock:
        # setdefault: should fal ever hand back a URL it already gave us, keep its job links
        _fal_files_load().setdefault(url, {"ts": time.time(), "jobs": [], "inflight": 0,
                                           "deleting": False})
        _fal_files_save()
    fal_reserve(url)
    fal_sweep_orphans()


def fal_call_begin():
    _fal_reserved.urls = []


def fal_call_end(job_id=None, release=False):
    """Hand this request's reservations over: to job_id if the provider took the job; released
    for deletion if release (a definitive rejection or a synchronous answer); otherwise kept
    for the age sweep, since an ambiguous failure may still have started a job."""
    urls, _fal_reserved.urls = getattr(_fal_reserved, "urls", None) or [], None
    if not urls:
        return
    with _fal_files_lock:
        files = _fal_files_load()
        for u in urls:
            e = files.get(u)
            if e is None:
                continue
            e["inflight"] = max(0, e["inflight"] - 1)
            if job_id and str(job_id) not in e["jobs"]:
                e["jobs"].append(str(job_id))
        if job_id:
            _fal_files_save()
    if release:
        _fal_release(urls)


def fal_job_finished(job_id):
    """A job reached a terminal state: release the uploads no other live job still needs."""
    job_id = str(job_id)
    with _fal_files_lock:
        files = _fal_files_load()
        mine = [u for u, e in files.items() if job_id in e["jobs"]]
        for u in mine:
            files[u]["jobs"].remove(job_id)
        if mine:
            _fal_files_save()
    _fal_release(mine)
    fal_sweep_orphans()  # also retries earlier failed deletes once they are old enough


def job_payload(j):
    """The nested task object: Kling's data{} on submit or its one-item data[] on a
    /tasks?task_ids= poll, QwenCloud's output{}. None when there is no such object."""
    if not isinstance(j, dict):
        return None
    d = j.get("data") or j.get("output")
    if isinstance(d, list) and len(d) == 1:
        d = d[0]
    return d if isinstance(d, dict) else None


def job_terminal(j):
    """True when a provider status payload says the job is over, whichever way it went."""
    if not isinstance(j, dict):
        return False
    d = job_payload(j)
    for src in (j, d or {}):
        for k in ("status", "task_status"):
            v = src.get(k)
            if isinstance(v, str) and v.lower() in TERMINAL_STATES:
                return True
    return False


def prepare_call_media(url, body, extra_headers=None):
    """Prepare outbound body and headers for local /files/ URLs.
    In Tunnel mode, re-point stale tunnel hostnames via retarget_files().
    In Direct mode, resolve each local upload using the target provider's native transport."""
    headers = dict(extra_headers or {})
    if body is None:
        return body, headers
    if upload_mode() != "direct":
        return retarget_files(body), headers
    # If the host is unknown or its API key is missing, skip media uploads and let call_api report it.
    if not auth_for(url)[1]:
        return body, headers

    qwen_video = is_qwen(url) and "/video-synthesis" in urllib.parse.urlsplit(url).path
    bria_v1 = is_bria(url) and urllib.parse.urlsplit(url).path.startswith("/v1/")
    model = body.get("model", "") if isinstance(body, dict) else ""

    def resolve_file(path):
        with open(path, "rb") as f:
            head = f.read(16)
        mime = _sniff_mime(path, head)
        is_img = mime.startswith("image/")
        if is_gemini(url):
            return _data_uri(path, mime)
        if is_kling(url):
            return _data_uri(path, mime) if is_img else _upload_public_image_or_media(path, mime, "Kling video/audio inputs")
        if is_ark(url):
            return _data_uri(path, mime) if is_img else _upload_public_image_or_media(path, mime, "BytePlus video/audio inputs")
        if is_qwen(url):
            if is_img and not qwen_video and path.stat().st_size <= QWEN_INLINE_MAX:
                return _data_uri(path, mime)
            headers["X-DashScope-OssResourceResolve"] = "enable"
            return _upload_dashscope_oss(path, mime, model)
        if is_fal(url):
            return _upload_public_image_or_media(path, mime, "fal.ai inputs")
        if is_bfl(url):
            return _raw_b64(path)
        if is_bria(url):
            return _upload_public_image_or_media(path, mime, "Bria v1 inputs") if bria_v1 else _raw_b64(path)
        return None

    def walk(node):
        if isinstance(node, dict):
            return {k: walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(v) for v in node]
        if isinstance(node, str):
            path = local_upload_file(node)
            if path is not None:
                replaced = resolve_file(path)
                if replaced is not None:
                    return replaced
        return node

    return walk(body), headers


# --- outbound API call --------------------------------------------------------

def call_api(method, url, body, extra_headers=None):
    headers, key, secret_hdr = auth_for(url)
    if not key:
        var = key_var(url)
        why = f"{var} missing from .env" if var else f"{_host(url)} is not a known provider"
        log("err", f"{method} {url} aborted - {why}")
        return {"ok": False, "status": 0, "error": why}
    headers.update(extra_headers or {})
    payload = json.dumps(body).encode() if body is not None else None

    # The per-call request/response dump used to go to the console on every submit and every
    # poll. It is gone now: a successful call logs nothing (the page shows "request submitted"
    # and its own live status), and only a failure is logged - with the full error body.
    started = time.time()
    req = urllib.request.Request(url, data=payload, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=240) as r:
            raw, status = r.read().decode("utf-8", "replace"), r.status
            resp_headers = dict(r.headers)
    except urllib.error.HTTPError as e:
        raw, status = e.read().decode("utf-8", "replace"), e.code
        resp_headers = dict(e.headers)
    except Exception as e:
        ms = int((time.time() - started) * 1000)
        log("err", f"{method} {url} -> transport error after {ms}ms: {e}")
        return {"ok": False, "status": 0, "error": str(e), "ms": ms}

    ms = int((time.time() - started) * 1000)
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = None
    if status >= 400:
        log("err", f"{status} {method} {url} ({ms}ms)",
            {"headers": resp_headers, "body": parsed if parsed is not None else raw})
    return {"ok": status < 400, "status": status, "ms": ms,
            "json": parsed, "text": raw[:20000], "headers": resp_headers}


# --- post-save script chain ---------------------------------------------------

VIDEO_EXTS = {".mp4", ".webm", ".mov", ".mkv", ".avi"}


IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff"}
MAX_POSTGEN = 3          # script slots per saved file, video or image
MAX_SCRIPTS = 8          # scripts on offer per category, in config.json
VID_PREFIX, IMG_PREFIX = "POSTVIDGEN", "POSTIMGGEN"
FACE_SCRIPT = "compare_faces"
FACE_TIMEOUT = 600       # seconds; a stalled comparison fails the check instead of hanging


def reference_video(name):
    if not isinstance(name, str) or not re.fullmatch(r"[0-9]+\.[A-Za-z0-9]+", name):
        return None
    path = VIDEO_REFERENCES / name
    if (path.suffix.lower() not in VIDEO_EXTS or not path.is_file()
            or path.resolve().parent != VIDEO_REFERENCES.resolve()):
        return None
    return path


def media_kind(path):
    """(script key prefix, extensions to look for downstream) for a saved file, or (None, None)
    if it is neither video nor image. Videos and images have separate script lists so a
    video filter is never handed a still, or the other way round.
    """
    ext = Path(path).suffix.lower()
    if ext in VIDEO_EXTS:
        return VID_PREFIX, VIDEO_EXTS
    if ext in IMAGE_EXTS:
        return IMG_PREFIX, IMAGE_EXTS
    return None, None


def _argv(cmd):
    """Split a command line. posix=False keeps Windows backslashes intact, but it also
    keeps the quotes, so strip those off each token. A bare path to an existing file is
    taken whole, so one with spaces works without quotes."""
    cmd = cmd.strip()
    if Path(cmd).is_file():
        return [cmd]
    return [t.strip("\"'") for t in shlex.split(cmd, posix=False) if t]


def postgen_scripts(prefix):
    """The scripts config.json holds for one category, in slot order. The label is the
    command's own filename, so there is no second name to keep in sync. An unreadable
    config.json offers none; /api/config reports why."""
    try:
        scripts = read_config()["scripts"]
    except (OSError, ValueError):
        return []
    return [{"key": key, "label": PureWindowsPath(_argv(cmd)[0]).stem, "cmd": cmd}
            for key, cmd in scripts.items() if key.startswith(prefix + "_")]


def face_verdict(output):
    verdicts = re.findall(
        r"^Estimated Toolpie-style score: \d+(?:\.\d+)?/100 - "
        r"(likely same person|unlikely same person)(?: \(extrapolated\))?\s*$",
        output, re.MULTILINE)
    return verdicts[0] == "likely same person" if len(verdicts) == 1 else None


def compare_faces(cmd, source, output):
    exe = Path(_argv(cmd)[0]).resolve()
    log("sys", f"{FACE_SCRIPT} <- {source} | {output}", {"postgen": True})
    # Expand quoted paths once in cmd.exe, not as literal shell syntax. Delayed
    # expansion is off so paths containing ! (or % or &) survive intact.
    argv = [str(exe), str(source), str(output)]
    opts = {}
    if os.name == "nt":
        shell = os.environ.get("ComSpec", r"C:\Windows\System32\cmd.exe")
        argv = f'"{shell}" /d /v:off /s /c ""%FACE_BATCH%" "%FACE_SOURCE%" "%FACE_OUTPUT%""'
        opts = {"executable": shell, "env": dict(os.environ, FACE_BATCH=str(exe),
                FACE_SOURCE=str(source), FACE_OUTPUT=str(output))}
    p = subprocess.run(argv, cwd=str(exe.parent), stdin=subprocess.DEVNULL,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                       encoding="utf-8", errors="replace", timeout=FACE_TIMEOUT, **opts)
    for line in p.stdout.splitlines():
        if line:
            log("out", f"[{FACE_SCRIPT}] {line}", {"bodyOnly": True, "postgen": True})
    if p.returncode:
        log("err", f"{FACE_SCRIPT} exited {p.returncode}", {"postgen": True})
        return None
    return face_verdict(p.stdout)


def download_media(url):
    inline = re.fullmatch(r"data:(image/(?:png|jpeg|webp));base64,([A-Za-z0-9+/=]+)", url)
    if inline:
        return base64.b64decode(inline[2], validate=True), inline[1]
    if not url.startswith(("http://", "https://")):
        raise ValueError("expected an image URL")
    url = local_files_url(url)
    req = urllib.request.Request(url, headers=download_headers(url))
    with urllib.request.urlopen(req, timeout=180) as r:
        return r.read(), r.headers.get_content_type()


def save_media(dest, blob):
    # Reserve the name atomically so concurrent saves cannot overwrite each other.
    candidate = dest
    n = 2
    while True:
        try:
            f = candidate.open("xb")
            break
        except FileExistsError:
            candidate = dest.with_name(f"{dest.stem}_{n}{dest.suffix}")
            n += 1
    try:
        with f:
            f.write(blob)
    except OSError:
        candidate.unlink(missing_ok=True)
        raise
    log("sys", f"saved -> {candidate}")
    return candidate


def run_script(cmd, path):
    """Run one post-gen command to completion with the video as its argument.

    cwd is the command's own folder - these scripts activate a relative venv - and
    stdin=DEVNULL so a trailing `pause` gets EOF instead of waiting on a keypress that
    will never come. The path is appended as the last argument, or substituted for {}
    if the command names a place for it.

    Output is streamed line by line: always to the terminal, and to the page as bodyOnly
    lines so the console only carries it when Bodies is on.
    """
    argv = _argv(cmd)
    exe, rest = Path(argv[0]), argv[1:]
    args = ([a.replace("{}", str(path)) for a in rest] if any("{}" in a for a in rest)
            else rest + [str(path)])
    log("sys", f"{exe.stem} <- {path}", {"postgen": True})
    p = subprocess.Popen([str(exe), *args], cwd=str(exe.parent),
                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True,
                         encoding="utf-8", errors="replace", bufsize=1)
    for line in p.stdout:
        line = line.rstrip()
        if line:
            log("out", f"[{exe.stem}] {line}", {"bodyOnly": True, "postgen": True})
    rc = p.wait()
    if rc:
        log("err", f"{exe.stem} exited {rc}", {"postgen": True})
        return False
    log("sys", f"{exe.stem} done", {"postgen": True})
    return True


def chain_output(path, before, exts):
    """What the next script in the chain gets: the newest file of the same kind this one
    wrote beside the input, or the same file if it wrote none in place.

    ponytail: newest-new-file heuristic. The scripts share no output-naming convention
    (rPPG writes <stem>_dm<n>.mp4, others write their own), so there is nothing to key
    on. If a script ever writes several videos at once, give config.json a per-script output
    pattern instead.
    """
    new = [f for f in path.parent.iterdir()
           if f.is_file() and f not in before and f.suffix.lower() in exts]
    return max(new, key=lambda f: f.stat().st_mtime) if new else path


def postprocess(path, keys, chain=False):
    """Run the picked scripts in the picked order. chain=False (the default) hands every
    one the original saved file; chain=True hands each what the one before produced.

    Which list a key may name is decided by the saved file itself, so a stale pick from
    the page can never run a video script on an image.

    Strictly sequential either way: these encoders open their output file as soon as
    encoding starts, so the file existing means nothing - only the process exiting means
    the output is finished. In chain mode a failure stops the run rather than feeding
    the next script a half-written file; run individually, the others still get their go.
    """
    prefix, exts = media_kind(path)
    if not prefix:
        log("warn", f"{path.name} is neither video nor image - no post-gen script run",
            {"postgen": True})
        return
    scripts = {s["key"]: s for s in postgen_scripts(prefix)}
    for key in list(keys)[:MAX_POSTGEN]:
        spec = scripts.get(key)
        if not spec:
            log("warn", f"post-gen script {key} is not defined in config.json - skipping",
                {"postgen": True})
            continue
        if spec["label"].lower() == FACE_SCRIPT:
            continue  # only the image generation gate has a source image and a retry loop
        before = set(path.parent.iterdir())
        ok = run_script(spec["cmd"], path)
        if not chain:
            continue
        if not ok:
            log("err", f"{spec['label']} failed - stopping the post-gen chain",
                {"postgen": True})
            return
        path = chain_output(path, before, exts)


PG_LIVE = set()   # ids of post-gen runs still going; /api/config publishes it


def start_postprocess(path, keys, chain):
    """Run postprocess off-thread and return its id. Whatever happens - every script run,
    a chain stopped early, an exception - the run ends with one pgEnd event, so the page
    can keep a provider badge blue until each of its post-gen runs has finished. The event
    is only the fast path: PG_LIVE in /api/config lets a page that missed it (dropped
    stream, server restart) clear the badge on its next poll. Random ids, so a restarted
    server never hands out an id an open page still holds."""
    pg = "pg" + secrets.token_hex(6)
    PG_LIVE.add(pg)

    def run():
        try:
            postprocess(path, keys, chain)
        finally:
            PG_LIVE.discard(pg)
            log("sys", f"post-gen finished for {Path(path).name}", {"postgen": True, "pgEnd": pg})

    threading.Thread(target=run, daemon=True).start()
    return pg


# --- the page -----------------------------------------------------------------

# --- user config: saved prompts, default prompts, post-gen profiles ---------------
# One JSON file next to server.py, gitignored and created on the first save. Every write
# is a single keyed operation applied under a lock, so two open tabs cannot overwrite each
# other's prompts with a stale whole-file copy. A file that will not parse is never
# overwritten: every read and write refuses until it is fixed or moved aside.
USER_CONFIG = ROOT / "user_config.json"
CONFIG_BACKUPS = ROOT / "config_backups"
_cfg_lock = threading.RLock()
CFG_SECTIONS = ("prompts", "defaultPrompts", "postgenProfiles")


def read_user_config(path=None):
    path = path or USER_CONFIG
    if not path.exists():
        cfg = {}
    else:
        cfg = json.loads(path.read_text(encoding="utf-8"))  # raises on a corrupt file
        if not isinstance(cfg, dict):
            raise ValueError(f"{path.name} is not a JSON object")
    cfg.setdefault("version", 1)
    for s in CFG_SECTIONS:
        if not isinstance(cfg.setdefault(s, {}), dict):
            raise ValueError(f"{path.name}: '{s}' is not an object")
    for svc, lst in cfg["prompts"].items():
        if not isinstance(lst, list) or not all(_valid_prompt(x) for x in lst):
            raise ValueError(f"{path.name}: prompts for '{svc}' are malformed")
    for svc, pid in cfg["defaultPrompts"].items():
        if not _valid_id(pid):
            raise ValueError(f"{path.name}: default prompt for '{svc}' is not an id")
    for svc, prof in cfg["postgenProfiles"].items():
        if not _valid_profile(prof):
            raise ValueError(f"{path.name}: post-gen profile for '{svc}' is malformed")
    return cfg


def write_user_config(cfg, path=None):
    """Write via a temp file and an atomic replace, keeping the previous file as .bak."""
    path = path or USER_CONFIG
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(cfg, indent=2, ensure_ascii=False))
        f.flush()
        os.fsync(f.fileno())
    if path.exists():
        shutil.copy2(path, path.with_name(path.name + ".bak"))
    os.replace(tmp, path)


def _valid_id(i):
    # A JS-safe integer: the page compares ids as Numbers, so larger ones would collide there.
    return isinstance(i, int) and not isinstance(i, bool) and abs(i) <= 2**53 - 1


def _valid_prompt(p):
    # params (the tab's settings) is optional - older records have none - and flat: a
    # setting is a string, number or true/false, never a nested value.
    params = p.get("params", {}) if isinstance(p, dict) else None
    # NaN / Infinity parse in Python but not in the browser, so one would break the page's load.
    return (isinstance(p, dict) and _valid_id(p.get("id"))
            and isinstance(p.get("title"), str) and isinstance(p.get("body"), str)
            and isinstance(params, dict)
            and all(isinstance(v, (str, int, bool)) or (isinstance(v, float) and math.isfinite(v))
                    for v in params.values()))


def _valid_profile(prof):
    return (isinstance(prof, dict) and isinstance(prof.get("chain"), bool)
            and isinstance(prof.get("scripts"), list) and len(prof["scripts"]) <= MAX_POSTGEN
            and all(isinstance(k, str) for k in prof["scripts"]))


def apply_config_op(cfg, data):
    """Apply one page operation to cfg in place. Raises ValueError on a malformed op."""
    op, svc = data.get("op"), data.get("svc")
    if not isinstance(svc, str) or not svc:
        raise ValueError("svc must be a model id")
    if op in ("prompt-add", "prompt-put"):        # create a new record / replace an existing one
        p = data.get("prompt")
        if not _valid_prompt(p):
            raise ValueError("prompt needs an integer id, a title and a body")
        lst = [x for x in cfg["prompts"].get(svc, []) if x.get("id") != p["id"]]
        exists = len(lst) != len(cfg["prompts"].get(svc, []))
        if op == "prompt-add" and exists:
            raise ValueError("another prompt was just saved with the same id - reload and save again")
        if op == "prompt-put" and not exists:
            raise ValueError("that prompt no longer exists (deleted in another tab?) - reload the page")
        cfg["prompts"][svc] = [p] + lst
    elif op == "prompt-del":
        pid = data.get("id")
        cfg["prompts"][svc] = [x for x in cfg["prompts"].get(svc, []) if x.get("id") != pid]
        if cfg["defaultPrompts"].get(svc) == pid:
            del cfg["defaultPrompts"][svc]
    elif op == "default":
        pid = data.get("id")
        if pid is None:
            cfg["defaultPrompts"].pop(svc, None)
        elif _valid_id(pid) and any(x.get("id") == pid for x in cfg["prompts"].get(svc, [])):
            cfg["defaultPrompts"][svc] = pid
        else:
            raise ValueError("default must name a saved prompt of this model")
    elif op == "profile":
        prof = data.get("profile")
        if prof is None:
            cfg["postgenProfiles"].pop(svc, None)
        elif _valid_profile(prof):
            cfg["postgenProfiles"][svc] = {"scripts": prof["scripts"], "chain": prof["chain"]}
        else:
            raise ValueError(f"profile needs up to {MAX_POSTGEN} script keys and a chain flag")
    else:
        raise ValueError(f"unknown config op {op!r}")


def merge_browser_prompts(cfg, items):
    """Fold one browser's localStorage prompt lists into cfg. Lossless by construction:
    an id not yet stored is added, an identical record is skipped, and a different record
    under an id already taken is kept as a separate copy with a fresh id - nothing in cfg
    or in the browser data is ever dropped. Returns (incoming records, unparsed svc ids)."""
    incoming, unparsed = [], []
    for svc, raw in items.items():
        try:
            lst = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            lst = None
        if not isinstance(lst, list):
            unparsed.append(svc)
            continue
        stored = cfg["prompts"].setdefault(svc, [])
        # A clash's copy needs an id clear of the stored ones and of this list's own.
        ids = [x.get("id") for x in stored + lst if isinstance(x, dict)]
        next_id = max([i for i in ids if isinstance(i, int)] + [0]) + 1
        for p in lst:
            if not _valid_prompt(p):
                unparsed.append(svc)
                continue
            incoming.append((svc, p))
            same = next((x for x in stored if x.get("id") == p["id"]), None)
            if same == p:
                continue
            if same is not None:
                p = dict(p, title=p["title"] + " (browser copy)")
                if any(dict(x, id=None) == dict(p, id=None) for x in stored):
                    continue                      # this copy was made on an earlier run
                p["id"] = next_id
                next_id += 1
            stored.append(p)
    return incoming, sorted(set(unparsed))


def migrate_browser_prompts(origin, items, path=None, backups=None):
    """Back up the browser's raw prompt data, merge it into the config, then re-read the
    file and confirm every incoming prompt is there. Raises if any step fails - the page
    keeps its browser copy and retries on its next load."""
    path, backups = path or USER_CONFIG, backups or CONFIG_BACKUPS
    stamp = datetime.now(AEST).strftime("%Y%m%d-%H%M%S")
    tag = re.sub(r"[^A-Za-z0-9.-]+", "_", str(origin))[:60] or "unknown"
    backups.mkdir(exist_ok=True)
    uid = uuid.uuid4().hex[:8]
    backup = backups / f"browser-prompts-{tag}-{stamp}-{uid}.json"
    with open(backup, "x", encoding="utf-8") as f:
        json.dump({"origin": origin, "items": items}, f, indent=2, ensure_ascii=False)
    with _cfg_lock:
        cfg = read_user_config(path)
        if path.exists():
            with open(backups / f"user_config-before-migration-{stamp}-{uid}.json", "xb") as f:
                f.write(path.read_bytes())
        incoming, unparsed = merge_browser_prompts(cfg, items)
        write_user_config(cfg, path)
        stored = read_user_config(path)["prompts"]
    strip = lambda p: {k: v for k, v in p.items() if k not in ("id", "title")}
    missing = [p["title"] for svc, p in incoming
               if not any(strip(x) == strip(p) for x in stored.get(svc, []))]
    if missing:
        raise ValueError(f"verification failed, not found after write: {missing[:5]}")
    return {"prompts": len(incoming), "unparsed": unparsed, "backup": str(backup)}


# --- config.json: prompt variables and post-gen scripts ---------------------------
# Machine-local and gitignored; edited on the page's Configuration tab. ensure_config()
# creates it on the first run, taking over the POSTVIDGEN_n / POSTIMGGEN_n lines that used
# to live in .env. Like user_config.json, a file that will not parse is never overwritten.
CONFIG = ROOT / "config.json"
UPLOAD_MODES = ("tunnel", "direct")
DEFAULT_UPLOAD_MODE = "tunnel"
DEFAULT_VARIABLES = {
    "time_of_day": ["morning", "day", "evening", "night"],
    "location": ["living room", "bedroom", "kitchen", "bathroom", "dining room", "hallway",
                 "backyard", "office"],
    "expression": ["bored", "annoyed", "impatient", "happy", "distracted"],
    "wardrobe": ["a t-shirt and jeans", "a hoodie", "a business shirt", "a suit", "a knitted jumper",
                 "a summer dress", "activewear", "pyjamas"],
}


def check_config(cfg):
    """A clean copy of cfg, scripts in slot order. Raises ValueError on anything malformed."""
    if not (isinstance(cfg, dict) and isinstance(cfg.get("variables"), dict)
            and isinstance(cfg.get("scripts"), dict)):
        raise ValueError("expected 'variables' and 'scripts' objects")
    mode = cfg.get("uploadMode", DEFAULT_UPLOAD_MODE)
    if not isinstance(mode, str) or mode not in UPLOAD_MODES:
        raise ValueError(f"uploadMode must be one of {list(UPLOAD_MODES)}")
    variables, scripts = {}, {}
    for name, default in DEFAULT_VARIABLES.items():
        vals = cfg["variables"].get(name, default)
        if not isinstance(vals, list) or not all(isinstance(v, str) for v in vals):
            raise ValueError(f"{name} must be a list of text values")
        vals = list(dict.fromkeys(v.strip() for v in vals if v.strip()))
        if "random" in (v.lower() for v in vals):
            raise ValueError(f"{name}: Random is built in and cannot be a value")
        variables[name] = vals
    slots = [f"{p}_{n}" for p in (VID_PREFIX, IMG_PREFIX) for n in range(1, MAX_SCRIPTS + 1)]
    extra = set(cfg["scripts"]) - set(slots)
    if extra:
        raise ValueError(f"unknown script slots {sorted(extra)} - {MAX_SCRIPTS} per category")
    for key in slots:
        cmd = cfg["scripts"].get(key, "")
        if not isinstance(cmd, str):
            raise ValueError(f"{key} must be a command")
        if not cmd.strip():
            continue
        try:
            argv = _argv(cmd)
        except ValueError as e:
            raise ValueError(f"{key}: {e}") from e
        if not argv or not argv[0]:
            raise ValueError(f"{key} names no program")
        scripts[key] = cmd.strip()
    return {"uploadMode": mode, "variables": variables, "scripts": scripts}


def read_config(path=None):
    path = path or CONFIG
    with _cfg_lock:            # Windows refuses to replace a file another thread has open
        text = path.read_text(encoding="utf-8") if path.exists() else '{"variables": {}, "scripts": {}}'
    return check_config(json.loads(text))


def upload_mode(path=None):
    try:
        return read_config(path)["uploadMode"]
    except (OSError, ValueError):
        return DEFAULT_UPLOAD_MODE


SCRIPT_LINE = re.compile(rf"\s*(#?)\s*({VID_PREFIX}|{IMG_PREFIX})_(\d+)\s*=(.*)")


def split_env(text):
    """Take the post-gen lines out of .env text: (scripts, remaining text, removed text).
    A block holding nothing but post-gen lines goes with its comments; in a mixed block only
    the post-gen lines go. Slots past the limit move to a free one."""
    found, kept, removed = {}, "", ""
    for _, group in itertools.groupby(text.splitlines(keepends=True), lambda x: bool(x.strip())):
        group = list(group)
        mine = [x for x in group if SCRIPT_LINE.match(x)]
        mixed = any(re.match(r"\s*#?\s*\w+\s*=", x) for x in group if x not in mine)
        for x in group:
            if mine and (x in mine or not mixed):
                removed += x
            else:
                kept += x
        for x in mine:
            off, prefix, n, cmd = SCRIPT_LINE.match(x).groups()
            if not off and cmd.strip().strip("\"'"):
                found[prefix, int(n)] = cmd.strip()
    scripts = {}
    for (prefix, n), cmd in sorted(found.items(),
                                   key=lambda i: (not 1 <= i[0][1] <= MAX_SCRIPTS, i[0][1])):
        free = [f"{prefix}_{i}" for i in range(1, MAX_SCRIPTS + 1) if f"{prefix}_{i}" not in scripts]
        key = f"{prefix}_{n}"
        if key not in free:
            if not free:
                log("warn", f"{key} dropped: {MAX_SCRIPTS} scripts per category. See {CONFIG_BACKUPS.name}/")
                continue
            log("warn", f"{key} moved to {free[0]} - reselect it where it was used")
            key = free[0]
        # One pair of quotes around the whole line was .env syntax, not part of the command.
        if re.fullmatch(r"""("[^"]*"|'[^']*')""", cmd):
            cmd = cmd[1:-1].strip()
        try:
            _argv(cmd)
        except ValueError:                      # a lone quote, which .env used to tolerate
            cmd = '"' + cmd.strip("\"'") + '"'
        scripts[key] = cmd
    return scripts, re.sub(r"(\r?\n)(?:[ \t]*\r?\n){2,}", r"\1\1", kept), removed


def ensure_config(path=None, env=None, backups=None):
    """First run: create config.json from the defaults plus .env's post-gen lines, then take
    those lines out of .env. They are kept in config_backups/, and .env is only touched once
    config.json is safely written."""
    path, env, backups = path or CONFIG, env or ROOT / ".env", backups or CONFIG_BACKUPS
    if path.exists():
        return
    text = env.read_bytes().decode("utf-8") if env.exists() else ""
    scripts, kept, removed = split_env(text)
    write_user_config(check_config({"variables": {}, "scripts": scripts}), path)
    log("sys", f"created {path.name} with {len(scripts)} post-gen scripts from .env")
    if removed:
        backups.mkdir(exist_ok=True)
        stamp = datetime.now(AEST).strftime("%Y%m%d-%H%M%S")
        (backups / f"env-postgen-lines-{stamp}.txt").write_bytes(removed.encode("utf-8"))
        tmp = env.with_name(env.name + ".tmp")
        tmp.write_bytes(kept.encode("utf-8"))
        os.replace(tmp, env)


def page_html():
    """index.html as served, with this process's session token swapped in."""
    html = (ROOT / "index.html").read_text(encoding="utf-8")
    # Hand the page this process's token. On disk the placeholder stays literal, so the file
    # still evals without a server (test_kling.js reads it straight off the filesystem).
    html = html.replace("__LOCAL_TOKEN__", LOCAL_TOKEN)
    return html.encode("utf-8")


# --- HTTP handler -------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, body=b"", ctype="application/json", extra=None):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        # Uploaded media only. On the page itself it would let any site read the session token.
        if self.path.startswith("/files/"):
            self.send_header("Access-Control-Allow-Origin", "*")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj), "application/json")

    def _read_json(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        if n > MAX_UPLOAD:
            raise ValueError("payload too large")
        return json.loads(self.rfile.read(n) or b"{}")

    # -- GET
    def do_GET(self):
        path = self.path.split("?", 1)[0]

        if path in ("/", "/index.html"):
            return self._send(200, page_html(), "text/html; charset=utf-8")

        if path == "/api/config":
            fkey, akey, kkey, qkey = fal_key(), ark_key(), kling_key(), qwen_key()
            gkey, bkey, flkey = gemini_key(), bria_key(), bfl_key()
            hint = lambda k: (k[:4] + "..." + k[-4:]) if len(k) > 8 else ""
            try:
                cfg_data = read_config()
                variables, up_mode, cfg_error = cfg_data["variables"], cfg_data["uploadMode"], ""
            except (OSError, ValueError) as e:
                variables, up_mode, cfg_error = {}, DEFAULT_UPLOAD_MODE, f"{CONFIG.name} unreadable: {e}"
            return self._json(200, {
                "hasGeminiKey": bool(gkey),
                "geminiKeyHint": hint(gkey),
                "hasFalKey": bool(fkey),
                "falKeyHint": hint(fkey),
                "hasArkKey": bool(akey),
                "arkKeyHint": hint(akey),
                "hasKlingKey": bool(kkey),
                "klingKeyHint": hint(kkey),
                "hasQwenKey": bool(qkey),
                "qwenKeyHint": hint(qkey),
                "hasBriaKey": bool(bkey),
                "briaKeyHint": hint(bkey),
                "hasBflKey": bool(flkey),
                "bflKeyHint": hint(flkey),
                # Read per request, so an edit shows up in the drop-downs on the next poll
                # without restarting the server.
                "uploadMode": up_mode,
                "variables": variables,
                "configError": cfg_error,
                "pgLive": sorted(PG_LIVE),
                "postgenVideo": [{"key": x["key"], "label": x["label"]}
                                 for x in postgen_scripts(VID_PREFIX)],
                "postgenImage": [{"key": x["key"], "label": x["label"]}
                                 for x in postgen_scripts(IMG_PREFIX)],
                "maxPostgen": MAX_POSTGEN,
                "publicBase": public_base(),
                "tunnel": STATE["tunnel"],
                "port": PORT,
            })

        if path == "/api/results":
            return self._json(200, {"history": STATE["history"][-200:]})

        if path == "/api/blob":
            return self._blob()

        if path == "/api/video-references":
            if not self._authed():
                return self._json(403, {"error": "reload the page for a current session token"})
            names = [p.name for p in VIDEO_REFERENCES.iterdir() if reference_video(p.name)] if VIDEO_REFERENCES.is_dir() else []
            return self._json(200, sorted(names, key=lambda n: (int(n.split(".")[0]), n)))

        if path == "/api/user-config":
            if not self._authed():
                return self._json(403, {"error": "reload the page for a current session token"})
            try:
                with _cfg_lock:
                    cfg = read_user_config()
                return self._json(200, cfg)
            except (OSError, ValueError) as e:
                log("err", f"{USER_CONFIG.name} unreadable - fix or move it aside: {e}")
                return self._json(500, {"error": f"{USER_CONFIG.name} unreadable: {e}"})

        if path == "/api/settings":
            return self._settings()

        if path == "/events":
            return self._sse()

        if path.startswith("/files/"):
            f = UPLOADS / os.path.basename(path[7:])
            if not f.exists():
                return self._json(404, {"error": "not found"})
            ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
            # no-store: these are the user's source images on a world-readable tunnel.
            # Nothing downstream should keep a copy longer than the fetch itself.
            return self._send(200, f.read_bytes(), ctype,
                              {"Cache-Control": "no-store, private"})

        self._json(404, {"error": "not found"})

    def do_HEAD(self):
        self.do_GET()

    def _blob(self):
        """Hand a result URL's bytes to the page, which writes them into the folder the user
        picked with the File System Access API (or renders them in a preview). Provider CDNs
        send no CORS headers, so the page cannot fetch them itself. Token-gated: without it this
        is an open, cross-origin-readable proxy for any site the user happens to visit."""
        if not self._authed():
            return self._json(403, {"error": "stale session token - reload the page "
                                             "(the server mints a new token each restart)"})
        url = urllib.parse.parse_qs(
            urllib.parse.urlsplit(self.path).query).get("url", [""])[0]
        if not url.startswith("http"):
            return self._json(400, {"error": "bad url"})
        url = local_files_url(url)  # read our own uploads over loopback, not via the tunnel
        try:
            req = urllib.request.Request(url, headers=download_headers(url))
            with urllib.request.urlopen(req, timeout=180) as r:
                blob, ctype = r.read(), r.headers.get_content_type()
        except Exception as e:
            return self._json(502, {"error": str(e)})
        # Never let an upstream serve HTML/SVG/etc. back on our loopback origin - only pass
        # media types through; anything else is handed over as an opaque download.
        if not ctype.startswith(("image/", "video/", "audio/")):
            ctype = "application/octet-stream"
        return self._send(200, blob, ctype, {"X-Content-Type-Options": "nosniff"})

    def _sse(self):
        q = queue.Queue(maxsize=1000)
        with _clients_lock:
            _clients.append(q)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        try:
            while True:
                try:
                    ev = q.get(timeout=15)
                    self.wfile.write(f"data: {json.dumps(ev)}\n\n".encode())
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                self.wfile.flush()
        except Exception:
            pass
        finally:
            with _clients_lock:
                if q in _clients:
                    _clients.remove(q)

    # -- POST
    def do_POST(self):
        path = self.path.split("?", 1)[0]

        # The page posts files as raw bytes with the name in the query string - a 200 MB
        # video must never become a base64 JSON document. Anything else here is JSON.
        if path == "/api/upload" and "?" in self.path:
            return self._upload_raw(self.path.split("?", 1)[1])

        try:
            data = self._read_json()
        except Exception as e:
            return self._json(400, {"error": str(e)})

        if path == "/api/upload":
            return self._upload(data)
        if path == "/api/video-reference":
            if not self._authed():
                return self._json(403, {"error": "reload the page for a current session token"})
            if not isinstance(data, dict):
                return self._json(400, {"error": "expected a reference video name"})
            ref = reference_video(data.get("name"))
            if not ref:
                return self._json(404, {"error": "reference video not found; check video_reference/"})
            try:
                if ref.stat().st_size > MAX_UPLOAD:
                    return self._json(413, {"error": "reference video exceeds the 200 MB upload limit"})
                return self._store_upload(ref.name, ref.read_bytes())
            except FileNotFoundError:
                return self._json(404, {"error": "reference video no longer exists"})
            except OSError as e:
                return self._json(500, {"error": str(e)})
        if path in ("/api/user-config", "/api/migrate-prompts"):
            if not self._authed():
                return self._json(403, {"error": "reload the page for a current session token"})
            if not isinstance(data, dict):
                return self._json(400, {"error": "expected a JSON object"})
            try:
                if path == "/api/migrate-prompts":
                    items = data.get("items")
                    if not isinstance(items, dict):
                        raise ValueError("expected items keyed by model id")
                    res = migrate_browser_prompts(data.get("origin"), items)
                    log("sys", f"migrated {res['prompts']} browser prompts into "
                               f"{USER_CONFIG.name} (backup: {res['backup']})")
                    return self._json(200, dict(res, ok=True))
                with _cfg_lock:
                    cfg = read_user_config()
                    apply_config_op(cfg, data)
                    write_user_config(cfg)
                return self._json(200, {"ok": True})
            except (OSError, ValueError, TypeError, AttributeError) as e:
                log("err", f"user config {data.get('op') or 'migration'} failed: {e}")
                return self._json(500 if isinstance(e, OSError) else 400, {"error": str(e)})
        if path == "/api/settings":
            return self._settings(data)
        if path == "/api/fetch-freeimage-key":
            if not self._authed() or not self._local_request():
                return self._json(403, {"error": "open the page on this computer (or reload it) to fetch the key"})
            try:
                key = fetch_freeimage_key()
                return self._json(200, {"ok": True, "hint": redact(key, key)})
            except (OSError, ValueError) as e:
                return self._json(502 if isinstance(e, ValueError) else 500, {"error": str(e)})
        if path == "/api/call":
            return self._call(data)
        if path == "/api/save":
            return self._save(data)

        self._json(404, {"error": "not found"})

    def _upload(self, data):
        name = os.path.basename(data.get("name", "file.bin")).replace(" ", "_")
        raw = base64.b64decode(data.get("data", "").split(",")[-1])
        return self._store_upload(name, raw)

    def _upload_raw(self, query):
        name = os.path.basename(
            urllib.parse.parse_qs(query).get("name", ["file.bin"])[0]).replace(" ", "_")
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_UPLOAD:
            return self._json(413, {"error": "file too large"})
        return self._store_upload(name, self.rfile.read(length))

    def _store_upload(self, name, raw):
        # Kling's fetcher 400s on URL-illegal bytes in the filename ([ ] et al.) with a
        # misleading "not valid base64" - keep names to the unreserved set from the start.
        name = re.sub(r"[^A-Za-z0-9._-]", "_", name)
        if len(raw) > MAX_UPLOAD:
            return self._json(413, {"error": "file too large"})
        UPLOADS.mkdir(exist_ok=True)
        fname = f"{uuid.uuid4().hex[:8]}_{name}"
        (UPLOADS / fname).write_bytes(raw)
        url = f"{public_base()}/files/{fname}"
        log("sys", f"uploaded {name} ({len(raw)//1024} KB) -> {url}")
        return self._json(200, {"url": url, "name": fname, "size": len(raw),
                                "local": f"http://127.0.0.1:{PORT}/files/{fname}",
                                "reachable": STATE["tunnel"] in ("up", "direct")})

    def _call(self, data):
        url = data.get("url", "")
        if not url.startswith("http"):
            return self._json(400, {"error": "url must be absolute"})
        fal_call_begin()  # fal CDN uploads this call resolves are reserved until fal_call_end
        try:
            body, extra_headers = prepare_call_media(url, data.get("body"), data.get("headers"))
        except (OSError, ValueError) as e:
            fal_call_end(release=True)  # nothing reached the provider
            log("err", f"POST {url} aborted - {e}")
            return self._json(400, {"error": str(e)})
        except BaseException:
            fal_call_end(release=True)
            raise
        try:
            return self._call_send(url, data, body, extra_headers)
        finally:
            fal_call_end()  # no-op once _call_send handed the reservations over

    def _call_send(self, url, data, body, extra_headers):
        res = call_api(data.get("method", "POST"), url, body, extra_headers)
        j = res.get("json")
        # fal returns request_id, BytePlus returns id. Kling
        # wraps the task in data{} and QwenCloud in output{} - and both top-level
        # request_ids name the HTTP call, not the job, so the nested id has to win or
        # history records the wrong thing.
        d = job_payload(j)
        rid = (d.get("id") or d.get("task_id")) if d else None
        rid = rid or ((j.get("requestId") or j.get("request_id") or j.get("id"))
                      if isinstance(j, dict) else None)
        STATE["history"].append({
            "ts": datetime.now(AEST).isoformat(timespec="seconds"),
            "url": url, "status": res["status"], "requestId": rid,
        })
        # Direct mode's fal CDN inputs: tie them to the job they went out with; delete them
        # when a poll shows that job is over, or now if the provider answered synchronously or
        # definitively refused. A timeout, transport error or 5xx may still have started a job,
        # so those inputs stay for the age sweep.
        done, status = job_terminal(j), res["status"]
        if res.get("ok") and rid and not done:
            fal_call_end(job_id=rid)
        else:
            refused = 400 <= status < 500 and status != 408
            fal_call_end(release=(res.get("ok") or refused))
        if rid and done:
            fal_job_finished(rid)
        return self._json(200, res)

    def _settings(self, data=None):
        """Read config.json, or replace it with data. Its scripts are commands this machine
        runs, so only the local page may see or change them."""
        if not self._authed() or not self._local_request():
            return self._json(403, {"error": "open the page on this computer (or reload it) to "
                                             "change the configuration"})
        try:
            with _cfg_lock:
                cfg = read_config()             # raises on a corrupt file: never overwrite one
                prev_mode = cfg["uploadMode"]
                if data is not None:
                    # Preserve current uploadMode if an older cached tab omits the field.
                    if isinstance(data, dict) and "uploadMode" not in data:
                        data = dict(data, uploadMode=prev_mode)
                    cfg = check_config(data)
                    write_user_config(cfg, CONFIG)
                    if cfg["uploadMode"] != prev_mode:
                        apply_upload_mode(cfg["uploadMode"])
            return self._json(200, dict(cfg, maxScripts=MAX_SCRIPTS,
                                        hasFreeimageKey=bool(freeimage_key())))
        except (OSError, ValueError) as e:
            return self._json(500 if isinstance(e, OSError) else 400, {"error": f"{CONFIG.name}: {e}"})

    def _local_request(self):
        """The local page, as opposed to something that came in over the tunnel. A tunnelled
        caller can forge the Host header, but both tunnels' proxies add X-Forwarded-For. A
        request made by another website carries that site's Origin."""
        local = ("127.0.0.1", "localhost", "::1")
        origin = self.headers.get("Origin")
        if self.headers.get("X-Forwarded-For") or (
                origin and urllib.parse.urlsplit(origin).hostname not in local):
            return False
        host = self.headers.get("Host", "").rsplit(":", 1)[0].strip("[]")
        return host in local

    def _authed(self):
        """True only if the caller carries this process's token - as the X-Local-Token header
        (fetch/POST) or the ?k= query param (media element src, which can't send a header). A
        cross-origin page cannot read our served HTML, so it cannot obtain the token."""
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        tok = self.headers.get("X-Local-Token") or (q.get("k") or [""])[0]
        return bool(tok) and secrets.compare_digest(tok, LOCAL_TOKEN)

    def _dest_dir(self, raw):
        """Resolve the caller's save folder, falling back to outputs/.

        /api/save is reachable through the public tunnel, so a caller-named directory
        is an arbitrary-file-write primitive. Tunnelled requests arrive with the
        trycloudflare Host header - that is what separates them from the local page,
        and only the local page gets to pick a path.
        """
        if not raw:
            return OUTPUTS
        if not self._local_request():
            log("warn", "ignoring save folder from a non-local request -> outputs/")
            return OUTPUTS
        d = Path(raw)
        # Must already exist and be absolute: no creating trees from a typo in a text box.
        if not d.is_absolute() or not d.is_dir():
            log("warn", f"save folder unusable ({raw}) -> outputs/")
            return OUTPUTS
        return d

    @staticmethod
    def _out_name(dest_dir, url, abbr, src_name=None):
        """<input>_<abbr>.<ext> when the job had an image input (e.g. portrait01_sd2.mp4),
        else <abbr>_<destination folder>.<ext>, e.g. C:\\new\\dir -> sd2_dir.mp4.

        The folder half is built from the *resolved* folder, so a rejected save path is
        named after the outputs/ it actually landed in rather than the one asked for.
        """
        src = os.path.basename(url.split("?")[0]) or f"{uuid.uuid4().hex[:8]}.bin"
        ext = os.path.splitext(src)[1] or ".bin"
        abbr = re.sub(r"[^A-Za-z0-9_-]", "", abbr or "")
        if not abbr:
            return f"{datetime.now(AEST).strftime('%Y%m%d_%H%M%S')}_{src}"
        src_name = re.sub(r"[^A-Za-z0-9_-]", "", src_name or "")
        if src_name:
            return f"{src_name}_{abbr}{ext}"
        # A drive root (C:\) has no name component. PureWindowsPath reads both slash
        # styles, so a Windows folder named on a Mac still yields its last component.
        p = PureWindowsPath(dest_dir)
        folder = p.name or p.drive.rstrip(":\\/") or "out"
        return f"{abbr}_{folder}{ext}"

    def _save(self, data):
        if not self._authed():
            return self._json(403, {"error": "stale session token - reload the page "
                                             "(the server mints a new token each restart)"})
        if "faceGate" in data:
            if not self._local_request():
                return self._json(403, {"error": "face comparison requires the local page"})
            return self._save_face_checked(data)
        url = data.get("url", "")
        if not url.startswith("http"):
            return self._json(400, {"error": "bad url"})
        url = local_files_url(url)  # a saved input re-read from our own uploads goes via loopback
        OUTPUTS.mkdir(exist_ok=True)
        dest_dir = self._dest_dir(data.get("dir"))
        # Fetched before the name is settled: a signed result URL can carry no extension
        # at all, and the .bin that falls out of that matches neither the video nor the
        # image script list, so the post-gen chain would quietly run nothing.
        try:
            blob, ctype = download_media(url)
        except Exception as e:
            log("err", f"save failed: {e}")
            return self._json(502, {"error": str(e)})
        stem, ext = os.path.splitext(self._out_name(dest_dir, url, data.get("abbr"), data.get("input")))
        if ext == ".bin":
            ext = mimetypes.guess_extension(ctype) or ".bin"
        dest = save_media(dest_dir / (stem + ext), blob)
        # Which scripts run is the local page's call, the same as the save folder is.
        keys = data.get("scripts") or []
        if not self._local_request():
            keys = []
        # Off-thread: the chain is minutes of encoding, the page is waiting on this response.
        pg = [start_postprocess(dest, keys, bool(data.get("chain")))] if keys else []
        return self._json(200, {"path": str(dest), "pg": pg})

    def _save_face_checked(self, data):
        keys = data.get("scripts")
        if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
            return self._json(400, {"error": "expected selected image script keys"})
        keys = keys[:MAX_POSTGEN]
        key = data["faceGate"]
        spec = next((s for s in postgen_scripts(IMG_PREFIX)
                     if s["key"] == key and s["label"].lower() == FACE_SCRIPT), None)
        urls, source = data.get("urls"), data.get("sourceImage")
        if (not spec or key not in keys or not isinstance(source, str)
                or not isinstance(urls, list) or not urls or not all(isinstance(u, str) for u in urls)):
            return self._json(400, {"error": "face check requires a configured compare_faces script, "
                                             "a source image and generated images"})
        paths = []
        try:
            OUTPUTS.mkdir(exist_ok=True)
            dest_dir = self._dest_dir(data.get("dir"))
            with tempfile.TemporaryDirectory(prefix=".face-check-", dir=dest_dir) as tmp:
                work = Path(tmp)

                def stage(url, name):
                    blob, ctype = download_media(url)
                    ext = (mimetypes.guess_extension(ctype) or "").lower()
                    if ext not in IMAGE_EXTS:
                        ext = Path(urllib.parse.urlsplit(url).path).suffix.lower()
                    if ext not in IMAGE_EXTS or ctype.startswith(("video/", "text/")):
                        raise ValueError("compare_faces requires image inputs and outputs")
                    path = work / (name + ext)
                    path.write_bytes(blob)
                    return path

                src = stage(source, "source")
                outputs = []
                for i, url in enumerate(urls):
                    out = stage(url, f"output-{i}")
                    verdict = compare_faces(spec["cmd"], src, out)
                    if verdict is False:
                        break
                    if verdict is None:
                        raise ValueError("compare_faces did not return a verdict")
                    outputs.append(out)
                else:
                    for out in outputs:
                        name = self._out_name(dest_dir, out.name, data.get("abbr") or "out",
                                              data.get("input"))
                        paths.append(save_media(dest_dir / name, out.read_bytes()))
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            for path in paths:
                path.unlink(missing_ok=True)
            log("err", f"face check failed: {e}", {"postgen": True})
            return self._json(502, {"error": str(e)})
        if not paths:
            log("warn", "compare_faces: unlikely same person - discarded this generation",
                {"postgen": True})
            return self._json(200, {"rejected": True})
        rest = [k for k in keys if k != key]
        pg = [start_postprocess(path, rest, bool(data.get("chain"))) for path in paths] if rest else []
        return self._json(200, {"paths": [str(p) for p in paths], "pg": pg})


class Server(ThreadingHTTPServer):
    allow_reuse_address = False  # so a second instance fails loudly instead of stealing traffic
    daemon_threads = True

    def handle_error(self, request, client_address):
        """SSE clients dropping mid-stream is normal - don't dump a traceback for it."""
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def main():
    UPLOADS.mkdir(exist_ok=True)
    OUTPUTS.mkdir(exist_ok=True)
    if not (ROOT / ".env").exists():
        (ROOT / ".env").write_text("FAL_KEY=\nBYTEPLUS_API_KEY=\nKLINGAI_API_KEY=\n"
            "QWENCLOUD_API_KEY=\nGEMINI_API_KEY=\nBRIA_API_KEY=\nBFL_API_KEY=\n", encoding="utf-8")
    try:
        srv = Server(("127.0.0.1", PORT), Handler)
    except OSError as e:
        print(f"\n  port {PORT} is already in use - another console is running.\n  {e}\n")
        return
    try:
        ensure_config()
    except (OSError, ValueError) as e:
        log("err", f"{CONFIG.name} was not created, .env is unchanged: {e}")
    apply_upload_mode(upload_mode())
    fal_sweep_orphans()  # inputs a crash or closed tab left on fal's CDN
    print(f"\n  PIXEL SLINGER  ->  http://127.0.0.1:{PORT}\n")
    print(f"  fal key:      {'set' if fal_key() else 'MISSING - add FAL_KEY to .env'}")
    print(f"  byteplus key: {'set' if ark_key() else 'MISSING - add BYTEPLUS_API_KEY to .env'}")
    print(f"  kling key:    {'set' if kling_key() else 'MISSING - add KLINGAI_API_KEY to .env'}")
    print(f"  qwen key:     {'set' if qwen_key() else 'MISSING - add QWENCLOUD_API_KEY to .env'}")
    print(f"  gemini key:   {'set' if gemini_key() else 'MISSING - add GEMINI_API_KEY to .env'}")
    print(f"  bria key:     {'set' if bria_key() else 'MISSING - add BRIA_API_KEY to .env'}")
    print(f"  bfl key:      {'set' if bfl_key() else 'MISSING - add BFL_API_KEY to .env'}\n")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n  shutting down...")
    finally:
        stop_tunnel()
        print("  tunnel closed, uploads/ is no longer reachable.\n")


if __name__ == "__main__":
    # cp1252 consoles choke on non-Latin text in a response body; replace, don't crash log().
    sys.stdout.reconfigure(errors="replace")
    main()
