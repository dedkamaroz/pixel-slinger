#!/usr/bin/env python3
"""Tools tab backend: session file tracking across post-gen flows, single-script manual runs,
media-type isolation, missing-file errors, manual AI check, streaming preview, and concurrency."""
import io
import os
import tempfile
import threading
import urllib.parse
from pathlib import Path
from unittest.mock import patch

import server


class ToolsH(server.Handler):
    """Minimal Handler harness to exercise /api/tools/* off-wire."""

    def __init__(self, path="/api/tools/run-script", headers=None, command="GET"):
        self.headers = {"Host": "127.0.0.1:8787", "X-Local-Token": server.LOCAL_TOKEN}
        if headers:
            self.headers.update(headers)
        self.path = path
        self.command = command
        self.sent_status = None
        self.sent_headers = {}
        self.wfile = io.BytesIO()

    def send_response(self, code, message=None):
        self.sent_status = code

    def send_header(self, k, v):
        self.sent_headers[k] = v

    def end_headers(self):
        pass

    def _json(self, status, body):
        return status, body

    def _send(self, code, body=b"", ctype="application/json", extra=None):
        return code, body, ctype, extra or {}


def _clear_session():
    with server._session_lock:
        server.SESSION_FILES.clear()
        server.TOOL_RUNS_ACTIVE.clear()
        server.TOOL_RUNS.clear()
        server.PG_HISTORY_ACTIVE.clear()
        server.PG_HISTORY.clear()
        server._app_writes.clear()
        server._active_script_runs.clear()


def check_session_registration_and_postprocess_events():
    """save_media and postprocess register every real file, emit pgStep / pgRemoved,
    store PG_HISTORY for reconnect recovery, and protect removed paths from reuse."""
    _clear_session()
    events = []
    real_log, server.log = server.log, lambda k, t, m=None: events.append((k, t, m))
    try:
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            staging_root = td / ".ai-loop"
            staging = staging_root / "loop-1"
            staging.mkdir(parents=True)
            out_dir = td / "out"
            out_dir.mkdir()
            with patch.object(server, "AI_STAGING", staging_root):
                staged = server.save_media(staging / "tmp.png", b"s")
                assert staged.resolve() not in server.SESSION_FILES, "staging file must not register"
                saved = server.save_media(out_dir / "pic.png", b"orig")
                assert saved.resolve() in server.SESSION_FILES, "saved file must register"

            cfg = {
                "variables": {},
                "scripts": {"POSTIMGGEN_1": '"s1.bat"', "POSTIMGGEN_2": '"s2.bat"'},
                "chainKeep": {"video": "all", "image": "last"},
            }

            def fake_run(cmd, path):
                p = Path(path)
                tag = cmd.strip('"').removesuffix(".bat")
                p.with_name(f"{p.stem}_{tag}{p.suffix}").write_bytes(b"step")
                return True

            done = threading.Event()
            orig_log = server.log

            def watch_log(k, t, m=None):
                orig_log(k, t, m)
                if m and m.get("pgEnd"):
                    done.set()

            server.log = watch_log
            with patch.object(server, "read_config", return_value=cfg), \
                 patch.object(server, "run_script", side_effect=fake_run):
                pg = server.start_postprocess(saved, ["POSTIMGGEN_1", "POSTIMGGEN_2"], True)
                assert done.wait(5), "postprocess did not emit pgEnd"

            steps = [m["pgStep"] for _, _, m in events if m and m.get("pgStep")]
            rems = [m["pgRemoved"] for _, _, m in events if m and m.get("pgRemoved")]
            assert len(steps) == 2, steps
            assert steps[0]["pg"] == pg and steps[0]["step"] == 1 and steps[0]["label"] == "s1"
            assert Path(steps[0]["output"]).name == "pic_s1.png"
            assert steps[1]["pg"] == pg and steps[1]["step"] == 2 and steps[1]["label"] == "s2"
            assert Path(steps[1]["output"]).name == "pic_s1_s2.png"
            removed_names = sorted(Path(r["path"]).name for r in rems if r["pg"] == pg)
            assert removed_names == ["pic.png", "pic_s1.png"], removed_names

            # /api/tools/pg-status returns full history for SSE reconnect recovery
            h_pg = ToolsH(path=f"/api/tools/pg-status?id={pg}")
            st, hist = h_pg._tools_pg_status()
            assert st == 200 and hist["status"] == "done"
            assert len(hist["steps"]) == 2 and len(hist["removed"]) == 2

            # Recreating a cleaned-up filename externally must NOT resurrect the removed session entry
            saved.write_bytes(b"unrelated replacement")
            p, code, msg = server._session_file(str(saved))
            assert p is None and code == 404 and "chain cleanup" in msg, (p, code, msg)
    finally:
        server.log = real_log


