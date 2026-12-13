from gzip import BadGzipFile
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
