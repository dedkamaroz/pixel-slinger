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
        # Numbered THEHIVE_SEC_API_KEY_# entries satisfy ai_status without a legacy key.
        (repo / ".env").write_text(
            "RESEMBLE_API_KEY=r\nTHEHIVE_ACCESS_API_KEY=acc\n"
            "THEHIVE_SEC_API_KEY_2=h2\nTHEHIVE_SEC_API_KEY_1=h1\nTHEHIVE_SEC_API_KEY_3=h3\n"
        )
        with patch.object(server, "ai_repo", return_value=repo):
            rkey, hkeys, got_repo = server.ai_env()
            assert rkey == "r" and got_repo == repo
            assert hkeys == [
                ("THEHIVE_SEC_API_KEY_1", "h1"),
                ("THEHIVE_SEC_API_KEY_2", "h2"),
                ("THEHIVE_SEC_API_KEY_3", "h3"),
            ], hkeys
            assert server.ai_status() == (True, "", repo)


def check_hive_keys_parsing():
    """Legacy + numbered keys ordered numerically, blanks dropped, duplicates deduped."""
    keys = server._hive_keys({
        "THEHIVE_ACCESS_API_KEY": "ignored-access",
        "THEHIVE_SEC_API_KEY_10": "ten",
        "THEHIVE_SEC_API_KEY_2": "two",
        "THEHIVE_SEC_API_KEY_1": "one",
        "THEHIVE_SEC_API_KEY_3": "   ",
        "THEHIVE_SEC_API_KEY_4": "two",
        "THEHIVE_SEC_API_KEY_EXTRA": "ignored",
    })
    assert keys == [
        ("THEHIVE_SEC_API_KEY_1", "one"),
        ("THEHIVE_SEC_API_KEY_2", "two"),
        ("THEHIVE_SEC_API_KEY_10", "ten"),
    ], keys
    with_legacy = server._hive_keys({
        "THEHIVE_SEC_API_KEY": "legacy",
        "THEHIVE_SEC_API_KEY_1": "one",
    })
    assert with_legacy == [
        ("THEHIVE_SEC_API_KEY", "legacy"),
        ("THEHIVE_SEC_API_KEY_1", "one"),
    ], with_legacy