def check_concurrent_save_and_deterministic_overwrite():
    """Concurrent save_media() during script execution is excluded from chain_output and
    never deleted by chainKeep='last'; deterministic overwrites report the sibling output."""
    _clear_session()
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        orig = server.save_media(d / "pic.png", b"orig")
        unrelated_box = []
        cfg = {
            "variables": {},
            "scripts": {"POSTIMGGEN_1": '"renoise.bat"'},
            "chainKeep": {"video": "all", "image": "last"},
        }

        def script_while_concurrent_save(cmd, path):
            # Another generation saves into the same directory while this script runs!
            unrelated_box.append(server.save_media(d / "other_gen.png", b"unrelated"))
            # Script writes its own deterministic output
            p = Path(path)
            p.with_name(f"{p.stem}_renoise{p.suffix}").write_bytes(b"denoised-v1")
            return True

        with patch.object(server, "read_config", return_value=cfg), \
             patch.object(server, "run_script", side_effect=script_while_concurrent_save):
            server.postprocess(orig, ["POSTIMGGEN_1"], chain=True)

        # Unrelated save must survive untouched; orig was replaced by pic_renoise.png
        assert (d / "other_gen.png").is_file(), "concurrent save must never be deleted"
        assert (d / "pic_renoise.png").is_file()
        assert not orig.exists()

        # Deterministic overwrite: running renoise again on a new input overwrites pic2_renoise.png
        orig2 = server.save_media(d / "pic2.png", b"orig2")
        out2 = d / "pic2_renoise.png"
        out2.write_bytes(b"old-v1")
        # Backdate old-v1 so mtime_ns is guaranteed distinct even on coarse clocks
        old_t = out2.stat().st_mtime - 5
        os.utime(out2, (old_t, old_t))

        events = []
        done = threading.Event()

        def cap_log(k, t, m=None):
            events.append((k, t, m))
            if m and m.get("toolRun"):
                done.set()

        real_log, server.log = server.log, cap_log
        try:
            def overwrite_script(cmd, path):
                out2.write_bytes(b"new-version-longer")
                return True

            with patch.object(server, "read_config", return_value=cfg), \
                 patch.object(server, "run_script", side_effect=overwrite_script):
                h = ToolsH()
                st, body = h._tools_run_script({"path": str(orig2), "key": "POSTIMGGEN_1"})
                assert st == 200, (st, body)
                assert done.wait(5)
            tr = [m["toolRun"] for _, _, m in events if m and m.get("toolRun")][-1]
            assert tr["ok"] and not tr["inPlace"], tr
            assert Path(tr["output"]).name == "pic2_renoise.png", tr
        finally:
            server.log = real_log


