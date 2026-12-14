"""Explicit reset contract; synthetic account and Kodi boundaries only."""
import types
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from urllib.parse import parse_qsl

import pytest

from test_plugin_playback import plugin
from test_account_watched import VIDEO, render
from account.progress import RemoteProgress
from account.operation_lock import progress_operation
from account.progress_sync import ProgressSync
from account.sync_store import SyncStore


@pytest.fixture
def reset_action(plugin, monkeypatch, tmp_path):
    class API:
        offset = 2
        error = None
        def __init__(self):
            self.writes = []
        def write(self, video_id, offset):
            self.writes.append((video_id, offset))
            if self.error:
                raise self.error
            self.offset = offset
        def read(self, video_id, *, require_id=False):
            timestamp = "2026-12-01T10:06:00Z" if self.offset == 0 else "2026-12-01T10:05:00Z"
            return RemoteProgress("valid", self.offset, timestamp, False)
    api = API()
    store = SyncStore(tmp_path / "uploads.sqlite3")
    sync = ProgressSync(store, api, "synthetic-account")
    monkeypatch.setattr(plugin, "_PROGRESS_SYNC_FILE", store.path)
    changes = []
    monkeypatch.setattr(plugin, "_account_progress_enabled", lambda: True)
    monkeypatch.setattr(plugin, "_account_progress_sync", lambda: sync)
    monkeypatch.setattr(plugin, "get_video_info", lambda ep: {"id": VIDEO, "source_length": 300})
    monkeypatch.setattr(plugin.xbmcgui.Dialog, "yesno", lambda *a, **k: True, raising=False)
    monkeypatch.setattr(plugin.xbmc, "Player", lambda: types.SimpleNamespace(isPlayingVideo=lambda: False))
    monkeypatch.setattr(plugin, "remove_record", lambda vfs, path: changes.append(("resume", path)) or True)
    monkeypatch.setattr(plugin, "clear_watched", lambda ep: changes.append(("watched", ep)) or True)
    monkeypatch.setattr(plugin.xbmc, "executebuiltin", lambda cmd: changes.append(("command", cmd)))
    return plugin, api, store, sync, changes


def test_confirmed_reset_posts_zero_and_clears_only_selected_private_and_failed_upload(reset_action):
    plugin, api, store, sync, changes = reset_action
    store.enqueue("synthetic-account", VIDEO, 75)
    store.enqueue("other-account", VIDEO, 99)
    store.enqueue("synthetic-account", "other-video", 88)
    assert plugin.handle_reset_resume({"episode": "1105"}) is True
    assert api.writes == [(VIDEO, 0)]
    assert store.pending("synthetic-account", VIDEO) is None
    assert store.pending("other-account", VIDEO)["offset"] == 99
    assert store.pending("synthetic-account", "other-video")["offset"] == 88
    assert changes == [("resume", plugin._resume_path(1105)), ("watched", 1105), ("command", "Container.Refresh")]
    reopened = ProgressSync(SyncStore(store.path), api, "synthetic-account")
    assert reopened.flush(VIDEO) == "synchronized"
    assert api.writes == [(VIDEO, 0)]
    assert sync.prepare_playback(VIDEO)["offset"] == 0


def test_cancelled_reset_does_not_touch_playback_account_or_private_state(reset_action, monkeypatch):
    plugin, api, store, _, changes = reset_action
    monkeypatch.setattr(plugin.xbmcgui.Dialog, "yesno", lambda *a, **k: False)
    monkeypatch.setattr(plugin.xbmc, "Player", lambda: pytest.fail("playback reached after cancellation"))
    assert plugin.handle_reset_resume({"episode": "1105"}) is False
    assert api.writes == [] and changes == []
    assert store.pending_uploads("synthetic-account") == []


def test_reset_defers_during_playback_without_stopping_it(reset_action, monkeypatch):
    plugin, api, _, _, changes = reset_action
    monkeypatch.setattr(plugin.xbmc, "Player", lambda: types.SimpleNamespace(isPlayingVideo=lambda: True))
    assert plugin.handle_reset_resume({"episode": "1105"}) is False
    assert api.writes == changes == []


@pytest.mark.parametrize("enabled", [False, True])
def test_reset_requires_optin_and_validated_session(reset_action, monkeypatch, enabled):
    plugin, api, _, _, changes = reset_action
    monkeypatch.setattr(plugin, "_account_progress_enabled", lambda: enabled)
    monkeypatch.setattr(plugin, "_account_progress_sync", lambda: None)
    assert plugin.handle_reset_resume({"episode": "1105"}) is False
    assert api.writes == changes == []


