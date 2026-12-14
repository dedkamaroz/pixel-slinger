#!/usr/bin/env python3
"""user_config.json: the browser-prompt migration must lose nothing, and a config file that
will not parse must never be overwritten."""
import json
import tempfile
from pathlib import Path

import server


def check_migration():
    with tempfile.TemporaryDirectory() as d:
        cfg_path, backups = Path(d) / "user_config.json", Path(d) / "backups"
        # Already in the config from another browser: id 1 (same as incoming), id 2 (edited
        # since), plus a default that must survive.
        server.write_user_config({"version": 1, "defaultPrompts": {"kora": 2}, "postgenProfiles": {},
                                  "prompts": {"kora": [{"id": 1, "title": "A", "body": "a"},
                                                       {"id": 2, "title": "B", "body": "b2"}]}},
                                 cfg_path)
        items = {
            "kora": json.dumps([{"id": 1, "title": "A", "body": "a"},              # identical
                                {"id": 2, "title": "B", "body": "b-old", "neg": "n"},  # clash
                                {"id": 3, "title": "C", "body": "c", "video": {"name": "1.mp4"}}]),
            "seedance": json.dumps([{"id": 9, "title": "V", "body": "v"}]),
            "broken": "{not json",
        }
        res = server.migrate_browser_prompts("http://127.0.0.1:8787", items, cfg_path, backups)
        cfg = server.read_user_config(cfg_path)
        kora = {p["id"]: p for p in cfg["prompts"]["kora"]}
        assert kora[1] == {"id": 1, "title": "A", "body": "a"}, "identical record not duplicated"
        assert kora[2]["body"] == "b2", "the config's own edit is kept"
        assert kora[4] == {"id": 4, "title": "B (browser copy)", "body": "b-old", "neg": "n"}, kora
        assert kora[3]["video"] == {"name": "1.mp4"}, "optional fields carried verbatim"
        assert len(kora) == 4 and cfg["prompts"]["seedance"][0]["body"] == "v"
        assert cfg["defaultPrompts"] == {"kora": 2}, "existing settings untouched"
        assert res["prompts"] == 4 and res["unparsed"] == ["broken"], res
        raw = json.loads(Path(res["backup"]).read_text(encoding="utf-8"))
        assert raw["items"] == items, "backup is the browser data verbatim, unparseable parts included"
        assert list(backups.glob("user_config-before-migration-*.json")), "prior config backed up"
        # Running again (another tab, a retry) adds nothing - and, in the same second, keeps
        # every backup rather than overwriting the first run's.
        server.migrate_browser_prompts("http://127.0.0.1:8787", items, cfg_path, backups)
        assert len(server.read_user_config(cfg_path)["prompts"]["kora"]) == 4, "migration is idempotent"
        assert len(list(backups.glob("browser-prompts-*.json"))) == 2, "backups never overwrite"
        assert len(list(backups.glob("user_config-before-migration-*.json"))) == 2


def check_corrupt_file_never_overwritten():
    with tempfile.TemporaryDirectory() as d:
        cfg_path = Path(d) / "user_config.json"
        cfg_path.write_text("{half a file", encoding="utf-8")
        try:
            server.migrate_browser_prompts("x", {"k": "[]"}, cfg_path, Path(d) / "b")
        except ValueError:
            pass
        else:
            raise AssertionError("a corrupt config must stop the migration")
        assert cfg_path.read_text(encoding="utf-8") == "{half a file", "corrupt file left as-is"
        # Valid JSON with a malformed record is refused the same way, not served to the page.
        bad = '{"prompts": {"k": [null]}}'
        cfg_path.write_text(bad, encoding="utf-8")
        try:
            server.read_user_config(cfg_path)
        except ValueError:
            pass
        else:
            raise AssertionError("a malformed prompt record must be refused")
        assert cfg_path.read_text(encoding="utf-8") == bad


