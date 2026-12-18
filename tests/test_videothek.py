import json
import threading
import types
from http.client import HTTPResponse
from io import BytesIO
from pathlib import Path
from socket import socket
from typing import cast
from urllib.parse import parse_qs, parse_qsl, urlsplit
from uuid import UUID

import pytest

from test_plugin_playback import plugin  # noqa: F401
import gronkhtv_api as api
from account import AuthenticationError, SessionError
from account.sync_store import SyncStore

A = '01a1efd4-4702-7096-b76e-1132060b433d'
B = '01a1f3b4-fbbb-7b68-9bed-3bbc6e3b2819'
SERIES = '01a1efd4-47c1-72e2-9245-0429a854fa95'
SEASON = '01a1efd4-4c1f-72f6-86ba-1f4400f748c7'
SERIES_B = '01a1f3b4-fbbb-7b68-9bed-3bbc6e3b2820'
SEASON_B = '01a1f3b4-fbbb-7b68-9bed-3bbc6e3b2821'
_GET_JSON = api.get_json


def video(video_id, kind='letsplay', tag_id=22):
    series, season = (SERIES_B, SEASON_B) if video_id == B else (SERIES, SEASON)
    return {'id': video_id, 'title': video_id, 'tags': [{'tag_id': tag_id, 'title': 'Demo'}],
            'meta': {'episode': '1', 'type': kind, 'season': {'id': season, 'title': 'Season 1',
                     'meta': {'playlist_id': series}}}}


def page(rows, current, last):
    return {'data': rows, 'meta': {'current_page': current, 'last_page': last}}


def series_row(series, title, category=None):
    return dict(playlist(series, seasonal=True, official=True), title=title, category=category,
                meta={'season_count': 1})


def test_series_excludes_flat_private_community_and_empty_season_lists(monkeypatch):
    rows = [playlist(A, official=True), playlist(B, seasonal=True),
            dict(series_row(SERIES, 'Private'), access_type=1),
            dict(series_row(SERIES, 'Empty'), meta={'season_count': 0})]
    responses = {1: page(rows, 1, 2), 2: page([series_row(SERIES, 'Actual series')], 2, 2)}
    monkeypatch.setattr(api, 'get_json', lambda path: responses[int(path.split('=')[-1])])
    assert api.catalog_series(1) == ([], 2, False)
    assert [row['title'] for row in api.catalog_series(2)[0]] == ['Actual series']
    assert set(api.catalog_playlists(1)[0]) == {A, B, SERIES}


def test_tag_filter_verifies_rows_and_continues_through_empty_pages(monkeypatch):
    responses = {
        1: page([video(A, tag_id=1), video(B, kind='stream')], 1, 3),
        2: page([video(A), video(B), None], 2, 3),
        3: page([video(A, tag_id=1)], 3, 3),
    }
    calls = []

    def post(path, payload):
        calls.append(payload)
        assert path == '/videos/search'
        return responses[payload['page']]

    monkeypatch.setattr(api, 'post_json', post)
    rows, more = api.catalog_videos(page=1, tag=22, query='demo', order='views')
    assert [row['id'] for row in rows] == [A, B]
    assert more is None
    assert calls == [{'page': n, 'tags': ['22'], 'query': 'demo', 'order': 'views', 'dir': 'desc'}
                     for n in (1, 2, 3)]
    assert api.catalog_videos(page=3, tag=22) == ([], None)


def test_most_viewed_ranks_official_episodes_without_scanning_stream_prefix(plugin, kodi, monkeypatch):
    ids = [str(UUID(int=n)) for n in range(1, 25)]
    source = [dict(video(i), views=n) for n, i in enumerate(ids)]
    official = series_row(SERIES, 'Official')
    calls = []

    def post(path, payload):
        calls.append((path, payload))
        if path == '/playlists/search':
            assert payload == {'letsplays': True, 'page': 1}
            return page([official], 1, 1)
        n = payload['page']
        return page([video(B, kind='stream')] if n <= 6 else source, n, 7)

    def get(path):
        if path == f'/playlists/{SERIES}/seasons':
            return {'data': [{'id': SEASON, 'meta': {'playlist_id': SERIES, 'is_public': True}}]}
        if path == f'/playlists/{SERIES}/seasons/{SEASON}/videos?page=1':
            return page([*source[:20], video(B, kind='stream')], 1, 2)
        if path == f'/playlists/{SERIES}/seasons/{SEASON}/videos?page=2':
            return page([source[19], *source[20:]], 2, 2)
        raise AssertionError(path)

    monkeypatch.setattr(api, 'post_json', post)
    monkeypatch.setattr(api, 'get_json', get)
    ranked = ids[::-1]
    plugin.router('action=videothek_videos&order=views')
    assert [item.label for _, item, folder in kodi.items if not folder] == ranked[:20]
    next_link, _, is_folder = kodi.items[-1]
    assert is_folder and parse_qs(urlsplit(next_link).query)['page'] == ['2']
    kodi.items.clear()
    plugin.router(urlsplit(next_link).query)
    assert [item.label for _, item, folder in kodi.items if not folder] == ranked[20:]
    assert not any(folder for _, _, folder in kodi.items)
    assert all(path == '/playlists/search' for path, _ in calls)

    source[0]['views'] = 999
    kodi.items.clear()
    plugin.router(urlsplit(next_link).query)
    [(restart, item, folder)] = kodi.items
    assert folder and item.label == '30322'
    assert parse_qs(urlsplit(restart).query) == {'action': ['videothek_videos'], 'order': ['views']}
    kodi.items.clear()
    plugin.router(urlsplit(restart).query)
    assert kodi.items[0][1].label == ids[0]


@pytest.mark.parametrize('outcome', ['empty', 'failure'])
def test_most_viewed_distinguishes_empty_from_provider_failure_and_retries(plugin, kodi, monkeypatch, outcome):
    def post(path, payload):
        if outcome == 'failure':
            raise RuntimeError('provider unavailable')
        return page([], 1, 1)

    monkeypatch.setattr(api, 'post_json', post)
    route = 'action=videothek_videos&order=views'
    plugin.router(route)
    assert not kodi.items
    assert kodi.ended[-1]['succeeded'] is (outcome == 'empty')
    assert kodi.notifications[-1][1] == ('30308' if outcome == 'empty' else '30309')
    monkeypatch.setattr(api, 'post_json', lambda path, payload: page([], 1, 1))
    plugin.router(route)
    assert kodi.ended[-1]['succeeded'] is True
    assert kodi.notifications[-1][1] == '30308'


def test_legacy_most_viewed_continuation_keeps_raw_page_and_seen_ids(plugin, kodi, monkeypatch):
    calls = []

    def post(path, payload):
        calls.append((path, payload))
        return page([video(A), video(B)], 6, 6)

    monkeypatch.setattr(api, 'post_json', post)
    # Literal continuation emitted by the previous version of the add-on.
    plugin.router('action=videothek_videos&order=views&page=6&cursor=b6b4d66b9d60f5ca%3A' + A)
    assert calls == [('/videos/search', {'order': 'views', 'dir': 'desc', 'page': 6})]
    assert [(item.label, folder) for _, item, folder in kodi.items] == [(B, False)]


def test_official_ranking_stops_at_request_budget_on_unfinished_provider_pages(monkeypatch):
    def post(path, payload):
        calls.append(payload['page'])
        return page([], payload['page'], 100)

    calls = []
    monkeypatch.setattr(api, 'post_json', post)
    with pytest.raises(RuntimeError, match='loading budget'):
        api.catalog_official_views()
    assert calls == list(range(1, 13))


@pytest.mark.parametrize('route', ['', '&query=demo', '&order=views&query=demo', '&tag=22'])
def test_catalog_navigation_preserves_rest_and_skips_duplicate_across_pages(plugin, kodi, monkeypatch, route):
    ids = [str(UUID(int=n)) for n in range(1, 25)]
    raw = [[video(B, kind='stream')], [video(i) for i in ids[:19]],
           [video(i) for i in (ids[18], *ids[19:22])],
           [video(i) for i in (ids[0], ids[22], ids[23])]]
    calls = []

    def post(path, payload):
        assert path == '/videos/search'
        calls.append(payload.copy())
        n = payload['page']
        return page(raw[n-1], n, len(raw))

    monkeypatch.setattr(api, 'post_json', post)
    plugin.router('action=videothek_videos' + route)
    assert [item.label for _, item, folder in kodi.items if not folder] == ids[:20]
    next_link, _, is_folder = kodi.items[-1]
    assert is_folder and parse_qs(urlsplit(next_link).query)['page'] == ['3']
    kodi.items.clear()
    plugin.router(urlsplit(next_link).query)
    assert [item.label for _, item, folder in kodi.items if not folder] == ids[20:]
    assert not any(folder for _, _, folder in kodi.items)
    assert [p['page'] for p in calls] == [1, 2, 3, 3, 4]
    assert all(dict(p, page=1) == calls[0] for p in calls)


def test_filtered_fetch_is_bounded_and_retry_reopens_the_same_page(monkeypatch):
    calls = []
    failed = True

    def post(_path, payload):
        n = payload['page']
        calls.append(n)
        if n == 7 and failed:
            raise RuntimeError('transient')
        rows = [video(A)] if n == 8 else [video(B, kind='stream')]
        return page(rows, n, 8)

    monkeypatch.setattr(api, 'post_json', post)
    rows, more = api.catalog_videos()
    assert not rows and 1 < len(calls) < 7
    with pytest.raises(RuntimeError, match='transient'):
        api.catalog_videos(**more)
    failed = False
    rows, more = api.catalog_videos(**more)
    assert [row['id'] for row in rows] == [A] and more is None


