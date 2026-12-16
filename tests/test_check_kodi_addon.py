import shutil
import subprocess
import sys
from gzip import BadGzipFile
from pathlib import Path
from types import SimpleNamespace
from xml.etree.ElementTree import ParseError

import pytest

from scripts.check_kodi_addon import load_repository


NEXUS_PRIMARY = "https://mirror.math.princeton.edu/pub/xbmc/addons/nexus/addons.xml.gz"
NEXUS_FALLBACK = "https://mirrors.xmission.com/kodi/addons/nexus/addons.xml.gz"
USABLE = SimpleNamespace(addons=[SimpleNamespace(id="fixture", version="1.0.0")])


@pytest.mark.parametrize(
    "bad_index",
    [
        SimpleNamespace(),  # The pinned loader swallows transport errors.
        SimpleNamespace(addons=[]),
        SimpleNamespace(addons=[SimpleNamespace(id=None, version="1.0.0")]),
        SimpleNamespace(addons=[SimpleNamespace(id="fixture", version=None)]),
        BadGzipFile("not gzipped"),
        ParseError("malformed XML"),
    ],
    ids=["unavailable", "empty", "missing-id", "missing-version", "invalid-gzip", "invalid-xml"],
)
def test_unusable_primary_uses_the_official_alternative(bad_index, capsys):
    calls = []

    def repository(branch, url):
        calls.append((branch, url))
        if url == NEXUS_PRIMARY:
            if isinstance(bad_index, Exception):
                raise bad_index
            return bad_index
        return USABLE

    assert load_repository(repository, "nexus", NEXUS_PRIMARY) is USABLE
    assert calls == [("nexus", NEXUS_PRIMARY), ("nexus", NEXUS_FALLBACK)]
    output = capsys.readouterr()
    assert NEXUS_PRIMARY in output.err
    assert f"nexus: 1 add-ons from {NEXUS_FALLBACK}" in output.out


def test_no_usable_mirror_fails_before_addon_validation(capsys):
    with pytest.raises(SystemExit, match="No usable Kodi index for nexus"):
        load_repository(lambda branch, url: SimpleNamespace(addons=[]), "nexus", NEXUS_PRIMARY)
    errors = capsys.readouterr().err
    assert NEXUS_PRIMARY in errors
    assert NEXUS_FALLBACK in errors


def test_usable_primary_is_passed_to_checker_unchanged(capsys):
    def repository(branch, url):
        assert (branch, url) == ("nexus", NEXUS_PRIMARY)
        return USABLE

    assert load_repository(repository, "nexus", NEXUS_PRIMARY) is USABLE
    assert f"nexus: 1 add-ons from {NEXUS_PRIMARY}" in capsys.readouterr().out


@pytest.mark.parametrize(
    "scenario,exit_code,uses_fallback",
    [
        ("wrong-root-primary", 0, True),
        ("wrong-root-both", 1, True),
        ("transport-primary", 0, True),
        ("checker-failure", 1, False),
    ],
)
def test_nexus_cli_with_pinned_repository(scenario, exit_code, uses_fallback, tmp_path):
    root = Path(__file__).resolve().parents[1]
    addon = tmp_path / ("wrong-addon-id" if scenario == "checker-failure" else "plugin.video.gronkhtv")
    addon.mkdir()
    for name in ("addon.xml", "addon.py"):
        shutil.copyfile(root / name, addon / name)
    shutil.copytree(root / "resources", addon / "resources")

    # Replace only HTTP transport; run the same loader and CLI as the workflow.
    result = subprocess.run(
        [sys.executable, "-B", "-c", """
import gzip
import runpy
import sys

from kodi_addon_checker.addons.Repository import Repository
from requests import ConnectionError, Response

scenario, primary, fallback = sys.argv[1:4]
del sys.argv[:4]
entries = ('<addon id="script.module.inputstreamhelper" version="0.6.1"/>'
           '<addon id="plugin.video.twitch" version="3.0.2"/>')

def get(url, *, timeout):
    if url in (primary, fallback):
        print(f"Fetched {url}")
    if scenario == "transport-primary" and url == primary:
        raise ConnectionError("test mirror unavailable")
    wrong_root = (scenario.startswith("wrong-root") and url == primary
                  or scenario == "wrong-root-both" and url == fallback)
    tag = "not-a-kodi-index" if wrong_root else "addons"
    response = Response()
    response.status_code = 200
    response._content = gzip.compress(f"<{tag}>{entries}</{tag}>".encode())
    return response

Repository._session.get = get
runpy.run_path(sys.argv[0], run_name="__main__")
""", scenario, NEXUS_PRIMARY, NEXUS_FALLBACK,
         str(root / "scripts/check_kodi_addon.py"), str(addon), "--branch=nexus"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == exit_code, result.stdout + result.stderr
    assert f"Fetched {NEXUS_PRIMARY}" in result.stdout
    assert (f"Fetched {NEXUS_FALLBACK}" in result.stdout) == uses_fallback, result.stdout + result.stderr
    if exit_code == 0:
        assert "We found no problems" in result.stdout
    elif scenario == "wrong-root-both":
        assert "No usable Kodi index for nexus" in result.stderr
    else:
        assert "does not match" in result.stdout
