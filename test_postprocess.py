#!/usr/bin/env python3
"""The post-gen chain: right scripts, right order, each fed what the last one wrote."""
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import server


def check_script_lists():
    """Each config.json slot becomes one drop-down entry, labelled by its own filename, and
    neither category picks up the other's."""
    cfg = server.check_config({"variables": {}, "scripts": {
        "POSTVIDGEN_2": r'"D:\Tools\deai-skill\gpuvideo.bat"',
        "POSTVIDGEN_1": r'"C:\scripts\original rppg\run_rppg.bat" --fast',
        "POSTVIDGEN_3": "",
        "POSTIMGGEN_1": r'"D:\Tools\upscale\img.bat"',
    }})
    with patch.object(server, "read_config", return_value=cfg):
        vid = [(s["key"], s["label"]) for s in server.postgen_scripts("POSTVIDGEN")]
        img = [(s["key"], s["label"]) for s in server.postgen_scripts("POSTIMGGEN")]
    assert vid == [("POSTVIDGEN_1", "run_rppg"), ("POSTVIDGEN_2", "gpuvideo")], vid
    assert img == [("POSTIMGGEN_1", "img")], img


def check_argv():
    """Quotes come off, backslashes stay on, and the video is the last argument
    unless the command says where it goes."""
    assert server._argv(r'"C:\a b\run.bat" --fast') == [r"C:\a b\run.bat", "--fast"]


def check_run_script_streams():
    """Every child line reaches log() as a bodyOnly line, and rc is honoured."""
    events = []
    real_log, server.log = server.log, lambda k, t, m=None: events.append((k, t, m))
    try:
        with tempfile.TemporaryDirectory() as td:
            # Same child, platform-appropriate shell: a .bat only runs under cmd.exe.
            if os.name == "nt":
                bat = Path(td) / "echo2.bat"
                bat.write_text("@echo off\r\necho one\r\necho two\r\nexit /b 3\r\n")
            else:
                bat = Path(td) / "echo2.sh"
                bat.write_text("#!/bin/sh\necho one\necho two\nexit 3\n")
                bat.chmod(0o755)
            assert server.run_script(f'"{bat}"', "x") is False
    finally:
        server.log = real_log
    out = [t for k, t, m in events if k == "out" and m and m.get("bodyOnly")]
    assert out == ["[echo2] one", "[echo2] two"], out
    assert any(k == "err" and "exited 3" in t for k, t, m in events), events