def test_search_can_end_on_exactly_twenty_without_phantom_next(monkeypatch):
    ids = [str(UUID(int=n)) for n in range(1, 21)]
    monkeypatch.setattr(api, 'post_json', lambda _, payload: page([video(i) for i in ids], payload['page'], 1))
    rows, more = api.catalog_videos(query='one page')
    assert [row['id'] for row in rows] == ids and more is None


def test_search_cursor_cannot_consume_another_query_or_sort(monkeypatch):
    calls = []

    def post(_, payload):
        calls.append(payload)
        return page([video(str(UUID(int=n))) for n in range(1, 22)], payload['page'], 1)

    monkeypatch.setattr(api, 'post_json', post)
    _, more = api.catalog_videos(query='one')
    for changed in ({'query': 'two'}, {'query': 'one', 'order': 'views'}, {'query': 'one', 'tag': 22}):
        with pytest.raises(ValueError, match='different search'):
            api.catalog_videos(**more, **changed)
    assert len(calls) == 1


def test_catalog_series_game_relation_and_season_paging(monkeypatch):
    def get(path):
        return {
            '/playlists?page=1': page([
                series_row(SERIES, 'Series', {'title': 'Game', 'meta': {'slug': '0-game'}}),
                series_row(SERIES, 'Series duplicate'),
            ], 1, 1),
            f'/playlists/{SERIES}/seasons': {'data': [{'id': SEASON, 'title': 'Season'}]},
            f'/playlists/{SERIES}/seasons/{SEASON}/videos?page=2': page([video(A)], 2, 2),
            '/tags': {'data': [{'tag_id': 22, 'title': 'Demo'}, {'id': A, 'title': 'Invalid'}]},
        }[path]

    monkeypatch.setattr(api, 'get_json', get)
    assert api.catalog_series(1) == ([{'id': SERIES, 'title': 'Series', 'game': 'Game', 'slug': '0-game',
                                      'season_count': 1}], None, False)
    assert api.catalog_seasons(SERIES) == [{'id': SEASON, 'title': 'Season'}]
    rows, more = api.catalog_videos(page=2, series=SERIES, season=SEASON)
    assert [v['id'] for v in rows] == [A]
    assert more is None
    assert api.catalog_tags() == [(22, 'Demo')]


@pytest.fixture
def kodi(plugin, monkeypatch):
    # Listing tests opt in to public video/playlist details explicitly.
    monkeypatch.setattr(api, 'get_json', lambda path: {'data': None})

    class Item:
        def __init__(self, label='', path=''):
            self.label, self.path = label, path
            self.properties = {}
            self.context = []
            self.art = {}

        def setArt(self, art):
            self.art.update(art)

        def getVideoInfoTag(self):
            return self

        def addContextMenuItems(self, items):
            self.context = items

        def setEpisode(self, episode):
            assert type(episode) is int

        def setGenres(self, genres):
            assert all(isinstance(genre, str) for genre in genres)
            self.genres = genres

        def setProperty(self, key, value):
            self.properties[key] = value

        def getProperty(self, key):
            return self.properties.get(key, '')

        def setTitle(self, title):
            self.title = title

        def setPlot(self, plot):
            self.plot = plot

        def setLabel(self, label):
            self.label = label

        def setResumePoint(self, position, duration):
            self.resume = position, duration

        def setPlaycount(self, count):
            self.playcount = count

        def __getattr__(self, name):
            return lambda *args: None

    events = types.SimpleNamespace(items=[], playback=[], notifications=[], details=[], ended=[],
                                   prompts=[], choice=0, on_select=lambda: None, query='')

    def select(heading, choices):
        events.prompts.append((heading, list(choices)))
        events.on_select()
        return events.choice

    monkeypatch.setattr(plugin.xbmcgui, 'ListItem', Item)
    monkeypatch.setattr(plugin.xbmc, 'getLocalizedString', {
        12021: 'Play from beginning', 12022: 'Resume from {0:s}', 16102: 'Watched',
    }.__getitem__, raising=False)
    monkeypatch.setattr(plugin.xbmc, 'getInfoLabel', lambda label: '22.0rc2' if label == 'System.BuildVersion' else '',
                        raising=False)
    monkeypatch.setattr(plugin.xbmcgui, 'Dialog', lambda: types.SimpleNamespace(
        notification=lambda *args: events.notifications.append(args),
        textviewer=lambda *args: events.details.append(args),
        select=select,
        input=lambda *a, **kw: events.query,
    ))
    for name, fn in {
        'addDirectoryItem': lambda _, url, item, folder: events.items.append((url, item, folder)),
        'endOfDirectory': lambda *a, **kw: events.ended.append(kw),
        'setResolvedUrl': lambda _, ok, listitem: events.playback.append((ok, listitem)),
        'setPluginCategory': lambda *args: None, 'setContent': lambda *args: None,
        'addSortMethod': lambda *args: None,
    }.items():
        monkeypatch.setattr(plugin.xbmcplugin, name, fn, raising=False)
    return events


def test_main_menu_and_videothek_keep_uuid_links_and_more_pages(plugin, kodi, monkeypatch):
    plugin.router('')
    assert [item.label for _, item, _ in kodi.items] == [
        '30312', '30313', '30314', '30315', '30316', '30323', '30328', '30200',
    ]
    lets_plays, archive, *_ = [url for url, _, _ in kodi.items]
    kodi.items.clear()
    plugin.router(urlsplit(archive).query)
    assert [parse_qs(urlsplit(url).query)['category'][0] for url, _, _ in kodi.items] == plugin._CATEGORIES[:5]
    kodi.items.clear()
    plugin.router(urlsplit(lets_plays).query)
    assert {'videothek_videos', 'videothek_search', 'videothek_tags', 'videothek_series', 'videothek_games'} == {
        parse_qs(urlsplit(url).query)['action'][0] for url, _, _ in kodi.items
    }
    kodi.items.clear()
    monkeypatch.setattr(api, 'post_json', lambda path, payload: page(
        [video(A), video(B)] if payload['page'] == 1 else [], payload['page'], 6))
    plugin.router('action=videothek_videos&tag=22&query=demo&order=views')
    playable = [(parse_qs(urlsplit(url).query), item) for url, item, folder in kodi.items if not folder]
    assert [params['id'][0] for params, _ in playable] == [A, B]
    assert all(f'id={params["id"][0]}' in item.context[0][1] for params, item in playable)
    assert any('page=6' in url and 'tag=22' in url and 'query=demo' in url and 'order=views' in url
               for url, _, folder in kodi.items if folder)
    assert kodi.ended[-1]['cacheToDisc'] is False


def playlist(playlist_id, *, seasonal=False, official=False, access=0):
    return {'id': playlist_id, 'title': 'Playlist', 'access_type': access, 'is_watch_later': False,
            'is_season_mode': seasonal, 'is_official': official}


def entry(entry_id, video_row, position):
    return {'id': entry_id, 'playlist_id': SERIES_B, 'position': position, 'video': video_row}


@pytest.mark.parametrize('query', ['', '&query=title'])
@pytest.mark.parametrize('proof', ['official', 'wrong-uuid', 'private', 'community', 'wrong-season', 'offline'])
def test_contextless_listing_jumps_only_to_verified_official_season(plugin, kodi, monkeypatch, query, proof):
    # List metadata is only a hint; the matching UUID detail determines the jump target.
    hint = video(A)
    hint['meta']['season'] = video(B)['meta']['season']
    detail = video(B if proof == 'wrong-uuid' else A)
    season = dict(detail['meta']['season'], meta={
        'playlist_id': SERIES_B if proof == 'wrong-season' else SERIES, 'is_public': True,
    })
    monkeypatch.setattr(api, 'post_json', lambda path, payload: page([hint], 1, 1))
    responses = {
        f'/videos/{A}': {'data': detail},
        f'/playlists/{SERIES}': {'data': playlist(SERIES, seasonal=True, official=proof != 'community',
                                                 access=int(proof == 'private'))},
        f'/playlists/{SERIES}/seasons': {'data': [season]},
    }

    def get(path):
        if proof == 'offline':
            raise RuntimeError('fixture API unavailable')
        return responses[path]

    monkeypatch.setattr(api, 'get_json', get)
    plugin.router('action=videothek_videos' + query)
    [(url, item, folder)] = kodi.items
    assert kodi.ended[-1]['succeeded'] and not folder
    assert dict(parse_qsl(urlsplit(url).query)) == {'action': 'videothek_play', 'id': A}
    assert item.context[0][1].startswith('RunPlugin(')
    assert item.context[1:] == ([
        ('30317', f'Container.Update(plugin://plugin.video.gronkhtv/?action=videothek_videos&series={SERIES}&season={SEASON})'),
        ('30318', f'Container.Update(plugin://plugin.video.gronkhtv/?action=videothek_seasons&series={SERIES})'),
    ] if proof == 'official' else [])