def check_tools_run_script_and_guards():
    """Local-only, media-type filtered, runs in the file's own folder, obvious 404 on missing,
    compare_faces SSRF guard, and active run eviction protection."""
    _clear_session()
    events = []
    done = threading.Event()

    def fake_log(k, t, m=None):
        events.append((k, t, m))
        if m and m.get("toolRun"):
            done.set()

    real_log, server.log = server.log, fake_log
    try:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            uploads = d / "uploads"
            uploads.mkdir()
            ref = uploads / "abc12345_ref.png"
            ref.write_bytes(b"ref-bytes")
            img = d / "portrait_sd55pro.png"
            img.write_bytes(b"img")
            vid = d / "clip_sd2.mp4"
            vid.write_bytes(b"vid")
            untracked = d / "secret.png"
            untracked.write_bytes(b"secret")
            server.register_session_file(img)
            server.register_session_file(vid)

            cfg = {
                "variables": {},
                "scripts": {
                    "POSTIMGGEN_1": '"renoise.bat"',
                    "POSTIMGGEN_2": '"strip_exif.bat"',
                    "POSTIMGGEN_3": '"compare_faces.bat"',
                    "POSTVIDGEN_1": '"run_rppg.bat"',
                },
            }

            # Auth / local-request guards
            for bad_hdr in (
                {"X-Local-Token": "wrong"},
                {"X-Forwarded-For": "203.0.113.5"},
                {"Origin": "https://evil.example"},
                {"Host": "public.example"},
            ):
                h = ToolsH(headers=bad_hdr)
                assert h._tools_run_script({"path": str(img), "key": "POSTIMGGEN_1"})[0] == 403
                assert h._tools_ai_check({"path": str(img)})[0] == 403
                h.path = f"/api/tools/file?path={img}"
                assert h._tools_file()[0] == 403

            h = ToolsH()
            with patch.object(server, "read_config", return_value=cfg), \
                 patch.object(server, "UPLOADS", uploads):
                # Untracked file refused even though it exists
                assert h._tools_run_script({"path": str(untracked), "key": "POSTIMGGEN_1"})[0] == 403

                # Media-type mismatch rejected
                st, body = h._tools_run_script({"path": str(img), "key": "POSTVIDGEN_1"})
                assert st == 400 and "image" in body["error"], (st, body)
                st, body = h._tools_run_script({"path": str(vid), "key": "POSTIMGGEN_1"})
                assert st == 400 and "video" in body["error"], (st, body)

                # compare_faces rejects missing sourceImage AND arbitrary URLs (SSRF protection)
                st, body = h._tools_run_script({"path": str(img), "key": "POSTIMGGEN_3"})
                assert st == 400 and "source image" in body["error"], (st, body)
                st, body = h._tools_run_script({
                    "path": str(img), "key": "POSTIMGGEN_3",
                    "sourceImage": "http://127.0.0.1:9999/internal",
                })
                assert st == 400, (st, body)

                # Valid image script produces a new file in the same folder and registers it
                def make_out(cmd, path):
                    p = Path(path)
                    p.with_name(f"{p.stem}_renoise{p.suffix}").write_bytes(b"denoised")
                    return True

                done.clear()
                with patch.object(server, "run_script", side_effect=make_out):
                    st, body = h._tools_run_script({"path": str(img), "key": "POSTIMGGEN_1"})
                    assert st == 200 and body["ok"] and body["label"] == "renoise", (st, body)
                    assert done.wait(5), "toolRun event not emitted"
                tr = [m["toolRun"] for _, _, m in events if m and m.get("toolRun")][-1]
                assert tr["ok"] and not tr["inPlace"]
                out_file = Path(tr["output"])
                assert out_file.parent == d and out_file.name == "portrait_sd55pro_renoise.png"
                assert out_file.resolve() in server.SESSION_FILES

                # Active runs survive 200+ completed run evictions
                server._record_tool_run("active-keep", {"runId": "active-keep", "status": "running"})
                for i in range(210):
                    server._record_tool_run(f"done-{i}", {"runId": f"done-{i}", "status": "done"})
                h_act = ToolsH(path="/api/tools/run-status?id=active-keep")
                assert h_act._tools_run_status()[0] == 200
                server._record_tool_run("active-keep", {"runId": "active-keep", "status": "done"})

                # In-place modification
                done.clear()
                with patch.object(server, "run_script", return_value=True):
                    st, body = h._tools_run_script({"path": str(out_file), "key": "POSTIMGGEN_2"})
                    assert st == 200, (st, body)
                    assert done.wait(5)
                tr2 = [m["toolRun"] for _, _, m in events if m and m.get("toolRun")][-1]
                assert tr2["ok"] and tr2["inPlace"] and Path(tr2["output"]) == out_file

                # compare_faces with valid uploaded /files/<name> passes directly from UPLOADS
                done.clear()
                with patch.object(server, "_compare_faces_detail",
                                  return_value=(True, "Estimated Toolpie-style score: 88.4/100 - likely same person")):
                    st, body = h._tools_run_script({
                        "path": str(out_file), "key": "POSTIMGGEN_3",
                        "sourceImage": "http://127.0.0.1:8787/files/abc12345_ref.png",
                    })
                    assert st == 200, (st, body)
                    assert done.wait(5)
                tr3 = [m["toolRun"] for _, _, m in events if m and m.get("toolRun")][-1]
                assert tr3["ok"] and tr3["faceCheck"] and tr3["verdict"] is True
                assert "88.4/100" in tr3["detail"]

                # Deleted file returns obvious 404
                img.unlink()
                st, body = h._tools_run_script({"path": str(img), "key": "POSTIMGGEN_1"})
                assert st == 404 and "File not found" in body["error"], (st, body)
    finally:
        server.log = real_log