def check_chain():
    """Picked order, sequentially, and script 2 gets the file script 1 wrote - not the
    original. This is the rPPG -> deai case: rPPG writes <stem>_dm<n>.mp4."""
    scripts = [{"key": "POSTVIDGEN_1", "n": 1, "label": "one", "cmd": '"one.bat"'},
               {"key": "POSTVIDGEN_2", "n": 2, "label": "two", "cmd": '"two.bat"'}]
    real = server.postgen_scripts, server.run_script, server.chain_keep_mode
    server.postgen_scripts = lambda prefix: scripts
    server.chain_keep_mode = lambda prefix: "all"
    try:
        with tempfile.TemporaryDirectory() as td:
            vid = Path(td) / "bs20_out.mp4"
            vid.write_bytes(b"x")
            (Path(td) / "bs20_out_dm1.mp4").write_bytes(b"x")   # already taken
            calls = []

            def fake_run(cmd, path):
                calls.append((cmd, Path(path)))
                if cmd == '"one.bat"':
                    assert len(calls) == 1, "script 2 ran before script 1 returned"
                    (Path(td) / "bs20_out_dm2.mp4").write_bytes(b"x")
                return True

            server.run_script = fake_run
            server.postprocess(vid, ["POSTVIDGEN_1", "POSTVIDGEN_2"], chain=True)
            assert calls == [('"one.bat"', vid),
                             ('"two.bat"', vid.with_name("bs20_out_dm2.mp4"))], calls

            # A failure stops the chain rather than handing on a half-written file.
            calls.clear()
            server.run_script = lambda cmd, path: calls.append(cmd) or False
            server.postprocess(vid, ["POSTVIDGEN_1", "POSTVIDGEN_2"], chain=True)
            assert calls == ['"one.bat"'], calls

            # Unchained (the default): every script gets the original, in slot order,
            # and one failing does not cost the others their run.
            calls.clear()
            (Path(td) / "bs20_out_dm3.mp4").write_bytes(b"x")   # a fresh "output"
            server.run_script = lambda cmd, path: calls.append((cmd, Path(path))) or False
            server.postprocess(vid, ["POSTVIDGEN_1", "POSTVIDGEN_2"])
            assert calls == [('"one.bat"', vid), ('"two.bat"', vid)], calls

            # Only three run, however many are picked, and an unknown key is skipped.
            calls.clear()
            server.postgen_scripts = lambda prefix: [
                dict(s, key=f"POSTVIDGEN_{i+1}", cmd=f'"{i+1}.bat"')
                for i, s in enumerate([scripts[0]] * 4)]
            server.run_script = lambda cmd, path: calls.append(cmd) or True
            server.postprocess(vid, ["POSTVIDGEN_1", "POSTVIDGEN_2",
                                     "POSTVIDGEN_3", "POSTVIDGEN_4"], chain=True)
            assert calls == ['"1.bat"', '"2.bat"', '"3.bat"'], calls
            calls.clear()
            server.postprocess(vid, ["POSTVIDGEN_9"])
            assert calls == [], calls
    finally:
        server.postgen_scripts, server.run_script, server.chain_keep_mode = real


