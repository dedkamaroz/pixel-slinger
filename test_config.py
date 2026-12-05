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
            "uploadMode": "tunnel", "variables": server.DEFAULT_VARIABLES, "scripts": {}}


def check_validation():
    ok = server.check_config({"variables": {"location": [" pier ", "", "pier"]}, "scripts": {}})
    assert ok["variables"]["location"] == ["pier"] and ok["uploadMode"] == "tunnel"
    ok_direct = server.check_config({"uploadMode": "direct", "variables": {}, "scripts": {}})
    assert ok_direct["uploadMode"] == "direct"
    for bad in ([], {"variables": {}},
                {"uploadMode": "bogus", "variables": {}, "scripts": {}},
                {"uploadMode": 123, "variables": {}, "scripts": {}},
                {"variables": {"location": "pier"}, "scripts": {}},
                {"variables": {"location": ["random"]}, "scripts": {}},
                {"variables": {}, "scripts": {"POSTIMGGEN_9": "a.bat"}},
                {"variables": {}, "scripts": {"POSTIMGGEN_1": '"a.bat'}},
                {"variables": {}, "scripts": {"POSTIMGGEN_1": '""'}}):
        try:
            server.check_config(bad)
        except ValueError:
            continue
        raise AssertionError(f"accepted {bad}")


if __name__ == "__main__":
    check_first_run()
    check_fresh_install()
    check_validation()
    print("ok - config.json: first-run takeover from .env, defaults, validation")
