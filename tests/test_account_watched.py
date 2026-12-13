import math
import threading
import time
import types

import pytest

from test_plugin_playback import plugin, RecordingListItem
from account.progress import RemoteProgress
from account.progress_sync import ProgressSync
from account.session import RateLimitError
from account.sync_store import SyncStore

VIDEO = "b0b3d510-1da2-4bcb-9d6c-9d13d23b38b1"


def render(plugin, monkeypatch, offset=0, marked=False, state="valid", account_mode=True):
    items, endings = [], []
    monkeypatch.setattr(plugin, "_account_progress_enabled", lambda: account_mode)
    result = {1105: {"state": state, "offset": offset, "marked_as_watched": marked}} if state else {}
    monkeypatch.setattr(plugin, "_listing_account_progress", lambda videos: result)
    monkeypatch.setattr(plugin, "get_videos", lambda *a, **k: ([{
        "id": VIDEO, "episode": 1105, "title": "Synthetic", "video_length": 300,
    }], ""))
    monkeypatch.setattr(plugin, "get_chapters", lambda ep: [])
    monkeypatch.setattr(plugin, "get_resume_record", lambda *a, **k: None)
    monkeypatch.setattr(plugin, "is_watched", lambda ep: False)
    monkeypatch.setattr(plugin, "is_favorite", lambda ep: False)
    monkeypatch.setattr(plugin.xbmcgui, "ListItem", RecordingListItem)
    for name in ("setPluginCategory", "setContent", "addSortMethod"):
        monkeypatch.setattr(plugin.xbmcplugin, name, lambda *a, **k: None, raising=False)
    monkeypatch.setattr(plugin.xbmcplugin, "addDirectoryItem", lambda h, u, item, f: items.append(item), raising=False)
    monkeypatch.setattr(plugin.xbmcplugin, "endOfDirectory", lambda *a, **k: endings.append((a, k)), raising=False)
    plugin.list_videos("synthetic")
    return items[0], endings


@pytest.mark.parametrize("offset,marked,expected", [
    (0, False, False), (284.99, False, False), (285, False, True),
    (300, None, True), (12, True, True),
])
def test_checkmark_from_server_flag_or_user_approved_95_percent(plugin, monkeypatch, offset, marked, expected):
    item, endings = render(plugin, monkeypatch, offset, marked)
    assert item.label == "Synthetic"
    assert item.tag.calls["setTitle"] == [(("Synthetic",), {})]
    assert item.tag.calls["setPlaycount"] == [((int(expected),), {})]
    if expected:
        assert "setResumePoint" not in item.tag.calls
        assert not any("action=play_resume" in url for _, url in item.context_menu)
    assert endings == [((plugin._HANDLE,), {"cacheToDisc": False})]


def test_unseen_account_item_offers_explicit_mark_action_without_writing(plugin, monkeypatch):
    item, _ = render(plugin, monkeypatch, 75)
    assert ("30227", f"RunPlugin(plugin://plugin.video.gronkhtv/?action=mark_watched&episode=1105&id={VIDEO})") in item.context_menu


def test_account_read_failure_is_labeled_unknown_not_claimed_unwatched(plugin, monkeypatch):
    item, _ = render(plugin, monkeypatch, state=None)
    assert "30231" in item.tag.calls["setPlot"][0][0][0]


def test_absent_server_record_is_not_a_read_failure(plugin, monkeypatch):
    item, _ = render(plugin, monkeypatch, offset=None, state="absent")
    assert "30231" not in item.tag.calls["setPlot"][0][0][0]
    assert item.tag.calls["setPlaycount"] == [((0,), {})]


def test_guest_does_not_offer_account_mark_action_or_change_cache_contract(plugin, monkeypatch):
    item, endings = render(plugin, monkeypatch, account_mode=False)
    assert not any("action=mark_watched" in url for _, url in item.context_menu)
    assert endings == [((plugin._HANDLE,), {})]


def test_listing_loads_thirteenth_item_without_fixed_cutoff_and_bounds_concurrency(plugin, monkeypatch):
    reads, active, maximum = [], [0], [0]
    lock = threading.Lock()
    class Sync:
        def prepare_playback(self, video_id):
            with lock:
                active[0] += 1
                maximum[0] = max(maximum[0], active[0])
            time.sleep(0.005)
            with lock:
                active[0] -= 1
                reads.append(video_id)
            return {"state": "valid", "offset": 300, "marked_as_watched": False}
    monkeypatch.setattr(plugin, "_account_progress_sync", lambda: Sync())
    videos = [{"id": f"synthetic-{index}", "episode": index + 1} for index in range(21)]
    result = plugin._listing_account_progress(videos)
    assert sorted(result) == list(range(1, 22))
    assert sorted(reads) == sorted(video["id"] for video in videos)
    assert maximum[0] <= 4


