import types
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID

import pytest

from test_playlist_continuation import ordered_page
from test_videothek import A, B, SERIES, SEASON, SERIES_B, SEASON_B, api, kodi, playlist, plugin, video  # noqa: F401
from test_videothek import provider as account_provider  # noqa: F401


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
                     extra={flat_path(FLAT, n): ordered_page([
                         dict(member(missing, entry_id=str(UUID(int=n))), position=n),
                     ], n, 100, 1)
                            for n in range(1, 26)})
    assert set(api.catalog_recent_uploads()) == {SERIES}
    assert len([p for p in calls if isinstance(p, str) and '/videos?' in p]) == 20


@pytest.mark.parametrize(('second_page', 'expected'), [
    ('unique', {SERIES, FLAT}), ('ambiguous', {SERIES}), ('repeated', {SERIES}),
])
def test_recent_requires_distinct_entries_on_every_flat_page(monkeypatch, second_page, expected):
    candidate = upload(B, season=False)
    unrelated = member(video(C), OTHER, C)
    second = {'unique': dict(member(video(D), OTHER, D), position=2),
              'ambiguous': dict(member(candidate, OTHER, B), position=2),
              'repeated': unrelated}[second_page]
    provider(monkeypatch, {1: [upload(A), candidate]}, [playlist(SERIES, seasonal=True), playlist(FLAT), playlist(OTHER)],
             extra={flat_path(FLAT): ordered_page([member(candidate)], 1, 1),
                    flat_path(OTHER): ordered_page([unrelated], 1, 2, 1),
                    flat_path(OTHER, 2): ordered_page([second], 2, 2, 1)})
    assert set(api.catalog_recent_uploads()) == expected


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


@pytest.fixture
def sort_methods(plugin, kodi, monkeypatch):
    methods = []

    def add_sort_method(handle, sortMethod, labelMask='', label2Mask=''):
        # Kodi Omega's ModuleXbmcplugin default for SORT_METHOD_NONE.
        methods.append((sortMethod, labelMask or '%T', label2Mask or '%D'))

    monkeypatch.setattr(plugin.xbmcplugin, 'addSortMethod', add_sort_method)
    return methods


@pytest.mark.parametrize('action', ['videothek', 'videothek_videos', 'continue_watching'])
def test_other_directories_keep_default_title_mask(plugin, kodi, monkeypatch, sort_methods, action):
    monkeypatch.setattr(api, 'post_json', lambda *_: ordered_page([upload(A)], 1, 1))
    plugin.router(f'action={action}')
    assert sort_methods == [(plugin.xbmcplugin.SORT_METHOD_NONE, '%T', '%D')]
    if action == 'continue_watching':
        assert kodi.notifications[-1][1] == '30310'  # No account in this fixture.
    else:
        assert kodi.ended[-1]['succeeded'] and kodi.items
        if action == 'videothek_videos':
            [(_, item, folder)] = kodi.items
            assert not folder and item.label == item.title == A


def test_recent_menu_group_and_video_routes_reuse_progress_and_context(plugin, kodi, monkeypatch, sort_methods):
    canonical, flat = upload(A), upload(B, season=False)
    canonical['meta']['duration'] = 300
    canonical['title'] = 'Z Newer episode'
    older = dict(upload(C, '2026-12-16T22:00:00Z'), title='A Older episode')
    provider(monkeypatch, {1: [older, canonical, flat]}, [
        dict(playlist(SERIES, seasonal=True), title='A series'), dict(playlist(FLAT), title='A flat playlist'),
    ], extra={flat_path(FLAT): ordered_page([member(flat)], 1, 1)})
    builtins, categories = [], []
    monkeypatch.setattr(plugin.xbmc, 'executebuiltin', builtins.append)
    monkeypatch.setattr(plugin.xbmcplugin, 'setPluginCategory', lambda _, label: categories.append(label))
    monkeypatch.setattr(plugin, '_listing_account_progress', lambda rows, uuid_only: {A: {'state': 'valid', 'offset': 42}})
    plugin.router('')
    [menu] = [url for url, item, folder in kodi.items if item.label == '30328' and folder]
    kodi.items.clear()
    sort_methods.clear()
    plugin.router(urlsplit(menu).query)
    groups = {item.label: url for url, item, folder in kodi.items if folder}
    assert set(groups) == {'A series', 'A flat playlist'} and categories[-1] == '30329'
    assert sort_methods == [(plugin.xbmcplugin.SORT_METHOD_NONE, '%T', '%D')]

    displayed = {}
    for group, rows, route_context, context_labels in [
        ('A series', [(A, 'Z Newer episode', '2026-12-17'), (C, 'A Older episode', '2026-12-16')],
         {'series': SERIES, 'season': SEASON}, {'30317', '30318'}),
        ('A flat playlist', [(B, B, '2026-12-17')], {}, {'30319'}),
    ]:
        kodi.items.clear()
        sort_methods.clear()
        plugin.router(urlsplit(groups[group]).query)
        [(method, label_mask, label2_mask)] = sort_methods
        assert (method, label2_mask) == (plugin.xbmcplugin.SORT_METHOD_NONE, '%D')
        assert len(kodi.items) == len(rows)
        displayed[group] = []
        for (url, item, folder), (video_id, title, date) in zip(kodi.items, rows):
            assert not folder and item.label == f'{date} · {title}'
            assert item.title == title
            assert dict(parse_qsl(urlsplit(url).query)) == {
                'action': 'videothek_play', 'id': video_id, **route_context,
            }
            assert context_labels <= {label for label, _ in item.context}
            if video_id == A:
                assert item.resume == (42, 300)
            # Replay only the two Kodi Omega LabelFormatter masks used here.
            displayed[group].append({'%L': item.label, '%T': item.title}[label_mask])
        assert kodi.ended[-1]['succeeded'] and not kodi.ended[-1]['cacheToDisc']
    assert displayed == {
        'A series': ['2026-12-17 · Z Newer episode', '2026-12-16 · A Older episode'],
        'A flat playlist': [f'2026-12-17 · {B}'],
    }
    assert not kodi.playback and not builtins
    # Kodi invokes non-playable rows as scripts; only an explicit click starts PlayMedia.
    monkeypatch.setattr(plugin, '_HANDLE', -1)
    plugin.router(urlsplit(url).query)
    assert builtins == [f'PlayMedia({url},noresume)']


