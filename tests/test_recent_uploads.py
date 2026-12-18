from urllib.parse import parse_qsl, urlsplit
from uuid import UUID

import pytest

from test_playlist_continuation import ordered_page
from test_videothek import A, B, SERIES, SEASON, SERIES_B, SEASON_B, api, kodi, playlist, plugin, video  # noqa: F401


FLAT, OTHER, PRIVATE, ENTRY, C, D, E, F = (str(UUID(int=n)) for n in range(1, 9))
DATE = '2026-12-17T22:00:00Z'
ACTION = 'action=recent_uploads'


def upload(video_id, date=DATE, *, season=True, kind='letsplay'):
    row = video(video_id, kind)
    row.update(created_at=date, public_release_on='2030-01-01')
    if season:
        row['meta']['season']['meta']['is_public'] = True
    else:
        del row['meta']['season']
    return row


def flat_path(playlist_id, number=1):
    return f'/playlists/{playlist_id}/videos?order=position&dir=asc&page={number}'


def member(row, playlist_id=FLAT, entry_id=ENTRY):
    return {'id': entry_id, 'playlist_id': playlist_id, 'position': 1, 'video': row}


def provider(monkeypatch, rows, playlists, *, later=False, extra=None):
    calls = []
    responses = {'/playlists?page=1': ordered_page(playlists, 1, len(playlists)), **(extra or {})}

    def post(path, payload):
        n = payload['page']
        calls.append(n)
        assert path == '/videos/search' and payload == {'order': 'uploaded', 'dir': 'desc', 'page': n}
        return {'data': rows.get(n, []), 'meta': {'current_page': n, 'last_page': 90 if later else max(rows)}}

    def get(path):
        calls.append(path)
        return responses[path]

    monkeypatch.setattr(api, 'post_json', post)
    monkeypatch.setattr(api, 'get_json', get)
    return calls


def test_recent_ranks_series_and_videos_by_utc_upload_time_and_dedupes(monkeypatch):
    playlists = [playlist(SERIES, seasonal=True), playlist(SERIES_B, seasonal=True), playlist(FLAT)]
    # The series have the same title, and so do all seasons; only IDs may group them.
    a = upload(A, '2026-12-18T00:30:00+03:00')
    b = upload(B, '2026-12-17T23:15:00Z')
    calls = provider(monkeypatch, {1: [a], 2: [b, a], 4: [upload(C)]}, playlists, later=True)
    groups = api.catalog_recent_uploads()
    assert list(groups) == [SERIES_B, SERIES]
    assert [(row['id'], row['upload_date']) for row in groups[SERIES][1]] == [
        (C, '2026-12-17'), (A, '2026-12-17'),
    ]
    assert calls.count('/playlists?page=1') == 1
    assert [n for n in calls if isinstance(n, int)] == [1, 2, 3, 4, 5]
    assert len(calls) == 6  # No flat scans or per-hit detail requests on the canonical path.


@pytest.mark.parametrize('bad_date', [None, '', 'not-a-date', '2026-02-30T00:00:00Z', '2026-12-18',
                                      '2026-12-18T00:00:00', '0001-01-01T00:00:00+01:00'])
def test_recent_skips_invalid_uploads_instead_of_using_release_or_playlist_date(monkeypatch, bad_date):
    provider(monkeypatch, {1: [upload(A, bad_date), upload(B, kind='stream')]}, [
        dict(playlist(SERIES, seasonal=True), created_at=DATE), playlist(SERIES_B, seasonal=True),
    ])
    assert api.catalog_recent_uploads() == {}


def test_recent_flat_fallback_requires_unique_public_entry_and_prefers_series(monkeypatch):
    canonical, unique, ambiguous, wrong, private, conflict = (
        upload(A), upload(B, season=False), upload(C, season=False), upload(D, season=False),
        upload(E, season=False), upload(F),
    )
    conflicting_row = upload(F)
    conflicting_row['meta']['season'] = upload(B)['meta']['season']
    flat_entries = [member(canonical), member(unique, entry_id=B), member(ambiguous, entry_id=C),
                    member(wrong, OTHER, D)]
    provider(monkeypatch, {1: [canonical, unique, ambiguous, wrong, private, conflict], 2: [conflicting_row]}, [
        playlist(SERIES, seasonal=True), playlist(SERIES_B, seasonal=True), playlist(FLAT), playlist(OTHER),
        playlist(PRIVATE, access=1),
    ], extra={flat_path(FLAT): ordered_page(flat_entries, 1, 4),
              flat_path(OTHER): ordered_page([member(ambiguous, OTHER, D)], 1, 1)})
    groups = api.catalog_recent_uploads()
    assert set(groups) == {SERIES, FLAT}
    assert [row['id'] for row in groups[SERIES][1]] == [A]
    [row] = groups[FLAT][1]
    assert row['id'] == B and row['playback_context'] == {'playlist': FLAT, 'entry': B}