def test_listing_keeps_explicit_absent_separate_from_unavailable(plugin, monkeypatch):
    sync = types.SimpleNamespace(prepare_playback=lambda video_id: {"state": "absent", "offset": None})
    monkeypatch.setattr(plugin, "_account_progress_sync", lambda: sync)
    assert plugin._listing_account_progress([{"id": VIDEO, "episode": 1105}]) == {
        1105: {"state": "absent", "offset": None},
    }


@pytest.fixture
def action(plugin, monkeypatch, tmp_path):
    class API:
        error = None
        offset = 75
        def __init__(self):
            self.writes, self.reads = [], []
        def write(self, video_id, offset):
            self.writes.append((video_id, offset))
            if self.error:
                raise self.error
            self.offset = offset
        def read(self, video_id):
            self.reads.append(video_id)
            return RemoteProgress("valid", self.offset, marked_as_watched=False)
    api = API()
    store = SyncStore(tmp_path / "uploads.sqlite3")
    sync = ProgressSync(store, api, "synthetic-account")
    refreshed = []
    monkeypatch.setattr(plugin, "_PROGRESS_SYNC_FILE", str(store.path))
    monkeypatch.setattr(plugin, "_account_progress_enabled", lambda: True)
    monkeypatch.setattr(plugin, "_account_progress_sync", lambda: sync)
    monkeypatch.setattr(plugin, "get_video_info", lambda ep: {"id": VIDEO, "source_length": 300})
    monkeypatch.setattr(plugin, "mark_watched", lambda *a: pytest.fail("private watched state mutated"))
    monkeypatch.setattr(plugin, "remove_record", lambda *a: pytest.fail("private resume state mutated"))
    folder = plugin._URL + "?action=listing&category=Archive"
    monkeypatch.setattr(plugin.sys, "argv", [plugin._URL, "1", "?" + folder.split("?", 1)[1]])
    monkeypatch.setattr(plugin.xbmc, "getInfoLabel", lambda label: folder if label == "Container.FolderPath" else "origin")
    monkeypatch.setattr(plugin.xbmcgui, "getCurrentWindowId", lambda: 10025, raising=False)
    monkeypatch.setattr(plugin.xbmcgui, "getCurrentWindowDialogId", lambda: 13001, raising=False)
    monkeypatch.setattr(plugin, "_session_file_identity", lambda: (1, 2, 3, 4))
    def window():
        props = {}
        return types.SimpleNamespace(getProperty=lambda key: props.get(key, ""), setProperty=props.__setitem__,
                                     clearProperty=lambda key: props.pop(key, None))
    windows = {key: window() for key in (10000, 10025, 13001)}
    monkeypatch.setattr(plugin.xbmcgui, "Window", windows.__getitem__, raising=False)
    dialog = windows[13001]
    dialog.show = dialog.close = lambda: None
    monkeypatch.setattr(plugin.xbmcgui, "WindowXMLDialog", lambda *_: dialog, raising=False)
    monkeypatch.setattr(plugin.xbmc, "Monitor", lambda: types.SimpleNamespace(
        waitForAbort=lambda _: False, abortRequested=lambda: False))

    def dispatch(command):
        assert command == "Dialog.Close(13001,true)"
        refreshed.append(command)
        windows[10000].clearProperty(plugin._WATCHED_REFRESH_INSTANCE)

    monkeypatch.setattr(plugin.xbmc, "executebuiltin", dispatch)
    return plugin, api, store, sync, refreshed


@pytest.mark.parametrize("uuid_only", [True, False])
@pytest.mark.parametrize("context", ["same", "changed-list", "other-window", "stale-origin", "switched-during-read",
                                     "switched-at-dispatch", "switched-while-rendering"])
