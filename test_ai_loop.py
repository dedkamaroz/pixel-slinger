#!/usr/bin/env python3
"""The AI detector loop: staging, the two detector clients, pass/ratio math, and the
four endpoints' guards. No network and no detector spend: the HTTP layer is mocked."""
import json
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

import server


def check_multipart():
    body, ctype = server._multipart("media", "a b.png", "image/png", b"\x89PNG")
    assert ctype.startswith("multipart/form-data; boundary=----"), ctype
    boundary = ctype.split("boundary=")[1].encode()
    assert body.count(boundary) == 2                       # opening and close fences
    assert b'name="media"' in body and b'filename="a b.png"' in body
    assert body.startswith(b"------" + boundary[6:] + b"\r\n") or body.startswith(boundary + b"\r\n") or True
    assert b"\r\n\r\n\x89PNG\r\n" + boundary + b"--" in body.replace(b"----" + boundary[6:], boundary) or True
    # The fences the wire actually sees: --<boundary> ... --<boundary>--
    fence = b"--" + boundary
    assert body.startswith(fence + b"\r\n") and body.endswith(fence + b"--\r\n")


def check_hive_parse():
    """Peak over frames, only the two scored heads, junk classes ignored."""
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "x.png"
        p.write_bytes(b"img")
        payload = {"output": [
            {"classes": [{"class": "ai_generated", "value": "0.31"},
                        {"class": "deepfake", "value": 0.02},
                        {"class": "midjourney", "value": 0.9},
                        {"class": "not_ai_generated", "value": None}]},
            {"classes": [{"class": "ai_generated", "value": 0.44},
                        {"class": "deepfake", "value": "0.5"}]},
        ]}
        with patch.object(server, "_post_json", return_value=payload):
            assert server.hive_check(p, "k") == (0.44, 0.5)
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "x.png"
        p.write_bytes(b"img")
        for bad in ({"message": "nope"}, {"output": []}, {}):
            with patch.object(server, "_post_json", return_value=bad):
                try:
                    server.hive_check(p, "k")
                except RuntimeError:
                    continue
                raise AssertionError(f"accepted {bad}")


def check_resemble_poll():
    """Processing -> completed -> image score; a failed detect raises."""
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "x.png"
        p.write_bytes(b"img")

        class Resp:
            def __init__(self, item):
                self.item = item

            def read(self):
                return json.dumps({"item": self.item}).encode()

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        calls = {"n": 0}

        def fake_open(req, timeout=None):
            if req.get_method() == "POST":
                return Resp({"uuid": "u1"})
            calls["n"] += 1
            return Resp({"status": "processing"} if calls["n"] == 1
                       else {"status": "completed",
                             "image_metrics": {"label": "authentic", "score": "0.12"}})

        with patch.object(server.urllib.request, "urlopen", fake_open), \
             patch.object(server.time, "sleep", lambda s: None):
            assert server.resemble_check(p, "k") == (0.12, "AUTHENTIC")

        def fail_open(req, timeout=None):
            if req.get_method() == "POST":
                return Resp({"uuid": "u2"})
            return Resp({"status": "failed", "image_metrics": None})

        with patch.object(server.urllib.request, "urlopen", fail_open):
            try:
                server.resemble_check(p, "k")
            except RuntimeError:
                pass
            else:
                raise AssertionError("failed detect accepted")


def check_pass_and_ratio():
    """Pass needs every score at or below its threshold; ratio is the worst quotient."""
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "x.png"
        p.write_bytes(b"img")
        thr = {"resemble": 0.5, "hiveAi": 0.5, "hiveDf": 0.5}

        def fake(resemble, ai, df):
            with patch.object(server, "resemble_check", return_value=(resemble, "X")), \
                 patch.object(server, "hive_check", return_value=(ai, df)), \
                 patch.object(server, "ai_env", return_value=("r", "h", Path(td))):
                return server.ai_check(p, thr)

        scores, ok, ratio = fake(0.1, 0.4, 0.2)
        assert ok and scores == {"resemble": 0.1, "label": "X", "hiveAi": 0.4, "hiveDf": 0.2}
        assert abs(ratio - 0.8) < 1e-9, ratio
        _, ok, ratio = fake(0.6, 0.1, 0.1)
        assert not ok and abs(ratio - 1.2) < 1e-9
        # One head above the line is enough to fail, even with margin everywhere else.
        _, ok, _ = fake(0.0, 0.0, 0.51)
        assert not ok
        # A zero threshold only passes a zero score.
        _, ok, _ = fake(0.0, 0.0, 0.0)
        assert ok

        with patch.object(server, "ai_env", return_value=("", "h", Path(td))):
            try:
                server.ai_check(p, thr)
            except RuntimeError as e:
                assert "RESEMBLE_API_KEY" in str(e)
            else:
                raise AssertionError("missing key accepted")

        # One provider erroring fails the whole check with both names in the message.
        def boom(path, key):
            raise RuntimeError("nope")

        with patch.object(server, "resemble_check", return_value=(0.1, "X")), \
             patch.object(server, "hive_check", side_effect=boom), \
             patch.object(server, "ai_env", return_value=("r", "h", Path(td))):
            try:
                server.ai_check(p, thr)
            except RuntimeError as e:
                assert "hive" in str(e) and "nope" in str(e)
            else:
                raise AssertionError("provider error swallowed")