@pytest.mark.parametrize('account_transport', [False, True])
@pytest.mark.parametrize('failed_path', [f'/videos/{A}', f'/playlists/{SERIES}', f'/playlists/{SERIES}/seasons'])
@pytest.mark.parametrize('query', ['', '&query=title'])
def test_contextless_listing_survives_truncated_jump_metadata(plugin, kodi, monkeypatch, tmp_path,
                                                             query, failed_path, account_transport):
    unrelated = video(B)
    unrelated['meta'].pop('season')
    responses = {
        f'/videos/{A}': {'data': video(A)},
        f'/playlists/{SERIES}': {'data': playlist(SERIES, seasonal=True, official=True)},
        f'/playlists/{SERIES}/seasons': {'data': [video(A)['meta']['season']]},
    }
    requested = []

    def open_response(request, timeout):
        path = urlsplit(request.full_url).path.removeprefix('/v3')
        requested.append(path)
        if path == '/videos/search':
            number = json.loads(request.data)['page']
            result = page([video(A), unrelated] if number == 1 else [], number, 6)
        else:
            result = responses[path]
        body = json.dumps(result).encode('utf-8')
        headers = f'HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n'.encode('ascii')
        wire = BytesIO(headers + (body[:8] if path == failed_path else body))
        response = HTTPResponse(cast(socket, types.SimpleNamespace(makefile=lambda *_: wire)))
        response.begin()
        return response

    monkeypatch.setattr(api, 'get_json', _GET_JSON)
    monkeypatch.setattr(api, 'urlopen', open_response)
    session = (plugin.GronkhTVSession(tmp_path / 'unused-cookies', opener=types.SimpleNamespace(open=open_response))
               if account_transport else None)
    monkeypatch.setattr(api, '_account_session', session)
    plugin.router('action=videothek_videos' + query)

    assert failed_path in requested
    assert kodi.ended[-1]['succeeded'] is True
    [(first_url, first, first_folder), (second_url, _, second_folder), (next_url, _, next_folder)] = kodi.items
    assert not first_folder and not second_folder and next_folder
    assert dict(parse_qsl(urlsplit(first_url).query)) == {'action': 'videothek_play', 'id': A}
    assert dict(parse_qsl(urlsplit(second_url).query)) == {'action': 'videothek_play', 'id': B}
    next_params = dict(parse_qsl(urlsplit(next_url).query))
    assert next_params.pop('cursor')
    assert next_params == dict(parse_qsl('action=videothek_videos&page=6' + query))
    assert len(first.context) == 1 and first.context[0][1].startswith('RunPlugin(')


def test_flat_public_playlist_opens_videos_with_entry_context_and_legacy_link(plugin, kodi, monkeypatch):
    stream = video(B, kind='stream')
    stream['meta']['episode'] = '1135'
    responses = {
        '/playlists?page=1': page([playlist(SERIES, access=1), playlist(SERIES_B)], 1, 1),
        f'/playlists/{SERIES_B}': {'data': playlist(SERIES_B)},
        f'/playlists/{SERIES_B}/videos?order=position&dir=asc&page=1': page([
            entry(SEASON, video(A), 1), entry(SEASON_B, stream, 2),
        ], 1, 2),
    }
    monkeypatch.setattr(api, 'get_json', responses.__getitem__)
    plugin.router('action=videothek_playlists')
    assert [item.label for _, item, _ in kodi.items] == ['Playlist']
    target = kodi.items.pop()[0]
    for query in (urlsplit(target).query, f'action=videothek_seasons&series={SERIES_B}'):
        kodi.items.clear()
        plugin.router(query)
        assert [item.label for _, item, _ in kodi.items[:2]] == [A, B]
        first, second, more = [dict(parse_qsl(urlsplit(url).query)) for url, _, _ in kodi.items]
        assert first == {'action': 'videothek_play', 'id': A, 'playlist': SERIES_B, 'entry': SEASON}
        assert second == {'action': 'play', 'video': '1135', 'id': B, 'playlist': SERIES_B, 'entry': SEASON_B}
        assert more == {'action': 'videothek_playlist_videos', 'playlist': SERIES_B, 'page': '2'}
        assert [label for label, _ in kodi.items[0][1].context[1:]] == ['30319']


def test_favorites_project_only_kodi_playlist_folders_alongside_old_videos(plugin, kodi, monkeypatch):
    base = 'plugin://plugin.video.gronkhtv/'
    series_url = f'{base}?action=videothek_seasons&series={SERIES}'
    flat_url = f'{base}?action=videothek_playlist_videos&playlist={SERIES_B}'
    season_url = f'{base}?action=videothek_videos&series={SERIES}&season={SEASON}'
    candidates = [
        ('Series', series_url), ('Flat', flat_url), ('Season', season_url), ('Duplicate', series_url),
        ('Other add-on', series_url.replace('gronkhtv', 'other')),
        ('Playback', f'{base}?action=videothek_play&id={A}'),
        ('Double id', f'{series_url}&series={SERIES_B}'), ('Extra arg', f'{flat_url}&evil=1'),
        ('Concatenated', f'{series_url}),RunPlugin({flat_url}'), ('Fragment', f'{series_url}#stuff'),
        ('Bad id', f'{base}?action=videothek_seasons&series=not-uuid'),
    ]
    favored = [{'type': 'window', 'title': title, 'windowparameter': uri} for title, uri in candidates]
    favored.append({'type': 'media', 'title': 'Not a folder', 'windowparameter': series_url})
    requests = []

    def rpc(request):
        requests.append(json.loads(request))
        return json.dumps({'result': {'favourites': favored}})

    monkeypatch.setattr(plugin.xbmc, 'executeJSONRPC', rpc, raising=False)
    monkeypatch.setattr(plugin, 'get_favorites', lambda: [{'title': 'Old video', 'episode': 42}])
    monkeypatch.setattr(plugin, 'get_chapters', lambda _: [])
    plugin.router('action=listing&category=Favoriten')
    assert [item.label for _, item, _ in kodi.items] == ['Series', 'Flat', 'Season', 'Old video']
    assert [(url, folder) for url, _, folder in kodi.items[:3]] == [(u, True) for u in (series_url, flat_url, season_url)]
    assert [request['method'] for request in requests] == ['Favourites.GetFavourites']
    favored.clear()
    kodi.items.clear()
    plugin.router('action=listing&category=Favoriten')
    assert [item.label for _, item, _ in kodi.items] == ['Old video']


@pytest.mark.parametrize('flow', ['search', 'season', 'flat-uuid', 'flat-stream'])
def test_videothek_rows_offer_account_action_and_refresh_to_authoritative_checkmark(plugin, kodi, monkeypatch, flow):
    row = video(A, kind='stream' if flow == 'flat-stream' else 'letsplay')
    row['meta']['duration'] = 300
    stored = {'state': 'valid', 'offset': 75}
    monkeypatch.setattr(plugin, '_account_progress_enabled', lambda: True)
    monkeypatch.setattr(plugin, '_listing_account_progress', lambda rows, uuid_only: {A: stored.copy()})
    monkeypatch.setattr(api, 'post_json', lambda *args: page([row], 1, 1))
    flat = f'/playlists/{SERIES_B}/videos?order=position&dir=asc&page=1'
    season = f'/playlists/{SERIES}/seasons/{SEASON}/videos?page=1'
    monkeypatch.setattr(api, 'get_json', {
        season: page([row], 1, 1), f'/playlists/{SERIES_B}': {'data': playlist(SERIES_B)},
        flat: page([entry(SEASON_B, row, 1)], 1, 1), f'/videos/{A}': {'data': row},
        '/videos/episode/1': {'data': row}, f'/playlists/{SERIES}': {'data': None},
    }.__getitem__)
    operations = []

    def mark(video_id, offset):
        operations.append((video_id, offset))
        stored['offset'] = offset
        return 'synchronized'

    monkeypatch.setattr(plugin, '_account_progress_sync', lambda: types.SimpleNamespace(
        mark_watched=mark, is_active=lambda: True,
        prepare_playback=lambda video_id: stored.copy() if video_id == A else {}))
    route = {'search': 'videothek_videos&query=title', 'season': f'videothek_videos&series={SERIES}&season={SEASON}'
             }.get(flow, f'videothek_playlist_videos&playlist={SERIES_B}')
    monkeypatch.setattr(plugin.xbmc, 'getInfoLabel', lambda label: '21.2' if label == 'System.BuildVersion'
                        else plugin._URL + f'?action={route}')
    monkeypatch.setattr(plugin.xbmcgui, 'getCurrentWindowId', lambda: 10025, raising=False)
    monkeypatch.setattr(plugin, '_session_file_identity', lambda: (1, 2, 3, 4))

    def refresh(window_id, instance, confirmed):
        kodi.items.clear()
        plugin.router(f'action={route}')

    monkeypatch.setattr(plugin, '_refresh_watched_listing', refresh)
    plugin.router(f'action={route}')
    item = kodi.items[0][1]
    assert item.playcount == 0 and item.resume == (75, 300)
    [command] = [command for label, command in item.context if label == '30227']
    plugin.router(urlsplit(command.removeprefix('RunPlugin(').removesuffix(')')).query)
    assert operations == [(A, 300)]
    item = kodi.items[0][1]
    assert item.playcount == 1
    assert item.label == item.title == video(A)['title']
    assert not any(label == '30227' for label, _ in item.context)


def test_season_listing_links_keep_explicit_context_not_canonical_series(plugin, kodi, monkeypatch):
    monkeypatch.setattr(api, 'get_json', lambda path: page([video(A)], 1, 1))
    plugin.router(f'action=videothek_videos&series={SERIES_B}&season={SEASON_B}')
    url, item, _ = kodi.items[0]
    assert dict(parse_qsl(urlsplit(url).query)) == {
        'action': 'videothek_play', 'id': A, 'series': SERIES_B, 'season': SEASON_B,
    }
    assert item.context[1:] == [
        ('30317', f'Container.Update(plugin://plugin.video.gronkhtv/?action=videothek_videos&series={SERIES_B}&season={SEASON_B})'),
        ('30318', f'Container.Update(plugin://plugin.video.gronkhtv/?action=videothek_seasons&series={SERIES_B})'),
    ]


