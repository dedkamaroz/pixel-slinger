#!/usr/bin/env python3
"""config.json: the first run takes .env's post-gen lines over without losing anything else."""
import json
import tempfile
from pathlib import Path

import server

ENV = r"""FAL_KEY=abc
BFL_API_KEY=def

# Post-generation scripts, split by output kind.
POSTVIDGEN_1="C:\my scripts\a.bat" --fast
POSTVIDGEN_2=
POSTVIDGEN_3="python tool.py --fast"

POSTIMGGEN_1="D:\img.bat"
POSTIMGGEN_12='D:\late.bat'
# POSTIMGGEN_3="D:\off.bat"

# Public tunnel
TUNNEL_SSH_HOST=example.com
POSTVIDGEN_4=D:\mixed.bat
"""


def check_first_run():
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        path, env, backups = d / "config.json", d / ".env", d / "backups"
        env.write_bytes(ENV.encode())
        server.ensure_config(path, env, backups)
        cfg = server.read_config(path)
        assert cfg["variables"] == server.DEFAULT_VARIABLES
        assert cfg["scripts"] == {
            "POSTVIDGEN_1": r'"C:\my scripts\a.bat" --fast', "POSTVIDGEN_4": r"D:\mixed.bat",
            "POSTVIDGEN_3": "python tool.py --fast",
            "POSTIMGGEN_1": r"D:\img.bat", "POSTIMGGEN_2": r"D:\late.bat"}, cfg["scripts"]
        assert server._argv(cfg["scripts"]["POSTVIDGEN_3"]) == ["python", "tool.py", "--fast"]
        assert env.read_text() == ("FAL_KEY=abc\nBFL_API_KEY=def\n\n"
                                   "# Public tunnel\nTUNNEL_SSH_HOST=example.com\n"), env.read_text()
        assert "off.bat" in next(backups.iterdir()).read_text(), "removed lines are kept"
        # Later runs leave both files alone.
        before = path.read_bytes()
        env.write_text("POSTVIDGEN_1=x.bat\n")
        server.ensure_config(path, env, backups)
        assert path.read_bytes() == before and env.read_text() == "POSTVIDGEN_1=x.bat\n"


def check_fresh_install():
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "config.json"
        server.ensure_config(path, Path(d) / ".env", Path(d) / "b")
        assert json.loads(path.read_text()) == {
            "variables": server.DEFAULT_VARIABLES,
            "scripts": {},
            "chainKeep": server.DEFAULT_CHAIN_KEEP,
            "aiCheck": server.DEFAULT_AI_CHECK,
            "aiPath": "",
        }


def check_validation():
    ok = server.check_config({"variables": {"location": [" pier ", "", "pier"]}, "scripts": {}})
    assert ok["variables"]["location"] == ["pier"]
    assert ok["chainKeep"] == {"video": "all", "image": "all"}
    ok2 = server.check_config({"variables": {}, "scripts": {}, "chainKeep": {"image": "last"}})
    assert ok2["chainKeep"] == {"video": "all", "image": "last"}
    ok3 = server.check_config({"variables": {}, "scripts": {},
                               "chainKeep": {"video": "last", "image": "all"}})
    assert ok3["chainKeep"] == {"video": "last", "image": "all"}
    ok4 = server.check_config({"variables": {}, "scripts": {},
                               "aiCheck": {"resemble": 0.2, "hiveAi": 0.9, "hiveDf": 0}})
    assert ok4["aiCheck"] == {"resemble": 0.2, "hiveAi": 0.9, "hiveDf": 0.0}
    # An older config.json without aiCheck reads cleanly with defaults.
    assert server.check_config({"variables": {}, "scripts": {}})["aiCheck"] == server.DEFAULT_AI_CHECK
    # The repo folder is stored as typed (minus surrounding blanks); existence is checked
    # at use time, not here, so a typo can be saved and then reported humanely.
    assert server.check_config({"variables": {}, "scripts": {}, "aiPath": "  D:\\Tools\\ai-gen_detection "})["aiPath"] == r"D:\Tools\ai-gen_detection"
    for bad in ([], {"variables": {}},
                {"variables": {"location": "pier"}, "scripts": {}},
                {"variables": {"location": ["random"]}, "scripts": {}},
                {"variables": {}, "scripts": {"POSTIMGGEN_9": "a.bat"}},
                {"variables": {}, "scripts": {"POSTIMGGEN_1": '"a.bat'}},
                {"variables": {}, "scripts": {"POSTIMGGEN_1": '""'}},
                {"variables": {}, "scripts": {}, "chainKeep": "last"},
                {"variables": {}, "scripts": {}, "chainKeep": {"audio": "last"}},
                {"variables": {}, "scripts": {}, "chainKeep": {"video": "first"}},
                {"variables": {}, "scripts": {}, "chainKeep": {"image": True}},
                {"variables": {}, "scripts": {}, "aiCheck": "off"},
                {"variables": {}, "scripts": {}, "aiCheck": {"resemble": 2}},
                {"variables": {}, "scripts": {}, "aiCheck": {"hiveAi": "0.5"}},
                {"variables": {}, "scripts": {}, "aiCheck": {"deepfake": 0.5}},
                {"variables": {}, "scripts": {}, "aiPath": 5}):
        try:
            server.check_config(bad)
        except ValueError:
            continue
        raise AssertionError(f"accepted {bad}")


def check_settings_roundtrip():
    from unittest.mock import patch

    class H(server.Handler):
        def __init__(self):
            self.headers = {"Host": "127.0.0.1:8787", "X-Local-Token": server.LOCAL_TOKEN}
            self.path = "/api/settings"

        def _json(self, status, body):
            return status, body

    with tempfile.TemporaryDirectory() as d:
        cfg_path = Path(d) / "config.json"
        # Older config.json without chainKeep reads cleanly with defaults.
        cfg_path.write_text(json.dumps({"variables": {}, "scripts": {}}), encoding="utf-8")
        h = H()
        with patch.object(server, "CONFIG", cfg_path):
            status, body = h._settings()
            assert status == 200 and body["chainKeep"] == {"video": "all", "image": "all"}, body
            status, body = h._settings({
                "variables": {},
                "scripts": {},
                "chainKeep": {"video": "last", "image": "all"},
            })
            assert status == 200 and body["chainKeep"] == {"video": "last", "image": "all"}, body
            # A settings save replaces the whole file, so aiCheck rides along with chainKeep.
            status, body = h._settings({
                "variables": {}, "scripts": {},
                "chainKeep": {"video": "last", "image": "all"},
                "aiCheck": {"resemble": 0.3, "hiveAi": 0.6, "hiveDf": 0.4},
                "aiPath": r"D:\Tools\ai-gen_detection",
            })
            assert status == 200 and body["aiCheck"]["resemble"] == 0.3, body
            assert body["aiPath"] == r"D:\Tools\ai-gen_detection", body
            status, _ = h._settings({"variables": {}, "scripts": {}, "aiCheck": {"resemble": 9}})
            assert status == 400
            on_disk = json.loads(cfg_path.read_text(encoding="utf-8"))
            assert on_disk["chainKeep"] == {"video": "last", "image": "all"}
            assert on_disk["aiCheck"]["hiveAi"] == 0.6, on_disk
            status, _ = h._settings({
                "variables": {},
                "scripts": {},
                "chainKeep": {"video": "bogus"},
            })
            assert status == 400


if __name__ == "__main__":
    check_first_run()
    check_fresh_install()
    check_validation()
    check_settings_roundtrip()
    print("ok - config.json: first-run takeover from .env, defaults, validation")
