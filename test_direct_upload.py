#!/usr/bin/env python3
"""Direct upload mode: provider-native media transport, fallbacks, redaction, and live mode switch."""
import base64
import io
import json
import tempfile
import urllib.error
from pathlib import Path
from unittest import mock

import server


class _FakeResp:
    def __init__(self, body, status=200, headers=None):
        self._raw = body.encode("utf-8") if isinstance(body, str) else body
        self.status = status
        self.headers = headers or {}

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _with_env(env_map, mode="direct"):
    """Context helper patching CONFIG, UPLOADS, env keys, and clearing caches."""
    class _Ctx:
        def __enter__(self_ctx):
            self_ctx.tmp = tempfile.TemporaryDirectory()
            d = Path(self_ctx.tmp.name)
            self_ctx.uploads = d / "uploads"
            self_ctx.uploads.mkdir()
            self_ctx.cfg_path = d / "config.json"
            self_ctx.cfg_path.write_text(
                json.dumps({"uploadMode": mode, "variables": {}, "scripts": {}}),
                encoding="utf-8",
            )
            self_ctx.pidfile = d / ".server.pid"
            self_ctx.fal_record = d / ".fal_uploads.json"
            self_ctx.old = (server.UPLOADS, server.CONFIG, server.PIDFILE, server.FAL_UPLOADS_FILE,
                            dict(server.STATE))
            server.UPLOADS = self_ctx.uploads
            server.CONFIG = self_ctx.cfg_path
            server.PIDFILE = self_ctx.pidfile
            server.FAL_UPLOADS_FILE = self_ctx.fal_record
            server._fal_files = None
            server._direct_cache.clear()
            server._fal_token.update({"key": "", "token": "", "token_type": "", "base_url": "", "expires": 0.0})
            self_ctx.patcher = mock.patch.object(server, "load_env", return_value=dict(env_map))
            self_ctx.patcher.start()
            return self_ctx

        def __exit__(self_ctx, *a):
            self_ctx.patcher.stop()
            server.UPLOADS, server.CONFIG, server.PIDFILE, server.FAL_UPLOADS_FILE, old_state = self_ctx.old
            server._fal_files = None
            server.STATE.clear()
            server.STATE.update(old_state)
            server._direct_cache.clear()
            self_ctx.tmp.cleanup()
    return _Ctx()


def test_inline_providers():
    png = b"\x89PNG\r\n\x1a\nfake-png"
    jpg = b"\xff\xd8\xff\xe0fake-jpg"
    keys = {
        "KLINGAI_API_KEY": "api-key-kling-test1234",
        "BYTEPLUS_API_KEY": "bp-secret-12345678",
        "QWENCLOUD_API_KEY": "sk-ws-test12345678",
        "BFL_API_KEY": "bfl-test-12345678",
        "BRIA_API_KEY": "bria-test-12345678",
    }
    with _with_env(keys, mode="direct") as ctx:
        (ctx.uploads / "aaaa1111_face.png").write_bytes(png)
        (ctx.uploads / "bbbb2222_shot.jpg").write_bytes(jpg)
        u_png = "http://127.0.0.1:8787/files/aaaa1111_face.png"
        u_jpg = "https://stale.trycloudflare.com/files/bbbb2222_shot.jpg"
        u_ext = "https://cdn.example.com/files/not_ours.png"

        # Kling image -> data URI; external URLs untouched
        body, hdrs = server.prepare_call_media(
            "https://api-singapore.klingai.com/image-to-video/kling-3.0",
            {"contents": [{"type": "image", "url": u_png}, {"type": "image", "url": u_ext}]},
        )
        assert body["contents"][0]["url"] == "data:image/png;base64," + base64.b64encode(png).decode()
        assert body["contents"][1]["url"] == u_ext
        assert hdrs == {}

        # BytePlus image -> data URI
        body, _ = server.prepare_call_media(
            "https://ark.ap-southeast.bytepluses.com/api/v3/images/generations",
            {"image": [u_jpg]},
        )
        assert body["image"][0] == "data:image/jpeg;base64," + base64.b64encode(jpg).decode()

        # Qwen-Image -> data URI (no OSS header needed)
        body, hdrs = server.prepare_call_media(
            "https://dashscope-intl.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation",
            {"model": "qwen-image-3.0-pro", "input": {"messages": [{"content": [{"image": u_png}]}]}},
        )
        assert body["input"]["messages"][0]["content"][0]["image"].startswith("data:image/png;base64,")
        assert "X-DashScope-OssResourceResolve" not in hdrs

        # bfl.ai Kontext -> raw base64 (no data: prefix)
        body, _ = server.prepare_call_media(
            "https://api.bfl.ai/v1/flux-kontext-pro",
            {"input_image": u_png, "prompt": "keep"},
        )
        assert body["input_image"] == base64.b64encode(png).decode()

        # Bria v2 -> raw base64 (no data: prefix)
        body, _ = server.prepare_call_media(
            "https://engine.prod.bria-api.com/v2/image/edit/relight",
            {"image": u_jpg},
        )
        assert body["image"] == base64.b64encode(jpg).decode()