@pytest.mark.parametrize('recent', [True, False], ids=['recent-uploads', 'explicit-playlist'])
def test_flat_upload_membership_does_not_offer_archive_successor(
        plugin, kodi, account_provider, tmp_path, monkeypatch, recent, sort_methods):
    account_provider.connect(tmp_path)
    account_provider.settings['sync_watch_progress'] = 'false'
    upload_row = upload(A, season=False)
    account_provider.rows[A] = upload_row
    stream = video(B, kind='stream')
    stream.update(title='Archive stream')
    stream['meta']['episode'] = '1135'
    provider(monkeypatch, {1: [upload_row]}, [playlist(FLAT)], extra={
        f'/playlists/{FLAT}': {'data': playlist(FLAT)},
        flat_path(FLAT): ordered_page([member(upload_row), dict(member(stream, entry_id=D), position=2)], 1, 2),
    })
    if recent:
        plugin.router('')
        [menu] = [url for url, item, folder in kodi.items if item.label == '30328' and folder]
        kodi.items.clear()
        plugin.router(urlsplit(menu).query)
        [(folder_url, _, is_folder)] = kodi.items
        assert is_folder
        kodi.items.clear()
        plugin.router(urlsplit(folder_url).query)
        [(url, item, is_folder)] = kodi.items
        assert not is_folder
        assert ('30319', f'Container.Update({plugin._URL}?action=videothek_playlist_videos&playlist={FLAT})') in item.context
    else:
        plugin.router(f'action=videothek_playlist_videos&playlist={FLAT}')
        url = kodi.items[0][0]
        assert sort_methods == [(plugin.xbmcplugin.SORT_METHOD_NONE, '%T', '%D')]

    players, prompts, starts = [], [], []
    current = None

    class Player:
        def __init__(self):
            players.append(self)

        def getPlayingItem(self):
            return current

        def isPlaying(self):
            return current is not None

        isPlayingVideo = isPlaying

    resolve = plugin.xbmcplugin.setResolvedUrl

    def resolve_and_finish(handle, success, listitem):
        nonlocal current
        resolve(handle, success, listitem)
        assert success and listitem.path == f'{api.API_BASE}/videos/{A}/playlist'
        current = listitem
        for player in players:
            player.onPlayBackStarted()
            player.onAVStarted()
        current = None
        for player in players:
            player.onPlayBackEnded()

    monkeypatch.setattr(plugin.xbmcplugin, 'setResolvedUrl', resolve_and_finish)
    monkeypatch.setattr(plugin.xbmc, 'Player', Player)
    monkeypatch.setattr(plugin.xbmc, 'Monitor', lambda: types.SimpleNamespace(
        waitForAbort=lambda _: False, abortRequested=lambda: False,
    ))
    monkeypatch.setattr(plugin.xbmc, 'executebuiltin', starts.append)
    monkeypatch.setattr(plugin._addon, 'getLocalizedString', lambda key: 'Next episode: {title}' if key == 30320 else str(key))
    monkeypatch.setattr(plugin.xbmcgui, 'Dialog', lambda: types.SimpleNamespace(
        yesno=lambda _, message: prompts.append(message) or False,
    ))
    sort_methods.clear()
    plugin.router(urlsplit(url).query)
    assert len(kodi.playback) == 1 and not starts and not sort_methods
    assert kodi.playback[0][1].title == A
    assert prompts == ([] if recent else ['Next episode: Archive stream'])