@pytest.mark.parametrize('metadata_id', [B, A])
def test_flat_stream_uses_verified_nested_uuid_for_existing_archive_resume(plugin, kodi, monkeypatch, metadata_id):
    path = f'{api.API_BASE}/videos/{B}/playlist'
    monkeypatch.setattr(plugin, 'get_playlist_url', lambda episode: path)
    monkeypatch.setattr(plugin, 'get_video_info', lambda episode: dict(id=metadata_id, source_length=300))
    playback = []
    monkeypatch.setattr(plugin, '_configure_authenticated_playback', lambda item, url: playback.append(url))
    monkeypatch.setattr(plugin, '_account_progress_sync', object)
    returned_resume = []

    def server_resume(sync, video_id, local_offset, *, duration):
        returned_resume.append((video_id, duration))
        return 42

    monkeypatch.setattr(plugin, '_account_resume_offset', server_resume)
    progress_ids = []
    monkeypatch.setattr(plugin.xbmc, 'Player', type('Player', (), {'getPlayingItem': lambda self: None}))
    monkeypatch.setattr(plugin.xbmc, 'Monitor', lambda: types.SimpleNamespace(waitForAbort=lambda _: True))
    monkeypatch.setattr(plugin, 'monitor_playback', lambda ep, *args, **kw: progress_ids.append((ep, kw['video_id'])))
    plugin.router(f'action=play&video=1135&id={B}&playlist={SERIES_B}&entry={SEASON_B}')
    [(ok, item)] = kodi.playback
    assert ok == (metadata_id == B)
    if ok:
        assert item.path == path and item.resume == (42, 300)
        assert playback == [path] and returned_resume == [(B, 300)] and progress_ids == [(1135, B)]
    else:
        assert not playback and not returned_resume and not progress_ids


@pytest.mark.parametrize('flow', ['idle', 'delayed', 'not-started', 'replaced', 'switch-during-read'])
def test_flat_stream_saves_only_its_own_resolved_items_time(plugin, kodi, monkeypatch, flow):
    path = f'{api.API_BASE}/videos/{B}/playlist'
    # Even another instance of the same stream is foreign.
    foreign = plugin.xbmcgui.ListItem(path='/fixture/foreign.mp4' if flow == 'delayed' else path)
    current = foreign if flow in ('delayed', 'not-started') else None
    writes = []

    class Player:
        def getPlayingItem(self):
            return current

        def isPlaying(self):
            return current is not None

        isPlayingVideo = isPlaying

        def getPlayingFile(self):
            return foreign.path if current is foreign else path

        def getTime(self):
            nonlocal current
            if flow == 'switch-during-read':
                current = foreign
            return 230 if current is foreign else 9

        def getTotalTime(self):
            return 300

        def getSpeed(self):
            return 1

    def resolve(handle, ok, listitem):
        nonlocal current
        kodi.playback.append((ok, listitem))
        if flow not in ('delayed', 'not-started'):
            current = listitem

    def wait(seconds):
        nonlocal current
        if flow == 'delayed' and current is foreign:
            current = kodi.playback[-1][1]
        elif flow == 'replaced' and current is not None and current is not foreign:
            current = foreign
        elif flow != 'not-started' or seconds == 1:
            current = None
        return False

    sync = types.SimpleNamespace(is_active=lambda: True, flush_pending=lambda **kw: None,
                                 record_position=lambda *a, **k: writes.append((a, k)) or 'synchronized')
    monkeypatch.setattr(plugin, 'get_playlist_url', lambda episode: path)
    monkeypatch.setattr(plugin, 'get_video_info', lambda episode: {'id': B, 'source_length': 300})
    monkeypatch.setattr(plugin, '_configure_authenticated_playback', lambda *a: False)
    monkeypatch.setattr(plugin, '_account_progress_sync', lambda: sync)
    monkeypatch.setattr(plugin, '_account_resume_offset', lambda *a, **k: 0)
    monkeypatch.setattr(plugin.xbmcplugin, 'setResolvedUrl', resolve)
    monkeypatch.setattr(plugin.xbmc, 'Player', Player)
    monkeypatch.setattr(plugin.xbmc, 'Monitor', lambda: types.SimpleNamespace(
        waitForAbort=wait, abortRequested=lambda: False))
    plugin.router(f'action=play&video=1135&id={B}&playlist={SERIES_B}&entry={SEASON_B}')
    assert kodi.playback[0][0]
    assert writes == ([] if flow in ('not-started', 'switch-during-read') else [((B, 9.0, 300.0), {'event': 'stop'})])


def test_game_picker_opens_its_series_even_without_category_videos(plugin, kodi, monkeypatch):
    def get(path):
        return {
            '/playlists?page=1': page([
                series_row(SERIES, 'Series', {'title': 'Game', 'meta': {'slug': '0-game'}}),
                series_row(B, 'Other', {'title': 'Else', 'meta': {'slug': 'else'}}),
            ], 1, 1),
            f'/playlists/{SERIES}': {'data': playlist(SERIES, seasonal=True, official=True)},
            f'/playlists/{SERIES}/seasons': {'data': [{'id': SEASON, 'title': 'Season'}]},
            f'/playlists/{SERIES}/seasons/{SEASON}/videos?page=1': page([video(A)], 1, 1),
        }[path]

    monkeypatch.setattr(api, 'get_json', get)
    plugin.router('action=videothek_games')
    selected = next(url for url, item, _ in kodi.items if item.label == 'Game')
    for label in ('Series', 'Season', A):
        kodi.items.clear()
        plugin.router(urlsplit(selected).query)
        assert [item.label for _, item, _ in kodi.items] == [label]
        selected = kodi.items[0][0]
    assert 'action=videothek_play' in selected


@pytest.mark.parametrize(('case', 'direct'), [
    ('single', True), ('second-series', False), ('second-season', False),
    ('partial-page', False), ('last-page', False), ('truncated-page', False),
    ('empty-seasons', False), ('season-error', False), ('wrong-parent', False),
    ('malformed-neighbor', False), ('unknown-visibility', False),
    ('season-pagination', False), ('stale-season-count', False),
])
def test_game_picker_shortens_only_a_proven_single_series_and_season(plugin, kodi, monkeypatch, case, direct):
    game = {'title': 'Zelda fixture', 'meta': {'slug': '0-zelda'}}
    listing = [series_row(SERIES, 'Series title', game)]
    if case == 'second-series':
        listing.append(series_row(SERIES_B, 'Series title', game))
    if case == 'second-season':
        listing[0] = dict(listing[0], meta={'season_count': 2})
    if case == 'malformed-neighbor':
        listing.append(series_row(None, 'Potential other series', game))
    if case == 'unknown-visibility':
        listing.append(dict(series_row(SERIES_B, 'Potential other series', game), access_type=None))
    number = 2 if case == 'last-page' else 1
    last = 2 if case in ('partial-page', 'last-page') else 1
    start = (number - 1) * 50 + 1
    result = {'data': listing, 'meta': {'current_page': number, 'last_page': last, 'per_page': 50,
                                         'from': start, 'to': start + len(listing) - 1,
                                         'total': 51 if last == 2 else len(listing) + int(case == 'truncated-page')}}
    if case == 'partial-page':
        # Valid first page of a paginated catalog: only one visible match.
        listing.extend([playlist(A)] * 49)
        result['meta']['to'] = 50
    season = {'id': SEASON, 'title': 'Different season title',
              'meta': {'playlist_id': SERIES_B if case == 'wrong-parent' else SERIES,
                       'is_public': True, 'video_count': 31}}
    season_reads = []

    def get(path):
        if path == f'/playlists?page={number}':
            return result
        if path == f'/playlists/{SERIES}/seasons':
            season_reads.append(path)
            if case == 'season-error':
                raise RuntimeError('fixture upstream unavailable')
            payload = {'data': [] if case == 'empty-seasons' else [season]}
            if case == 'stale-season-count':
                payload['data'].append(dict(season, id=SEASON_B))
            if case == 'season-pagination':
                payload['meta'] = {'current_page': 1, 'last_page': 2}
            return payload
        if path == f'/playlists/{SERIES}/seasons/{SEASON}/videos?page=1':
            return page([video(A)], 1, 2)
        if path == f'/playlists/{SERIES}/seasons/{SEASON}/videos?page=2':
            return page([video(B)], 2, 2)
        pytest.fail(f'unexpected catalog request {path}')

    monkeypatch.setattr(api, 'get_json', get)
    plugin.router(f'action=videothek_games&page={number}')
    route = next(urlsplit(url).query for url, item, folder in kodi.items if folder and item.label == 'Zelda fixture')
    target = dict(parse_qsl(route))
    if not direct:
        assert target == {'action': 'videothek_series', 'game': '0-zelda'}
        if case in ('second-series', 'second-season', 'partial-page', 'last-page', 'truncated-page',
                    'malformed-neighbor', 'unknown-visibility'):
            assert not season_reads
        assert kodi.ended[-1]['succeeded']
        return
    assert target == {'action': 'videothek_videos', 'series': SERIES, 'season': SEASON}
    assert len(season_reads) == 1
    kodi.items.clear()
    plugin.router(route)
    first, more = kodi.items
    assert dict(parse_qsl(urlsplit(first[0]).query)) == {
        'action': 'videothek_play', 'id': A, 'series': SERIES, 'season': SEASON,
    }
    assert not first[2]
    jump = f'Container.Update(plugin://plugin.video.gronkhtv/?action=videothek_videos&series={SERIES}&season={SEASON})'
    assert any(command == jump for _, command in first[1].context)
    kodi.items.clear()
    plugin.router(urlsplit(more[0]).query)
    assert [(item.label, folder) for _, item, folder in kodi.items] == [(B, False)]