def check_chain_keep():
    """chainKeep ('all' vs 'last') is configured separately for videos and images:
    'last' deletes the original saved file and intermediate step outputs once the chain
    finishes without error, leaving only the final step's output; 'all', unchained runs,
    in-place steps, unrelated files, and failed chains keep their files intact."""
    cfg = {
        "variables": {},
        "scripts": {
            "POSTVIDGEN_1": '"v1.bat"',
            "POSTVIDGEN_2": '"v2.bat"',
            "POSTVIDGEN_3": '"v3.bat"',
            "POSTIMGGEN_1": '"i1.bat"',
            "POSTIMGGEN_2": '"i2.bat"',
        },
        "chainKeep": {"video": "last", "image": "all"},
    }

    def step_writer(fail_on=None, inplace=()):
        def run(cmd, path):
            p = Path(path)
            tag = cmd.strip('"').removesuffix(".bat")
            if tag == fail_on:
                return False
            if tag not in inplace:
                p.with_name(f"{p.stem}_{tag}{p.suffix}").write_bytes(b"out")
            return True
        return run

    with patch.object(server, "read_config", return_value=cfg):
        # Video set to 'last': 3-step chain removes original, step 1, and step 2;
        # unrelated files in the same folder are never touched.
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            other = d / "unrelated.mp4"
            other.write_bytes(b"keep")
            vid = d / "clip.mp4"
            vid.write_bytes(b"orig")
            with patch.object(server, "run_script", side_effect=step_writer()):
                server.postprocess(vid, ["POSTVIDGEN_1", "POSTVIDGEN_2", "POSTVIDGEN_3"], chain=True)
            assert sorted(f.name for f in d.iterdir()) == ["clip_v1_v2_v3.mp4", "unrelated.mp4"], \
                sorted(f.name for f in d.iterdir())

        # Image still set to 'all': every step's image is kept independently of video='last'.
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            img = d / "pic.png"
            img.write_bytes(b"orig")
            with patch.object(server, "run_script", side_effect=step_writer()):
                server.postprocess(img, ["POSTIMGGEN_1", "POSTIMGGEN_2"], chain=True)
            assert sorted(f.name for f in d.iterdir()) == ["pic.png", "pic_i1.png", "pic_i1_i2.png"]

        # Mid-chain failure: nothing is deleted so earlier outputs remain for inspection.
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            vid = d / "clip.mp4"
            vid.write_bytes(b"orig")
            with patch.object(server, "run_script", side_effect=step_writer(fail_on="v2")):
                server.postprocess(vid, ["POSTVIDGEN_1", "POSTVIDGEN_2"], chain=True)
            assert sorted(f.name for f in d.iterdir()) == ["clip.mp4", "clip_v1.mp4"]

        # Unchained mode ignores chainKeep='last': original and all outputs stay.
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            vid = d / "clip.mp4"
            vid.write_bytes(b"orig")
            with patch.object(server, "run_script", side_effect=step_writer()):
                server.postprocess(vid, ["POSTVIDGEN_1", "POSTVIDGEN_2"], chain=False)
            assert sorted(f.name for f in d.iterdir()) == ["clip.mp4", "clip_v1.mp4", "clip_v2.mp4"]

        # In-place step (writes no new file): final file is never deleted.
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            vid = d / "clip.mp4"
            vid.write_bytes(b"orig")
            with patch.object(server, "run_script", side_effect=step_writer(inplace=("v2",))):
                server.postprocess(vid, ["POSTVIDGEN_1", "POSTVIDGEN_2"], chain=True)
            assert sorted(f.name for f in d.iterdir()) == ["clip_v1.mp4"]

        # All in-place: original file is the final output and stays intact.
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            vid = d / "clip.mp4"
            vid.write_bytes(b"orig")
            with patch.object(server, "run_script", side_effect=step_writer(inplace=("v1",))):
                server.postprocess(vid, ["POSTVIDGEN_1"], chain=True)
            assert sorted(f.name for f in d.iterdir()) == ["clip.mp4"]

    # Flip: image='last', video='all' - 1-step image chain keeps only step 1 output, video keeps all.
    cfg_img_last = dict(cfg, chainKeep={"video": "all", "image": "last"})
    with patch.object(server, "read_config", return_value=cfg_img_last):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            img = d / "pic.png"
            img.write_bytes(b"orig")
            with patch.object(server, "run_script", side_effect=step_writer()):
                server.postprocess(img, ["POSTIMGGEN_1"], chain=True)
            assert sorted(f.name for f in d.iterdir()) == ["pic_i1.png"]

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            vid = d / "clip.mp4"
            vid.write_bytes(b"orig")
            with patch.object(server, "run_script", side_effect=step_writer()):
                server.postprocess(vid, ["POSTVIDGEN_1", "POSTVIDGEN_2"], chain=True)
            assert sorted(f.name for f in d.iterdir()) == ["clip.mp4", "clip_v1.mp4", "clip_v1_v2.mp4"]


def check_kind_split():
    """The saved file picks the list: an image is looked up in POSTIMGGEN, a video in
    POSTVIDGEN, and anything else runs nothing at all."""
    asked, calls = [], []
    real = server.postgen_scripts, server.run_script
    server.postgen_scripts = lambda prefix: asked.append(prefix) or [
        {"key": f"{prefix}_1", "n": 1, "label": "a", "cmd": '"a.bat"'},
        {"key": f"{prefix}_2", "n": 2, "label": "b", "cmd": '"b.bat"'}]
    server.run_script = lambda cmd, path: calls.append(cmd) or True
    try:
        with tempfile.TemporaryDirectory() as td:
            img = Path(td) / "sd5e_dir.jpeg"
            img.write_bytes(b"x")
            server.postprocess(img, ["POSTIMGGEN_1", "POSTIMGGEN_2"])
            assert asked == ["POSTIMGGEN"], asked
            assert calls == ['"a.bat"', '"b.bat"'], calls

            asked.clear(); calls.clear()
            txt = Path(td) / "notes.txt"
            txt.write_bytes(b"x")
            server.postprocess(txt, ["POSTVIDGEN_1"])
            assert (asked, calls) == ([], []), (asked, calls)
    finally:
        server.postgen_scripts, server.run_script = real


