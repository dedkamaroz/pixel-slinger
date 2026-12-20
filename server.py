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
import contextlib
import hashlib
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


def start_tunnel():
    """Open the public tunnel: reverse SSH to the VPS when configured, else cloudflared."""
    if TUNNEL_SSH_HOST:
        start_ssh_tunnel()
    else:
        start_cloudflared()


def start_ssh_tunnel():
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
        while not _tunnel_stop.is_set():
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
            _tunnel_proc = proc
            PIDFILE.write_text(json.dumps({"server": os.getpid(), "ssh": proc.pid}))

            def mark_up(p=proc):
                # ssh -N is silent on success; call it up once it survives a few seconds.
                if _tunnel_stop.wait(4) or p.poll() is not None:
                    return
                STATE["public_base"], STATE["tunnel"] = base, "up"
                log("sys", f"tunnel up: {base}")
            threading.Thread(target=mark_up, daemon=True).start()

            started = time.time()
            out = [line.rstrip() for line in proc.stdout]
            proc.wait()
            if _tunnel_stop.is_set():
                break
            STATE["tunnel"], STATE["public_base"] = "down", ""
            if time.time() - started > 10:
                backoff = 2  # it was genuinely up for a while; this is a fresh drop
            tail = "; ".join(l for l in out[-3:] if l)
            log("warn", f"ssh tunnel dropped{(' - ' + tail) if tail else ''} - retrying in {backoff}s")
            _tunnel_stop.wait(backoff)
            backoff = min(backoff * 2, 30)

    threading.Thread(target=run, daemon=True).start()


def start_cloudflared():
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
    _tunnel_proc = proc
    # Windows does not kill children with the parent. An orphaned tunnel keeps serving
    # uploads/ to the internet after this process is gone, so record the pid for stop.bat
    # and tear it down on any clean exit.
    PIDFILE.write_text(json.dumps({"server": os.getpid(), "cloudflared": proc.pid}))
    atexit.register(stop_tunnel)

    def reader():
        seen = {}
        for line in proc.stdout:
            tunnel_line(line, seen)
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
    try:
        p = urllib.parse.urlsplit(url)
    except ValueError:
        return url
    name = os.path.basename(p.path)
    if p.path.startswith("/files/") and name and (UPLOADS / name).is_file():
        return f"http://127.0.0.1:{PORT}/files/{name}"
    return url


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
MEDIA_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
}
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


def chain_keep_mode(prefix):
    """How chain mode retains files for one category: 'all' keeps every step's file
    (including the original saved file); 'last' removes earlier files once the chain
    finishes successfully, leaving only the last step's output."""
    kind = "video" if prefix == VID_PREFIX else "image"
    try:
        return read_config().get("chainKeep", {}).get(kind, "all")
    except (OSError, ValueError):
        return "all"


FACE_VERDICT_RE = re.compile(
    r"^Estimated Toolpie-style score: \d+(?:\.\d+)?/100 - "
    r"(likely same person|unlikely same person)(?: \(extrapolated\))?\s*$",
    re.MULTILINE,
)


def face_verdict(output):
    verdicts = FACE_VERDICT_RE.findall(output)
    return verdicts[0] == "likely same person" if len(verdicts) == 1 else None


def _face_detail(output):
    matches = list(FACE_VERDICT_RE.finditer(output))
    return matches[0].group(0).strip() if len(matches) == 1 else ""


def _compare_faces_detail(cmd, source, output):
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
        return None, ""
    return face_verdict(p.stdout), _face_detail(p.stdout)


def compare_faces(cmd, source, output):
    return _compare_faces_detail(cmd, source, output)[0]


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
            _record_app_write(candidate)
            f.write(blob)
        _record_app_write(candidate)
    except OSError:
        candidate.unlink(missing_ok=True)
        raise
    log("sys", f"saved -> {candidate}")
    register_session_file(candidate)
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


def _dir_snapshot(folder, exts):
    """Map each matching media file in folder to (mtime_ns, size) before a script runs."""
    snap = {}
    for f in Path(folder).iterdir():
        try:
            if f.is_file() and f.suffix.lower() in exts:
                st = f.stat()
                snap[f] = (st.st_mtime_ns, st.st_size)
        except OSError:
            pass
    return snap


def _stem_match_score(cand_stem, input_stem):
    """Score how closely cand_stem derives from input_stem, or None if unrelated.
    Higher tuples are stronger matches:
      (3, len) exact stem match
      (2, len) prefix match followed by a non-alphanumeric separator (e.g. stem_dm1)
      (1, len) whole-token match inside cand_stem (e.g. out_stem or out_stem_v2)
      (0, len) raw prefix match without separator (e.g. stem2)
    """
    c = cand_stem.lower()
    s = input_stem.lower()
    if not s:
        return None
    if c == s:
        return (3, len(s))
    if c.startswith(s):
        return (2 if not c[len(s)].isalnum() else 0, len(s))
    start = 0
    while True:
        idx = c.find(s, start)
        if idx == -1:
            return None
        left_ok = idx == 0 or not c[idx - 1].isalnum()
        end = idx + len(s)
        right_ok = end == len(c) or not c[end].isalnum()
        if left_ok and right_ok:
            return (1, len(s))
        start = idx + 1


def chain_output(path, before, exts, exclude=None, peer_stems=None):
    """What the next script in the chain gets: the newest file of the same kind this one
    wrote beside the input (either newly created, or an existing sibling output overwritten
    by a deterministic script), ignoring files concurrently written by the app itself or
    clearly belonging to a concurrent peer run; or the same file if it modified in place /
    wrote none.

    ponytail: newest-new-file heuristic. The scripts share no output-naming convention
    (rPPG writes <stem>_dm<n>.mp4, others write their own), so there is nothing to key
    on. If a script ever writes several videos at once, give config.json a per-script output
    pattern instead.
    """
    path = Path(path)
    src_res = path.resolve()
    excluded = {Path(x).resolve() for x in (exclude or ())}
    peers = [s for s in (peer_stems or ()) if s]
    is_map = isinstance(before, dict)
    new_own, new_other, mod_own, mod_other = [], [], [], []
    for f in path.parent.iterdir():
        try:
            if not f.is_file() or f.suffix.lower() not in exts:
                continue
            res = f.resolve()
            if res in excluded:
                continue
            st = f.stat()
        except OSError:
            continue
        is_new = f not in before
        is_mod = (not is_new and is_map and res != src_res
                  and (st.st_mtime_ns, st.st_size) != before[f])
        if not is_new and not is_mod:
            continue
        own = _stem_match_score(f.stem, path.stem)
        best_peer = max((sc for ps in peers
                         if (sc := _stem_match_score(f.stem, ps)) is not None),
                        default=None)
        if best_peer is not None and (own is None or best_peer > own):
            continue
        item = (st.st_mtime_ns, f)
        if is_new:
            (new_own if own is not None else new_other).append(item)
        else:
            (mod_own if own is not None else mod_other).append(item)
    for bucket in (new_own, mod_own, new_other, mod_other):
        if bucket:
            return max(bucket, key=lambda item: item[0])[1]
    return path


def _run_script_step(path, cmd, exts, parallel=False):
    """Run one post-gen script step and detect its output file.

    When parallel=False (images), serializes on _dir_lock(folder) across the whole script.
    When parallel=True (videos), runs concurrently across different files (caller holds
    _file_lock(path)), holding _claim_lock(folder) only around the brief start snapshot
    and end output attribution so concurrent video scripts in the same folder do not
    cross-attribute outputs.
    """
    path = Path(path)
    folder = path.parent
    if not parallel:
        with _dir_lock(folder):
            cursor = _app_write_cursor()
            before = _dir_snapshot(folder, exts)
            ok = run_script(cmd, path)
            out_path = (chain_output(path, before, exts,
                                     exclude=_app_writes_since(folder, cursor))
                        if ok else None)
        return ok, out_path

    folder_key = folder.resolve()
    run_rec = {"stem": path.stem, "peers": set()}
    with _claim_lock(folder):
        with _session_lock:
            cursor = _app_write_seq
            active = _active_script_runs.setdefault(folder_key, [])
            for other in active:
                run_rec["peers"].add(other["stem"])
                other["peers"].add(path.stem)
            active.append(run_rec)
        before = _dir_snapshot(folder, exts)
    try:
        ok = run_script(cmd, path)
        with _claim_lock(folder):
            excluded = _app_writes_since(folder, cursor)
            with _session_lock:
                peers = set(run_rec["peers"])
            out_path = (chain_output(path, before, exts,
                                     exclude=excluded, peer_stems=peers)
                        if ok else None)
            if ok and out_path is not None:
                _record_app_write(out_path)
        return ok, out_path
    finally:
        with _session_lock:
            active = _active_script_runs.get(folder_key)
            if active is not None:
                try:
                    active.remove(run_rec)
                except ValueError:
                    pass
                if not active:
                    _active_script_runs.pop(folder_key, None)


