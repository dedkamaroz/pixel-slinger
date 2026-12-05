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
            self_ctx.old = (server.UPLOADS, server.CONFIG, server.PIDFILE, dict(server.STATE))
            server.UPLOADS = self_ctx.uploads
            server.CONFIG = self_ctx.cfg_path
            server.PIDFILE = self_ctx.pidfile
            server._direct_cache.clear()
            server._fal_token.update({"key": "", "token": "", "token_type": "", "base_url": "", "expires": 0.0})
            self_ctx.patcher = mock.patch.object(server, "load_env", return_value=dict(env_map))
            self_ctx.patcher.start()
            return self_ctx

        def __exit__(self_ctx, *a):
            self_ctx.patcher.stop()
            server.UPLOADS, server.CONFIG, server.PIDFILE, old_state = self_ctx.old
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

    # Missing both FAL_KEY and FREEIMAGE_API_KEY on Bria v1 -> clear actionable error
    with _with_env({"BRIA_API_KEY": "bria-key-12345"}, mode="direct") as ctx:
        (ctx.uploads / "car.png").write_bytes(png)
        try:
            server.prepare_call_media(
                "https://engine.prod.bria-api.com/v1/product/vehicle/harmonize",
                {"image_url": "http://127.0.0.1:8787/files/car.png"},
            )
            raise AssertionError("expected ValueError")
        except ValueError as e:
            assert "FAL_KEY or FREEIMAGE_API_KEY" in str(e) and "Tunnel" in str(e)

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

    def boom(req, timeout=30):
        raise urllib.error.HTTPError(
            req.full_url, 403, "Forbidden", {},
            io.BytesIO(f"rejected key={secret}".encode()),
        )

    with _with_env({"BRIA_API_KEY": "bria-key-12345", "FREEIMAGE_API_KEY": secret}, mode="direct") as ctx, \
            mock.patch.object(server.urllib.request, "urlopen", side_effect=boom):
        (ctx.uploads / "x.png").write_bytes(png)
        try:
            server.prepare_call_media(
                "https://engine.prod.bria-api.com/v1/product/vehicle/harmonize",
                {"image_url": "http://127.0.0.1:8787/files/x.png"},
            )
            raise AssertionError("expected ValueError")
        except ValueError as e:
            assert secret not in str(e), f"secret leaked in error: {e}"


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


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"ok  {name}")
    print("\nall passed")
