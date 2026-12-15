"""Real HTTP round-trip through the production adapters, using a synthetic API.

This is transport/integration evidence, not a substitute for two Kodi devices or
for undocumented completion behavior of the real GronkhTV backend.
"""

import json
import sqlite3
import sys
import threading
from http.cookiejar import Cookie, CookieJar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError

import pytest

LIB = Path(__file__).resolve().parents[1] / "resources" / "lib"
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

import account.session as session_module
from account.session import GronkhTVSession
from account.progress import ProgressClient
from account.progress_sync import ProgressSync
from account.sync_store import SyncStore
import test_plugin_playback as playback

VIDEO = "b0b3d510-1da2-4bcb-9d6c-9d13d23b38b1"
OTHER_VIDEO = "d0b3d510-1da2-4bcb-9d6c-9d13d23b38b1"
plugin = playback.plugin


@pytest.fixture
def progress_http(tmp_path, monkeypatch):
    state = {"offset": 75.125, "fail_post": False, "posts": [], "id": None, "limit": None}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, data):
            body = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == f"/v3/videos/{VIDEO}":
                data = {"watch_progress": {
                    "offset": state["offset"], "marked_as_watched": False,
                }}
                if state["id"] is not None:
                    data["id"] = state["id"]
                self.reply(200, {"data": data})
            else:
                self.reply(404, {})

        def do_POST(self):
            assert self.path in {f"/v3/watched/progress/{video}" for video in (VIDEO, OTHER_VIDEO)}
            assert self.headers.get("X-XSRF-TOKEN") == "synthetic-csrf"
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert set(payload) == {"offset"}
            state["posts"].append(payload)
            if type(payload["offset"]) is not int or (state["limit"] and payload["offset"] > state["limit"]):
                self.reply(422, {"message": "synthetic wire contract rejection"})
            elif state["fail_post"]:
                self.reply(503, {"message": "synthetic offline failure"})
            else:
                if self.path.endswith(VIDEO):
                    state["offset"] = payload["offset"]
                self.reply(200, {"data": {}})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(session_module, "API_BASE", f"http://127.0.0.1:{server.server_port}/v3")

    def client(name):
        jar = CookieJar()
        jar.set_cookie(Cookie(0, "XSRF-TOKEN", "synthetic-csrf", None, False,
                              "127.0.0.1", False, False, "/", True, False,
                              None, True, None, None, {}))
        session = GronkhTVSession(tmp_path / f"{name}.cookies", cookie_jar=jar)
        store = SyncStore(tmp_path / f"{name}.sqlite3")
        return ProgressSync(store, ProgressClient(session), "synthetic-account"), store

    try:
        yield state, client
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


@pytest.mark.parametrize("position,duration,expected,fail_post,queued", [
    (4082.005, 4082, 4082, False, None),
    (4082.005, 4082, 4082, True, 4082.005),
    (4082.75, 4082, 4082, True, 4082.0),
    (4082.75, 0, 4083, False, None),
    (150.5, 4082, 151, True, 150.5),
])
def test_playback_monitor_posts_catalog_bounded_sample_over_http(
    plugin, monkeypatch, progress_http, position, duration, expected, fail_post, queued,
):
    state, client = progress_http
    state.update(limit=duration, fail_post=fail_post)
    sync, store = client("playback")
    monitor = playback.PlaybackMonitor(2)
    # Kodi's media duration is deliberately different from the catalog's cap.
    media_duration = 4084 if duration else 4082
    player = playback.PlaybackPlayer(monitor, [(position - 1, media_duration), (position, media_duration)])
    monkeypatch.setattr(plugin, "_PROGRESS_SYNC_FILE", store.path)
    monkeypatch.setattr(plugin, "_account_progress_sync", lambda: sync)
    monkeypatch.setattr(plugin, "get_video_info", lambda _: {"id": VIDEO, "source_length": duration})
    monkeypatch.setattr(plugin, "_configure_authenticated_playback", lambda *a: False)
    monkeypatch.setattr(plugin.xbmc, "Monitor", lambda: monitor)
    monkeypatch.setattr(plugin.xbmc, "Player", lambda: player)
    monkeypatch.setattr(plugin.xbmcgui, "ListItem", lambda **kw: playback.RecordingListItem())
    monkeypatch.setattr(plugin.xbmcplugin, "setResolvedUrl", lambda *a, **kw: None, raising=False)
    refreshes = []
    monkeypatch.setattr(plugin.xbmc, "executebuiltin", lambda cmd: refreshes.append(cmd))

    plugin.play_video("https://media.invalid/playlist", 1105)

    assert state["posts"] == [{"offset": expected}]
    assert type(state["posts"][0]["offset"]) is int
    if fail_post:
        assert refreshes == []
        assert state["offset"] == 75.125
        reopened, reopened_store = client("playback")
        record = reopened_store.pending("synthetic-account", VIDEO)
        assert type(record["offset"]) is float and record["offset"] == queued
        state["fail_post"] = False
        assert reopened.flush(VIDEO) == "synchronized"
        assert reopened_store.pending("synthetic-account", VIDEO) is None
        assert state["posts"] == [{"offset": expected}, {"offset": expected}]
        assert type(state["posts"][1]["offset"]) is int
    else:
        assert refreshes == ["Container.Refresh"]
        assert store.pending("synthetic-account", VIDEO) is None
    assert sync.prepare_playback(VIDEO)["offset"] == expected