def test_qwen_video_uses_dashscope_oss():
    mp4 = b"\x00\x00\x00\x18ftypmp42fakevideo"
    png = b"\x89PNG\r\n\x1a\nframe"
    keys = {"QWENCLOUD_API_KEY": "sk-ws-secret999999"}
    calls = []

    def fake_urlopen(req, timeout=30):
        calls.append((req.get_method(), req.full_url, dict(req.header_items())))
        if "action=getPolicy" in req.full_url:
            return _FakeResp(json.dumps({
                "data": {
                    "upload_host": "https://dashscope-oss.example/upload",
                    "upload_dir": "temp/wan",
                    "oss_access_key_id": "ak",
                    "signature": "sig-secret-12345",
                    "policy": "pol",
                    "x_oss_object_acl": "private",
                    "x_oss_forbid_overwrite": "true",
                }
            }))
        # Multipart upload: ensure 'file' part is last
        assert b'name="file";' in req.data
        assert req.data.rfind(b'name="file";') > req.data.rfind(b'name="key"')
        return _FakeResp("", status=200)

    with _with_env(keys, mode="direct") as ctx, mock.patch.object(server.urllib.request, "urlopen", side_effect=fake_urlopen):
        (ctx.uploads / "v1_clip.mp4").write_bytes(mp4)
        (ctx.uploads / "i1_ref.png").write_bytes(png)
        body, hdrs = server.prepare_call_media(
            "https://dashscope-intl.aliyuncs.com/api/v1/services/aigc/video-generation/video-synthesis",
            {
                "model": "wan3.0-video-prime",
                "input": {"media": [
                    {"type": "first_frame", "url": "http://127.0.0.1:8787/files/i1_ref.png"},
                    {"type": "reference_video", "url": "http://127.0.0.1:8787/files/v1_clip.mp4"},
                ]},
            },
        )
        assert hdrs.get("X-DashScope-OssResourceResolve") == "enable"
        assert body["input"]["media"][0]["url"].startswith("oss://temp/wan/")
        assert body["input"]["media"][1]["url"].startswith("oss://temp/wan/")
        assert len(calls) == 4  # 2 policy + 2 upload

        # Second call reuses cache -> 0 new HTTP requests
        body2, hdrs2 = server.prepare_call_media(
            "https://dashscope-intl.aliyuncs.com/api/v1/services/aigc/video-generation/video-synthesis",
            {
                "model": "wan3.0-video-prime",
                "input": {"media": [{"type": "reference_video", "url": "http://127.0.0.1:8787/files/v1_clip.mp4"}]},
            },
        )
        assert body2["input"]["media"][0]["url"] == body["input"]["media"][1]["url"]
        assert hdrs2.get("X-DashScope-OssResourceResolve") == "enable"
        assert len(calls) == 4