def test_archive_game_picker_uses_nested_counts_and_paginates_without_probing_each_game(plugin, kodi, monkeypatch):
    calls = []

    def post(path, payload):
        assert path == '/categories/search'
        n = payload.get('page', 1)
        calls.append(n)
        return {1: page([{'title': 'Only in chapters', 'meta': {
                             'slug': '0-empty', 'videos_count': 0, 'chapters_count': 8}}], 1, 2),
                2: page([{'title': 'Modern game', 'meta': {'slug': '0-modern', 'videos_count': 42},
                          'urls': {'cover': 'https://test.invalid/cover.png'}},
                         {'title': 'Legacy game', 'slug': '0-legacy', 'videos_count': 1}], 2, 2)}[n]

    def get(path):
        n = {'/categories/0-modern/videos?page=1': 1, '/categories/0-modern/videos?page=2': 2}[path]
        return page([video(A)] if n == 1 else [video(B, kind='stream')], n, 2)

    monkeypatch.setattr(api, 'post_json', post)
    monkeypatch.setattr(api, 'get_json', get)
    monkeypatch.setattr(plugin, 'get_chapters', lambda _: [])
    plugin.router('action=listing&category=Nach+Spielen')
    assert len(kodi.items) == 1 and kodi.items[0][2]
    link = kodi.items.pop()[0]
    plugin.router(urlsplit(link).query)
    assert len(kodi.items) == 2
    assert kodi.items[0][1].art['thumb'] == 'https://test.invalid/cover.png'
    link = kodi.items[0][0]
    kodi.items.clear()
    plugin.router(urlsplit(link).query)
    assert len(kodi.items) == 1 and kodi.items[0][2]
    link = kodi.items.pop()[0]
    plugin.router(urlsplit(link).query)
    assert len(kodi.items) == 1 and not kodi.items[0][2] and 'video=1' in kodi.items[0][0]
    assert calls == [1, 2]


def test_archive_game_named_like_a_menu_entry_stays_in_game_context(plugin, kodi, monkeypatch):
    calls = []

    def get(path):
        calls.append(path)
        n = len(calls)
        return page([video(A, kind='stream')], n, 2)

    monkeypatch.setattr(api, 'get_json', get)
    monkeypatch.setattr(plugin, 'get_chapters', lambda _: [])
    plugin.handle_list_game_videos({'game_id': '0-game', 'game_title': plugin._CATEGORIES[3]})
    assert len(kodi.items) == 2 and 'video=1' in kodi.items[0][0]
    assert 'action=list_game_videos' in kodi.items[1][0]
    assert calls == ['/categories/0-game/videos?page=1']


def test_game_picker_reaches_series_before_and_after_the_page_where_selected(plugin, kodi, monkeypatch):
    game = {'title': 'Game', 'meta': {'slug': '0-game'}}
    other = series_row(B, 'Other', {'title': 'Else', 'meta': {'slug': 'else'}})
    pages = {
        '/playlists?page=1': page([series_row(SERIES, 'Early', game), other], 1, 3),
        '/playlists?page=2': page([other], 2, 3),
        '/playlists?page=3': page([series_row(SERIES_B, 'Late', game)], 3, 3),
    }
    requests = []

    def get(path):
        requests.append(path)
        return pages[path]

    def open_link(url):
        kodi.items.clear()
        plugin.router(urlsplit(url).query)
        assert kodi.ended[-1]['succeeded']

    monkeypatch.setattr(api, 'get_json', get)
    plugin.router('action=videothek_games&page=3')
    open_link(next(url for url, item, _ in kodi.items if item.label == 'Game'))
    assert [item.label for url, item, _ in kodi.items if 'action=videothek_seasons' in url] == ['Early']
    assert requests == ['/playlists?page=3', '/playlists?page=1']
    open_link(next(url for url, _, _ in kodi.items if 'page=2' in url))
    assert len(kodi.items) == 1  # Empty filtered page still has a Next link.
    open_link(kodi.items[0][0])
    assert [item.label for _, item, _ in kodi.items] == ['Late']
    assert requests[2:] == ['/playlists?page=2', '/playlists?page=3']


@pytest.mark.parametrize('bad_offset', [-1, 'nan', 'inf', 31536001, True, 'not seconds', None])
def test_latest_uploads_omits_bad_chapter_and_still_renders_neighbor(plugin, kodi, monkeypatch, bad_offset):
    first = {'title': 'Current', 'meta': {'type': 'stream', 'episode': '1135'}}
    second = {'title': 'Neighbor', 'meta': {'type': 'stream', 'episode': '1136'}}
    responses = {
        '/videos/discovery/newest': {'data': [first, second]},
        '/videos/episode/1135': {'data': dict(first, chapters=[
            {'title': 'Bad chapter', 'start_offset': bad_offset},
            {'title': 'Good chapter', 'offset': '42', 'category': {'title': 17}},
        ])},
        '/videos/episode/1136': {'data': second},
    }
    monkeypatch.setattr(api, 'get_json', responses.__getitem__)
    plugin.router(f'action=listing&category={plugin._CATEGORIES[0]}')
    assert [item.label for _, item, _ in kodi.items] == ['Current', 'Neighbor']
    chapter_links = [url for _, url in kodi.items[0][1].context if 'action=jump_to_chapter' in url]
    assert chapter_links == ['RunPlugin(plugin://plugin.video.gronkhtv/?action=jump_to_chapter&episode=1135&offset=42)']
    assert len(kodi.ended) == 1


def test_latest_uploads_omits_bad_tag_title_and_still_renders_neighbor(plugin, kodi, monkeypatch):
    first = {'title': 'Current', 'meta': {'type': 'stream', 'episode': '1135'},
             'tags': [{'title': 17}, {'title': 'Valid genre'}]}
    second = {'title': 'Neighbor', 'meta': {'type': 'stream', 'episode': '1136'}}
    responses = {
        '/videos/discovery/newest': {'data': [first, second]},
        '/videos/episode/1135': {'data': first},
        '/videos/episode/1136': {'data': second},
    }
    monkeypatch.setattr(api, 'get_json', responses.__getitem__)
    plugin.router(f'action=listing&category={plugin._CATEGORIES[0]}')
    assert [item.label for _, item, _ in kodi.items] == ['Current', 'Neighbor']
    assert kodi.items[0][1].genres == ["Streams und Let's Plays", 'Valid genre']
    assert len(kodi.ended) == 1


def test_mixed_stream_search_keeps_next_page_after_filtering(plugin, kodi, monkeypatch):
    monkeypatch.setattr(api, 'post_json', lambda path, payload: page([video(A)], 1, 2))
    plugin.router(f'action=listing&category={plugin._CATEGORIES[3]}&search_str=demo')
    assert any('offset=20' in url and 'search_str=demo' in url for url, _, folder in kodi.items if folder)


def test_empty_filtered_page_is_not_end_of_results(plugin, kodi, monkeypatch):
    monkeypatch.setattr(api, 'post_json', lambda path, payload: page([video(A, tag_id=1)], payload['page'], 6))
    plugin.router('action=videothek_videos&tag=22')
    assert len(kodi.items) == 1
    assert 'page=6' in kodi.items[0][0] and kodi.items[0][2]


def test_legacy_archive_search_with_short_saved_query_does_not_repeat_the_same_input(plugin, kodi, monkeypatch):
    warnings = []

    def warn(*args):
        warnings.append(args)
        assert len(warnings) == 1, 'Same short search query was retried without user input'

    monkeypatch.setattr(plugin.xbmcgui, 'Dialog', lambda: types.SimpleNamespace(ok=warn))
    assert plugin.get_videos(plugin._CATEGORIES[3], search_str='x') == ([], '')
    assert len(warnings) == 1


@pytest.mark.parametrize('failure', [None, 'expired', 'denied', 'wrong-id', 'not-hls', 'missing-cookie'])
def test_videothek_uuid_details_and_protected_playback(plugin, kodi, monkeypatch, failure):
    requests = []

    class Session:
        def current_user(self):
            if failure == 'expired':
                raise AuthenticationError('session secret', status=401)
            return {'id': 'test-user'}

        def request_json(self, path):
            requests.append(path)
            assert path in (f'/videos/{A}', f'/videos/{B}')
            return {'data': video(A if failure == 'wrong-id' else path.rsplit('/', 1)[-1])}

        def request_bytes(self, path):
            requests.append(path)
            assert path == f'/videos/{B}/playlist'
            if failure == 'denied':
                raise AuthenticationError('playlist secret', status=403)
            return b'not hls' if failure == 'not-hls' else b'#EXTM3U\n'

        def request_headers(self, url):
            assert url == f'{api.API_BASE}/videos/{B}/playlist'
            if failure == 'missing-cookie':
                return {'User-Agent': 'test'}
            return {'Cookie': 'synthetic_session=1'}

    monkeypatch.setattr(plugin, '_account_session', Session())
    monkeypatch.setattr(plugin, 'GronkhTVSession', lambda path: Session())
    cookie = Path(plugin._ACCOUNT_COOKIE_FILE)
    cookie.parent.mkdir(parents=True, exist_ok=True)
    cookie.touch()
    monkeypatch.setattr(plugin.inputstreamhelper, 'Helper', lambda _: types.SimpleNamespace(
        check_inputstream=lambda: True, inputstream_addon='inputstream.adaptive'))
    monkeypatch.setattr(api, 'urlopen', lambda *a, **kw: pytest.fail('guest fallback'))
    if failure is None:
        plugin.router(f'action=videothek_details&id={A}')
        assert kodi.details[0][0] == A
    plugin.router(f'action=videothek_play&id={B}')
    success, item = kodi.playback[-1]
    assert success is (failure is None)
    if failure is None:
        assert requests == [f'/videos/{A}', f'/videos/{B}', f'/videos/{B}/playlist']
        assert item.path == f'{api.API_BASE}/videos/{B}/playlist'
        assert 'synthetic_session' in item.properties['inputstream.adaptive.manifest_headers']
        assert 'inputstream.adaptive.stream_headers' not in item.properties
    else:
        assert not item.path
        assert kodi.notifications and 'secret' not in repr(kodi.notifications)