def check_pg_end():
    """Each tracked run ends with exactly one pgEnd event carrying its own id - also when
    the chain raises - so the page's blue badge cannot stick on."""
    import threading
    events, done = [], threading.Event()

    def fake_log(k, t, m=None):
        events.append((k, t, m))
        if m and m.get("pgEnd"):
            done.set()

    def boom(*a):
        assert pg_box[0] in server.PG_LIVE, "a running id is published in /api/config"
        raise RuntimeError("script crashed")

    pg_box = [None]

    real = server.log, server.postprocess
    server.log, server.postprocess = fake_log, boom
    try:
        gate = threading.Event()
        real_boom = boom

        def gated(*a):
            gate.wait(5)
            return real_boom(*a)

        server.postprocess = gated
        pg = pg_box[0] = server.start_postprocess(Path("x.mp4"), ["POSTVIDGEN_1"], True)
        gate.set()
        assert done.wait(5), "no pgEnd event"
        assert pg not in server.PG_LIVE, "an ended run leaves the live list"
        other = server.start_postprocess(Path("y.mp4"), ["POSTVIDGEN_1"], True)
        assert other != pg, "ids never repeat, so a restarted server cannot reuse one a page holds"
    finally:
        server.log, server.postprocess = real
    ends = [m["pgEnd"] for k, t, m in events if m and m.get("pgEnd")]
    assert ends[0] == pg and ends.count(pg) == 1, ends
    assert pg.startswith("pg"), pg


def main():
    check_pg_end()
    check_script_lists()
    check_kind_split()
    check_argv()
    check_run_script_streams()
    check_chain()
    check_chain_keep()
    check_parallel_video_and_serial_image()
    check_face_gate()
    check_face_batch_arguments()
    print("ok")


def check_face_gate():
    class Handler(server.Handler):
        def __init__(self, directory):
            self.directory = directory
            self.headers = {"Host": "localhost:8787", "X-Local-Token": server.LOCAL_TOKEN}
            self.path = "/api/save"

        def _json(self, status, body):
            return status, body

    with tempfile.TemporaryDirectory() as td:
        directory = Path(td)
        h = Handler(directory)
        urls = ["https://cdn.example/one.png", "https://cdn.example/two.png"]
        source = "https://cdn.example/ref.png"
        data = {"urls": urls, "sourceImage": source, "dir": td,
                "abbr": "edit", "input": "portrait", "faceGate": "POSTIMGGEN_2",
                "scripts": ["POSTIMGGEN_1", "POSTIMGGEN_2"], "chain": True}
        existing = directory / "portrait_edit.png"
        existing.write_bytes(b"previous")
        with patch.dict(h.headers, {"Host": "public.example"}):
            assert h._save(data)[0] == 403
        with patch.dict(h.headers, {"X-Forwarded-For": "203.0.113.9"}):   # forged Host via a tunnel
            assert h._save(data)[0] == 403
            assert h._settings({"variables": {}, "scripts": {}})[0] == 403
        with patch.dict(h.headers, {"Origin": "https://evil.example"}):   # another site in the browser
            assert h._settings({"variables": {}, "scripts": {}})[0] == 403
        with patch.dict(h.headers, {"X-Local-Token": "wrong"}):
            assert h._save(data)[0] == 403
        for decisions, response in [([True, False], {"rejected": True}),
                                    ([True, None], {"error": "compare_faces did not return a verdict"}),
                                    ([True, True], None)]:
            def compare(cmd, src, out):
                assert cmd == "compare_faces.bat"
                assert src.read_bytes() == source.encode()
                assert out.read_bytes() in [u.encode() for u in urls]
                assert list(directory.glob("*.png")) == [existing]
                return decisions.pop(0)

            with patch.object(server, "read_config", return_value={"scripts": {
                    "POSTIMGGEN_1": "other.bat", "POSTIMGGEN_2": "compare_faces.bat"}}), \
                 patch.object(server, "OUTPUTS", directory), \
                 patch.object(server, "download_media", side_effect=lambda url: (url.encode(), "image/png")), \
                 patch.object(server, "compare_faces", side_effect=compare) as gate, \
                 patch.object(server, "start_postprocess", side_effect=lambda *a: "pgX") as worker:
                status, body = h._save(data)
                assert gate.call_count == 2
                assert existing.read_bytes() == b"previous"
                if response:
                    assert body == response, (status, body)
                    assert list(directory.iterdir()) == [existing]
                    worker.assert_not_called()
                else:
                    assert status == 200
                    paths = [Path(p) for p in body["paths"]]
                    assert [p.read_bytes() for p in paths] == [u.encode() for u in urls]
                    assert all(args.args[1:] == (["POSTIMGGEN_1"], True)
                               for args in worker.call_args_list)
                    assert worker.call_count == 2
                    assert body["pg"] == ["pgX", "pgX"], body

    assert server.face_verdict("warning\nEstimated Toolpie-style score: 79.6/100 - unlikely same person\n") is False
    assert server.face_verdict("Estimated Toolpie-style score: 81.9/100 - likely same person (extrapolated)") is True
    assert server.face_verdict("warning: likely same person") is None
    assert server.download_media("data:image/png;base64,cG5n") == (b"png", "image/png")