@pytest.mark.parametrize("legacy_offset", [4082.005, 4082.0])
def test_upgrade_does_not_post_legacy_upload_over_newer_server_progress(progress_http, legacy_offset):
    state, client = progress_http
    state.update(offset=1500, limit=4082)
    _, store = client("upgrade")
    # Old schema: a plain UUID and a REAL, with no way to tell 422 from 503.
    with sqlite3.connect(store.path) as db:
        db.execute("INSERT INTO pending_uploads VALUES (?, ?, ?, ?)",
                   ("synthetic-account", VIDEO, legacy_offset, "7b03d510-1da2-4bcb-9d6c-9d13d23b38b1"))
        assert db.execute("SELECT offset, typeof(offset) FROM pending_uploads").fetchone() == (legacy_offset, "real")

    sync, reopened = client("upgrade")
    assert sync.prepare_playback(VIDEO)["offset"] == 1500
    assert reopened.pending("synthetic-account", VIDEO)["offset"] == legacy_offset
    assert sync.record_position(OTHER_VIDEO, 25, event="stop") == "synchronized"
    sync.flush_pending(exclude_video_id=OTHER_VIDEO)

    assert sync.prepare_playback(VIDEO)["offset"] == 1500
    assert state["posts"] == [{"offset": 25}]
    assert reopened.pending("synthetic-account", VIDEO) is None


@pytest.mark.parametrize("reject_on_retry", [False, True])
def test_confirmed_422_is_not_retried_after_reopen(progress_http, reject_on_retry):
    state, client = progress_http
    sync, store = client("rejected")
    if reject_on_retry:
        state["fail_post"] = True
        assert sync.record_position(VIDEO, 4082.005, event="stop") == "pending"
        assert store.pending("synthetic-account", VIDEO)["offset"] == 4082.005
        state["fail_post"] = False
    state["limit"] = 4081
    if reject_on_retry:
        assert sync.flush(VIDEO) == "invalid"
    else:
        assert sync.record_position(VIDEO, 4082.005, event="stop") == "invalid"

    # Later acceptance of the same wire value must not resurrect a rejected write.
    state.update(limit=4082, offset=1500)
    reopened, reopened_store = client("rejected")
    reopened.flush_pending()
    assert reopened.prepare_playback(VIDEO)["offset"] == 1500
    assert reopened_store.pending("synthetic-account", VIDEO) is None
    assert state["posts"] == [{"offset": 4082}] * (2 if reject_on_retry else 1)


@pytest.mark.parametrize("retry", [True, False], ids=["retry", "direct"])
@pytest.mark.parametrize("transition", ["none", "logout", "switch_with_replacement"])
def test_confirmed_422_retires_only_old_upload_after_session_change(
    progress_http, plugin, tmp_path, monkeypatch, retry, transition,
):
    state, client = progress_http
    seed, store = client("switch")
    cookie_file = tmp_path / "binding.cookie"
    cookie_file.touch()
    monkeypatch.setattr(plugin, "_ACCOUNT_COOKIE_FILE", str(cookie_file))
    monkeypatch.setattr(plugin, "_PROGRESS_SYNC_FILE", store.path)
    monkeypatch.setattr(plugin, "_setting_enabled", lambda *_: True)
    session = seed._api._session
    account = "synthetic-account"
    other_account = "other-synthetic-account"
    sync = plugin._bound_progress_sync(session, {"id": account}, plugin._session_file_identity())
    assert sync is not None and sync.is_active()
    state.update(offset=1500, limit=4082, fail_post=True)
    assert sync.record_position(VIDEO, 4082.005, event="stop") == "pending"
    original = store.pending(account, VIDEO)
    assert original["offset"] == 4082.005
    foreign = store.enqueue(other_account, VIDEO, 123.5)
    state.update(limit=4081, fail_post=False)
    observed_422 = []
    remote_open = session.opener.open
    replacement = None

    def transition_before_delivering_response(request, *args, **kwargs):
        nonlocal replacement
        try:
            return remote_open(request, *args, **kwargs)
        except HTTPError as response:
            if response.code == 422 and request.get_method() == "POST":
                assert sync.is_active()
                if transition != "none":
                    GronkhTVSession(cookie_file).logout()
                    assert not sync.is_active()
                if transition == "switch_with_replacement":
                    # Interleave a second writer's same-value replacement before cleanup.
                    replacement = SyncStore(store.path).enqueue(account, VIDEO, original["offset"])
                    assert replacement["upload_id"] != original["upload_id"]
                    cookie_file.write_text("new synthetic binding", encoding="utf-8")
                    assert plugin._bound_progress_sync(
                        session, {"id": other_account}, plugin._session_file_identity(),
                    ).is_active()
                    assert not sync.is_active()
                observed_422.append(response.code)
            raise

    monkeypatch.setattr(session.opener, "open", transition_before_delivering_response)
    result = sync.flush(VIDEO) if retry else sync.record_position(VIDEO, 4082.005, event="stop")
    assert result == "invalid"
    assert observed_422 == [422]
    assert store.pending(other_account, VIDEO) == foreign

    if transition == "switch_with_replacement":
        assert replacement is not None and store.pending(account, VIDEO) == replacement
        assert state["posts"] == [{"offset": 4082}, {"offset": 4082}]
    else:
        # A later stop on the same account normally drains outstanding retries.
        state["limit"] = 4082
        cookie_file.touch()
        next_seed, reopened = client("switch")
        resumed = plugin._bound_progress_sync(
            next_seed._api._session, {"id": account}, plugin._session_file_identity(),
        )
        assert resumed is not None and resumed.prepare_playback(VIDEO)["offset"] == 1500
        assert resumed.record_position(OTHER_VIDEO, 25, event="stop") == "synchronized"
        resumed.flush_pending(exclude_video_id=OTHER_VIDEO)
        assert resumed.prepare_playback(VIDEO)["offset"] == 1500
        assert state["posts"] == [{"offset": 4082}, {"offset": 4082}, {"offset": 25}]
        assert reopened.pending(account, VIDEO) is None
        assert reopened.pending(other_account, VIDEO) == foreign