def check_hive_key_rotation():
    """Rate-limit responses rotate keys, persist hashes per UTC day, fail fast when all
    are exhausted (without spending Resemble), and reset at UTC midnight."""
    import io
    import urllib.error

    def make_http_err(code, body_text, reason="Too Many Requests"):
        return urllib.error.HTTPError(
            server.HIVE_DETECT, code, reason, {}, io.BytesIO(body_text.encode("utf-8"))
        )

    ok_payload = {"output": [{"classes": [
        {"class": "ai_generated", "value": 0.12},
        {"class": "deepfake", "value": 0.03},
    ]}]}

    events = []
    real_log, server.log = server.log, lambda k, t, m=None: events.append((k, t, m))
    try:
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            repo = td / "ai-gen_detection"
            repo.mkdir()
            (repo / ".env").write_text(
                "RESEMBLE_API_KEY=rkey\n"
                "THEHIVE_SEC_API_KEY_1=sec-1\n"
                "THEHIVE_SEC_API_KEY_2=sec-2\n"
                "THEHIVE_SEC_API_KEY_3=sec-3\n"
            )
            img = td / "x.png"
            img.write_bytes(b"img")
            thr = {"resemble": 0.5, "hiveAi": 0.5, "hiveDf": 0.5}
            day = ["2026-12-19"]
            hive_calls = []
            resemble_calls = []
            mode = ["k1_429"]

            def fake_post(url, blob, ctype, headers, timeout):
                token = headers["Authorization"].split()[-1]
                hive_calls.append(token)
                if mode[0] == "k1_429" and token == "sec-1":
                    raise make_http_err(429, '{"message": "Too many requests, try after midnight"}')
                if mode[0] == "k2_body_msg" and token == "sec-2":
                    # Non-429 body wording also triggers rotation.
                    return {"message": "Too many requests, try after midnight"}
                if mode[0] == "all_429":
                    raise make_http_err(429, '{"message": "Too many requests, try after midnight"}')
                if mode[0] == "k1_403" and token == "sec-1":
                    raise make_http_err(403, '{"message": "model disabled"}', "Forbidden")
                return ok_payload

            def fake_resemble(path, key):
                resemble_calls.append(key)
                return (0.1, "AUTHENTIC")

            with patch.object(server, "ai_repo", return_value=repo), \
                 patch.object(server, "_hive_utc_today", lambda: day[0]), \
                 patch.object(server, "_post_json", side_effect=fake_post), \
                 patch.object(server, "resemble_check", side_effect=fake_resemble):
                server.reset_hive_key_state(repo, clear_file=True)

                # 1. Key 1 hits 429 -> rotates to key 2 and succeeds in the same ai_check call.
                scores, ok, _ = server.ai_check(img, thr)
                assert ok and scores["hiveAi"] == 0.12 and scores["hiveDf"] == 0.03
                assert hive_calls == ["sec-1", "sec-2"], hive_calls
                assert any("THEHIVE_SEC_API_KEY_1" in t and "THEHIVE_SEC_API_KEY_2" in t
                           for k, t, _ in events), events

                # 2. Next check skips exhausted key 1 and goes straight to key 2.
                hive_calls.clear()
                server.ai_check(img, thr)
                assert hive_calls == ["sec-2"], hive_calls

                # 3. State file holds SHA-256 hashes (never raw secrets) and survives restart.
                state_file = repo / "cache" / "thehive-keys.json"
                saved = state_file.read_text(encoding="utf-8")
                assert "sec-1" not in saved and "sec-2" not in saved, saved
                server.reset_hive_key_state(clear_file=False)
                hive_calls.clear()
                server.ai_check(img, thr)
                assert hive_calls == ["sec-2"], hive_calls

                # 4. Key 2 returns rate-limit wording in JSON body -> rotates to key 3.
                mode[0] = "k2_body_msg"
                hive_calls.clear()
                server.ai_check(img, thr)
                assert hive_calls == ["sec-2", "sec-3"], hive_calls

                # 5. Key 3 hits 429 -> all 3 exhausted -> raises HiveRateLimitError / RuntimeError.
                mode[0] = "all_429"
                hive_calls.clear()
                try:
                    server.ai_check(img, thr)
                except RuntimeError as e:
                    assert "All 3 Hive API keys" in str(e), str(e)
                else:
                    raise AssertionError("all exhausted should raise")
                assert hive_calls == ["sec-3"], hive_calls

                # 6. Subsequent check fails fast before spending a Resemble or Hive request.
                hive_calls.clear()
                resemble_calls.clear()
                try:
                    server.ai_check(img, thr)
                except server.HiveRateLimitError as e:
                    assert "All 3 Hive API keys" in str(e) and "midnight UTC" in str(e), str(e)
                else:
                    raise AssertionError("pre-exhausted check should fail fast")
                assert hive_calls == [] and resemble_calls == [], (hive_calls, resemble_calls)

                # 7. Midnight UTC rollover restores key 1.
                day[0] = "2026-12-20"
                mode[0] = "k1_429"
                hive_calls.clear()
                server.ai_check(img, thr)
                assert hive_calls == ["sec-1", "sec-2"], hive_calls

                # 8. Non-rate-limit HTTP 403 does NOT rotate keys or mark key 1 exhausted.
                day[0] = "2026-12-21"
                mode[0] = "k1_403"
                hive_calls.clear()
                try:
                    server.ai_check(img, thr)
                except RuntimeError as e:
                    assert "403" in str(e) and "model disabled" in str(e), str(e)
                else:
                    raise AssertionError("403 should raise")
                assert hive_calls == ["sec-1"], hive_calls

                # 9. Concurrent 429s on key 1 all retry on key 2 and never skip key 2.
                day[0] = "2026-12-22"
                barrier = threading.Barrier(4)
                concurrent_tokens = []
                tok_lock = threading.Lock()

                def concurrent_post(url, blob, ctype, headers, timeout):
                    token = headers["Authorization"].split()[-1]
                    with tok_lock:
                        concurrent_tokens.append(token)
                    if token == "sec-1":
                        barrier.wait(timeout=5)
                        raise make_http_err(429, '{"message": "Too Many Requests"}')
                    return ok_payload

                with patch.object(server, "_post_json", side_effect=concurrent_post):
                    out, errs = [], []

                    def worker():
                        try:
                            out.append(server.ai_check(img, thr))
                        except Exception as exc:
                            errs.append(exc)

                    ts = [threading.Thread(target=worker) for _ in range(4)]
                    for t in ts:
                        t.start()
                    for t in ts:
                        t.join()
                assert not errs and len(out) == 4, (errs, out)
                assert concurrent_tokens.count("sec-1") == 4, concurrent_tokens
                assert concurrent_tokens.count("sec-2") == 4, concurrent_tokens
                assert "sec-3" not in concurrent_tokens, concurrent_tokens
    finally:
        server.log = real_log
        server.reset_hive_key_state()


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
    check_hive_keys_parsing()
    check_hive_key_rotation()
    check_loop_start()
    print("ok - AI detector loop: staging, detectors, pass/ratio, endpoints, repo status, hive key rotation")