def check_ops():
    cfg = server.read_user_config(Path("does-not-exist.json"))
    op = lambda **d: server.apply_config_op(cfg, d)
    op(op="prompt-add", svc="k", prompt={"id": 1, "title": "t", "body": "b"})
    op(op="prompt-add", svc="k", prompt={"id": 2, "title": "t2", "body": "b2"})
    op(op="prompt-put", svc="k", prompt={"id": 1, "title": "edited", "body": "b",
                                         "params": {"mode": "a", "seed": 7, "hd": True}})
    assert [p["title"] for p in cfg["prompts"]["k"]] == ["edited", "t2"], "replace by id"
    assert cfg["prompts"]["k"][0]["params"] == {"mode": "a", "seed": 7, "hd": True}, "settings kept"
    op(op="default", svc="k", id=1)
    op(op="prompt-del", svc="k", id=1)
    assert cfg["prompts"]["k"] == [{"id": 2, "title": "t2", "body": "b2"}]
    assert "k" not in cfg["defaultPrompts"], "deleting the default clears it"
    op(op="profile", svc="k", profile={"scripts": ["POSTIMGGEN_1", "", ""], "chain": True})
    assert cfg["postgenProfiles"]["k"] == {"scripts": ["POSTIMGGEN_1", "", ""], "chain": True}
    op(op="profile", svc="k", profile=None)
    assert cfg["postgenProfiles"] == {}
    for bad in ({"op": "default", "svc": "k", "id": 99},                       # not a saved prompt
                {"op": "profile", "svc": "k", "profile": {"scripts": ["a"] * 4, "chain": False}},
                {"op": "prompt-put", "svc": "k", "prompt": {"id": "1", "title": "t", "body": ""}},
                {"op": "nope", "svc": "k"}, {"op": "prompt-del", "svc": ""},
                # another tab created id 2 first: a create must not overwrite it
                {"op": "prompt-add", "svc": "k", "prompt": {"id": 2, "title": "other", "body": "x"}},
                # deleted in another tab: an edit must not resurrect it
                {"op": "prompt-put", "svc": "k", "prompt": {"id": 7, "title": "gone", "body": "x"}},
                {"op": "prompt-add", "svc": "k", "prompt": {"id": 2**53, "title": "t", "body": ""}},
                # settings are a flat map of plain values
                {"op": "prompt-add", "svc": "k", "prompt": {"id": 8, "title": "t", "body": "", "params": [1]}},
                {"op": "prompt-add", "svc": "k", "prompt": {"id": 9, "title": "t", "body": "", "params": {"a": {"b": 1}}}},
                # NaN / Infinity parse in Python but would break the browser's JSON.parse
                {"op": "prompt-add", "svc": "k", "prompt": {"id": 10, "title": "t", "body": "", "params": {"seed": float("nan")}}},
                {"op": "prompt-add", "svc": "k", "prompt": {"id": 11, "title": "t", "body": "", "params": {"seed": float("inf")}}}):
        try:
            server.apply_config_op(cfg, bad)
        except ValueError:
            continue
        raise AssertionError(f"accepted {bad}")


def check_workflows():
    prompt = {"id": 1, "title": "t", "body": "b", "params": {"mode": "x"}}
    step = lambda svc: {"svc": svc, "prompt": prompt}
    kstep = lambda kind, svc: {"kind": kind, "svc": svc, "prompt": prompt}
    legacy = {"workflows": [{"id": 5, "name": "w", "image": step("sd55pro"), "video": step("happywanprime")}]}
    expected_legacy = {"workflows": [{"id": 5, "name": "w",
        "first": kstep("image", "sd55pro"), "second": kstep("video", "happywanprime")}]}
    multi = {"workflows": [
        {"id": 5, "name": "img-vid", "first": kstep("image", "sd55pro"), "second": kstep("video", "happywanprime")},
        {"id": 6, "name": "img-img", "first": kstep("image", "nbpro"), "second": kstep("image", "sd55pro")},
        {"id": 7, "name": "vid-vid", "first": kstep("video", "k30"), "second": kstep("video", "k30omni")},
    ]}
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "workflows.json"
        assert server.read_workflows(path) == {"workflows": []}, "no file reads as an empty list"
        # Legacy {image, video} files on disk load and normalise to {first, second}.
        server.write_user_config(legacy, path)
        assert server.read_workflows(path) == expected_legacy
        # New {first, second} workflows (including same-category) round-trip cleanly.
        server.write_user_config(server.check_workflows(multi), path)
        assert server.read_workflows(path) == multi
    w = legacy["workflows"][0]
    w2 = multi["workflows"][1]
    for bad in ({}, {"workflows": {}}, {"workflows": [dict(w, name=" ")]},
                {"workflows": [dict(w, id="5")]}, {"workflows": [w, w]},
                {"workflows": [dict(w, video={"svc": "k30"})]},
                {"workflows": [dict(w, image={"svc": "", "prompt": prompt})]},
                {"workflows": [dict(w2, first=kstep("video", "k30"), second=kstep("image", "sd55pro"))]},
                {"workflows": [dict(w2, first=kstep("audio", "nbpro"))]},
                {"workflows": [dict(w2, second={"kind": "image", "svc": "sd55pro"})]}):
        try:
            server.check_workflows(bad)
        except ValueError:
            continue
        raise AssertionError(f"accepted {bad}")


if __name__ == "__main__":
    check_migration()
    check_corrupt_file_never_overwritten()
    check_ops()
    check_workflows()
    print("ok - user config: lossless migration with backups, corrupt file untouched, op validation")