def test_fal_cdn_and_freeimage_fallback():
    png = b"\x89PNG\r\n\x1a\nfaltest"
    mp4 = b"\x00\x00\x00\x18ftypmp42klingvid"
    keys = {
        "FAL_KEY": "fal-secret-key-99999",
        "KLINGAI_API_KEY": "api-key-kling-test1234",
        "BRIA_API_KEY": "bria-test-12345678",
    }
    seen = []

    def fake_urlopen(req, timeout=30):
        seen.append(req.full_url)
        if "storage/auth/token" in req.full_url:
            return _FakeResp(json.dumps({
                "token": "tok-secret-abcdef123",
                "token_type": "Bearer",
                "base_url": "https://v3.fal.media",
                "expires_at": "2099-01-01T00:00:00Z",
            }))
        if req.full_url == "https://v3.fal.media/files/upload":
            return _FakeResp(json.dumps({"access_url": "https://v3.fal.media/files/mock/uploaded.bin"}))
        raise AssertionError(f"unexpected url {req.full_url}")

    with _with_env(keys, mode="direct") as ctx, mock.patch.object(server.urllib.request, "urlopen", side_effect=fake_urlopen):
        (ctx.uploads / "f1_img.png").write_bytes(png)
        (ctx.uploads / "f2_vid.mp4").write_bytes(mp4)

        # fal.ai uses fal CDN
        body, _ = server.prepare_call_media(
            "https://queue.fal.run/blackforestlabs/flux-3/edit-image",
            {"image_urls": ["http://127.0.0.1:8787/files/f1_img.png"]},
        )
        assert body["image_urls"] == ["https://v3.fal.media/files/mock/uploaded.bin"]

        # Kling video input also uses fal CDN when FAL_KEY is set
        body, _ = server.prepare_call_media(
            "https://api-singapore.klingai.com/motion-control/kling-3.0",
            {"contents": [{"type": "video", "url": "http://127.0.0.1:8787/files/f2_vid.mp4"}]},
        )
        assert body["contents"][0]["url"] == "https://v3.fal.media/files/mock/uploaded.bin"
        # Token fetched once, reused across both uploads
        assert sum("storage/auth/token" in u for u in seen) == 1

    # Bria v1 with NO FAL_KEY falls back to freeimage.host when FREEIMAGE_API_KEY is set
    def fake_freeimage(req, timeout=30):
        assert req.full_url == server.FREEIMAGE_UPLOAD_URL
        return _FakeResp(json.dumps({"status_code": 200, "image": {"url": "https://iili.io/mock123.png"}}))

    with _with_env({"BRIA_API_KEY": "bria-key-12345", "FREEIMAGE_API_KEY": "fi-secret-987654"}, mode="direct") as ctx, \
            mock.patch.object(server.urllib.request, "urlopen", side_effect=fake_freeimage):
        (ctx.uploads / "car.png").write_bytes(png)
        body, _ = server.prepare_call_media(
            "https://engine.prod.bria-api.com/v1/product/vehicle/harmonize",
            {"image_url": "http://127.0.0.1:8787/files/car.png"},
        )
        assert body["image_url"] == "https://iili.io/mock123.png"

    # Missing both FAL_KEY and FREEIMAGE_API_KEY on Bria v1 when auto-fetch fails -> clear actionable error
    with _with_env({"BRIA_API_KEY": "bria-key-12345"}, mode="direct") as ctx, \
            mock.patch.object(server, "fetch_freeimage_key", side_effect=ValueError("offline")):
        (ctx.uploads / "car.png").write_bytes(png)
        try:
            server.prepare_call_media(
                "https://engine.prod.bria-api.com/v1/product/vehicle/harmonize",
                {"image_url": "http://127.0.0.1:8787/files/car.png"},
            )
            raise AssertionError("expected ValueError")
        except ValueError as e:
            assert "FAL_KEY or FREEIMAGE_API_KEY" in str(e) and "Tunnel" in str(e)

    # Auto-fetch succeeds on first use when FAL_KEY and FREEIMAGE_API_KEY are absent
    with _with_env({"BRIA_API_KEY": "bria-key-12345"}, mode="direct") as ctx, \
            mock.patch.object(server, "fetch_freeimage_key", return_value="abcdef0123456789abcdef0123456789") as mf, \
            mock.patch.object(server.urllib.request, "urlopen", side_effect=fake_freeimage):
        (ctx.uploads / "car2.png").write_bytes(png)
        body, _ = server.prepare_call_media(
            "https://engine.prod.bria-api.com/v1/product/vehicle/harmonize",
            {"image_url": "http://127.0.0.1:8787/files/car2.png"},
        )
        assert body["image_url"] == "https://iili.io/mock123.png"
        assert mf.call_count == 1

    # Kling video with NO FAL_KEY -> clear error (freeimage is images-only)
    with _with_env({"KLINGAI_API_KEY": "api-key-kling-test1234", "FREEIMAGE_API_KEY": "fi-secret-987654"}, mode="direct") as ctx:
        (ctx.uploads / "clip.mp4").write_bytes(mp4)
        try:
            server.prepare_call_media(
                "https://api-singapore.klingai.com/motion-control/kling-3.0",
                {"contents": [{"type": "video", "url": "http://127.0.0.1:8787/files/clip.mp4"}]},
            )
            raise AssertionError("expected ValueError")
        except ValueError as e:
            assert "FAL_KEY" in str(e) and "Tunnel" in str(e)