def check_tools_ai_check():
    """Manual AI check validates thresholds strictly (400 on bad input), uses an immutable
    snapshot, rejects videos/missing files/unready config."""
    _clear_session()
    events = []
    real_log, server.log = server.log, lambda k, t, m=None: events.append((k, t, m))
    try:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            img = d / "shot_nbpro.png"
            img.write_bytes(b"img-v1")
            vid = d / "clip.mp4"
            vid.write_bytes(b"vid")
            server.register_session_file(img)
            server.register_session_file(vid)

            h = ToolsH(path="/api/tools/ai-check")

            with patch.object(server, "ai_status", return_value=(False, "repo folder not set", None)):
                st, body = h._tools_ai_check({"path": str(img)})
                assert st == 400 and "repo folder" in body["error"], (st, body)

            with patch.object(server, "ai_status", return_value=(True, "", d)):
                st, body = h._tools_ai_check({"path": str(vid)})
                assert st == 400 and "image" in body["error"].lower(), (st, body)

                # Bad thresholds return clean 400 JSON errors (no uncaught ValueError)
                for bad_thr in (
                    {"resemble": "not-a-number"},
                    {"resemble": True},
                    {"hiveAi": 1.5},
                    {"hiveDf": -0.1},
                    {"extra": 0.5},
                    "bad",
                ):
                    st, body = h._tools_ai_check({"path": str(img), "thresholds": bad_thr})
                    assert st == 400 and "error" in body, (bad_thr, st, body)

                ret = ({"resemble": 0.14, "label": "AUTHENTIC", "hiveAi": 0.08, "hiveDf": 0.02}, True, 0.7)
                cfg = {"variables": {}, "scripts": {},
                       "aiCheck": {"resemble": 0.2, "hiveAi": 0.5, "hiveDf": 0.2}}
                with patch.object(server, "read_config", return_value=cfg), \
                     patch.object(server, "ai_check", return_value=ret):
                    st, body = h._tools_ai_check({"path": str(img)})
                assert st == 200 and body["pass"] is True and body["scores"]["resemble"] == 0.14, (st, body)
                assert body["thresholds"] == cfg["aiCheck"]
                kind, text, meta = events[-1]
                assert kind == "sys" and meta == {"postgen": True, "aiCheck": True}
                assert "shot_nbpro.png" in text and str(d) not in text, text

                # Missing file -> obvious 404
                img.unlink()
                st, body = h._tools_ai_check({"path": str(img)})
                assert st == 404 and "File not found" in body["error"], (st, body)
    finally:
        server.log = real_log


def check_tools_file_preview_streaming():
    """Local preview streams only requested ranges (never read_bytes), skips reads on HEAD,
    supports ETag/304, maps explicit MIME types (.webp/.mkv), and 404s when deleted."""
    _clear_session()
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        vid = d / "clip.mkv"
        vid.write_bytes(b"0123456789" * 100)  # 1000 bytes
        webp = d / "pic.webp"
        webp.write_bytes(b"WEBP")
        server.register_session_file(vid)
        server.register_session_file(webp)

        q_vid = urllib.parse.urlencode({"path": str(vid), "k": server.LOCAL_TOKEN})
        q_webp = urllib.parse.urlencode({"path": str(webp), "k": server.LOCAL_TOKEN})

        # Ensure Path.read_bytes is never called during preview
        with patch.object(Path, "read_bytes", side_effect=AssertionError("must stream, not read_bytes")):
            # Explicit MIME type for .webp
            hw = ToolsH(path=f"/api/tools/file?{q_webp}")
            hw._tools_file()
            assert hw.sent_status == 200 and hw.wfile.getvalue() == b"WEBP"
            assert hw.sent_headers["Content-Type"] == "image/webp"

            # Range request streams only the 4 requested bytes + explicit video/x-matroska
            h_rng = ToolsH(path=f"/api/tools/file?{q_vid}", headers={"Range": "bytes=2-5"})
            h_rng._tools_file()
            assert h_rng.sent_status == 206 and h_rng.wfile.getvalue() == b"2345"
            assert h_rng.sent_headers["Content-Type"] == "video/x-matroska"
            assert h_rng.sent_headers["Content-Range"] == "bytes 2-5/1000"
            assert h_rng.sent_headers["Content-Length"] == "4"
            etag = h_rng.sent_headers["ETag"]

            # HEAD sends headers with 0 body bytes read
            h_head = ToolsH(path=f"/api/tools/file?{q_vid}", command="HEAD")
            h_head._tools_file()
            assert h_head.sent_status == 200 and h_head.wfile.getvalue() == b""
            assert h_head.sent_headers["Content-Length"] == "1000"

            # ETag revalidation returns 304
            h_304 = ToolsH(path=f"/api/tools/file?{q_vid}", headers={"If-None-Match": etag})
            code, body, _, _ = h_304._tools_file()
            assert code == 304 and body == b""

        # Deleted file -> 404
        vid.unlink()
        h_del = ToolsH(path=f"/api/tools/file?{q_vid}")
        st, err = h_del._tools_file()
        assert st == 404 and "File not found" in err["error"], (st, err)