@pytest.fixture
def provider(plugin, kodi, monkeypatch):
    offsets, requests = {}, []
    state = types.SimpleNamespace(read=None, offline=False, hls=b'#EXTM3U\n', hook=lambda phase: None)
    settings = {'sync_watch_progress': 'true'}
    monkeypatch.setattr(plugin._addon, 'getSetting', lambda key: settings.get(key, ''))
    monkeypatch.setattr(plugin.inputstreamhelper, 'Helper', lambda _: types.SimpleNamespace(
        check_inputstream=lambda: True, inputstream_addon='inputstream.adaptive'))
    monkeypatch.setattr(plugin, 'get_video_info', lambda *a: pytest.fail('stream lookup'))
    monkeypatch.setattr(plugin, 'save_resume_point', lambda *a: pytest.fail('legacy write'))
    monkeypatch.setattr(plugin, 'get_resume_record', lambda *a: pytest.fail('legacy read'))
    rows = {key: video(key) for key in (A, B)}
    for row in rows.values():
        row['meta']['duration'] = 300
    monkeypatch.setattr(api, 'post_json', lambda path, payload: page(list(rows.values()), 1, 1))

    class Session:
        def __init__(self, path):
            self.user = Path(path).read_text()

        def current_user(self, timeout=None):
            return {'id': self.user}

        def request_bytes(self, path):
            requests.append((self.user, 'HLS', path, None))
            state.hook('hls')
            return state.hls

        def request_headers(self, url):
            return {'Cookie': f'synthetic={self.user}'}

        def request_json(self, path, timeout=None, method='GET', payload=None):
            requests.append((self.user, method, path, payload))
            _, endpoint, key = path.rsplit('/', 2)
            assert key in rows
            if method == 'POST':
                assert endpoint == 'progress'
                assert payload is not None
                if state.offline:
                    raise SessionError('offline')
                offsets[self.user, key] = {'offset': payload['offset']}
                return {'data': {}}
            assert endpoint == 'videos'
            if timeout is not None:
                state.hook('read')
                if state.read == 'error':
                    raise SessionError('failed progress read')
                if state.read == 'timeout':
                    raise TimeoutError()
                if state.read == 'expired-read':
                    raise AuthenticationError('expired progress read')
            response = dict(rows[key], watch_progress=offsets.get((self.user, key)))
            if timeout is not None and state.read == 'wrong-uuid':
                response['id'] = B if key == A else A
            return {'data': response}

    monkeypatch.setattr(plugin, 'GronkhTVSession', Session)

    def connect(root, user='alice'):
        root.mkdir(exist_ok=True)
        cookie = root / 'session.txt'
        cookie.write_text(user)
        monkeypatch.setattr(plugin, '_ACCOUNT_COOKIE_FILE', str(cookie))
        monkeypatch.setattr(plugin, '_PROGRESS_SYNC_FILE', str(root / 'progress.sqlite'))
        # The production playback route should not reuse the long-lived login object.
        monkeypatch.setattr(plugin, '_account_session', Session(cookie))
        return cookie

    return types.SimpleNamespace(state=state, offsets=offsets, requests=requests, connect=connect, rows=rows,
                                 settings=settings, posts=lambda: [r for r in requests if r[1] == 'POST'])


@pytest.mark.parametrize('has_preview', [True, False])
def test_videothek_passes_selected_preview_to_playback_osd(plugin, kodi, provider, tmp_path, has_preview):
    provider.connect(tmp_path)
    provider.settings['sync_watch_progress'] = 'false'
    provider.rows[A]['urls'] = {'thumbnail': 'https://art.example.test/other.jpg'}
    preview = 'https://art.example.test/selected.jpg'
    if has_preview:
        provider.rows[B]['urls'] = {'thumbnail': preview}

    plugin.router('action=videothek_videos')
    url, row, _ = next(entry for entry in kodi.items if entry[1].label == B)
    assert row.art.get('thumb', '') == (preview if has_preview else '')

    plugin.router(urlsplit(url).query)
    [(success, item)] = kodi.playback
    assert success
    assert item.art == ({'thumb': preview, 'landscape': preview} if has_preview else {})


@pytest.mark.parametrize(('outcome', 'progress_route'), [
    (outcome, None) for outcome in ('natural', 'decline', 'stop', 'error', 'abort', 'early-end', 'foreign',
                                   'replace-after-start', 'replace-in-dialog', 'account-in-dialog', 'no-successor')
] + [('natural', 'uuid'), ('natural', 'flat'), ('account-during-refresh', 'uuid')])
def test_playback_only_offers_successor_after_own_natural_end(plugin, kodi, provider, tmp_path, monkeypatch,
                                                            outcome, progress_route):
    cookie = provider.connect(tmp_path)
    provider.settings['sync_watch_progress'] = 'true' if progress_route else 'false'
    if progress_route == 'flat':
        path = f'{api.API_BASE}/videos/{A}/playlist'
        monkeypatch.setattr(plugin, 'get_playlist_url', lambda episode: path)
        monkeypatch.setattr(plugin, 'get_video_info', lambda episode: {'id': A, 'source_length': 300})
    if progress_route:
        folder = f'{plugin._URL}?action=videothek_videos&playlist={SERIES_B}'
        monkeypatch.setattr(plugin.xbmc, 'getInfoLabel', lambda label: folder, raising=False)
    instances, calls, prompts = [], [], []
    refresh_in_flight = False
    dialog_confirmed = False
    refresh_at_launch = []
    current = None
    aborted = False
    events = iter(['early-end' if outcome == 'early-end' else 'start', outcome])

    class Player:
        def __init__(self):
            instances.append(self)

        def getPlayingItem(self):
            return current

        def isPlaying(self):
            return current is not None

        isPlayingVideo = isPlaying

        def getPlayingFile(self):
            return current.path if current is not None else ''

        def getTime(self):
            return 60

        def getTotalTime(self):
            return 300

        def getSpeed(self):
            return 1

    def send(name):
        for player in instances:
            getattr(player, name, lambda: None)()

    def wait(timeout):
        nonlocal current, aborted, refresh_in_flight
        if dialog_confirmed and refresh_in_flight and timeout >= 0.1:
            if outcome == 'account-during-refresh':
                cookie.write_text('other-account')
            refresh_in_flight = False
        event = next(events, None)
        if event == 'early-end':
            send('onPlayBackEnded')
        elif event == 'start':
            current = kodi.playback[-1][1]
            if outcome == 'foreign':
                current = plugin.xbmcgui.ListItem(path=current.path)  # Same URL is not the same start.
            send('onPlayBackStarted')
            send('onAVStarted')
        elif event:
            current = None
            if event == 'abort':
                aborted = True
            elif event == 'replace-after-start':
                send('onPlayBackStarted')
                send('onPlayBackEnded')
            else:
                send({'stop': 'onPlayBackStopped', 'error': 'onPlayBackError'}.get(event, 'onPlayBackEnded'))
                send('onPlayBackEnded')  # Duplicate/stale callback must have no effect.
        return aborted

    monkeypatch.setattr(plugin.xbmc, 'Player', Player)
    monkeypatch.setattr(plugin.xbmc, 'Monitor', lambda: types.SimpleNamespace(
        waitForAbort=wait, abortRequested=lambda: aborted,
    ))

    def builtin(command):
        nonlocal refresh_in_flight
        if command == 'Container.Refresh':
            # Kodi can still be loading the list when an asynchronous builtin returns.
            refresh_in_flight = True
        else:
            refresh_at_launch.append(refresh_in_flight)
            calls.append(command)

    monkeypatch.setattr(plugin.xbmc, 'executebuiltin', builtin)
    monkeypatch.setattr(plugin.xbmc, 'getCondVisibility',
                        lambda condition: condition == 'Window.IsActive(busydialog)' and refresh_in_flight,
                        raising=False)
    monkeypatch.setattr(plugin._addon, 'getLocalizedString', lambda key: 'Next episode: {title}' if key == 30320 else str(key))
    outgoing = {'action': 'videothek_play', 'id': B, 'playlist': SERIES_B, 'entry': SEASON_B}
    successor_calls = []

    def successor(video_id, context, detail, **kwargs):
        successor_calls.append((video_id, context))
        if outcome != 'no-successor':
            return 'The actual title', outgoing

    monkeypatch.setattr(plugin, 'catalog_successor', successor, raising=False)

    def yesno(heading, message):
        nonlocal dialog_confirmed
        prompts.append((heading, message))
        if outcome == 'replace-in-dialog':
            send('onPlayBackStarted')
        if outcome == 'account-in-dialog':
            cookie.write_text('other-account')
        dialog_confirmed = outcome != 'decline'
        return dialog_confirmed

    monkeypatch.setattr(plugin.xbmcgui, 'Dialog', lambda: types.SimpleNamespace(yesno=yesno))
    action = 'action=play&video=1135' if progress_route == 'flat' else 'action=videothek_play'
    plugin.router(f'{action}&id={A}&playlist={SERIES_B}&entry={SEASON}')
    assert kodi.playback[-1][0]
    may_offer = outcome in ('natural', 'decline', 'replace-in-dialog', 'account-in-dialog',
                            'account-during-refresh', 'no-successor')
    assert successor_calls == ([(A, {'playlist': SERIES_B, 'entry': SEASON})] if may_offer else [])
    assert prompts == ([('Gronkh.tv', 'Next episode: The actual title')] if may_offer and outcome != 'no-successor' else [])
    assert calls == ([f'PlayMedia(plugin://plugin.video.gronkhtv/?action=videothek_play&id={B}&playlist={SERIES_B}&entry={SEASON_B},noresume)']
                     if outcome == 'natural' else [])
    if progress_route:
        assert provider.posts() == [('alice', 'POST', f'/watched/progress/{A}', {'offset': 60.0})]
        assert refresh_at_launch == ([False] if outcome == 'natural' else []), 'PlayMedia during directory refresh'