def test_secret_redaction_on_upload_errors():
    png = b"\x89PNG\r\n\x1a\nleakcheck"
    secret = "fi-SUPERSECRET-TOKEN-9999"

    def boom_fi(req, timeout=30):
        raise urllib.error.HTTPError(
            req.full_url, 403, "Forbidden", {},
            io.BytesIO(f"rejected key={secret}".encode()),
        )

    with _with_env({"BRIA_API_KEY": "bria-key-12345", "FREEIMAGE_API_KEY": secret}, mode="direct") as ctx, \
            mock.patch.object(server.urllib.request, "urlopen", side_effect=boom_fi):
        (ctx.uploads / "x.png").write_bytes(png)
        try:
            server.prepare_call_media(
                "https://engine.prod.bria-api.com/v1/product/vehicle/harmonize",
                {"image_url": "http://127.0.0.1:8787/files/x.png"},
            )
            raise AssertionError("expected ValueError")
        except ValueError as e:
            assert secret not in str(e), f"secret leaked in error: {e}"

    # fal CDN token + key redacted on 500 error
    fal_secret = "fal-SUPERSECRET-99999"
    tok_secret = "tok-SUPERSECRET-88888"

    def boom_fal(req, timeout=30):
        if "storage/auth/token" in req.full_url:
            return _FakeResp(json.dumps({
                "token": tok_secret, "token_type": "Bearer",
                "base_url": "https://v3.fal.media", "expires_at": "2099-01-01T00:00:00Z",
            }))
        raise urllib.error.HTTPError(
            req.full_url, 500, "Server Error", {},
            io.BytesIO(f"bad token={tok_secret} key={fal_secret}".encode()),
        )

    with _with_env({"FAL_KEY": fal_secret}, mode="direct") as ctx, \
            mock.patch.object(server, "fetch_freeimage_key", side_effect=ValueError("offline")), \
            mock.patch.object(server.urllib.request, "urlopen", side_effect=boom_fal):
        (ctx.uploads / "f.png").write_bytes(png)
        try:
            server.prepare_call_media(
                "https://queue.fal.run/blackforestlabs/flux-3/edit-image",
                {"image_urls": ["http://127.0.0.1:8787/files/f.png"]},
            )
            raise AssertionError("expected ValueError")
        except ValueError as e:
            assert fal_secret not in str(e) and tok_secret not in str(e), f"secret leaked: {e}"

    # DashScope signature + key redacted on OSS error
    qwen_secret = "sk-ws-SUPERSECRET-7777"
    sig_secret = "sig-SUPERSECRET-6666"

    def boom_oss(req, timeout=30):
        if "action=getPolicy" in req.full_url:
            return _FakeResp(json.dumps({"data": {
                "upload_host": "https://oss.example/up", "upload_dir": "temp",
                "oss_access_key_id": "ak", "signature": sig_secret, "policy": "pol",
            }}))
        raise urllib.error.HTTPError(
            req.full_url, 403, "Forbidden", {},
            io.BytesIO(f"sig={sig_secret} key={qwen_secret}".encode()),
        )

    with _with_env({"QWENCLOUD_API_KEY": qwen_secret}, mode="direct") as ctx, \
            mock.patch.object(server.urllib.request, "urlopen", side_effect=boom_oss):
        (ctx.uploads / "v.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
        try:
            server.prepare_call_media(
                "https://dashscope-intl.aliyuncs.com/api/v1/services/aigc/video-generation/video-synthesis",
                {"model": "wan3.0-video", "input": {"media": [{"url": "http://127.0.0.1:8787/files/v.mp4"}]}},
            )
            raise AssertionError("expected ValueError")
        except ValueError as e:
            assert qwen_secret not in str(e) and sig_secret not in str(e), f"secret leaked: {e}"


def test_fal_401_retry_multipart_and_auth_no_fallback():
    png = b"\x89PNG\r\n\x1a\n" + b"A" * 24
    calls = []

    # 1) 401 on first upload refreshes token (force=True) and succeeds on retry
    def retry_once(req, timeout=30):
        calls.append(req.full_url)
        if "storage/auth/token" in req.full_url:
            n = sum("storage/auth/token" in u for u in calls)
            return _FakeResp(json.dumps({
                "token": f"tok-round-{n}", "token_type": "Bearer",
                "base_url": "https://v3.fal.media", "expires_at": "2099-01-01T00:00:00Z",
            }))
        if req.get_header("Authorization") == "Bearer tok-round-1":
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"expired"))
        return _FakeResp(json.dumps({"access_url": "https://v3.fal.media/files/retried.png"}))

    with _with_env({"FAL_KEY": "fal-key-123456789"}, mode="direct") as ctx, \
            mock.patch.object(server.urllib.request, "urlopen", side_effect=retry_once):
        (ctx.uploads / "r.png").write_bytes(png)
        body, _ = server.prepare_call_media(
            "https://queue.fal.run/blackforestlabs/flux-3/edit-image",
            {"image_urls": ["http://127.0.0.1:8787/files/r.png"]},
        )
        assert body["image_urls"] == ["https://v3.fal.media/files/retried.png"]
        assert sum("storage/auth/token" in u for u in calls) == 2

    # 2) fal 5xx falls back to freeimage.host when FREEIMAGE_API_KEY is set
    def fal_503_then_fi(req, timeout=30):
        if "storage/auth/token" in req.full_url:
            raise urllib.error.HTTPError(req.full_url, 503, "Unavailable", {}, io.BytesIO(b"down"))
        if req.full_url == server.FREEIMAGE_UPLOAD_URL:
            return _FakeResp(json.dumps({"status_code": 200, "image": {"url": "https://iili.io/fallback.png"}}))
        raise AssertionError(f"unexpected {req.full_url}")

    with _with_env({"FAL_KEY": "fal-key-123456789", "FREEIMAGE_API_KEY": "fi-key-123456789"}, mode="direct") as ctx, \
            mock.patch.object(server.urllib.request, "urlopen", side_effect=fal_503_then_fi):
        (ctx.uploads / "fb.png").write_bytes(png)
        body, _ = server.prepare_call_media(
            "https://queue.fal.run/blackforestlabs/flux-3/edit-image",
            {"image_urls": ["http://127.0.0.1:8787/files/fb.png"]},
        )
        assert body["image_urls"] == ["https://iili.io/fallback.png"]

    # 3) fal 401 auth failure must NOT silently publish to freeimage.host
    def fal_401_bad_key(req, timeout=30):
        if "storage/auth/token" in req.full_url:
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"bad key"))
        raise AssertionError("must not fall back to freeimage on auth error")

    with _with_env({"FAL_KEY": "fal-bad-key-12345", "FREEIMAGE_API_KEY": "fi-key-123456789"}, mode="direct") as ctx, \
            mock.patch.object(server.urllib.request, "urlopen", side_effect=fal_401_bad_key):
        (ctx.uploads / "priv.png").write_bytes(png)
        try:
            server.prepare_call_media(
                "https://queue.fal.run/blackforestlabs/flux-3/edit-image",
                {"image_urls": ["http://127.0.0.1:8787/files/priv.png"]},
            )
            raise AssertionError("expected auth error")
        except ValueError as e:
            assert "401" in str(e)

    # 4) Streaming multipart path (> FAL_MULTIPART_THRESHOLD)
    mp_parts = []

    def fake_mp(req, timeout=30):
        if "storage/auth/token" in req.full_url:
            return _FakeResp(json.dumps({
                "token": "tok-mp", "token_type": "Bearer",
                "base_url": "https://v3.fal.media", "expires_at": "2099-01-01T00:00:00Z",
            }))
        if req.full_url.endswith("/files/upload/multipart"):
            return _FakeResp(json.dumps({"access_url": "https://v3.fal.media/files/mp/big.mp4", "uploadId": "up1"}))
        if "/multipart/up1/" in req.full_url and req.get_method() == "PUT":
            mp_parts.append(req.data)
            return _FakeResp("", headers={"etag": f"etag-{len(mp_parts)}"})
        if req.full_url.endswith("/multipart/up1/complete"):
            payload = json.loads(req.data.decode())
            assert len(payload["parts"]) == 3
            return _FakeResp("{}")
        raise AssertionError(f"unexpected {req.full_url}")

    with _with_env({"FAL_KEY": "fal-key-123456789"}, mode="direct") as ctx, \
            mock.patch.object(server, "FAL_MULTIPART_THRESHOLD", 10), \
            mock.patch.object(server, "FAL_MULTIPART_CHUNK", 10), \
            mock.patch.object(server.urllib.request, "urlopen", side_effect=fake_mp):
        big = b"\x00\x00\x00\x18ftypmp42" + b"Z" * 15  # 27 bytes -> 3 chunks (10, 10, 7)
        (ctx.uploads / "big.mp4").write_bytes(big)
        body, _ = server.prepare_call_media(
            "https://queue.fal.run/fal-ai/kling-video/v2.6/pro/image-to-video",
            {"video_url": "http://127.0.0.1:8787/files/big.mp4"},
        )
        assert body["video_url"] == "https://v3.fal.media/files/mp/big.mp4"
        assert b"".join(mp_parts) == big