def test_two_clients_server_authority_and_durable_failed_post_over_real_http(progress_http, monkeypatch, plugin):
    state, client = progress_http
    first, store = client("first")
    second, _ = client("second")
    assert first.prepare_playback(VIDEO)["offset"] == 75.125
    assert first.record_position(VIDEO, 150.125, 300, event="stop") == "synchronized"
    assert second.prepare_playback(VIDEO)["offset"] == 150
    state["fail_post"] = True
    assert first.record_position(VIDEO, 2.125, 300, event="stop") == "pending"
    assert store.pending("synthetic-account", VIDEO)["offset"] == 2.125
    # Even the originating client must read the server, not its pending POST.
    assert first.prepare_playback(VIDEO)["offset"] == 150
    state["fail_post"] = False
    reopened, reopened_store = client("first")
    assert reopened.flush(VIDEO) == "synchronized"
    assert reopened_store.pending("synthetic-account", VIDEO) is None
    assert second.prepare_playback(VIDEO)["offset"] == 2
    # Explicit user action through the real Kodi route and HTTP adapters;
    # the synthetic backend keeps marked_as_watched=False throughout.
    monkeypatch.setattr(plugin, "_account_progress_enabled", lambda: True)
    monkeypatch.setattr(plugin, "_account_progress_sync", lambda: first)
    monkeypatch.setattr(plugin, "_session_file_identity", lambda: (1, 2, 3, 4))
    monkeypatch.setattr(plugin, "get_video_info", lambda ep: {"id": VIDEO, "source_length": 300})
    assert plugin.handle_mark_watched({"episode": "1105"}) is True
    assert plugin._account_watched(second.prepare_playback(VIDEO), 300) is True
    monkeypatch.setattr(plugin.xbmcgui.Dialog, "yesno", lambda *a, **k: True, raising=False)
    monkeypatch.setattr(plugin.xbmc, "Player", lambda: type("Stopped", (), {"isPlayingVideo": lambda self: False})())
    monkeypatch.setattr(plugin, "remove_record", lambda *a: True)
    monkeypatch.setattr(plugin, "clear_watched", lambda *a: True)
    assert plugin.handle_reset_resume({"episode": "1105"}) is True
    assert first.prepare_playback(VIDEO)["offset"] == 0
    assert plugin._account_watched(first.prepare_playback(VIDEO), 300) is False
    assert state["posts"] == [
        {"offset": 150}, {"offset": 2}, {"offset": 2}, {"offset": 300}, {"offset": 0},
    ]
    # A destructive action needs an explicit, matching identity on readback.
    assert second.prepare_playback(VIDEO, require_id=True)["state"] == "unavailable"
    state["id"] = "a0b3d510-1da2-4bcb-9d6c-9d13d23b38b1"
    assert second.prepare_playback(VIDEO, require_id=True)["state"] == "unavailable"
    state["id"] = VIDEO
    state["offset"] = 75
    assert first.prepare_playback(VIDEO, require_id=True)["offset"] == 75
    assert first.reset_resume(VIDEO, lambda: True) == "synchronized"
    assert second.prepare_playback(VIDEO, require_id=True) == {
        "state": "valid", "offset": 0, "marked_as_watched": False,
    }
    assert state["posts"][5:] == [{"offset": 0}]