def test_recent_no_flat_guess_after_exhausting_membership_budget(monkeypatch):
    missing = upload(B, season=False)
    calls = provider(monkeypatch, {1: [upload(A), missing]}, [playlist(SERIES, seasonal=True), playlist(FLAT)],
                     extra={flat_path(FLAT, n): ordered_page([member(missing)], n, 100, 1)
                            for n in range(1, 26)})
    assert set(api.catalog_recent_uploads()) == {SERIES}
    assert len([p for p in calls if isinstance(p, str) and '/videos?' in p]) == 20


@pytest.mark.parametrize('outcome', ['empty', 'failure', 'invalid'])
def test_recent_navigation_handles_empty_outage_and_retry(plugin, kodi, monkeypatch, outcome):
    def post(*args):
        if outcome == 'failure':
            raise RuntimeError('provider unavailable')
        return {'data': None} if outcome == 'invalid' else {'data': [], 'meta': {'current_page': 1, 'last_page': 1}}

    monkeypatch.setattr(api, 'post_json', post)
    plugin.router(ACTION)
    assert not kodi.items and not kodi.playback
    assert kodi.ended[-1]['succeeded'] is (outcome == 'empty')
    assert kodi.notifications[-1][1] == ('30308' if outcome == 'empty' else '30309')
    provider(monkeypatch, {1: [upload(A)]}, [playlist(SERIES, seasonal=True)])
    plugin.router(ACTION)
    assert kodi.ended[-1]['succeeded'] and len(kodi.items) == 1


def test_recent_menu_group_and_video_routes_reuse_progress_and_context(plugin, kodi, monkeypatch):
    canonical, flat = upload(A), upload(B, season=False)
    canonical['meta']['duration'] = 300

    provider(monkeypatch, {1: [canonical, flat]}, [
        dict(playlist(SERIES, seasonal=True), title='A series'), dict(playlist(FLAT), title='A flat playlist'),
    ], extra={flat_path(FLAT): ordered_page([member(flat)], 1, 1)})
    builtins, categories = [], []
    monkeypatch.setattr(plugin.xbmc, 'executebuiltin', builtins.append)
    monkeypatch.setattr(plugin.xbmcplugin, 'setPluginCategory', lambda _, label: categories.append(label))
    monkeypatch.setattr(plugin, '_listing_account_progress', lambda rows, uuid_only: {A: {'state': 'valid', 'offset': 42}})
    plugin.router('')
    [menu] = [url for url, item, folder in kodi.items if item.label == '30328' and folder]
    kodi.items.clear()
    plugin.router(urlsplit(menu).query)
    groups = {item.label: url for url, item, folder in kodi.items if folder}
    assert set(groups) == {'A series', 'A flat playlist'} and categories[-1] == '30329'
    for group, expected, context_labels in [
        ('A series', {'action': 'videothek_play', 'id': A, 'series': SERIES, 'season': SEASON}, {'30317', '30318'}),
        ('A flat playlist', {'action': 'videothek_play', 'id': B, 'playlist': FLAT, 'entry': ENTRY}, {'30319'}),
    ]:
        kodi.items.clear()
        plugin.router(urlsplit(groups[group]).query)
        [(url, item, folder)] = kodi.items
        assert not folder and item.label == f'2026-12-17 · {expected["id"]}'
        assert dict(parse_qsl(urlsplit(url).query)) == expected
        assert context_labels <= {label for label, _ in item.context}
        assert kodi.ended[-1]['succeeded'] and not kodi.ended[-1]['cacheToDisc']
        if group == 'A series':
            assert item.resume == (42, 300)
    assert not kodi.playback and not builtins
    # Kodi invokes non-playable rows as scripts; only an explicit click starts PlayMedia.
    monkeypatch.setattr(plugin, '_HANDLE', -1)
    plugin.router(urlsplit(url).query)
    assert builtins == [f'PlayMedia({url},noresume)']