def test_qwen_inline_size_boundary_and_gemini_fallback():
    big_png = b"\x89PNG\r\n\x1a\n" + b"X" * 32

    def fake_oss(req, timeout=30):
        if "action=getPolicy" in req.full_url:
            return _FakeResp(json.dumps({"data": {
                "upload_host": "https://oss.example/up", "upload_dir": "temp/img",
                "oss_access_key_id": "ak", "signature": "sig", "policy": "pol",
            }}))
        return _FakeResp("", status=200)

    with _with_env({"QWENCLOUD_API_KEY": "sk-ws-test12345678", "GEMINI_API_KEY": "AIzaTestKey12345678"}, mode="direct") as ctx, \
            mock.patch.object(server, "QWEN_INLINE_MAX", 16), \
            mock.patch.object(server.urllib.request, "urlopen", side_effect=fake_oss):
        (ctx.uploads / "big.png").write_bytes(big_png)
        body, hdrs = server.prepare_call_media(
            "https://dashscope-intl.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation",
            {"model": "qwen-image-3.0-pro", "input": {"img": "http://127.0.0.1:8787/files/big.png"}},
        )
        assert body["input"]["img"].startswith("oss://temp/img/")
        assert hdrs.get("X-DashScope-OssResourceResolve") == "enable"

        # Gemini direct URL survival -> inline data URI
        gbody, _ = server.prepare_call_media(
            "https://generativelanguage.googleapis.com/v1beta/interactions",
            {"url": "http://127.0.0.1:8787/files/big.png"},
        )
        assert gbody["url"].startswith("data:image/png;base64,")