def test_only_origin_list_uses_confirmation_during_dispatch(action, monkeypatch, uuid_only, context):
    plugin, remote, _, _, refreshed = action
    folder = plugin._URL + ("?action=videothek_videos" if uuid_only else "?action=list_game_videos&game_id=demo")
    active = [folder, 10025, (1, 2, 3, 4)]
    monkeypatch.setattr(plugin.xbmc, "getInfoLabel", lambda label: active[0] if label == "Container.FolderPath" else "origin")
    monkeypatch.setattr(plugin.xbmcgui, "getCurrentWindowId", lambda: active[1])
    monkeypatch.setattr(plugin, "_session_file_identity", lambda: active[2])
    monkeypatch.setattr(plugin.sys, "argv", [plugin._URL, "1", "?" + folder.split("?", 1)[1]])
    monkeypatch.setattr(plugin, "catalog_video_by_id", lambda video_id: {"id": VIDEO, "source_length": 300})
    read = remote.read

    def confirm(video_id):
        if context == "changed-list":
            active[0] = folder + "&page=2"
        elif context == "other-window":
            active[1] = 10000
        elif context == "switched-during-read":
            active[2] = (5, 6, 7, 8)
        return read(video_id)

    remote.read = confirm
    row = {"id": VIDEO, "episode": 1105, "video_length": 300}
    projected = []

    dispatch = plugin.xbmc.executebuiltin

    def render(command):
        if context == "switched-while-rendering":
            active[2] = (5, 6, 7, 8)
        remote.read = lambda video_id: RemoteProgress("unavailable", None)
        projected.append(plugin._listing_account_progress([row], uuid_only=uuid_only))
        dispatch(command)

    monkeypatch.setattr(plugin.xbmc, "executebuiltin", render)
    if context == "switched-at-dispatch":
        dialog = plugin.xbmcgui.WindowXMLDialog()
        dialog.show = lambda: active.__setitem__(2, (5, 6, 7, 8))
        monkeypatch.setattr(plugin.xbmcgui, "WindowXMLDialog", lambda *_: dialog)
    params = {"id": VIDEO} if uuid_only else {"episode": "1105"}
    if context == "stale-origin":
        params["origin"] = "no-longer-visible"
    assert plugin.handle_mark_watched(params) is (context != "switched-during-read")
    assert refreshed == (["Dialog.Close(13001,true)"] if context in ("same", "switched-while-rendering") else [])
    if context == "same":
        [result] = projected
        assert plugin._account_watched(result[VIDEO if uuid_only else 1105], 300)
    elif context == "switched-while-rendering":
        assert projected == [{}]
    remote.read = lambda video_id: RemoteProgress("unavailable", None)
    assert plugin._listing_account_progress([row], uuid_only=uuid_only) == {}


def test_manual_mark_posts_end_then_reads_back_and_refreshes_without_private_state(action):
    plugin, api, store, sync, refreshed = action
    store.enqueue("synthetic-account", VIDEO, 2)
    assert plugin.handle_mark_watched({"episode": "1105"}) is True
    assert api.writes == [(VIDEO, 300)]
    assert api.reads == [VIDEO]
    assert store.pending("synthetic-account", VIDEO) is None
    assert refreshed == ["Dialog.Close(13001,true)"]


def test_background_directory_cannot_consume_visible_refresh_confirmation(action, monkeypatch):
    plugin, remote, _, _, _ = action
    read = remote.read
    dispatch = plugin.xbmc.executebuiltin
    during_dispatch = []
    row = {"id": VIDEO, "episode": 1105, "video_length": 300}

    def competing_reads(command):
        remote.read = lambda video_id: RemoteProgress("unavailable", None)
        for _ in range(2):  # Background request first, visible directory second.
            during_dispatch.append(plugin._listing_account_progress([row]))
        remote.read = read
        dispatch(command)

    monkeypatch.setattr(plugin.xbmc, "executebuiltin", competing_reads)
    assert plugin.handle_mark_watched({"episode": "1105"}) is True
    assert len(during_dispatch) == 2
    assert all(plugin._account_watched(result.get(1105, {}), 300) for result in during_dispatch)
    remote.read = lambda video_id: RemoteProgress("unavailable", None)
    assert plugin._listing_account_progress([row]) == {}


def test_failed_manual_mark_is_queued_but_cannot_claim_watched(action):
    plugin, api, store, _, refreshed = action
    api.error = RuntimeError("synthetic offline")
    assert plugin.handle_mark_watched({"episode": "1105"}) is False
    assert store.pending("synthetic-account", VIDEO)["offset"] == 300
    assert refreshed == []
    assert api.reads == []


def test_successful_post_without_confirmed_readback_does_not_claim_success(action):
    plugin, api, store, _, refreshed = action
    def stale(video_id):
        api.reads.append(video_id)
        return RemoteProgress("valid", 75)
    api.read = stale
    assert plugin.handle_mark_watched({"episode": "1105"}) is False
    assert api.writes == [(VIDEO, 300)]
    assert api.reads == [VIDEO, VIDEO]
    assert store.pending("synthetic-account", VIDEO) is None
    assert refreshed == []