def playback_samples(plugin, kodi, monkeypatch, before, after, *, native_pause=False):
    samples = iter(after)
    current = before
    resolved = plugin.xbmcplugin.setResolvedUrl

    def advance():
        nonlocal current
        current = next(samples, (None, 0, 1))

    def resolve(*args, **kwargs):
        resolved(*args, **kwargs)
        advance()

    monkeypatch.setattr(plugin.xbmcplugin, 'setResolvedUrl', resolve)
    player = types.SimpleNamespace(
        isPlayingVideo=lambda: current[0] is not None,
        getPlayingFile=lambda: current[0], getTime=lambda: current[1],
        getTotalTime=lambda: 300,
    )
    if native_pause:
        def condition(label):
            assert label == 'Player.Paused'
            return current[2] == 0

        monkeypatch.setattr(plugin.xbmc, 'getCondVisibility', condition, raising=False)
    else:
        player.getSpeed = lambda: current[2]
    monkeypatch.setattr(plugin.xbmc, 'Player', lambda: player)

    def wait(seconds):
        advance()
        return False

    monkeypatch.setattr(plugin.xbmc, 'Monitor', lambda: types.SimpleNamespace(
        waitForAbort=wait, abortRequested=lambda: False))


@pytest.mark.parametrize('form', ['resolved', 'protocol-options', 'plugin-route'])
def test_videothek_progress_roundtrip_two_clients(plugin, kodi, monkeypatch, tmp_path, provider, form):
    provider.connect(tmp_path / 'client-a')
    resolved = f'{api.API_BASE}/videos/{A}/playlist'
    path = {'resolved': resolved, 'protocol-options': resolved + '|User-Agent=Kodi',
            'plugin-route': f'plugin://plugin.video.gronkhtv/?id={A}&action=videothek_play'}[form]
    other = f'{api.API_BASE}/videos/{B}/playlist'
    with monkeypatch.context() as m:
        playback_samples(plugin, kodi, m, (other, 290, 0), [
            (other, 291, 0), (path, float('nan'), 0), (path, 61.25, 0),
            (path, 70.75, 1), (other, 299, 0),
        ], native_pause=form == 'resolved')
        plugin.router(f'action=videothek_play&id={A.upper()}')
    assert kodi.playback[-1][0] is True
    assert provider.posts() == [
        ('alice', 'POST', f'/watched/progress/{A}', {'offset': 61}),
        ('alice', 'POST', f'/watched/progress/{A}', {'offset': 71}),
    ]
    assert all(type(payload['offset']) is int for _, _, _, payload in provider.posts())
    provider.connect(tmp_path / 'client-b')
    plugin.router('action=videothek_videos')
    first, second = [item for _, item, folder in kodi.items if not folder]
    assert first.resume == (71, 300)
    assert first.playcount == 0
    assert 'resume' not in vars(second)
    assert 'playcount' not in vars(second)
    playback_samples(plugin, kodi, monkeypatch, (None, 0, 1), [])
    plugin.router(f'action=videothek_play&id={A}')
    assert kodi.playback[-1][1].resume == (71, 300)
    assert len(provider.posts()) == 2


def test_videothek_progress_is_readable_before_play(plugin, kodi, monkeypatch, tmp_path, provider):
    provider.connect(tmp_path / 'client')
    provider.offsets['alice', A] = {'offset': 75}
    plugin.router('action=videothek_videos')
    _, item, folder = kodi.items[0]
    assert not folder
    assert item.label == item.title == A
    assert '25.0%' not in item.plot and '0:01:15' not in item.plot
    assert item.resume == (75, 300) and item.playcount == 0
    assert not kodi.playback and not provider.posts()


def test_videothek_selection_routes_around_native_resume_menu(plugin, kodi, monkeypatch, tmp_path, provider):
    provider.connect(tmp_path / 'client')
    provider.offsets['alice', A] = {'offset': 75}
    plugin.router('action=videothek_videos')
    route, listed, folder = kodi.items[0]
    # Piers GUIWindowVideoBase::OnSelect enters the native video action
    # processor for nonfolder playable plugin URLs. It sees this bookmark.
    assert listed.resume == (75, 300) and not folder
    assert listed.properties.get('IsPlayable') != 'true'
    calls = []
    monkeypatch.setattr(plugin, '_HANDLE', -1)
    monkeypatch.setattr(plugin.xbmc, 'executebuiltin', calls.append)
    plugin.router(urlsplit(route).query)
    assert calls == [f'PlayMedia({route},noresume)']
    assert not kodi.prompts and not kodi.playback and not provider.posts()


@pytest.mark.parametrize('offset', [75, 0])
def test_videothek_nexus_shields_listing_from_local_bookmark(
    plugin, kodi, monkeypatch, tmp_path, provider, offset,
):
    provider.connect(tmp_path / 'client')
    provider.offsets['alice', A] = {'offset': offset}
    monkeypatch.setattr(plugin.xbmc, 'getInfoLabel', lambda label: '20.1 (20.1.0)')
    plugin.router('action=videothek_videos')
    route, item, folder = kodi.items[0]
    # Nexus falls back to its video DB if the tag lacks a bookmark with positive total time.
    assert vars(item).get('resume') == (0, 300)
    assert not folder and item.properties['IsPlayable'] == 'false'
    assert route.endswith(f'?action=videothek_play&id={A}')
    if offset:
        assert item.properties['WatchedProgress'] == '25'
    else:
        assert 'WatchedProgress' not in item.properties
    assert item.title == item.label == video(A)['title']
    assert '25.0%' not in item.plot


@pytest.mark.parametrize('choice', [0, 1, -1])
def test_videothek_prompts_for_fresh_position_even_without_listing_bookmark(
    plugin, kodi, monkeypatch, tmp_path, provider, choice,
):
    provider.connect(tmp_path / 'client')
    plugin.router('action=videothek_videos')
    route, listed, _ = kodi.items[0]
    assert 'resume' not in vars(listed)
    provider.offsets['alice', A] = {'offset': 90}
    kodi.choice = choice
    playback_samples(plugin, kodi, monkeypatch, (None, 0, 1), [])
    plugin.router(urlsplit(route).query)
    assert len(kodi.prompts) == 1
    assert kodi.prompts[0][1] == ['Resume from 0:01:30', 'Play from beginning']
    assert len(kodi.playback) == 1
    ok, resolved = kodi.playback[0]
    assert ok == (choice != -1)
    if choice == 0:
        assert resolved.resume == (90, 300) and 'StartPercent' not in resolved.properties
    elif choice == 1:
        assert resolved.properties['StartPercent'] == '0' and 'resume' not in vars(resolved)
    else:
        assert not resolved.path
    assert provider.offsets['alice', A] == {'offset': 90} and not provider.posts()


@pytest.mark.parametrize('change', ['switch', 'logout', 'sync-off'])
def test_videothek_choice_does_not_survive_context_change(plugin, kodi, monkeypatch, tmp_path, provider, change):
    root = tmp_path / 'client'
    cookie = provider.connect(root)
    provider.offsets['alice', A] = {'offset': 90}
    if change == 'switch':
        kodi.on_select = lambda: provider.connect(root, user='bob')
    elif change == 'logout':
        kodi.on_select = cookie.unlink
    else:
        kodi.on_select = lambda: provider.settings.update(sync_watch_progress='false')
    playback_samples(plugin, kodi, monkeypatch, (None, 0, 1), [])
    plugin.router(f'action=videothek_play&id={A}')
    assert len(kodi.prompts) == 1
    assert [ok for ok, _ in kodi.playback] == [False]
    assert not provider.posts()


def test_videothek_search_refreshes_results_without_reopening_keyboard(plugin, kodi, monkeypatch, tmp_path, provider):
    provider.connect(tmp_path / 'client')
    plugin.router('action=videothek')
    source, _, folder = next(row for row in kodi.items if 'action=videothek_search' in row[0])
    assert not folder
    kodi.items.clear()
    kodi.query = 'Demo + Test'
    commands = []
    with monkeypatch.context() as m:
        m.setattr(plugin, '_HANDLE', -1)
        m.setattr(plugin.xbmc, 'executebuiltin', commands.append)
        plugin.router(urlsplit(source).query)
    assert commands == ['Container.Update(plugin://plugin.video.gronkhtv/?action=videothek_videos&query=Demo+%2B+Test)']
    query = urlsplit(commands[0].removeprefix('Container.Update(').removesuffix(')')).query
    kodi.query = ''
    for progress in [{'offset': 90}, {'offset': 15}, {'offset': 0}]:
        provider.offsets['alice', A] = progress
        kodi.items.clear()
        plugin.router(query)
        item = kodi.items[0][1]
        assert item.label == item.title == A and item.playcount == 0
        if progress['offset']:
            assert item.resume == (progress['offset'], 300)
        else:
            assert 'resume' not in vars(item)
        assert not kodi.ended[-1]['cacheToDisc']
    assert not provider.posts()


def test_videothek_successful_pause_and_stop_refresh_current_listing(plugin, kodi, monkeypatch, tmp_path, provider):
    provider.connect(tmp_path / 'client')
    folder = 'action=videothek_videos'
    monkeypatch.setattr(plugin.xbmc, 'getInfoLabel', lambda label: '21.3' if label == 'System.BuildVersion'
                        else f'{plugin._URL}?{folder}', raising=False)
    plugin.router(folder)
    route = kodi.items[0][0]
    refreshed = []

    def builtin(command):
        assert command == 'Container.Refresh'
        kodi.items.clear()
        plugin.router(folder)
        item = kodi.items[0][1]
        refreshed.append((item.label, item.resume))

    monkeypatch.setattr(plugin.xbmc, 'executebuiltin', builtin)
    path = f'{api.API_BASE}/videos/{A}/playlist'
    playback_samples(plugin, kodi, monkeypatch, (None, 0, 1), [(path, 60, 0), (path, 90, 1)])
    plugin.router(urlsplit(route).query)
    assert refreshed == [(A, (60, 300)), (A, (90, 300))]