def test_offline_reset_queues_zero_without_clearing_private_state_or_claiming_success(reset_action):
    plugin, api, store, _, changes = reset_action
    store.enqueue("synthetic-account", VIDEO, 75)
    api.error = RuntimeError("synthetic offline")
    assert plugin.handle_reset_resume({"episode": "1105"}) is False
    assert changes == []
    assert store.pending("synthetic-account", VIDEO)["offset"] == 0


def test_reset_requires_zero_and_unwatched_readback_before_clearing_private_state(reset_action):
    plugin, api, _, _, changes = reset_action
    api.read = lambda video_id: RemoteProgress("valid", 0, marked_as_watched=True)
    assert plugin.handle_reset_resume({"episode": "1105"}) is False
    assert changes == []


def test_private_delete_failure_does_not_claim_complete_reset(reset_action, monkeypatch):
    plugin, api, _, _, changes = reset_action
    monkeypatch.setattr(plugin, "remove_record", lambda *args: False)
    assert plugin.handle_reset_resume({"episode": "1105"}) is False
    assert api.writes == [(VIDEO, 0)]
    assert changes == [("command", "Container.Refresh")]


@pytest.mark.parametrize("offset,marked,offered", [(0, False, False), (2, False, True), (75, False, True),
                                                  (300, False, False), (2, True, False), (2, None, False)])
def test_archive_offers_only_distinct_safe_resume_reset(plugin, monkeypatch, offset, marked, offered):
    monkeypatch.setattr(plugin, "_session_file_identity", lambda: (1, 2, 3, 4))
    monkeypatch.setattr(plugin.sys, "argv", [plugin._URL, "1", "?action=listing&category=Archive"])
    item, _ = render(plugin, monkeypatch, offset=offset, marked=marked)
    assert [label for label, url in item.context_menu if "action=reset_" in url] == (["30236"] if offered else [])


def test_reset_route_is_nonplaying(plugin, monkeypatch):
    calls = []
    monkeypatch.setattr(plugin, "handle_reset_resume", lambda params: calls.append(params), raising=False)
    plugin.router("action=reset_resume&episode=1105")
    assert calls == [{"action": "reset_resume", "episode": "1105"}]


@pytest.mark.parametrize("case", ["ok", "cancel", "wrong-video", "wrong-row", "wrong-instance", "switch-before",
                                   "switch-preflight", "changed-id", "watched", "timeout", "stale", "stale-zero",
                                   "null-readback", "same-timestamp", "missing-before", "missing-after",
                                   "retry-read", "navigation", "playback-lock", "competing-mark"])