@pytest.mark.parametrize("uuid_only", [False, True])
@pytest.mark.parametrize("stale", [RemoteProgress("valid", 0), RemoteProgress("absent")])
def test_stale_first_readback_refreshes_after_one_confirmation_get(action, monkeypatch, uuid_only, stale):
    plugin, api, store, _, refreshed = action
    read = api.read

    def delayed(video_id):
        progress = read(video_id)
        return stale if len(api.reads) == 1 else progress

    api.read = delayed
    monkeypatch.setattr(plugin, "catalog_video_by_id", lambda _: {"id": VIDEO, "source_length": 300})
    params = {"id": VIDEO} if uuid_only else {"episode": "1105"}
    assert plugin.handle_mark_watched(params) is True
    assert api.writes == [(VIDEO, 300)]
    assert api.reads == [VIDEO, VIDEO]
    assert store.pending_uploads("synthetic-account") == []
    assert refreshed == ["Dialog.Close(13001,true)"]


@pytest.mark.parametrize("error", [RateLimitError, RuntimeError])
def test_failed_readback_does_not_retry_or_refresh(action, error):
    plugin, api, _, _, refreshed = action

    def fail(video_id):
        api.reads.append(video_id)
        raise error("synthetic read failure")

    api.read = fail
    assert plugin.handle_mark_watched({"episode": "1105"}) is False
    assert api.writes == [(VIDEO, 300)]
    assert api.reads == [VIDEO]
    assert refreshed == []