def postprocess(path, keys, chain=False):
    """Run the picked scripts in the picked order. chain=False (the default) hands every
    one the original saved file; chain=True hands each what the one before produced.

    Which list a key may name is decided by the saved file itself, so a stale pick from
    the page can never run a video script on an image.

    Strictly sequential within one saved file either way: these encoders open their output
    file as soon as encoding starts, so the file existing means nothing - only the process
    exiting means the output is finished. In chain mode a failure stops the run rather than
    feeding the next script a half-written file; run individually, the others still get their go.

    Across different generations in the same folder, video scripts run in parallel (locked
    per input file only), while image scripts stay serialized per folder.

    When chain=True and config.json sets chainKeep for this media kind to 'last', every
    earlier file in the chain (including the original saved file) is removed once the
    chain finishes without error, leaving only the last step's output.
    """
    path = Path(path)
    prefix, exts = media_kind(path)
    if not prefix:
        log("warn", f"{path.name} is neither video nor image - no post-gen script run",
            {"postgen": True})
        return
    is_video = (prefix == VID_PREFIX)
    pg_id = getattr(_pg_ctx, "id", None)
    scripts = {s["key"]: s for s in postgen_scripts(prefix)}
    keep_last_only = bool(chain) and chain_keep_mode(prefix) == "last"
    superseded = []
    step_num = 0
    for key in list(keys)[:MAX_POSTGEN]:
        spec = scripts.get(key)
        if not spec:
            log("warn", f"post-gen script {key} is not defined in config.json - skipping",
                {"postgen": True})
            continue
        if spec["label"].lower() == FACE_SCRIPT:
            continue  # only the image generation gate has a source image and a retry loop
        if is_video:
            with _file_lock(path):
                ok, out_path = _run_script_step(path, spec["cmd"], exts, parallel=True)
        else:
            ok, out_path = _run_script_step(path, spec["cmd"], exts, parallel=False)
        if ok and out_path is not None:
            register_session_file(out_path)
            step_num += 1
            in_place = out_path.resolve() == path.resolve()
            step_info = {
                "pg": pg_id,
                "step": step_num,
                "scriptKey": key,
                "label": spec["label"],
                "input": str(path),
                "output": str(out_path),
                "inPlace": in_place,
                "chain": bool(chain),
            }
            _record_pg_step(pg_id, step_info)
            step_meta = {"postgen": True, "pgStep": step_info}
            if in_place:
                log("sys", f"{spec['label']} updated {out_path.name} in place", step_meta)
            else:
                log("sys", f"{spec['label']} -> {out_path.name}", step_meta)
        if not chain:
            continue
        if not ok:
            log("err", f"{spec['label']} failed - stopping the post-gen chain",
                {"postgen": True})
            return
        next_path = out_path if out_path is not None else path
        if next_path != path:
            superseded.append(path)
        path = next_path
    if keep_last_only and superseded and path.exists():
        final = path.resolve()
        seen = set()
        for old in superseded:
            resolved = old.resolve()
            if resolved == final or resolved in seen:
                continue
            seen.add(resolved)
            try:
                if is_video:
                    with _file_lock(old):
                        old.unlink()
                else:
                    old.unlink()
                mark_session_file_removed(old)
                rem_info = {"pg": pg_id, "path": str(old)}
                _record_pg_removed(pg_id, rem_info)
                log("sys", f"chain cleanup: removed {old.name}",
                    {"postgen": True, "pgRemoved": rem_info})
            except FileNotFoundError:
                mark_session_file_removed(old)
            except OSError as e:
                log("warn", f"chain cleanup: could not remove {old.name}: {e}", {"postgen": True})


PG_LIVE = set()   # ids of post-gen runs still going; /api/config publishes it
# Session-generated media paths the Tools tab may inspect, preview, script or AI-check.
# Staging files under outputs/.ai-loop/ are excluded so transient candidates are never exposed.
SESSION_FILES = {}      # resolved Path -> {"removed": bool}
_session_lock = threading.Lock()
_dir_locks = {}
_claim_locks = {}
_file_locks = {}        # resolved Path -> [threading.Lock, active_waiters]
_active_script_runs = {}  # resolved folder Path -> [{"stem": str, "peers": set[str]}]
_app_write_seq = 0
_app_writes = {}        # resolved folder Path -> [(seq, resolved Path)] (capped per folder)
TOOL_RUNS_ACTIVE = {}   # active run_id -> running dict (never evicted while running)
TOOL_RUNS = {}          # completed run_id -> result dict (capped to last 200 completed)
PG_HISTORY_ACTIVE = {}  # active pg_id -> {"pg", "status", "steps", "removed"}
PG_HISTORY = {}         # completed pg_id -> history dict (capped to last 200 completed)
_pg_ctx = threading.local()


def _is_under(path, root):
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except (ValueError, OSError):
        return False


def _record_app_write(path):
    """Record a file written by Pixel Slinger itself (save_media / _loop_finish) so a
    concurrent script's chain_output() never mistakes it for script output."""
    global _app_write_seq
    try:
        p = Path(path).resolve()
    except OSError:
        return
    folder = p.parent
    with _session_lock:
        _app_write_seq += 1
        bucket = _app_writes.setdefault(folder, [])
        bucket.append((_app_write_seq, p))
        if len(bucket) > 500:
            del bucket[:len(bucket) - 500]


def _app_write_cursor():
    with _session_lock:
        return _app_write_seq


def _app_writes_since(folder, cursor):
    try:
        key = Path(folder).resolve()
    except OSError:
        return set()
    with _session_lock:
        return {p for seq, p in _app_writes.get(key, ()) if seq > cursor}


def register_session_file(path):
    """Record a session-generated media file so /api/tools/* may inspect or process it."""
    if not path:
        return None
    try:
        p = Path(path).resolve()
    except OSError:
        return None
    if _is_under(p, AI_STAGING):
        return None
    with _session_lock:
        SESSION_FILES[p] = {"removed": False}
    return p


def mark_session_file_removed(path):
    """Mark a session file as removed by chain cleanup so path reuse cannot resurrect it."""
    if not path:
        return
    try:
        p = Path(path).resolve()
    except OSError:
        return
    with _session_lock:
        if p in SESSION_FILES:
            SESSION_FILES[p]["removed"] = True


def _session_file(raw):
    """Validate a path for /api/tools/*. Returns (Path, status_code, error_message)."""
    if not isinstance(raw, str) or not raw.strip():
        return None, 400, "missing file path"
    try:
        p = Path(raw).resolve()
    except OSError:
        return None, 400, f"invalid file path: {raw}"
    with _session_lock:
        entry = SESSION_FILES.get(p)
    if entry is None:
        return None, 403, f"file is not from this session: {p.name}"
    if entry.get("removed"):
        return None, 404, f"File not found: {p} (removed by chain cleanup)"
    if not p.is_file():
        return None, 404, (f"File not found: {p} "
                           f"(it may have been moved, deleted, or removed by chain cleanup)")
    return p, 200, ""


def _dir_lock(folder):
    key = Path(folder).resolve()
    with _session_lock:
        lock = _dir_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _dir_locks[key] = lock
        return lock