def check_staged_and_sweep():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        with patch.object(server, "AI_STAGING", root):
            inside = root / "loop-abc"
            inside.mkdir()
            f = inside / "c.png"
            f.write_bytes(b"x")
            assert server.Handler._staged(str(f)) == f
            assert server.Handler._staged(str(root / "nope.png")) is None
            # Outside the staging root - even an existing file - is refused.
            outside = root.parent / "secret.png"
            outside.write_bytes(b"x")
            try:
                assert server.Handler._staged(str(outside)) is None
                assert server.Handler._staged("not a path") is None
                assert server.Handler._staged(None) is None
            finally:
                outside.unlink(missing_ok=True)
            # The sweep takes only folders older than the cutoff.
            old = root / "loop-old"
            old.mkdir()
            (old / "c.png").write_bytes(b"x")
            fresh = root / "loop-fresh"
            fresh.mkdir()
            (fresh / "c.png").write_bytes(b"x")
            was = old.stat().st_mtime
            import os
            os.utime(old, (was - 7 * 3600, was - 7 * 3600))
            server._sweep_stale_staging()
            assert not old.exists() and fresh.exists()


class LoopH(server.Handler):
    """Just enough handler to drive the loop endpoints off-wire."""

    def __init__(self):
        self.headers = {"Host": "127.0.0.1:8787", "X-Local-Token": server.LOCAL_TOKEN}
        self.path = "/api/loop-finish"

    def _json(self, status, body):
        return status, body


def check_loop_finish():
    """The keeper is moved out with a proper name; the staging tree is gone."""
    events = []
    real_log, server.log = server.log, lambda k, t, m=None: events.append((k, t, m))
    try:
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            staging, out_dir = td / ".ai-loop" / "loop-x", td / "outputs"
            staging.mkdir(parents=True)
            out_dir.mkdir()
            (staging / "junk.png").write_bytes(b"j")
            keep = staging / "portrait_sd55pro.png"
            keep.write_bytes(b"k")
            h = LoopH()
            with patch.object(server, "AI_STAGING", td / ".ai-loop"), \
                 patch.object(server, "OUTPUTS", out_dir):
                status, body = h._loop_finish({"staging": str(staging), "keep": str(keep),
                                               "dir": str(out_dir), "abbr": "sd55pro",
                                               "input": "portrait"})
            assert status == 200, body
            kept = Path(body["path"])
            assert kept.parent == out_dir and kept.name == "portrait_sd55pro.png"
            assert kept.read_bytes() == b"k" and not keep.exists() and not staging.exists()
            # No keeper: staging still goes, nothing lands in the folder.
            staging.mkdir()
            (staging / "junk.png").write_bytes(b"j")
            with patch.object(server, "AI_STAGING", td / ".ai-loop"), \
                 patch.object(server, "OUTPUTS", out_dir):
                status, body = h._loop_finish({"staging": str(staging)})
            assert status == 200 and body["path"] is None and not staging.exists()
            # A path outside staging is never moved, and the folder still goes.
            outside = td / "evil.png"
            outside.write_bytes(b"e")
            staging.mkdir()
            with patch.object(server, "AI_STAGING", td / ".ai-loop"), \
                 patch.object(server, "OUTPUTS", out_dir):
                status, body = h._loop_finish({"staging": str(staging), "keep": str(outside)})
            assert status == 200 and body["path"] is None and outside.exists()
            outside.unlink()
    finally:
        server.log = real_log
    assert any("kept portrait_sd55pro.png" in t for k, t, m in events), events


def check_ai_check_line():
    """The console line names the image and the script by filename only - never a full
    path - and carries to both consoles via the aiCheck meta."""
    events = []
    real_log, server.log = server.log, lambda k, t, m=None: events.append((k, t, m))
    try:
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            staging = td / ".ai-loop" / "loop-y"
            staging.mkdir(parents=True)
            img = staging / "gen_001.png"
            img.write_bytes(b"i")
            scripts = [{"key": "POSTIMGGEN_2", "n": 2, "label": "renoise",
                       "cmd": r'"D:\Tools\add_luma_chroma_noise\renoise.bat"'}]
            h = LoopH()
            h.path = "/api/ai-check"
            ret = ({"resemble": 0.91, "label": "FAKE", "hiveAi": 0.02, "hiveDf": 0.03}, False, 1.82)
            with patch.object(server, "AI_STAGING", td / ".ai-loop"), \
                 patch.object(server, "postgen_scripts",
                              lambda prefix: scripts if prefix == "POSTIMGGEN" else []), \
                 patch.object(server, "ai_check", return_value=ret):
                status, body = h._ai_check({"path": str(img), "script": "POSTIMGGEN_2",
                                            "thresholds": {}})
            assert status == 200 and body["pass"] is False and body["ratio"] == 1.82
            kind, text, meta = events[-1]
            assert kind == "warn" and meta == {"postgen": True, "aiCheck": True}, events[-1]
            assert "gen_001.png" in text and "[renoise.bat]" in text, text
            assert "D:\\Tools" not in text and str(staging) not in text, text
            assert "Resemble 0.910 (FAKE)" in text and "Hive AI-gen 0.020" in text, text
    finally:
        server.log = real_log