@pytest.mark.parametrize('watch_progress', [{'offset': 285}, {'offset': 15, 'marked_as_watched': True}])
def test_videothek_watched_projects_without_resuming(plugin, kodi, monkeypatch, tmp_path, provider, watch_progress):
    provider.connect(tmp_path / 'client')
    provider.offsets['alice', A] = watch_progress
    plugin.router('action=videothek_videos')
    item = kodi.items[0][1]
    assert item.playcount == 1 and 'resume' not in vars(item)
    assert item.label == item.title == A and 'Watched' not in item.plot
    playback_samples(plugin, kodi, monkeypatch, (None, 0, 1), [])
    plugin.router(f'action=videothek_play&id={A}')
    assert kodi.playback[-1][1].playcount == 1 and 'resume' not in vars(kodi.playback[-1][1])
    assert not provider.posts()


@pytest.mark.parametrize('mode', ['disabled', 'error', 'timeout', 'absent', 'malformed', 'wrong-uuid', 'expired-read'])
def test_videothek_optional_read_does_not_block_playback(plugin, kodi, monkeypatch, tmp_path, provider, mode):
    provider.connect(tmp_path / 'client')
    if mode == 'disabled':
        provider.settings['sync_watch_progress'] = 'false'
        provider.state.hook = lambda phase: pytest.fail('disabled sync read') if phase == 'read' else None
    else:
        provider.state.read = mode
    if mode == 'malformed':
        provider.offsets['alice', A] = {'offset': 'corrupt', 'marked_as_watched': True}
    if mode == 'wrong-uuid':
        provider.offsets['alice', A] = {'offset': 80}
    plugin.router('action=videothek_videos')
    playback_samples(plugin, kodi, monkeypatch, (None, 0, 1), [])
    plugin.router(f'action=videothek_play&id={A}')
    assert kodi.playback[-1][0] is True
    for item in (kodi.items[0][1], kodi.playback[-1][1]):
        assert 'resume' not in vars(item) and 'playcount' not in vars(item)
    if mode not in ('disabled', 'absent'):
        assert '30231' in kodi.items[0][1].plot
    assert not kodi.prompts
    assert not provider.posts()


@pytest.mark.parametrize(('mode', 'start', 'watched'), [
    ('fresh', 90, 0), ('account-switch', 0, None), ('error', 0, None),
    ('disabled', 0, None), ('now-watched', 0, 1), ('was-watched', 0, None),
    ('local-bookmark-only', 0, None), ('unknown-duration', 0, 0),
])
def test_videothek_kodi_resume_uses_only_fresh_account_state(
    plugin, kodi, monkeypatch, tmp_path, provider, mode, start, watched,
):
    root = tmp_path / 'client'
    provider.connect(root)
    if mode != 'local-bookmark-only':
        provider.offsets['alice', A] = {'offset': 285 if mode == 'was-watched' else 75}
    plugin.router('action=videothek_videos')
    route, listed, _ = kodi.items[0]
    if mode == 'was-watched':
        assert listed.playcount == 1
        provider.offsets.clear()
    elif mode != 'local-bookmark-only':
        assert listed.resume == (75, 300)

    if mode == 'fresh':
        provider.offsets['alice', A] = {'offset': 90}
    elif mode == 'account-switch':
        provider.connect(root, user='bob')
    elif mode == 'error':
        provider.state.read = 'error'
    elif mode == 'disabled':
        provider.settings['sync_watch_progress'] = 'false'
    elif mode == 'now-watched':
        provider.offsets['alice', A] = {'offset': 285}
    elif mode == 'unknown-duration':
        provider.rows[A]['meta']['duration'] = 0

    playback_samples(plugin, kodi, monkeypatch, (None, 0, 1), [])
    plugin.router(urlsplit(route).query)
    success, resolved = kodi.playback[-1]
    assert success
    # Kodi Nexus/Omega: GetPluginResult uses OverrideInfotag on the source
    # item; without it VideoInfoTag::Merge preserves an unset resume/playcount.
    candidate = vars(resolved).get('resume', (0, 0))
    playcount = vars(resolved).get('playcount')
    if listed.properties.get('OverrideInfotag', '').lower() == 'true':
        assert resolved.title == A and listed.title.startswith(A)
        resume = candidate
    else:
        resume = candidate if candidate[1] > 0 else vars(listed).get('resume', (0, 0))
        if playcount is None:
            playcount = vars(listed).get('playcount')
    # PlayFile handles StartPercent before STARTOFFSET_RESUME (set by the
    # Resume menu), which otherwise takes the tag or falls back to a bookmark.
    properties = {**listed.properties, **resolved.properties}
    actual = float(properties['StartPercent']) * 300 / 100 if 'StartPercent' in properties else (
        resume[0] if resume[1] > 0 else 44
    )
    assert actual == start
    assert resume == ((90, 300) if mode == 'fresh' else (0, 0))
    assert playcount == watched
    assert len(kodi.prompts) == (1 if mode == 'fresh' else 0)
    if mode == 'fresh':
        assert '0:01:30' in kodi.prompts[0][1][0]
    assert not provider.posts()


@pytest.mark.parametrize('mode', ['same-before', 'different-before', 'invalid-sample', 'no-start', 'non-hls', 'bad-id'])
def test_videothek_does_not_upload_unbound_samples(plugin, kodi, monkeypatch, tmp_path, provider, mode):
    provider.connect(tmp_path / 'client')
    path = f'{api.API_BASE}/videos/{A}/playlist'
    lookalike = f'{path}/extra'
    before, after = {
        'same-before': (path, [(path, 299, 0)] * 4),
        'different-before': (lookalike, [(lookalike, 299, 0)] * 4),
        'invalid-sample': (None, [(path, -1, 0), (path, float('inf'), 0), (path, 301, 0)]),
    }.get(mode, (None, []))
    if mode == 'non-hls':
        provider.state.hls = b'<html>not a playlist</html>'
    playback_samples(plugin, kodi, monkeypatch, (before, 290, 0), after)
    plugin.router(f'action=videothek_play&id={1 if mode == "bad-id" else A}')
    assert kodi.playback[-1][0] is (mode not in {'bad-id', 'non-hls'})
    assert not provider.posts()


@pytest.mark.parametrize('phase', ['hls', 'read', 'during-play'])
def test_videothek_account_switch_rejects_stale_session(plugin, kodi, monkeypatch, tmp_path, provider, phase):
    cookie = provider.connect(tmp_path / 'client')
    provider.offsets['alice', A] = {'offset': 75}
    provider.state.hook = lambda at: cookie.write_text('new-account') if at == phase else None
    path = f'{api.API_BASE}/videos/{A}/playlist'
    playback_samples(plugin, kodi, monkeypatch, (None, 0, 1), [(path, 75, 1), (path, 95, 0)])
    if phase == 'during-play':
        monitor = plugin.xbmc.Monitor

        def switched_monitor():
            result = monitor()
            wait = result.waitForAbort

            def switch(seconds):
                cookie.write_text('new-account')
                return wait(seconds)

            result.waitForAbort = switch
            return result

        monkeypatch.setattr(plugin.xbmc, 'Monitor', switched_monitor)
    plugin.router(f'action=videothek_play&id={A}')
    assert kodi.playback[-1][0] is (phase == 'during-play')
    if phase == 'during-play':
        assert kodi.playback[-1][1].resume == (75, 300)
    assert not provider.posts()
    assert not SyncStore(plugin._PROGRESS_SYNC_FILE).pending_uploads('alice')


@pytest.mark.parametrize('logout', [True, False], ids=['logout', 'switch'])
def test_videothek_rechecks_session_after_player_preflight(plugin, kodi, monkeypatch, tmp_path, provider, logout):
    cookie = provider.connect(tmp_path / 'client')
    provider.offsets['alice', A] = {'offset': 75}

    def get_playing_file():
        if logout:
            cookie.unlink()
        else:
            cookie.write_text('bob')
        return f'{api.API_BASE}/videos/{A}/playlist'

    monkeypatch.setattr(plugin.xbmc, 'Monitor', lambda: types.SimpleNamespace(abortRequested=lambda: False))
    monkeypatch.setattr(plugin.xbmc, 'Player', lambda: types.SimpleNamespace(
        isPlayingVideo=lambda: True, getPlayingFile=get_playing_file,
    ))
    plugin.router(f'action=videothek_play&id={A}')
    assert [success for success, _ in kodi.playback] == [False]
    assert not provider.posts()


def test_videothek_failed_write_is_queued_only_for_playing_account(plugin, kodi, monkeypatch, tmp_path, provider):
    root = tmp_path / 'client'
    provider.connect(root)
    provider.state.offline = True
    path = f'{api.API_BASE}/videos/{A}/playlist'
    with monkeypatch.context() as m:
        playback_samples(plugin, kodi, m, (None, 0, 1), [(path, 40.25, 1)])
        plugin.router(f'action=videothek_play&id={A}')
    store = SyncStore(plugin._PROGRESS_SYNC_FILE)
    assert store.pending('alice', A)['offset'] == 40.25
    provider.connect(root, user='bob')
    provider.state.offline = False
    playback_samples(plugin, kodi, monkeypatch, (None, 0, 1), [(path, 22.5, 1)])
    plugin.router(f'action=videothek_play&id={A}')
    assert provider.posts()[-1] == ('bob', 'POST', f'/watched/progress/{A}', {'offset': 23})
    assert store.pending('alice', A)['offset'] == 40.25
    assert not store.pending_uploads('bob')


def test_videothek_listing_discards_late_reads_and_never_uses_episode_number(plugin, kodi, monkeypatch, tmp_path, provider):
    provider.connect(tmp_path / 'client')
    provider.offsets['alice', A] = {'offset': 75}
    reading, release = threading.Event(), threading.Event()

    def block(phase):
        if phase == 'read':
            reading.set()
            release.wait(3)

    provider.state.hook = block
    try:
        assert plugin._listing_account_progress(
            [{'episode': 1}, {'episode': 1, 'id': '1'}, {'id': A.upper()}],
            timeout_seconds=0.1, uuid_only=True,
        ) == {}
        assert reading.is_set() and not release.is_set()
        assert provider.requests == [('alice', 'GET', f'/videos/{A}', None)]
    finally:
        release.set()