def _claim_lock(folder):
    key = Path(folder).resolve()
    with _session_lock:
        lock = _claim_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _claim_locks[key] = lock
        return lock


@contextlib.contextmanager
def _file_lock(path):
    """Per-file mutex for parallel video scripts so different generations run concurrently
    while two scripts targeting the exact same video file still serialize safely."""
    key = Path(path).resolve()
    with _session_lock:
        entry = _file_locks.get(key)
        if entry is None:
            entry = [threading.Lock(), 0]
            _file_locks[key] = entry
        entry[1] += 1
        lock = entry[0]
    acquired = False
    try:
        lock.acquire()
        acquired = True
        yield
    finally:
        if acquired:
            lock.release()
        with _session_lock:
            entry[1] -= 1
            if entry[1] == 0 and _file_locks.get(key) is entry:
                _file_locks.pop(key, None)


def _record_tool_run(run_id, entry):
    with _session_lock:
        if entry.get("status") == "running":
            TOOL_RUNS_ACTIVE[run_id] = entry
        else:
            TOOL_RUNS_ACTIVE.pop(run_id, None)
            TOOL_RUNS[run_id] = entry
            while len(TOOL_RUNS) > 200:
                TOOL_RUNS.pop(next(iter(TOOL_RUNS)))


def _pg_history_start(pg_id):
    if not pg_id:
        return
    with _session_lock:
        PG_HISTORY_ACTIVE[pg_id] = {"pg": pg_id, "status": "running", "steps": [], "removed": []}


def _record_pg_step(pg_id, step_info):
    if not pg_id:
        return
    with _session_lock:
        rec = PG_HISTORY_ACTIVE.get(pg_id)
        if rec is not None:
            rec["steps"].append(step_info)


def _record_pg_removed(pg_id, rem_info):
    if not pg_id:
        return
    with _session_lock:
        rec = PG_HISTORY_ACTIVE.get(pg_id)
        if rec is not None:
            rec["removed"].append(rem_info)


def _pg_history_finish(pg_id):
    if not pg_id:
        return
    with _session_lock:
        rec = PG_HISTORY_ACTIVE.pop(pg_id, None)
        if rec is None:
            return
        rec["status"] = "done"
        PG_HISTORY[pg_id] = rec
        while len(PG_HISTORY) > 200:
            PG_HISTORY.pop(next(iter(PG_HISTORY)))
# --- AI detector loop: Resemble.ai + Hivedetect, keys from the ai-gen_detection repo ---
# With the loop armed, the page stages every candidate under outputs/.ai-loop/<id>/ instead
# of the save folder: only the image the detectors let through is moved out at the end (or,
# if nothing passed in five generations, the closest one); everything else is deleted with
# the staging folder. The repo folder is typed on the Configuration tab (blank = the whole
# feature hides from the page); its .env holds both detector keys and never reaches the
# browser, the same rule as every provider key here.
AI_STAGING = OUTPUTS / ".ai-loop"
RESEMBLE_DETECT = "https://app.resemble.ai/api/v2/detect"
HIVE_DETECT = ("https://api.thehive.ai/api/v3/hive/"
               "ai-generated-and-deepfake-content-detection")
_HIVE_KEY_PREFIX = "THEHIVE_SEC_API_KEY"
_HIVE_NUMBERED_KEY_RE = re.compile(r"^THEHIVE_SEC_API_KEY_(\d+)$")
_HIVE_RATE_LIMIT_RE = re.compile(
    r"too\s+many\s+requests|rate[\s-]*limit|after\s+midnight|daily\s+(?:request\s+)?limit",
    re.IGNORECASE,
)
_hive_key_lock = threading.Lock()
_hive_exhausted_state = {"path": None, "date": None, "ids": set()}


class HiveRateLimitError(RuntimeError):
    """Raised when Hive rejects a request for exceeding its rate or daily limit."""


def _hive_utc_today():
    return datetime.now(timezone.utc).date().isoformat()


def _hive_key_id(secret):
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _hive_state_path(repo):
    """Shared daily exhaustion file with ai-gen_detection's thehive_detect.py."""
    if repo is None:
        return None
    p = Path(repo)
    return (p / "cache" / "thehive-keys.json") if p.is_dir() else None


def _hive_keys(env):
    """Return configured Hive secret keys as (env_name, secret) pairs.

    Supports legacy THEHIVE_SEC_API_KEY and numbered THEHIVE_SEC_API_KEY_#
    entries sorted numerically. Blank entries are ignored and identical secrets
    are deduplicated so rotation never retries the same key twice.
    """
    candidates = []
    legacy = (env.get(_HIVE_KEY_PREFIX) or "").strip()
    if legacy:
        candidates.append((-1, _HIVE_KEY_PREFIX, legacy))
    for name, value in env.items():
        m = _HIVE_NUMBERED_KEY_RE.fullmatch(name)
        if not m:
            continue
        secret = (value or "").strip()
        if secret:
            candidates.append((int(m.group(1)), name, secret))
    candidates.sort(key=lambda item: (item[0], item[1]))
    keys, seen = [], set()
    for _, name, secret in candidates:
        if secret not in seen:
            seen.add(secret)
            keys.append((name, secret))
    return keys


def _normalize_hive_keys(raw):
    """Accept either a list of (env_name, secret) pairs or a single legacy key string."""
    if isinstance(raw, str):
        s = raw.strip()
        return [(_HIVE_KEY_PREFIX, s)] if s else []
    keys, seen = [], set()
    for item in raw or ():
        if isinstance(item, (tuple, list)) and len(item) == 2:
            name, secret = str(item[0]), str(item[1]).strip()
        elif isinstance(item, str):
            name, secret = _HIVE_KEY_PREFIX, item.strip()
        else:
            continue
        if secret and secret not in seen:
            seen.add(secret)
            keys.append((name, secret))
    return keys


def _get_hive_exhausted_locked(today, state_path):
    if (_hive_exhausted_state["path"] != state_path
            or _hive_exhausted_state["date"] != today):
        _hive_exhausted_state["path"] = state_path
        _hive_exhausted_state["date"] = today
        _hive_exhausted_state["ids"] = set()
    if state_path is not None:
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict) and data.get("date") == today:
            stored = data.get("exhausted")
            if isinstance(stored, list):
                _hive_exhausted_state["ids"].update(
                    item for item in stored if isinstance(item, str)
                )
    return _hive_exhausted_state["ids"]