def check_face_batch_arguments():
    if os.name != "nt":
        return
    with tempfile.TemporaryDirectory(prefix="face %PATH% ! & ") as td:
        directory = Path(td)
        batch = directory / "compare_faces.bat"
        source, output = directory / "ref one.png", directory / "generated two.png"
        source.write_text("input")
        output.write_text("output")
        checks = ('@echo off\n'
                  'if not exist "compare_faces.bat" exit /b 2\n'
                  'if not "%~nx1"=="ref one.png" exit /b 3\n'
                  'if not exist "%~1" exit /b 4\n'
                  'if not "%~nx2"=="generated two.png" exit /b 5\n'
                  'if not exist "%~2" exit /b 6\n'
                  'if not "%~3"=="" exit /b 7\n')
        for verdict, rc, expected in [("likely", 0, True), ("unlikely", 0, False), ("likely", 1, None)]:
            batch.write_text(checks + f"echo Estimated Toolpie-style score: 81.9/100 - {verdict} same person\n"
                             f"exit /b {rc}\n")
            assert server.compare_faces(f'"{batch}"', source, output) is expected


def check_parallel_video_and_serial_image():
    """Video post-gen scripts for different generations run in parallel in the same folder
    with accurate output attribution (even with prefix-overlapping stems and in-place steps),
    while scripts on the same video file and all image scripts remain serialized."""
    import threading
    import time

    cfg = {
        "variables": {},
        "scripts": {
            "POSTVIDGEN_1": '"dm1.bat"',
            "POSTVIDGEN_2": '"s2.bat"',
            "POSTIMGGEN_1": '"img1.bat"',
        },
        "chainKeep": {"video": "last", "image": "all"},
    }

    # 1. Two video generations with prefix-overlapping stems run step 1 truly in parallel.
    with tempfile.TemporaryDirectory() as td, patch.object(server, "read_config", return_value=cfg):
        d = Path(td)
        v1 = server.save_media(d / "bs20_out.mp4", b"v1")
        v2 = server.save_media(d / "bs20_out.mp4", b"v2")
        assert v1.name == "bs20_out.mp4" and v2.name == "bs20_out_2.mp4"

        barrier = threading.Barrier(2, timeout=3)
        errors = []
        calls = []
        calls_lock = threading.Lock()

        def parallel_vid_run(cmd, path):
            p = Path(path)
            tag = cmd.strip('"').removesuffix(".bat")
            with calls_lock:
                calls.append((tag, p.name))
            if tag == "dm1":
                # Write before barrier so BOTH outputs exist concurrently while both scripts run.
                p.with_name(f"{p.stem}_dm1{p.suffix}").write_bytes(b"step1")
                barrier.wait()  # proves parallel execution; would time out if serialized
            else:
                p.with_name(f"{p.stem}_{tag}{p.suffix}").write_bytes(b"step2")
            return True

        def worker(v):
            try:
                server.postprocess(v, ["POSTVIDGEN_1", "POSTVIDGEN_2"], chain=True)
            except Exception as e:
                errors.append(e)

        with patch.object(server, "run_script", side_effect=parallel_vid_run):
            t1 = threading.Thread(target=worker, args=(v1,))
            t2 = threading.Thread(target=worker, args=(v2,))
            t1.start(); t2.start()
            t1.join(5); t2.join(5)
        assert not errors, errors
        assert sorted(f.name for f in d.iterdir()) == [
            "bs20_out_2_dm1_s2.mp4",
            "bs20_out_dm1_s2.mp4",
        ], sorted(f.name for f in d.iterdir())
        assert ("s2", "bs20_out_dm1.mp4") in calls and ("s2", "bs20_out_2_dm1.mp4") in calls, calls

    # 2. In-place video script overlapping a sibling-writing video script does not steal output.
    with tempfile.TemporaryDirectory() as td, patch.object(server, "read_config", return_value=cfg):
        d = Path(td)
        va = server.save_media(d / "clip.mp4", b"a")
        vb = server.save_media(d / "clip.mp4", b"b")  # clip_2.mp4
        b_wrote = threading.Event()
        a_done = threading.Event()
        errors = []

        def inplace_vs_writer(cmd, path):
            p = Path(path)
            if p.name == "clip_2.mp4":
                p.with_name("clip_2_dm1.mp4").write_bytes(b"b-out")
                b_wrote.set()
                assert a_done.wait(3), "in-place run did not finish while sibling ran"
            else:
                assert b_wrote.wait(3), "sibling run did not overlap in-place run"
                p.write_bytes(b"a-inplace")
            return True

        def run_a():
            try:
                server.postprocess(va, ["POSTVIDGEN_1"], chain=True)
            except Exception as e:
                errors.append(e)
            finally:
                a_done.set()

        def run_b():
            try:
                server.postprocess(vb, ["POSTVIDGEN_1"], chain=True)
            except Exception as e:
                errors.append(e)

        with patch.object(server, "run_script", side_effect=inplace_vs_writer):
            ta = threading.Thread(target=run_a)
            tb = threading.Thread(target=run_b)
            ta.start(); tb.start()
            ta.join(5); tb.join(5)
        assert not errors, errors
        assert sorted(f.name for f in d.iterdir()) == ["clip.mp4", "clip_2_dm1.mp4"], \
            sorted(f.name for f in d.iterdir())

    # 3. Same video file still serializes via _file_lock; different images still serialize via _dir_lock.
    for kind, names, key in [
        ("same-video", ("same.mp4", "same.mp4"), "POSTVIDGEN_1"),
        ("images", ("pic1.png", "pic2.png"), "POSTIMGGEN_1"),
    ]:
        with tempfile.TemporaryDirectory() as td, patch.object(server, "read_config", return_value=cfg):
            d = Path(td)
            p1 = d / names[0]
            p2 = d / names[1]
            p1.write_bytes(b"1")
            if p2 != p1:
                p2.write_bytes(b"2")
            active = 0
            max_active = 0
            mu = threading.Lock()

            def serial_check(cmd, path):
                nonlocal active, max_active
                with mu:
                    active += 1
                    max_active = max(max_active, active)
                time.sleep(0.05)
                with mu:
                    active -= 1
                return True

            with patch.object(server, "run_script", side_effect=serial_check):
                t1 = threading.Thread(target=server.postprocess, args=(p1, [key], False))
                t2 = threading.Thread(target=server.postprocess, args=(p2, [key], False))
                t1.start(); t2.start()
                t1.join(5); t2.join(5)
            assert max_active == 1, f"{kind} must stay serialized, saw {max_active} concurrent"


if __name__ == "__main__":
    main()