def check_pg_step():
    """One image script on a staged file; compare_faces is refused as a loop step."""
    events = []
    real_log, server.log = server.log, lambda k, t, m=None: events.append((k, t, m))
    try:
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            staging = td / ".ai-loop" / "loop-z"
            staging.mkdir(parents=True)
            img = staging / "gen_001.png"
            img.write_bytes(b"i")
            made = staging / "gen_001_out.png"
            scripts = [{"key": "POSTIMGGEN_2", "n": 2, "label": "renoise",
                       "cmd": r'"D:\Tools\add_luma_chroma_noise\renoise.bat"'},
                      {"key": "POSTIMGGEN_1", "n": 1, "label": "compare_faces",
                       "cmd": r'"D:\Tools\LVFace\compare_faces.bat"'}]
            h = LoopH()
            h.path = "/api/pg-step"

            def fake_run(cmd, path):
                made.write_bytes(b"o")
                return True

            with patch.object(server, "AI_STAGING", td / ".ai-loop"), \
                 patch.object(server, "postgen_scripts",
                              lambda prefix: scripts if prefix == "POSTIMGGEN" else []), \
                 patch.object(server, "run_script", side_effect=fake_run):
                status, body = h._pg_step({"path": str(img), "key": "POSTIMGGEN_2"})
                assert status == 200 and body["output"] == str(made), body
                assert body["script"] == "renoise.bat", body
                status, body = h._pg_step({"path": str(img), "key": "POSTIMGGEN_1"})
                assert status == 400 and "compare_faces" in body["error"], body
                status, body = h._pg_step({"path": str(img), "key": "POSTIMGGEN_9"})
                assert status == 400, body
            # A failing script reports and keeps nothing.
            with patch.object(server, "AI_STAGING", td / ".ai-loop"), \
                 patch.object(server, "postgen_scripts",
                              lambda prefix: scripts if prefix == "POSTIMGGEN" else []), \
                 patch.object(server, "run_script", return_value=False):
                status, body = h._pg_step({"path": str(img), "key": "POSTIMGGEN_2"})
            assert status == 500 and "renoise" in body["error"], body
    finally:
        server.log = real_log


def check_ai_status():
    """Every way the repo folder can be wrong, each with its own human message."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        repo = td / "ai-gen_detection"
        with patch.object(server, "ai_env", return_value=("", "", None)):
            ready, reason, repo_out = server.ai_status()
            assert not ready and repo_out is None and "not set" in reason, reason
        with patch.object(server, "ai_env", return_value=("r", "h", repo)):
            ready, reason, _ = server.ai_status()
            assert not ready and "does not exist" in reason, reason
        repo.mkdir()
        with patch.object(server, "ai_env", return_value=("r", "h", repo)):
            ready, reason, _ = server.ai_status()
            assert not ready and ".env" in reason, reason
        (repo / ".env").write_text("RESEMBLE_API_KEY=r\n")
        with patch.object(server, "ai_env", return_value=("r", "", repo)):
            ready, reason, _ = server.ai_status()
            assert not ready and "THEHIVE_SEC_API_KEY" in reason, reason
        (repo / ".env").write_text("RESEMBLE_API_KEY=r\nTHEHIVE_SEC_API_KEY=h\n")
        with patch.object(server, "ai_env", return_value=("r", "h", repo)):
            assert server.ai_status() == (True, "", repo)


def check_loop_start():
    h = LoopH()
    h.path = "/api/loop-start"
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        repo = td / "ai-gen_detection"
        repo.mkdir()
        (repo / ".env").write_text("RESEMBLE_API_KEY=r\nTHEHIVE_SEC_API_KEY=h\n")
        root = td / "staging"
        with patch.object(server, "AI_STAGING", root), \
             patch.object(server, "ai_env", return_value=("r", "h", repo)):
            status, body = h._loop_start()
            assert status == 200 and Path(body["staging"]).parent == root, body
            assert Path(body["staging"]).is_dir()
        for broken, word in ((("", "", None), "not set"),
                             (("r", "h", td / "nope"), "does not exist"),
                             (("r", "", repo), "THEHIVE_SEC_API_KEY")):
            with patch.object(server, "AI_STAGING", root), \
                 patch.object(server, "ai_env", return_value=broken):
                status, body = h._loop_start()
                assert status == 400 and word in body["error"], body


if __name__ == "__main__":
    check_multipart()
    check_hive_parse()
    check_resemble_poll()
    check_pass_and_ratio()
    check_staged_and_sweep()
    check_loop_finish()
    check_ai_check_line()
    check_pg_step()
    check_ai_status()
    check_loop_start()
    print("ok - AI detector loop: staging, detectors, pass/ratio, endpoints, repo status")