def _save_hive_exhausted_locked(today, ids, state_path):
    if state_path is None:
        return
    payload = json.dumps({"date": today, "exhausted": sorted(ids)})
    tmp = state_path.with_name(
        f"{state_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, state_path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def reset_hive_key_state(repo=None, clear_file=False):
    """Clear in-memory (and optionally persisted) Hive key exhaustion state."""
    state_path = _hive_state_path(repo) if repo is not None else None
    with _hive_key_lock:
        if state_path is None:
            state_path = _hive_exhausted_state["path"]
        _hive_exhausted_state["path"] = None
        _hive_exhausted_state["date"] = None
        _hive_exhausted_state["ids"] = set()
        if clear_file and state_path is not None:
            try:
                state_path.unlink(missing_ok=True)
            except OSError:
                pass


def _pick_hive_key(keys, tried, state_path):
    today = _hive_utc_today()
    with _hive_key_lock:
        exhausted = _get_hive_exhausted_locked(today, state_path)
        for name, secret in keys:
            if secret in tried:
                continue
            if _hive_key_id(secret) in exhausted:
                continue
            return name, secret
    return None


def _mark_hive_key_exhausted(secret, keys, state_path):
    """Mark a key exhausted for the current UTC day.

    Returns (newly_exhausted, next_available_key_name_or_None).
    """
    today = _hive_utc_today()
    kid = _hive_key_id(secret)
    with _hive_key_lock:
        exhausted = _get_hive_exhausted_locked(today, state_path)
        newly_exhausted = kid not in exhausted
        if newly_exhausted:
            exhausted.add(kid)
            _save_hive_exhausted_locked(today, exhausted, state_path)
        next_name = next(
            (name for name, sec in keys if _hive_key_id(sec) not in exhausted),
            None,
        )
    return newly_exhausted, next_name


def _is_hive_rate_limit(code, detail):
    return code == 429 or bool(detail and _HIVE_RATE_LIMIT_RE.search(detail))


def _read_http_error(e):
    """Read an HTTPError body once; return (raw_text, formatted_summary)."""
    try:
        raw = e.read(4096).decode("utf-8", "replace")
    except Exception:
        raw = ""
    return raw, f"HTTP {e.code}: {raw[:300] or e.reason}"


def _hive_exhausted_message(total, last_error=None):
    if total == 1:
        base = str(last_error) if last_error is not None else "HTTP 429: Too Many Requests"
        return f"{base} [Hive daily request limit reached; resets at midnight UTC]"
    if last_error is not None:
        return (f"{last_error} [All {total} Hive API keys are exhausted for today UTC; "
                f"resets at midnight UTC]")
    return f"All {total} Hive API keys are exhausted for today UTC; resets at midnight UTC"


def ai_repo():
    """The configured ai-gen_detection repo folder, or None when the field is blank."""
    try:
        raw = (read_config().get("aiPath") or "").strip()
    except (OSError, ValueError):
        raw = ""
    return Path(raw) if raw else None


def ai_env():
    """(resemble key, hive keys, repo folder) - the configured repo's .env.
    hive keys is a list of (env_name, secret) pairs from THEHIVE_SEC_API_KEY
    and/or numbered THEHIVE_SEC_API_KEY_# entries."""
    repo = ai_repo()
    env = load_env(repo / ".env") if repo else {}
    return env.get("RESEMBLE_API_KEY", ""), _hive_keys(env), repo


def ai_status():
    """(ready, human-readable reason, repo folder) for the AI detector loop. A blank
    path is off, not broken; anything else wrong with the folder, its .env or the keys
    is reported as the reason, and the page stops the task with it."""
    rkey, raw_hkeys, repo = ai_env()
    hkeys = _normalize_hive_keys(raw_hkeys)
    if repo is None:
        return False, "the ai-gen_detection repo folder is not set - fill it in on the Configuration tab", None
    if not repo.is_dir():
        return False, f"the ai-gen_detection repo folder does not exist: {repo}", repo
    env_file = repo / ".env"
    if not env_file.is_file():
        return False, (f"{repo.name} has no .env - copy that repo's .env.example beside its "
                      f"scripts and add the detector keys"), repo
    missing = [name for name, present in (
        ("RESEMBLE_API_KEY", bool(rkey)),
        ("THEHIVE_SEC_API_KEY (or THEHIVE_SEC_API_KEY_1..N)", bool(hkeys)),
    ) if not present]
    if missing:
        return False, (f"{', '.join(missing)} not set in {env_file} - add the detector "
                      f"keys in the ai-gen_detection repo's .env"), repo
    return True, "", repo


def _multipart(field, name, ctype, blob):
    """One-file multipart body: the detector APIs take no JSON upload and this server
    is stdlib-only, so the form is built by hand."""
    boundary = "----" + secrets.token_hex(12)
    head = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field}\"; "
            f"filename=\"{name}\"\r\nContent-Type: {ctype}\r\n\r\n").encode("utf-8")
    return head + blob + f"\r\n--{boundary}--\r\n".encode("utf-8"), \
        f"multipart/form-data; boundary={boundary}"


def _api_error(e):
    """An HTTPError carries the provider's own message; surface it, not just the code."""
    if isinstance(e, urllib.error.HTTPError):
        try:
            detail = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            detail = ""
        return f"HTTP {e.code}: {detail or e.reason}"
    return str(e)


def resemble_check(path, key):
    """Resemble Detect: submit the file, poll the uuid, return (image score, label)."""
    blob, ctype = _multipart("file", path.name,
                             mimetypes.guess_type(path.name)[0] or "application/octet-stream",
                             path.read_bytes())
    body = _post_json(RESEMBLE_DETECT, blob, ctype, {"Authorization": f"Bearer {key}"}, 600)
    item = body.get("item") or {}
    if body.get("success") is False or not item.get("uuid"):
        raise RuntimeError(f"Resemble: {body.get('message') or body.get('error') or 'no uuid'}")
    detect_id = item["uuid"]
    deadline = time.monotonic() + 180
    while True:
        req = urllib.request.Request(f"{RESEMBLE_DETECT}/{detect_id}",
                                     headers={"Authorization": f"Bearer {key}"})
        with urllib.request.urlopen(req, timeout=60) as r:
            item = (json.loads(r.read().decode("utf-8", "replace")) or {}).get("item") or {}
        status = item.get("status") or "processing"
        if status == "failed":
            raise RuntimeError(f"Resemble: detect failed: {json.dumps(item)[:200]}")
        if status == "completed":
            break
        if time.monotonic() >= deadline:
            raise RuntimeError("Resemble: detect did not finish within 180 s")
        time.sleep(3)
    metrics = item.get("image_metrics") or {}
    if metrics.get("label") is None or metrics.get("score") is None:
        raise RuntimeError(f"Resemble: no image verdict: {json.dumps(item)[:200]}")
    return float(metrics["score"]), str(metrics["label"]).upper()


def hive_check(path, key):
    """Hive V3: one synchronous request, return (ai_generated peak, deepfake peak)."""
    blob, ctype = _multipart("media", path.name,
                             mimetypes.guess_type(path.name)[0] or "application/octet-stream",
                             path.read_bytes())
    try:
        body = _post_json(HIVE_DETECT, blob, ctype, {"Authorization": f"Bearer {key}"}, 600)
    except urllib.error.HTTPError as e:
        raw, summary = _read_http_error(e)
        if _is_hive_rate_limit(e.code, raw or str(e.reason)):
            raise HiveRateLimitError(summary) from e
        raise RuntimeError(summary) from e
    out = body.get("output")
    if not isinstance(out, list) or not out:
        msg = body.get("message") or body.get("error") or "no output"
        if _is_hive_rate_limit(None, str(msg)):
            raise HiveRateLimitError(f"Hive: {msg}")
        raise RuntimeError(f"Hive: {msg}")
    scores = {"ai_generated": 0.0, "deepfake": 0.0}
    for frame in out:            # an image is one frame; peak reads either way
        for c in frame.get("classes") or []:
            if c.get("class") in scores:
                try:
                    scores[c["class"]] = max(scores[c["class"]], float(c.get("value") or 0.0))
                except (TypeError, ValueError):
                    pass
    return scores["ai_generated"], scores["deepfake"]


def hive_check_rotated(path, keys, repo=None):
    """Run hive_check with automatic key rotation on Hive rate/daily-limit responses.

    Exhausted keys are tracked by SHA-256 hash per UTC day and persisted in
    <repo>/cache/thehive-keys.json (shared with ai-gen_detection's thehive_detect.py).
    """
    norm_keys = _normalize_hive_keys(keys)
    if not norm_keys:
        raise RuntimeError(f"{_HIVE_KEY_PREFIX} not set")
    state_path = _hive_state_path(repo)
    tried = set()
    last_error = None
    while True:
        selected = _pick_hive_key(norm_keys, tried, state_path)
        if selected is None:
            raise HiveRateLimitError(_hive_exhausted_message(len(norm_keys), last_error))
        key_name, key_secret = selected
        tried.add(key_secret)
        try:
            return hive_check(path, key_secret)
        except HiveRateLimitError as exc:
            last_error = exc
        except urllib.error.HTTPError as exc:
            raw, summary = _read_http_error(exc)
            if not _is_hive_rate_limit(exc.code, raw or str(exc.reason)):
                raise RuntimeError(summary) from exc
            last_error = HiveRateLimitError(summary)
        except RuntimeError as exc:
            if not _is_hive_rate_limit(None, str(exc)):
                raise
            last_error = HiveRateLimitError(str(exc))

        newly_exhausted, next_key = _mark_hive_key_exhausted(key_secret, norm_keys, state_path)
        if newly_exhausted:
            if next_key:
                log("warn", f"Hive {key_name} hit rate limit; rotating to {next_key}",
                    {"postgen": True, "aiCheck": True})
            else:
                log("warn", f"Hive {key_name} hit rate limit; all {len(norm_keys)} Hive keys "
                    "exhausted for today UTC", {"postgen": True, "aiCheck": True})