def check_tools_parallel_video_vs_serial_image():
    """Tools manual script runs execute in parallel for different video files, serialize on
    the same video file, and stay folder-serialized for images."""
    import time

    _clear_session()
    cfg = {
        "variables": {},
        "scripts": {
            "POSTVIDGEN_1": '"rppg.bat"',
            "POSTIMGGEN_1": '"img.bat"',
        },
        "chainKeep": {"video": "all", "image": "all"},
    }

    # 1. Two different videos in the same folder run concurrently and attribute outputs cleanly.
    with tempfile.TemporaryDirectory() as td, patch.object(server, "read_config", return_value=cfg):
        d = Path(td)
        v1 = server.save_media(d / "vid1.mp4", b"v1")
        v2 = server.save_media(d / "vid10.mp4", b"v10")
        barrier = threading.Barrier(2, timeout=3)
        runs = {}
        done = threading.Event()
        real_log = server.log

        def cap_log(k, t, m=None):
            if m and m.get("toolRun"):
                tr = m["toolRun"]
                runs[tr["runId"]] = tr
                if len(runs) == 2:
                    done.set()

        def parallel_run(cmd, path):
            p = Path(path)
            p.with_name(f"{p.stem}_rppg{p.suffix}").write_bytes(b"out")
            barrier.wait()  # proves parallel execution
            return True

        server.log = cap_log
        try:
            with patch.object(server, "run_script", side_effect=parallel_run):
                st1, b1 = ToolsH()._tools_run_script({"path": str(v1), "key": "POSTVIDGEN_1"})
                st2, b2 = ToolsH()._tools_run_script({"path": str(v2), "key": "POSTVIDGEN_1"})
                assert st1 == 200 and st2 == 200
                assert done.wait(5), "parallel Tools video runs did not finish"
            r1, r2 = runs[b1["runId"]], runs[b2["runId"]]
            assert r1["ok"] and Path(r1["output"]).name == "vid1_rppg.mp4", r1
            assert r2["ok"] and Path(r2["output"]).name == "vid10_rppg.mp4", r2
        finally:
            server.log = real_log

    # 2. Same video file and different image files both serialize (max_active == 1).
    for label, names, key in [
        ("same-video", ("dup.mp4", "dup.mp4"), "POSTVIDGEN_1"),
        ("images", ("a.png", "b.png"), "POSTIMGGEN_1"),
    ]:
        _clear_session()
        with tempfile.TemporaryDirectory() as td, patch.object(server, "read_config", return_value=cfg):
            d = Path(td)
            p1 = server.save_media(d / names[0], b"1")
            p2 = p1 if names[1] == names[0] else server.save_media(d / names[1], b"2")
            active = 0
            max_active = 0
            mu = threading.Lock()
            finished = 0
            done = threading.Event()
            real_log = server.log

            def cap_log(k, t, m=None):
                nonlocal finished
                if m and m.get("toolRun"):
                    with mu:
                        finished += 1
                        if finished == 2:
                            done.set()

            def serial_run(cmd, path):
                nonlocal active, max_active
                with mu:
                    active += 1
                    max_active = max(max_active, active)
                time.sleep(0.05)
                with mu:
                    active -= 1
                return True

            server.log = cap_log
            try:
                with patch.object(server, "run_script", side_effect=serial_run):
                    st1, _ = ToolsH()._tools_run_script({"path": str(p1), "key": key})
                    st2, _ = ToolsH()._tools_run_script({"path": str(p2), "key": key})
                    assert st1 == 200 and st2 == 200
                    assert done.wait(5), f"{label} Tools runs did not finish"
                assert max_active == 1, f"{label} must stay serialized, saw {max_active}"
            finally:
                server.log = real_log


if __name__ == "__main__":
    check_session_registration_and_postprocess_events()
    check_concurrent_save_and_deterministic_overwrite()
    check_tools_run_script_and_guards()
    check_tools_ai_check()
    check_tools_file_preview_streaming()
    check_tools_parallel_video_vs_serial_image()
    print("ok - Tools backend: flow tracking, concurrency, overwrites, streaming, AI check, guards, 404s")