def test_tunnel_mode_unchanged_and_live_switch():
    with _with_env({"KLINGAI_API_KEY": "api-key-kling-test1234"}, mode="tunnel") as ctx:
        (ctx.uploads / "p.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        server.STATE["tunnel"] = "up"
        server.STATE["public_base"] = "https://live.trycloudflare.com"
        body, hdrs = server.prepare_call_media(
            "https://api-singapore.klingai.com/image-to-video/kling-3.0",
            {"url": "http://127.0.0.1:8787/files/p.png"},
        )
        assert body["url"] == "https://live.trycloudflare.com/files/p.png" and hdrs == {}

        # Switching to direct stops tunnel, sets state, writes server PID for stop.bat
        server.apply_upload_mode("direct")
        assert server.STATE["tunnel"] == "direct"
        assert server.STATE["public_base"] == ""
        assert json.loads(ctx.pidfile.read_text()) == {"server": server.os.getpid()}

        # Switching direct -> tunnel invokes start_tunnel with the new generation; stale gen is a no-op
        started_gens = []
        with mock.patch.object(server, "start_cloudflared", side_effect=lambda g=None: started_gens.append(g)), \
                mock.patch.object(server, "TUNNEL_SSH_HOST", ""):
            server.apply_upload_mode("tunnel")
            stale_gen = server._tunnel_gen - 1
            server.start_tunnel(stale_gen)
            assert stale_gen not in started_gens
            server.apply_upload_mode("direct")
            assert server.STATE["tunnel"] == "direct"


def test_fetch_freeimage_key_and_save_env():
    html = '<h2>API Key</h2>\n<input id="code" type="text" value="0123456789abcdef0123456789abcdef" readonly="">'
    with tempfile.TemporaryDirectory() as d:
        env = Path(d) / ".env"
        env.write_text("KLINGAI_API_KEY=keep-me\n# FREEIMAGE_API_KEY=\n", encoding="utf-8")
        with mock.patch.object(server.urllib.request, "urlopen", return_value=_FakeResp(html)):
            got = server.fetch_freeimage_key(env_path=env)
        assert got == "0123456789abcdef0123456789abcdef"
        text = env.read_text(encoding="utf-8")
        assert "KLINGAI_API_KEY=keep-me\n" in text
        assert "FREEIMAGE_API_KEY=0123456789abcdef0123456789abcdef\n" in text
        assert "# FREEIMAGE_API_KEY=" not in text

        # Appending when no placeholder line exists
        env2 = Path(d) / ".env2"
        env2.write_text("FAL_KEY=xyz", encoding="utf-8")
        with mock.patch.object(server.urllib.request, "urlopen", return_value=_FakeResp(html)):
            server.fetch_freeimage_key(env_path=env2)
        assert env2.read_text(encoding="utf-8") == "FAL_KEY=xyz\nFREEIMAGE_API_KEY=0123456789abcdef0123456789abcdef\n"


class _SyncThread:
    """Runs the target on start(), so the off-thread fal deletes are deterministic here."""
    def __init__(self, target=None, args=(), daemon=None):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


def test_fal_cdn_inputs_deleted_when_job_ends():
    png = b"\x89PNG\r\n\x1a\ncleanup"
    keys = {"FAL_KEY": "fal-secret-key-99999", "KLINGAI_API_KEY": "api-key-kling-test1234"}
    uploads, deleted, lifecycle = iter(range(100)), [], []
    provider = {}  # url -> canned provider JSON for the /api/call under test

    def fake_urlopen(req, timeout=30):
        url = req.full_url
        if "storage/auth/token" in url:
            return _FakeResp(json.dumps({"token": "tok", "token_type": "Bearer",
                                         "base_url": "https://v3.fal.media",
                                         "expires_at": "2099-01-01T00:00:00Z"}))
        if url == "https://v3.fal.media/files/upload":
            lifecycle.append(req.get_header("X-fal-object-lifecycle-preference"))
            return _FakeResp(json.dumps({"access_url": f"https://v3.fal.media/files/m/{next(uploads)}.bin"}))
        if url == server.FAL_DELETE_URL:
            assert req.get_header("Authorization") == "Key fal-secret-key-99999"
            deleted.append(json.loads(req.data)["file_url"])
            return _FakeResp("")
        if url in provider:
            return _FakeResp(json.dumps(provider[url]))
        raise AssertionError(f"unexpected url {url}")

    class H:
        _call_send = server.Handler._call_send

        def _json(self, code, obj):
            self.out = obj

    def call(url, body=None, method="POST"):
        h = H()
        server.Handler._call(h, {"url": url, "body": body, "method": method})
        return h.out

    sub = "https://queue.fal.run/fal-ai/x"
    poll = "https://queue.fal.run/fal-ai/x/requests/r1/status"
    with _with_env(keys, mode="direct") as ctx, \
            mock.patch.object(server.urllib.request, "urlopen", side_effect=fake_urlopen), \
            mock.patch.object(server.threading, "Thread", _SyncThread):
        (ctx.uploads / "c1_img.png").write_bytes(png)
        local = "http://127.0.0.1:8787/files/c1_img.png"

        # Queued job: input uploaded with an expiry request, recorded against the job, kept while running
        provider[sub] = {"request_id": "r1", "status": "IN_QUEUE"}
        call(sub, {"image_url": local})
        assert json.loads(lifecycle[0]) == {"expiration_duration_seconds": 86400}
        rec = json.loads(ctx.fal_record.read_text())
        assert rec["https://v3.fal.media/files/m/0.bin"]["jobs"] == ["r1"] and not deleted
        provider[poll] = {"request_id": "r1", "status": "IN_PROGRESS"}
        call(poll, method="GET")
        assert not deleted

        # A second job reusing the cached upload keeps it alive past the first job's end
        provider[sub] = {"request_id": "r2", "status": "IN_QUEUE"}
        call(sub, {"image_url": local})
        assert len(lifecycle) == 1  # cache hit, no re-upload
        provider[poll] = {"request_id": "r1", "status": "COMPLETED"}
        call(poll, method="GET")
        assert not deleted
        provider[poll] = {"request_id": "r2", "status": "COMPLETED"}
        call(poll, method="GET")
        assert deleted == ["https://v3.fal.media/files/m/0.bin"]
        assert json.loads(ctx.fal_record.read_text()) == {} and not server._direct_cache

        # Kling's real shapes (README): submit nests the id in data{}, the /tasks?task_ids= poll
        # answers a one-item data[] list
        kl = "https://api-singapore.klingai.com/motion-control/kling-3.0"
        klpoll = "https://api-singapore.klingai.com/tasks?task_ids=k1"
        (ctx.uploads / "c2_vid.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42v")
        provider[kl] = {"code": 0, "request_id": "http-call", "data": {"id": "k1", "status": "submitted"}}
        call(kl, {"contents": [{"type": "video", "url": "http://127.0.0.1:8787/files/c2_vid.mp4"}]})
        assert server._fal_files["https://v3.fal.media/files/m/1.bin"]["jobs"] == ["k1"]
        provider[klpoll] = {"code": 0, "data": [{"id": "k1", "status": "processing"}]}
        call(klpoll, method="GET")
        assert "https://v3.fal.media/files/m/1.bin" not in deleted
        provider[klpoll] = {"code": 0, "data": [{"id": "k1", "status": "failed"}]}
        call(klpoll, method="GET")
        assert deleted[-1] == "https://v3.fal.media/files/m/1.bin"

        # A rejected submit and a synchronous answer both release inputs at once
        provider.pop(sub)
        def reject(req, timeout=30):
            if req.full_url == sub:
                raise urllib.error.HTTPError(sub, 422, "bad", {}, io.BytesIO(b'{"detail":"bad"}'))
            return fake_urlopen(req, timeout)
        with mock.patch.object(server.urllib.request, "urlopen", side_effect=reject):
            call(sub, {"image_url": local})
        assert deleted[-1] == "https://v3.fal.media/files/m/2.bin"
        sync = "https://fal.run/fal-ai/x"
        provider[sync] = {"images": [{"url": "https://v3.fal.media/files/out.png"}]}
        call(sync, {"image_url": local})
        assert deleted[-1] == "https://v3.fal.media/files/m/3.bin"

        # An ambiguous failure (5xx, timeout) may still have started a job: inputs stay on record
        n = len(deleted)
        def flaky(req, timeout=30):
            if req.full_url == sub:
                raise urllib.error.HTTPError(sub, 503, "busy", {}, io.BytesIO(b"{}"))
            return fake_urlopen(req, timeout)
        with mock.patch.object(server.urllib.request, "urlopen", side_effect=flaky):
            call(sub, {"image_url": local})
        assert len(deleted) == n
        kept = [u for u, e in json.loads(ctx.fal_record.read_text()).items() if not e["jobs"]]
        assert kept == ["https://v3.fal.media/files/m/4.bin"]
        assert server._fal_files[kept[0]]["inflight"] == 0

        # Race: job A ends while job B's submit, reusing A's cached upload, is still in flight
        provider[sub] = {"request_id": "rA", "status": "IN_QUEUE"}
        server._fal_files.clear(); server._direct_cache.clear()
        call(sub, {"image_url": local})
        shared = "https://v3.fal.media/files/m/5.bin"
        server.fal_call_begin()
        b_body, _ = server.prepare_call_media(sub, {"image_url": local})
        assert b_body["image_url"] == shared and server._fal_files[shared]["inflight"] == 1
        server.fal_job_finished("rA")
        assert shared not in deleted  # B holds it
        server.fal_call_end(job_id="rB")
        assert server._fal_files[shared]["jobs"] == ["rB"] and shared not in deleted
        server.fal_job_finished("rB")
        assert deleted[-1] == shared

        # An upload mid-delete is never handed out from the cache: the next call uploads afresh
        provider[sub] = {"request_id": "rC", "status": "IN_QUEUE"}
        call(sub, {"image_url": local})
        mid = "https://v3.fal.media/files/m/6.bin"
        server._fal_files[mid]["deleting"] = True
        server._fal_files[mid]["jobs"] = []
        server.fal_call_begin()
        again, _ = server.prepare_call_media(sub, {"image_url": local})
        server.fal_call_end(release=True)
        assert again["image_url"] == "https://v3.fal.media/files/m/7.bin"

        # Age sweep: unclaimed past FAL_ORPHAN_AGE goes; claimed survives until FAL_JOB_MAX_AGE
        now = server.time.time()
        lost = "https://v3.fal.media/files/m/lost.bin"
        stale = "https://v3.fal.media/files/m/stale.bin"
        live = "https://v3.fal.media/files/m/live.bin"
        new = "https://v3.fal.media/files/m/new.bin"
        ctx.fal_record.write_text(json.dumps({
            lost: {"ts": now - server.FAL_ORPHAN_AGE - 5, "jobs": []},
            stale: {"ts": now - server.FAL_JOB_MAX_AGE - 5, "jobs": ["gone"]},
            live: {"ts": now - server.FAL_ORPHAN_AGE - 5, "jobs": ["running"]},
            new: {"ts": now, "jobs": ["live"]}}))
        server._fal_files = None
        server.fal_sweep_orphans()
        assert lost in deleted and stale in deleted and live not in deleted and new not in deleted
        assert sorted(json.loads(ctx.fal_record.read_text())) == sorted([live, new])

        # A failed delete stays on record for the next sweep
        def fail_delete(req, timeout=30):
            if req.full_url == server.FAL_DELETE_URL:
                raise urllib.error.HTTPError(req.full_url, 500, "boom", {}, io.BytesIO(b""))
            return fake_urlopen(req, timeout)
        with mock.patch.object(server.urllib.request, "urlopen", side_effect=fail_delete):
            server.fal_job_finished("live")
        assert new in json.loads(ctx.fal_record.read_text())
        assert server._fal_files[new]["deleting"] is False  # free for the sweep to retry

        # A corrupt record is set aside, not silently overwritten
        ctx.fal_record.write_text("{not json")
        server._fal_files = None
        with server._fal_files_lock:
            assert server._fal_files_load() == {}
        assert (ctx.fal_record.parent / ".fal_uploads.json.corrupt").read_text() == "{not json"


def test_job_terminal_states():
    t = server.job_terminal
    assert t({"status": "COMPLETED"}) and t({"status": "succeeded"}) and t({"status": "expired"})
    assert t({"data": {"task_status": "succeed"}}) and t({"output": {"task_status": "FAILED"}})
    assert t({"code": 0, "data": [{"id": "k1", "status": "succeeded"}]})
    assert not t({"code": 0, "data": [{"id": "k1", "status": "submitted"}]})
    assert server.job_payload({"data": [{"id": "k1"}]}) == {"id": "k1"}
    assert server.job_payload({"data": [{"id": "a"}, {"id": "b"}]}) is None
    assert not t({"status": "IN_QUEUE"}) and not t({"data": {"task_status": "processing"}})
    assert not t({"output": {"task_status": "RUNNING"}}) and not t({"status": 200}) and not t(None)


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"ok  {name}")
    print("\nall passed")