def ai_check(path, thresholds):
    """Both detectors on one file. Returns (scores, pass, ratio): pass is every score
    at or below its threshold, ratio is the worst score/threshold quotient (1 = exactly
    on the line, lower = more margin) so the page can rank near-misses."""
    rkey, raw_hkeys, repo = ai_env()
    hkeys = _normalize_hive_keys(raw_hkeys)
    missing = [name for name, present in (
        ("RESEMBLE_API_KEY", bool(rkey)),
        ("THEHIVE_SEC_API_KEY (or THEHIVE_SEC_API_KEY_1..N)", bool(hkeys)),
    ) if not present]
    if missing:
        raise RuntimeError(f"{', '.join(missing)} not set in {repo / '.env' if repo else 'the repo .env'}")
    state_path = _hive_state_path(repo)
    if _pick_hive_key(hkeys, set(), state_path) is None:
        raise HiveRateLimitError(_hive_exhausted_message(len(hkeys)))
    path = Path(path)
    # Snapshot the bytes once under the directory lock so both detectors inspect the
    # exact same immutable revision even if an in-place edit finishes concurrently.
    with _dir_lock(path.parent):
        blob = path.read_bytes()
    results, errors = {}, {}

    def run(name, fn):
        try:
            results[name] = fn()
        except Exception as e:            # noqa: BLE001 - reported to the page verbatim
            errors[name] = _api_error(e)

    with tempfile.TemporaryDirectory(prefix=".ai-snap-") as tmp:
        snap = Path(tmp) / path.name
        snap.write_bytes(blob)
        jobs = [("resemble", lambda: resemble_check(snap, rkey)),
                ("hive", lambda: hive_check_rotated(snap, hkeys, repo))]
        threads = [threading.Thread(target=run, args=j) for j in jobs]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    if errors:
        raise RuntimeError("; ".join(f"{k}: {v}" for k, v in errors.items()))
    r_score, r_label = results["resemble"]
    h_ai, h_df = results["hive"]
    thr = {k: float(thresholds.get(k) if thresholds and thresholds.get(k) is not None
                   else DEFAULT_AI_CHECK[k]) for k in DEFAULT_AI_CHECK}
    ok = (r_score <= thr["resemble"] and h_ai <= thr["hiveAi"] and h_df <= thr["hiveDf"])
    ratio = max(r_score / thr["resemble"] if thr["resemble"] else r_score,
                h_ai / thr["hiveAi"] if thr["hiveAi"] else h_ai,
                h_df / thr["hiveDf"] if thr["hiveDf"] else h_df)
    return {"resemble": r_score, "label": r_label, "hiveAi": h_ai, "hiveDf": h_df}, ok, ratio


def _post_json(url, blob, ctype, headers, timeout):
    req = urllib.request.Request(url, data=blob, method="POST",
                                 headers={**headers, "Content-Type": ctype})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _sweep_stale_staging():
    """A closed tab can abandon its staging folder; anything untouched for 6h goes.
    Windows bumps a folder's mtime when a child is added, so an active loop's folder
    is never old enough to sweep."""
    cutoff = time.time() - 6 * 3600
    for d in AI_STAGING.iterdir():
        try:
            if d.is_dir() and d.stat().st_mtime < cutoff:
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass


def start_postprocess(path, keys, chain):
    """Run postprocess off-thread and return its id. Whatever happens - every script run,
    a chain stopped early, an exception - the run ends with one pgEnd event, so the page
    can keep a provider badge blue until each of its post-gen runs has finished. The event
    is only the fast path: PG_LIVE in /api/config lets a page that missed it (dropped
    stream, server restart) clear the badge on its next poll. Random ids, so a restarted
    server never hands out an id an open page still holds."""
    pg = "pg" + secrets.token_hex(6)
    with _session_lock:
        PG_LIVE.add(pg)
    _pg_history_start(pg)

    def run():
        _pg_ctx.id = pg
        try:
            postprocess(path, keys, chain)
        finally:
            _pg_ctx.id = None
            _pg_history_finish(pg)
            with _session_lock:
                PG_LIVE.discard(pg)
            log("sys", f"post-gen finished for {Path(path).name}", {"postgen": True, "pgEnd": pg})

    threading.Thread(target=run, daemon=True).start()
    return pg