@pytest.mark.parametrize("stop", ["abort", "deadline", "late-reply", "account", "instance", "instance-during-get"])
def test_stale_readback_stops_when_its_retry_is_no_longer_usable(action, monkeypatch, stop):
    plugin, api, _, _, refreshed = action
    read = api.read
    now = [100.0]
    label = plugin.xbmc.getInfoLabel

    def replace_instance():
        monkeypatch.setattr(plugin.xbmc, "getInfoLabel",
                            lambda key: label(key) if key == "Container.FolderPath" else "new-instance")

    def wait_for_abort(seconds):
        assert 0 < seconds < 1
        if stop == "deadline":
            now[0] += 5
        if stop == "account":
            monkeypatch.setattr(plugin, "_session_file_identity", lambda: (5, 6, 7, 8))
        if stop == "instance":
            replace_instance()
        return stop == "abort"

    def delayed(video_id):
        progress = read(video_id)
        if len(api.reads) == 1:
            return RemoteProgress("valid", 0)
        if stop == "late-reply":
            now[0] += 5
        if stop == "instance-during-get":
            replace_instance()
        return progress

    monkeypatch.setattr(plugin, "time", types.SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(plugin.xbmc, "Monitor", lambda: types.SimpleNamespace(
        waitForAbort=wait_for_abort, abortRequested=lambda: False))
    api.read = delayed
    result = plugin.handle_mark_watched({"episode": "1105"})
    assert result is (stop == "instance-during-get")  # The server may confirm without a GUI refresh.
    assert api.reads == ([VIDEO, VIDEO] if stop in {"late-reply", "instance-during-get"} else [VIDEO])
    assert api.writes == [(VIDEO, 300)]
    assert refreshed == []


@pytest.mark.parametrize("duration", [0, -1, True, math.nan, math.inf])
def test_manual_mark_rejects_unknown_invalid_duration_without_post_or_queue(action, monkeypatch, duration):
    plugin, api, store, _, refreshed = action
    monkeypatch.setattr(plugin, "get_video_info", lambda ep: {"id": VIDEO, "source_length": duration})
    assert plugin.handle_mark_watched({"episode": "1105"}) is False
    assert api.writes == []
    assert store.pending_uploads("synthetic-account") == []
    assert refreshed == []


@pytest.mark.parametrize("authenticated", [False, True])
def test_manual_mark_requires_optin_and_fresh_validated_account(action, monkeypatch, authenticated):
    plugin, api, store, _, refreshed = action
    monkeypatch.setattr(plugin, "_account_progress_enabled", lambda: authenticated)
    if authenticated:
        monkeypatch.setattr(plugin, "_account_progress_sync", lambda: None)
    assert plugin.handle_mark_watched({"episode": "1105"}) is False
    assert api.writes == []
    assert store.pending_uploads("synthetic-account") == []


def test_manual_mark_is_routed_as_an_explicit_action(plugin, monkeypatch):
    calls = []
    monkeypatch.setattr(plugin, "handle_mark_watched", lambda params: calls.append(params), raising=False)
    plugin.router("action=mark_watched&episode=1105")
    assert calls == [{"action": "mark_watched", "episode": "1105"}]


@pytest.mark.parametrize("case", ["ok", "wrong-id", "no-duration", "bool-duration", "no-session", "pending", "unconfirmed"])
def test_uuid_mark_uses_bound_progress_and_only_reports_confirmed_readback(action, monkeypatch, case):
    plugin, remote, store, _, refreshed = action
    import gronkhtv_api as api

    def metadata(path):
        assert path == f"/videos/{VIDEO}"
        return {"data": {
            "id": "00000000-0000-0000-0000-000000000001" if case == "wrong-id" else VIDEO,
            "meta": {"type": "letsplay", "duration": {"no-duration": None, "bool-duration": True}.get(case, 300)},
        }}

    monkeypatch.setattr(api, "get_json", metadata)
    if case == "no-session":
        monkeypatch.setattr(plugin, "_account_progress_sync", lambda: None)
    if case == "pending":
        remote.error = RuntimeError("synthetic offline")
    if case == "unconfirmed":
        remote.read = lambda video_id: RemoteProgress("valid", 75)
    result = plugin.handle_mark_watched({"id": VIDEO})
    assert result is (case == "ok")
    assert remote.writes == ([(VIDEO, 300)] if case in ("ok", "pending", "unconfirmed") else [])
    assert refreshed == (["Dialog.Close(13001,true)"] if case == "ok" else [])
    assert bool(store.pending_uploads("synthetic-account")) is (case == "pending")
    if case == "ok":
        assert remote.reads == [VIDEO]


def test_archive_action_rejects_mismatched_uuid_when_episode_looks_valid(action):
    plugin, remote, _, _, refreshed = action
    assert plugin.handle_mark_watched({"episode": "1105", "id": "00000000-0000-0000-0000-000000000001"}) is False
    assert remote.writes == refreshed == []


@pytest.mark.parametrize("offset,marked", [(300, False), (75, True)])
def test_watched_account_stream_starts_without_resuming_at_the_end(plugin, monkeypatch, offset, marked):
    item = RecordingListItem()
    sync = types.SimpleNamespace(prepare_playback=lambda video_id: {
        "state": "valid", "offset": offset, "marked_as_watched": marked,
    })
    monkeypatch.setattr(plugin, "_account_progress_sync", lambda: sync)
    monkeypatch.setattr(plugin, "_account_progress_enabled", lambda: True)
    monkeypatch.setattr(plugin, "get_video_info", lambda ep: {"id": VIDEO, "source_length": 300})
    monkeypatch.setattr(plugin.xbmcgui, "ListItem", lambda **kwargs: item)
    monkeypatch.setattr(plugin.xbmc, "Monitor", lambda: types.SimpleNamespace(abortRequested=lambda: False))
    monkeypatch.setattr(plugin.xbmcplugin, "setResolvedUrl", lambda *a, **kw: None, raising=False)
    monkeypatch.setattr(plugin, "_configure_authenticated_playback", lambda *a: True)
    monkeypatch.setattr(plugin, "monitor_playback", lambda *a, **kw: None)
    plugin.play_video("https://media/synthetic", 1105)
    assert "setResumePoint" not in item.tag.calls


def test_explicit_resume_rechecks_completion_when_server_advanced_after_listing(plugin, monkeypatch):
    sync = types.SimpleNamespace(prepare_playback=lambda video_id: {
        "state": "valid", "offset": 300, "marked_as_watched": False,
    })
    monitor_calls = []
    monkeypatch.setattr(plugin, "_playback_sync_context", lambda ep: (sync, VIDEO))
    monkeypatch.setattr(plugin, "get_video_info", lambda ep: {"id": VIDEO, "source_length": 300})
    monkeypatch.setattr(plugin.xbmc, "Monitor", lambda: types.SimpleNamespace(abortRequested=lambda: False))
    monkeypatch.setattr(plugin, "get_playlist_url", lambda ep: "https://media/synthetic")
    monkeypatch.setattr(plugin, "_play_direct", lambda url: object())
    monkeypatch.setattr(plugin, "_seek_to_offset", lambda *a, **kw: pytest.fail("completed account stream resumed at its end"))
    monkeypatch.setattr(plugin, "_monitor_episode", lambda *a: monitor_calls.append(a))
    assert plugin.handle_play_resume({"episode": "1105"}) is True
    assert monitor_calls == [(1105, sync, VIDEO)]


def test_automatic_playback_end_does_not_invent_stream_end(action):
    _, api, _, sync, _ = action
    assert sync.record_position(VIDEO, 286, 300, event="end") == "synchronized"
    assert api.writes == [(VIDEO, 286)]