def test_bound_account_resume_reset(reset_action, monkeypatch, case):
    plugin, api, store, sync, changes = reset_action
    folder = plugin._URL + "?action=listing&category=Archive"
    monkeypatch.setattr(plugin.sys, "argv", [plugin._URL, "1", "?" + folder.split("?", 1)[1]])
    session = [(1, 2, 3, 4)]
    monkeypatch.setattr(plugin, "_session_file_identity", lambda: session[0])
    labels = {"Container.FolderPath": folder}
    monkeypatch.setattr(plugin.xbmc, "getInfoLabel", lambda label: labels.get(label, ""))
    monkeypatch.setattr(plugin.xbmcgui, "getCurrentWindowId", lambda: 10025, raising=False)
    monkeypatch.setattr(plugin.xbmc, "Monitor", lambda: types.SimpleNamespace(
        waitForAbort=lambda _: False, abortRequested=lambda: False))
    monkeypatch.setattr(plugin.xbmcplugin, "setProperty", lambda _, key, value:
                        labels.__setitem__(f"Container.Property({key})", value))
    refreshed = []
    monkeypatch.setattr(plugin, "_refresh_watched_listing", lambda w, i, result: refreshed.append(result))
    row, _ = render(plugin, monkeypatch, offset=2)
    [command] = [url for _, url in row.context_menu if "action=reset_account_resume" in url]
    labels.update({f"ListItem.Property({key})": val for key, val in row.properties.items()})
    params = dict(parse_qsl(command.split("?", 1)[1][:-1]))
    if case == "wrong-video":
        params["id"] = "a0b3d510-1da2-4bcb-9d6c-9d13d23b38b1"
    if case == "wrong-instance":
        labels[f"Container.Property({plugin._WATCHED_LIST_INSTANCE})"] = "new-instance"
    if case == "wrong-row":
        labels[f"ListItem.Property({plugin._RESUME_RESET_TARGET})"] = "other-row"
    if case == "switch-before":
        session[0] = (5, 6, 7, 8)
    if case == "cancel":
        monkeypatch.setattr(plugin.xbmcgui.Dialog, "yesno", lambda *a: False)
    if case == "changed-id":
        monkeypatch.setattr(plugin, "get_video_info", lambda _: {"id": "a0b3d510-1da2-4bcb-9d6c-9d13d23b38b1"})
    reads = []
    original_read = api.read
    original_write = api.write
    unconfirmed = {"stale", "stale-zero", "null-readback", "same-timestamp", "missing-before", "missing-after"}

    if case in unconfirmed:
        # Acknowledge the zero POST without changing the persistent offset.
        api.write = lambda video_id, offset: api.writes.append((video_id, offset))

    def read(video_id, *, require_id=False):
        reads.append(video_id)
        if case == "switch-preflight":
            session[0] = (5, 6, 7, 8)
        if case == "watched":
            return RemoteProgress("valid", 2, marked_as_watched=True)
        if case == "missing-before" and not api.writes:
            return RemoteProgress("valid", 2, marked_as_watched=False)
        if api.writes:
            if case == "null-readback":
                return RemoteProgress("absent")
            if case in {"stale-zero", "same-timestamp", "missing-before", "missing-after"}:
                timestamp = {"stale-zero": "2026-12-01T10:00:00Z", "same-timestamp": "2026-12-01T11:05:00+01:00",
                             "missing-before": "2026-12-01T10:06:00Z", "missing-after": None}[case]
                return RemoteProgress("valid", 0, timestamp, False)
            if case == "navigation":
                labels["Container.FolderPath"] += "&page=2"
            if case == "stale" or (case == "retry-read" and len(reads) == 2):
                return RemoteProgress("valid", 2, marked_as_watched=False)
        return original_read(video_id, require_id=require_id)

    api.read = read
    if case == "timeout":
        api.error = TimeoutError
    store.enqueue("synthetic-account", VIDEO, 75)
    store.enqueue("synthetic-account", "other-video", 50)
    store.enqueue("other-account", VIDEO, 99)
    command = "&".join(f"{key}={value}" for key, value in params.items())
    if case == "competing-mark":
        competitor = ProgressSync(SyncStore(store.path), api, "synthetic-account")
        def race(video_id, offset):
            with ThreadPoolExecutor(max_workers=1) as pool:
                assert pool.submit(competitor.mark_watched, VIDEO, 300).result(2) == "busy"
            original_write(video_id, offset)
        api.write = race
    if case == "playback-lock":
        ready, release = Event(), Event()
        def hold():
            with progress_operation(store.path) as acquired:
                assert acquired
                ready.set()
                assert release.wait(3)
        with ThreadPoolExecutor(max_workers=1) as pool:
            worker = pool.submit(hold)
            try:
                assert ready.wait(2)
                plugin.router(command)
            finally:
                release.set()
            worker.result()
    else:
        plugin.router(command)
    wrote = case in unconfirmed | {"ok", "timeout", "retry-read", "navigation", "competing-mark"}
    assert api.writes == ([(VIDEO, 0)] if wrote else [])
    old = store.pending("synthetic-account", VIDEO)
    assert (old is None) is wrote
    assert store.pending("synthetic-account", "other-video")["offset"] == 50
    assert store.pending("other-account", VIDEO)["offset"] == 99
    assert len(refreshed) == (1 if case in {"ok", "retry-read", "competing-mark"} else 0)
    if refreshed:
        assert refreshed[0]["id"] == VIDEO and refreshed[0]["progress"]["offset"] == 0
        assert sync.prepare_playback(VIDEO)["offset"] == 0
    if case in unconfirmed:
        assert plugin.xbmcgui.Dialog.notifications == [(plugin._plugin, "30235", plugin.xbmcgui.NOTIFICATION_WARNING)]
        assert original_read(VIDEO, require_id=True).offset == 2
        assert sync.flush(VIDEO) == "synchronized"
        assert api.writes == [(VIDEO, 0)]
    assert changes == []  # No local side effects or untargeted refresh.