def _resolve_tool_source_image(raw):
    """Restrict compare_faces sourceImage on Tools to a local upload in uploads/, an
    inline data:image URI, or a registered session image file (no arbitrary URL fetch)."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("compare_faces requires a source image "
                         "(this image has no source image from generation)")
    s = raw.strip()
    inline = re.fullmatch(r"data:(image/(?:png|jpeg|webp));base64,([A-Za-z0-9+/=]+)", s)
    if inline:
        return ("inline", inline[1], base64.b64decode(inline[2], validate=True))
    if s.startswith(("http://", "https://")):
        parsed = urllib.parse.urlsplit(s)
        name = os.path.basename(parsed.path)
        if parsed.path.startswith("/files/") and name:
            cand = (UPLOADS / name).resolve()
            if cand.parent == UPLOADS.resolve() and cand.is_file() and cand.suffix.lower() in IMAGE_EXTS:
                return ("file", None, cand)
        raise ValueError("compare_faces source image must be an uploaded or session image")
    p, _, msg = _session_file(s)
    if p and p.suffix.lower() in IMAGE_EXTS:
        return ("file", None, p)
    raise ValueError(msg or "compare_faces source image must be an uploaded or session image")


def _validate_ai_thresholds(raw):
    """Validate optional manual AI check thresholds (0..1 finite numbers, no booleans)."""
    if not isinstance(raw, dict):
        raise ValueError("thresholds must be an object")
    extra = set(raw) - set(DEFAULT_AI_CHECK)
    if extra:
        raise ValueError(f"unknown threshold keys {sorted(extra)}")
    out = {}
    for k, default in DEFAULT_AI_CHECK.items():
        val = raw.get(k, default)
        if val is None:
            val = default
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or not 0 <= val <= 1:
            raise ValueError(f"thresholds.{k} must be a number between 0 and 1")
        out[k] = float(val)
    return out


def start_tool_script(path, spec, exts, source_image=None):
    """Run one configured post-gen script on a session media file off-thread (Tools tab).
    Outputs stay in the file's own folder; completion emits a toolRun + pgEnd SSE event
    and stores the final state in TOOL_RUNS for reconnect reconciliation. Video scripts
    run in parallel across different files (per-file lock); image scripts stay serialized
    per folder."""
    p = Path(path)
    run_id = "tr" + secrets.token_hex(6)
    with _session_lock:
        PG_LIVE.add(run_id)
    _record_tool_run(run_id, {"runId": run_id, "status": "running", "input": str(p),
                              "scriptKey": spec["key"], "label": spec["label"]})

    def run():
        result = {"runId": run_id, "status": "done", "ok": False, "error": "",
                  "input": str(p), "output": None, "inPlace": False,
                  "scriptKey": spec["key"], "label": spec["label"]}
        try:
            if not p.is_file():
                result["error"] = (f"File not found: {p} "
                                   f"(it may have been moved, deleted, or removed by chain cleanup)")
                log("err", result["error"], {"postgen": True})
                return
            if spec["label"].lower() == FACE_SCRIPT:
                result["faceCheck"] = True
                kind, ctype, payload = _resolve_tool_source_image(source_image)
                if kind == "file":
                    verdict, detail = _compare_faces_detail(spec["cmd"], payload, p)
                else:
                    ext = (mimetypes.guess_extension(ctype) or ".png").lower()
                    with tempfile.TemporaryDirectory(prefix=".face-check-", dir=p.parent) as tmp:
                        src = Path(tmp) / ("source" + ext)
                        src.write_bytes(payload)
                        verdict, detail = _compare_faces_detail(spec["cmd"], src, p)
                result["verdict"] = verdict
                result["detail"] = detail
                if verdict is None:
                    result["error"] = "compare_faces did not return a verdict"
                else:
                    result["ok"] = True
                    log("sys" if verdict else "warn",
                        f"tools {spec['label']} on {p.name}: "
                        f"{detail or ('likely same person' if verdict else 'unlikely same person')}",
                        {"postgen": True})
                return
            if exts == VIDEO_EXTS:
                with _file_lock(p):
                    if not p.is_file():
                        result["error"] = (f"File not found: {p} "
                                           f"(it may have been moved, deleted, or removed by chain cleanup)")
                        log("err", result["error"], {"postgen": True})
                        return
                    ok, out_path = _run_script_step(p, spec["cmd"], exts, parallel=True)
            else:
                with _dir_lock(p.parent):
                    if not p.is_file():
                        result["error"] = (f"File not found: {p} "
                                           f"(it may have been moved, deleted, or removed by chain cleanup)")
                        log("err", result["error"], {"postgen": True})
                        return
                    cursor = _app_write_cursor()
                    before = _dir_snapshot(p.parent, exts)
                    ok = run_script(spec["cmd"], p)
                    out_path = (chain_output(p, before, exts,
                                             exclude=_app_writes_since(p.parent, cursor))
                                if ok else None)
            if not ok:
                result["error"] = f"{spec['label']} exited non-zero (see Post-gen console for details)"
                return
            register_session_file(out_path)
            in_place = out_path.resolve() == p.resolve()
            result.update({"ok": True, "output": str(out_path), "inPlace": in_place})
        except Exception as e:             # noqa: BLE001 - surfaced directly against the file in Tools
            result["error"] = str(e)
            log("err", f"tools {spec['label']} on {p.name} failed: {e}", {"postgen": True})
        finally:
            _record_tool_run(run_id, result)
            with _session_lock:
                PG_LIVE.discard(run_id)
            if result["ok"] and not result.get("faceCheck"):
                tail = (f"updated {p.name} in place" if result["inPlace"]
                        else f"-> {Path(result['output']).name}")
                msg = f"tools {spec['label']} {tail}"
            elif result["ok"]:
                msg = f"tools {spec['label']} finished for {p.name}"
            else:
                msg = f"tools {spec['label']} failed for {p.name}: {result['error']}"
            log("sys" if result["ok"] else "err", msg,
                {"postgen": True, "pgEnd": run_id, "toolRun": result})

    threading.Thread(target=run, daemon=True).start()
    return run_id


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


# --- workflows.json: two-step model chains -------------------------------------------
# Tracked in git (unlike user_config.json), so saved workflows ship with every push and
# every install. Each step keeps its own copy of the prompt record it was built from.
# Supports image -> video, image -> image, and video -> video (legacy {image, video}
# entries are normalised to {first, second} on read).
WORKFLOWS = ROOT / "workflows.json"
WORKFLOW_PAIRS = {("image", "video"), ("image", "image"), ("video", "video")}


def check_workflows(data):
    """The workflow list, validated and normalised. Raises ValueError on anything malformed."""
    wfs = data.get("workflows") if isinstance(data, dict) else None
    if not isinstance(wfs, list):
        raise ValueError("expected a 'workflows' list")
    out = []
    for w in wfs:
        if not (isinstance(w, dict) and _valid_id(w.get("id"))
                and isinstance(w.get("name"), str) and w["name"].strip()):
            raise ValueError("every workflow needs an integer id and a name")
        if "first" in w or "second" in w:
            steps = {}
            for slot in ("first", "second"):
                s = w.get(slot)
                if not (isinstance(s, dict) and s.get("kind") in ("image", "video")
                        and isinstance(s.get("svc"), str) and s["svc"]
                        and _valid_prompt(s.get("prompt"))):
                    raise ValueError(f"workflow '{w['name']}': {slot} step needs a kind, a model and a saved prompt")
                steps[slot] = {"kind": s["kind"], "svc": s["svc"], "prompt": s["prompt"]}
            if (steps["first"]["kind"], steps["second"]["kind"]) not in WORKFLOW_PAIRS:
                raise ValueError(f"workflow '{w['name']}': {steps['first']['kind']} -> {steps['second']['kind']} is not supported")
            out.append({"id": w["id"], "name": w["name"], "first": steps["first"], "second": steps["second"]})
        else:
            steps = {}
            for slot, kind in (("first", "image"), ("second", "video")):
                s = w.get(kind)
                if not (isinstance(s, dict) and isinstance(s.get("svc"), str) and s["svc"]
                        and _valid_prompt(s.get("prompt"))):
                    raise ValueError(f"workflow '{w['name']}': {kind} step needs a model and a saved prompt")
                steps[slot] = {"kind": kind, "svc": s["svc"], "prompt": s["prompt"]}
            out.append({"id": w["id"], "name": w["name"], "first": steps["first"], "second": steps["second"]})
    if len({w["id"] for w in out}) != len(out):
        raise ValueError("workflow ids must be unique")
    return {"workflows": out}


def read_workflows(path=None):
    path = path or WORKFLOWS
    with _cfg_lock:
        return check_workflows(json.loads(path.read_text(encoding="utf-8"))) if path.exists() \
            else {"workflows": []}


# --- config.json: prompt variables and post-gen scripts ---------------------------
# Machine-local and gitignored; edited on the page's Configuration tab. ensure_config()
# creates it on the first run, taking over the POSTVIDGEN_n / POSTIMGGEN_n lines that used
# to live in .env. Like user_config.json, a file that will not parse is never overwritten.
CONFIG = ROOT / "config.json"
DEFAULT_VARIABLES = {
    "time_of_day": ["morning", "day", "evening", "night"],
    "location": ["living room", "bedroom", "kitchen", "bathroom", "dining room", "hallway",
                 "backyard", "office"],
    "expression": ["bored", "annoyed", "impatient", "happy", "distracted"],
    "wardrobe": ["a t-shirt and jeans", "a hoodie", "a business shirt", "a suit", "a knitted jumper",
                 "a summer dress", "activewear", "pyjamas"],
}
CHAIN_KEEP_MODES = ("all", "last")
DEFAULT_CHAIN_KEEP = {"video": "all", "image": "all"}
# The AI detector loop's pass thresholds, one per scored head: Resemble's image
# score, Hive's ai_generated and deepfake. A candidate passes only when every one
# of the three sits at or below its threshold. 0.5 = "likely" territory on both.
DEFAULT_AI_CHECK = {"resemble": 0.5, "hiveAi": 0.5, "hiveDf": 0.5}
# The ai-gen_detection repo folder, as typed on the Configuration tab. Blank switches
# the whole AI check loop off (no checkbox, no thresholds on the page).
DEFAULT_AI_PATH = ""


def check_config(cfg):
    """A clean copy of cfg, scripts in slot order. Raises ValueError on anything malformed."""
    if not (isinstance(cfg, dict) and isinstance(cfg.get("variables"), dict)
            and isinstance(cfg.get("scripts"), dict)):
        raise ValueError("expected 'variables' and 'scripts' objects")
    variables, scripts, chain_keep = {}, {}, {}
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
    raw_keep = cfg.get("chainKeep", {})
    if not isinstance(raw_keep, dict):
        raise ValueError("chainKeep must be an object")
    extra_keep = set(raw_keep) - set(DEFAULT_CHAIN_KEEP)
    if extra_keep:
        raise ValueError(f"unknown chainKeep keys {sorted(extra_keep)}")
    for kind, default in DEFAULT_CHAIN_KEEP.items():
        val = raw_keep.get(kind, default)
        if not isinstance(val, str) or val not in CHAIN_KEEP_MODES:
            raise ValueError(f"chainKeep.{kind} must be one of {', '.join(CHAIN_KEEP_MODES)}")
        chain_keep[kind] = val
    raw_path = cfg.get("aiPath", DEFAULT_AI_PATH)
    if not isinstance(raw_path, str):
        raise ValueError("aiPath must be text - the ai-gen_detection repo folder")
    raw_ai = cfg.get("aiCheck", {})
    if not isinstance(raw_ai, dict):
        raise ValueError("aiCheck must be an object")
    extra_ai = set(raw_ai) - set(DEFAULT_AI_CHECK)
    if extra_ai:
        raise ValueError(f"unknown aiCheck keys {sorted(extra_ai)}")
    ai_check = {}
    for key, default in DEFAULT_AI_CHECK.items():
        val = raw_ai.get(key, default)
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not 0 <= val <= 1:
            raise ValueError(f"aiCheck.{key} must be a number between 0 and 1")
        ai_check[key] = float(val)
    return {"variables": variables, "scripts": scripts, "chainKeep": chain_keep,
            "aiCheck": ai_check, "aiPath": raw_path.strip()}


def read_config(path=None):
    path = path or CONFIG
    with _cfg_lock:            # Windows refuses to replace a file another thread has open
        text = path.read_text(encoding="utf-8") if path.exists() else '{"variables": {}, "scripts": {}}'
    return check_config(json.loads(text))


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
                cfg = read_config()
                variables, cfg_error = cfg["variables"], ""
                ai_check, ai_path = cfg["aiCheck"], cfg["aiPath"]
            except (OSError, ValueError) as e:
                variables, cfg_error = {}, f"{CONFIG.name} unreadable: {e}"
                ai_check, ai_path = dict(DEFAULT_AI_CHECK), DEFAULT_AI_PATH
            ai_ready, ai_err, _ = ai_status()
            with _session_lock:
                pg_live = sorted(PG_LIVE)
            return self._json(200, {
                "aiCheck": ai_check,
                "aiPath": ai_path,
                "aiReady": ai_ready,
                "aiError": ai_err,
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
                "variables": variables,
                "configError": cfg_error,
                "pgLive": pg_live,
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

        if path == "/api/workflows":
            return self._workflows()

        if path == "/api/tools/file":
            return self._tools_file()

        if path == "/api/tools/run-status":
            return self._tools_run_status()

        if path == "/api/tools/pg-status":
            return self._tools_pg_status()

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
        if path == "/api/workflows":
            return self._workflows(data)
        if path == "/api/call":
            return self._call(data)
        if path == "/api/save":
            return self._save(data)
        if path == "/api/loop-start":
            return self._loop_start()
        if path == "/api/ai-check":
            return self._ai_check(data)
        if path == "/api/pg-step":
            return self._pg_step(data)
        if path == "/api/loop-finish":
            return self._loop_finish(data)
        if path == "/api/tools/run-script":
            return self._tools_run_script(data)
        if path == "/api/tools/ai-check":
            return self._tools_ai_check(data)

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
                                "reachable": STATE["tunnel"] == "up"})

    def _call(self, data):
        url = data.get("url", "")
        if not url.startswith("http"):
            return self._json(400, {"error": "url must be absolute"})
        body = retarget_files(data.get("body"))
        res = call_api(data.get("method", "POST"), url, body, data.get("headers"))
        j = res.get("json")
        # fal returns request_id, BytePlus returns id. Kling
        # wraps the task in data{} and QwenCloud in output{} - and both top-level
        # request_ids name the HTTP call, not the job, so the nested id has to win or
        # history records the wrong thing.
        d = (j.get("data") or j.get("output")) if isinstance(j, dict) else None
        rid = (d.get("id") or d.get("task_id")) if isinstance(d, dict) else None
        rid = rid or ((j.get("requestId") or j.get("request_id") or j.get("id"))
                      if isinstance(j, dict) else None)
        STATE["history"].append({
            "ts": datetime.now(AEST).isoformat(timespec="seconds"),
            "url": url, "status": res["status"], "requestId": rid,
        })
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
                if data is not None:
                    cfg = check_config(data)
                    write_user_config(cfg, CONFIG)
            return self._json(200, dict(cfg, maxScripts=MAX_SCRIPTS))
        except (OSError, ValueError) as e:
            return self._json(500 if isinstance(e, OSError) else 400, {"error": f"{CONFIG.name}: {e}"})

    def _workflows(self, data=None):
        """Read workflows.json, or replace it with data (the whole list, validated)."""
        if not self._authed():
            return self._json(403, {"error": "reload the page for a current session token"})
        try:
            with _cfg_lock:
                wfs = read_workflows()          # raises on a corrupt file: never overwrite one
                if data is not None:
                    wfs = check_workflows(data)
                    write_user_config(wfs, WORKFLOWS)
            return self._json(200, wfs)
        except (OSError, ValueError) as e:
            return self._json(500 if isinstance(e, OSError) else 400, {"error": f"{WORKFLOWS.name}: {e}"})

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

    # --- AI detector loop endpoints ------------------------------------------------
    # All four are local-page-only: they spend real detector money and move files, the
    # same trust line /api/settings sits on.

    def _loop_local(self):
        return self._authed() and self._local_request()

    @staticmethod
    def _staged(raw):
        """A path the loop may touch: inside outputs/.ai-loop, and it exists."""
        if not isinstance(raw, str) or not raw:
            return None
        p = Path(raw)
        try:
            p.resolve().relative_to(AI_STAGING.resolve())
        except (ValueError, OSError):
            return None
        return p if p.exists() else None

    def _loop_start(self):
        if not self._loop_local():
            return self._json(403, {"error": "the AI check loop runs from the local page only"})
        ready, reason, _ = ai_status()
        if not ready:
            return self._json(400, {"error": reason})
        try:
            AI_STAGING.mkdir(exist_ok=True)
            _sweep_stale_staging()
            staging = AI_STAGING / f"loop-{secrets.token_hex(6)}"
            staging.mkdir()
        except OSError as e:
            return self._json(500, {"error": str(e)})
        return self._json(200, {"staging": str(staging)})

    def _ai_check(self, data):
        if not self._loop_local():
            return self._json(403, {"error": "the AI check loop runs from the local page only"})
        path = self._staged(data.get("path"))
        if not path or path.suffix.lower() not in IMAGE_EXTS:
            return self._json(400, {"error": "expected a staged image path"})
        # The script that produced this candidate, named by file only - the console line
        # never carries a script's full path.
        after = ""
        key = data.get("script")
        if isinstance(key, str) and key:
            spec = next((s for s in postgen_scripts(IMG_PREFIX) if s["key"] == key), None)
            if spec:
                after = f" [{Path(_argv(spec['cmd'])[0]).name}]"
        try:
            scores, ok, ratio = ai_check(path, data.get("thresholds"))
        except Exception as e:             # noqa: BLE001 - one line, surfaced to the page
            log("err", f"AI check {path.name}{after}: {e}", {"postgen": True, "aiCheck": True})
            return self._json(502, {"error": str(e)})
        log("sys" if ok else "warn",
            f"AI check {path.name}{after}: Resemble {scores['resemble']:.3f} ({scores['label']}), "
            f"Hive AI-gen {scores['hiveAi']:.3f}, deepfake {scores['hiveDf']:.3f} - "
            f"{'pass' if ok else 'above threshold'}",
            {"postgen": True, "aiCheck": True})
        return self._json(200, {"scores": scores, "pass": ok, "ratio": ratio})

    def _pg_step(self, data):
        """Run exactly one image post-gen script on a staged file, to completion. The
        loop drives scripts one at a time because it checks each output before deciding
        whether the next one runs at all."""
        if not self._loop_local():
            return self._json(403, {"error": "the AI check loop runs from the local page only"})
        path = self._staged(data.get("path"))
        if not path or media_kind(path)[0] != IMG_PREFIX:
            return self._json(400, {"error": "expected a staged image"})
        key = data.get("key")
        spec = next((s for s in postgen_scripts(IMG_PREFIX)
                     if s.get("key") == key), None) if isinstance(key, str) else None
        if not spec:
            return self._json(400, {"error": f"unknown image script {key}"})
        if spec["label"].lower() == FACE_SCRIPT:
            return self._json(400, {"error": "compare_faces runs as the generation gate, "
                                              "not as a loop step"})
        before = set(path.parent.iterdir())
        if not run_script(spec["cmd"], path):
            return self._json(500, {"error": f"{spec['label']} exited non-zero"})
        out = chain_output(path, before, IMAGE_EXTS)
        return self._json(200, {"output": str(out),
                                "script": Path(_argv(spec["cmd"])[0]).name})

    def _loop_finish(self, data):
        """Move the one keeper out to the save folder (proper name), delete the staging
        tree - every other candidate from the loop goes with it."""
        if not self._loop_local():
            return self._json(403, {"error": "the AI check loop runs from the local page only"})
        staging = self._staged(data.get("staging"))
        if not staging or not staging.is_dir():
            return self._json(400, {"error": "unknown staging folder"})
        keep = self._staged(data.get("keep")) if data.get("keep") else None
        final = None
        try:
            if keep and keep.is_file():
                dest_dir = self._dest_dir(data.get("dir"))
                name = self._out_name(dest_dir, keep.name, data.get("abbr"), data.get("input"))
                dest, n = dest_dir / name, 2
                while dest.exists():            # save_media's _2 suffix, for a move
                    dest = dest_dir / f"{dest.stem}_{n}{dest.suffix}"
                    n += 1
                _record_app_write(dest)
                shutil.move(str(keep), str(dest))
                final = dest
                register_session_file(final)
                log("sys", f"AI loop: kept {keep.name} -> {dest}")
            shutil.rmtree(staging, ignore_errors=True)
        except OSError as e:
            return self._json(500, {"error": str(e)})
        return self._json(200, {"path": str(final) if final else None})

    # --- Tools tab endpoints -------------------------------------------------------
    # Local-page-only and scoped strictly to files registered during this session.

    def _stream_file(self, code, path, start, length, ctype, extra=None):
        """Stream a bounded slice of path in 64 KB chunks; HEAD sends headers with no read."""
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command == "HEAD" or length <= 0:
            return
        remaining = length
        with open(path, "rb") as f:
            if start:
                f.seek(start)
            while remaining > 0:
                chunk = f.read(min(65536, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def _tools_file(self):
        """Serve a session-generated media file for thumbnail / lightbox preview on Tools,
        streaming bounded chunks for Range requests and skipping reads for HEAD / 304."""
        if not self._loop_local():
            return self._json(403, {"error": "Tools media preview runs from the local page only"})
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        raw = (q.get("path") or [""])[0]
        p, code, msg = _session_file(raw)
        if not p:
            return self._json(code, {"error": msg})
        if not media_kind(p)[0]:
            return self._json(400, {"error": "not a supported image or video file"})
        ctype = MEDIA_MIME.get(p.suffix.lower()) or mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        if not ctype.startswith(("image/", "video/")):
            ctype = "application/octet-stream"
        try:
            st = p.stat()
        except OSError as e:
            return self._json(404, {"error": f"File not found: {p} ({e})"})
        size = st.st_size
        etag = f'"{st.st_mtime_ns:x}-{size:x}"'
        hdrs = {
            "Cache-Control": "private, max-age=300",
            "ETag": etag,
            "X-Content-Type-Options": "nosniff",
            "Accept-Ranges": "bytes",
        }
        rng = self.headers.get("Range")
        if not rng and self.headers.get("If-None-Match") == etag:
            return self._send(304, b"", ctype, hdrs)
        if rng and rng.startswith("bytes="):
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip())
            if not m or not (m.group(1) or m.group(2)):
                return self._send(416, b"", ctype, {**hdrs, "Content-Range": f"bytes */{size}"})
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            else:
                suffix = int(m.group(2))
                if suffix <= 0:
                    return self._send(416, b"", ctype, {**hdrs, "Content-Range": f"bytes */{size}"})
                start = max(size - suffix, 0)
                end = size - 1
            if size == 0 or start >= size or start > end:
                return self._send(416, b"", ctype, {**hdrs, "Content-Range": f"bytes */{size}"})
            end = min(end, size - 1)
            return self._stream_file(206, p, start, end - start + 1, ctype,
                                     {**hdrs, "Content-Range": f"bytes {start}-{end}/{size}"})
        return self._stream_file(200, p, 0, size, ctype, hdrs)

    def _tools_run_status(self):
        if not self._loop_local():
            return self._json(403, {"error": "Tools runs from the local page only"})
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        run_id = (q.get("id") or [""])[0]
        with _session_lock:
            entry = TOOL_RUNS_ACTIVE.get(run_id) or TOOL_RUNS.get(run_id)
        if not entry:
            return self._json(404, {"error": "unknown tool run id"})
        return self._json(200, entry)

    def _tools_pg_status(self):
        if not self._loop_local():
            return self._json(403, {"error": "Tools runs from the local page only"})
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        pg_id = (q.get("id") or [""])[0]
        with _session_lock:
            entry = PG_HISTORY_ACTIVE.get(pg_id) or PG_HISTORY.get(pg_id)
        if not entry:
            return self._json(404, {"error": "unknown post-gen run id"})
        return self._json(200, entry)

    def _tools_run_script(self, data):
        """Trigger one configured post-gen script on any session media file in its own folder."""
        if not self._loop_local():
            return self._json(403, {"error": "Tools scripts run from the local page only"})
        if not isinstance(data, dict):
            return self._json(400, {"error": "expected a JSON object"})
        p, code, msg = _session_file(data.get("path"))
        if not p:
            return self._json(code, {"error": msg})
        prefix, exts = media_kind(p)
        if not prefix:
            return self._json(400, {"error": f"{p.name} is neither a supported image nor video"})
        key = data.get("key")
        spec = next((s for s in postgen_scripts(prefix)
                     if s.get("key") == key), None) if isinstance(key, str) else None
        if not spec:
            kind_name = "video" if prefix == VID_PREFIX else "image"
            return self._json(400, {"error": f"script {key!r} is not configured for {kind_name} files"})
        source_image = None
        if spec["label"].lower() == FACE_SCRIPT:
            source_image = data.get("sourceImage")
            try:
                _resolve_tool_source_image(source_image)
            except ValueError as e:
                return self._json(400, {"error": str(e)})
        run_id = start_tool_script(p, spec, exts, source_image=source_image)
        return self._json(200, {"ok": True, "runId": run_id, "label": spec["label"],
                                "scriptKey": spec["key"]})

    def _tools_ai_check(self, data):
        """Manually run the Resemble.ai + Hivedetect check on a session image file."""
        if not self._loop_local():
            return self._json(403, {"error": "AI check runs from the local page only"})
        if not isinstance(data, dict):
            return self._json(400, {"error": "expected a JSON object"})
        ready, reason, _ = ai_status()
        if not ready:
            return self._json(400, {"error": reason})
        p, code, msg = _session_file(data.get("path"))
        if not p:
            return self._json(code, {"error": msg})
        if p.suffix.lower() not in IMAGE_EXTS:
            return self._json(400, {"error": "AI check supports image files only"})
        raw_thr = data.get("thresholds")
        try:
            if raw_thr is not None:
                eff_thr = _validate_ai_thresholds(raw_thr)
            else:
                try:
                    cfg_thr = read_config().get("aiCheck") or dict(DEFAULT_AI_CHECK)
                except (OSError, ValueError):
                    cfg_thr = dict(DEFAULT_AI_CHECK)
                eff_thr = _validate_ai_thresholds(cfg_thr)
        except ValueError as e:
            return self._json(400, {"error": str(e)})
        try:
            scores, ok, ratio = ai_check(p, eff_thr)
        except Exception as e:             # noqa: BLE001 - reported directly against the file
            log("err", f"AI check {p.name}: {e}", {"postgen": True, "aiCheck": True})
            return self._json(502, {"error": str(e)})
        log("sys" if ok else "warn",
            f"AI check {p.name}: Resemble {scores['resemble']:.3f} ({scores['label']}), "
            f"Hive AI-gen {scores['hiveAi']:.3f}, deepfake {scores['hiveDf']:.3f} - "
            f"{'pass' if ok else 'above threshold'}",
            {"postgen": True, "aiCheck": True})
        return self._json(200, {"scores": scores, "pass": ok, "ratio": ratio,
                                "thresholds": eff_thr})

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
    threading.Thread(target=start_tunnel, daemon=True).start()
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
