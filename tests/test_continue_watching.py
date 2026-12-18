import json
from contextlib import contextmanager
from http.client import IncompleteRead
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest

from test_playlist_continuation import ordered_page
from test_videothek import A, B, SEASON, SERIES, SERIES_B, api, kodi, playlist, plugin, video  # noqa: F401
from account import AuthenticationError, GronkhTVSession, SessionError


HISTORY = '/watched/history?page='
DETAIL = '/videos/'
SEASONS = f'/playlists/{SERIES}/seasons'
SEQUENCE = f'{SEASONS}/{SEASON}/videos?page='


def history_page(rows, page=1, total=None, size=30):
    result = ordered_page(rows, page, len(rows) if total is None else total, size)
    result['links'] = {'next': 'https://unused.invalid/never-follow' if page < result['meta']['last_page'] else None}
    return result


def row(key=A, offset=40, watched=False, kind='letsplay'):
    data = video(key, kind=kind)
    data.update(title=f'Synthetic {key[-4:]}', watch_progress={'offset': offset, 'marked_as_watched': watched})
    data['meta']['duration'] = 300
    return {'id': SERIES_B, 'video': data, 'offset_end': 270}


def test_history_pages_use_fixed_get_paths_provider_order_and_latest_snapshot():
    third = str(UUID(int=3))
    pages = {
        HISTORY + '1': history_page([row(B, kind='stream'), row(A)], total=5, size=2),
        HISTORY + '2': history_page([row(A, 90), row(third, 71)], page=2, total=5, size=2),
    }
    requests = []

    def get(path):
        requests.append(path)
        return pages[path]

    assert hasattr(api, 'catalog_watch_history'), 'missing bounded account history GET adapter'
    videos, more = api.catalog_watch_history(get)
    assert more is True
    assert [(v['id'], v['account_progress']['offset']) for v in videos] == [(B, 40), (A, 40), (third, 71)]
    assert requests == [HISTORY + '1', HISTORY + '2']


@pytest.mark.parametrize('bad', ['repeated-page', 'changed-layout', 'missing-data', 'wrong-more', 'incomplete',
                                 'huge', 'bool-range'])
def test_history_cannot_silently_accept_invalid_paging(bad):
    first = history_page([row(A)], total=2, size=1)
    second = history_page([row(B)], page=2, total=2, size=1)
    if bad == 'repeated-page':
        second = first
    elif bad == 'changed-layout':
        second['meta']['total'] = second['meta']['last_page'] = 3
    elif bad == 'missing-data':
        del first['data']
    elif bad == 'wrong-more':
        first['links']['next'] = None
    elif bad == 'incomplete':
        second['data'] = []
    elif bad == 'bool-range':
        first['meta']['from'] = True
    else:
        first['meta']['per_page'] = 1000000
    assert hasattr(api, 'catalog_watch_history'), 'missing bounded account history GET adapter'
    with pytest.raises(ValueError):
        api.catalog_watch_history({HISTORY + '1': first, HISTORY + '2': second}.__getitem__)


@pytest.fixture
def server(plugin, kodi, monkeypatch, tmp_path):
    cookie = tmp_path / 'fixture-cookie'
    monkeypatch.setattr(plugin, '_ACCOUNT_COOKIE_FILE', str(cookie))
    monkeypatch.setattr(plugin, '_PROGRESS_SYNC_FILE', str(tmp_path / 'progress.sqlite3'))
    cookie.write_text('fixture-account-one')
    properties = {}
    monkeypatch.setattr(plugin.xbmcgui, 'Window', lambda _: SimpleNamespace(
        getProperty=lambda key: properties.get(key, ''), setProperty=properties.__setitem__,
        clearProperty=lambda key: properties.pop(key, None),
    ), raising=False)
    monkeypatch.setattr(plugin._addon, 'getSetting', lambda key: 'false' if key == 'sync_watch_progress' else '')
    monkeypatch.setattr(plugin._addon, 'getLocalizedString', lambda key: 'Next episode: {title}' if key == 30327 else str(key))
    monkeypatch.setattr(plugin.inputstreamhelper, 'Helper', lambda _: SimpleNamespace(
        check_inputstream=lambda: True, inputstream_addon='inputstream.adaptive'))
    monkeypatch.setattr(plugin, 'get_resume_record', lambda *a, **k: pytest.fail('must not read local progress'))
    monkeypatch.setattr(plugin, 'monitor_playback', lambda *a, **k: None)
    monkeypatch.setattr(plugin, 'watch_end', lambda *a: None)
    monkeypatch.setattr(api, 'get_json', lambda path: pytest.fail(f'unbound read: {path}'))
    calls = []
    commands = []
    messages = []
    monkeypatch.setattr(plugin.xbmc, 'executebuiltin', commands.append)
    monkeypatch.setattr(plugin.xbmc, 'log', lambda message, *_: messages.append(message))
    state = SimpleNamespace(cookie=cookie, calls=calls, commands=commands, messages=messages,
                            responses={}, hook=lambda path: None, user=None, timeouts=[])

    class Session:
        def __init__(self, path):
            self.user = Path(path).read_text()

        def current_user(self, timeout=None):
            calls.append('/users/self')
            state.hook('/users/self')
            return {'id': state.user or self.user}

        def request_json(self, path, method='GET', timeout=None):
            assert method == 'GET'
            assert timeout is not None
            calls.append(path)
            state.timeouts.append(timeout)
            result = state.responses[path]
            state.hook(path)
            if isinstance(result, Exception):
                raise result
            return result

        def request_headers(self, _url):
            return {'Cookie': 'synthetic-cookie=fixture'}

        def request_bytes(self, path):
            calls.append(path)
            state.hook(path)
            return b'#EXTM3U\n'

    monkeypatch.setattr(plugin, 'GronkhTVSession', Session)
    return state


def browse(plugin, kodi):
    plugin.router('')
    folder = [(url, item, folder) for url, item, folder in kodi.items if 'action=continue_watching' in url]
    assert len(folder) == 1, 'Continue Watching must be present in the real main menu'
    [(url, item, is_folder)] = folder
    assert item.label == '30323' and is_folder
    kodi.items.clear()
    plugin.router(urlsplit(url).query)
    assert kodi.ended[-1]['cacheToDisc'] is False


@pytest.mark.parametrize('outcome', ['slow-success', 'timeout', 'account-changed'])
def test_history_socket_timeout_is_bounded_and_specific_to_history(plugin, kodi, server, monkeypatch, outcome):
    # Keep real session parsing and error translation. Replace only the opener:
    # these response delays are compared against the actual socket timeout without sleeping.
    calls = []
    first, second = HISTORY + '1', HISTORY + '2'
    pages = {
        first: history_page([row(A)], total=3, size=1),
        second: history_page([row(B)], page=2, total=3, size=1),
    }

    @contextmanager
    def open_response(request, timeout):
        url = urlsplit(request.full_url)
        path = url.path.removeprefix('/v3') + (f'?{url.query}' if url.query else '')
        assert request.get_method() == 'GET'
        calls.append((path, timeout))
        if path == '/users/self':
            payload = {'data': {'id': 'fixture-account-one'}}
        else:
            payload = pages[path]
            delay = 7 if outcome == 'timeout' and path == second else 3
            if delay > timeout:
                raise TimeoutError('fixture response exceeded socket timeout')
            if outcome == 'account-changed' and path == second:
                server.cookie.write_text('fixture-account-two')
        yield SimpleNamespace(status=200, read=lambda: json.dumps(payload).encode())

    opener = SimpleNamespace(open=open_response)
    monkeypatch.setattr(plugin, 'GronkhTVSession', lambda path: GronkhTVSession(path, opener=opener))
    browse(plugin, kodi)

    expected_calls = [('/users/self', 2), (first, 6), (second, 6)]
    assert kodi.ended[-1]['succeeded'] is (outcome == 'slow-success')
    if outcome == 'slow-success':
        expected_calls.append(('/users/self', 2))
        assert [parse_qs(urlsplit(url).query)['id'] for url, _, _ in kodi.items] == [[A], [B]]
        assert [notice[1] for notice in kodi.notifications] == ['30325']  # existing two-page cap
    else:
        assert not kodi.items
        assert [notice[1] for notice in kodi.notifications] == ['30309' if outcome == 'timeout' else '30310']
    assert not kodi.playback and not server.commands
    assert calls == expected_calls


@pytest.mark.parametrize('major, kind', [('20', 'stream'), ('21', 'stream'), ('20', 'letsplay'), ('21', 'letsplay')])
def test_menu_displays_snapshot_and_click_uses_fresh_offset(plugin, kodi, server, monkeypatch, major, kind):
    monkeypatch.setattr(plugin.xbmc, 'getInfoLabel', lambda label: major + '.0')
    watched = row(A, 40, kind=kind)
    server.responses[HISTORY + '1'] = history_page([watched])
    server.responses[DETAIL + A] = {'data': row(A, 103, kind=kind)['video']}
    browse(plugin, kodi)
    [(url, item, folder)] = kodi.items
    assert not folder and item.properties['IsPlayable'] == 'false'
    assert item.resume == ((0, 300) if major == '20' else (40, 300))
    if major == '20':
        assert item.properties['WatchedProgress'] == '13'
    assert not kodi.playback and not server.commands
    assert server.calls == ['/users/self', HISTORY + '1', '/users/self']
    assert 'fixture-account' not in url and 'synthetic-cookie' not in url

    # GUI activation of the non-playable row goes through the normal PlayMedia bridge.
    monkeypatch.setattr(plugin, '_HANDLE', -1)
    plugin.router(urlsplit(url).query)
    [command] = server.commands
    assert command == f'PlayMedia({url},noresume)'
    monkeypatch.setattr(plugin, '_HANDLE', 1)
    plugin.router(urlsplit(url).query)
    [(ok, item)] = kodi.playback
    assert ok and item.path == api.API_BASE + DETAIL + A + '/playlist'
    assert item.resume == (103, 300) and '0:01:43' in kodi.prompts[0][1][0]
    assert 'fixture-account' not in repr(server.messages)


@pytest.mark.parametrize('mode, message, passed', [
    ('logged-out', '30310', False), ('empty', '30324', True), ('failure', '30309', False),
    ('no-progress', '30326', True), ('invalid-progress', '30326', True), ('overflow-progress', '30326', True),
    ('truncated', '30325', True),
])
def test_empty_and_unusable_history_are_not_request_errors(plugin, kodi, server, mode, message, passed):
    data = row()
    if mode == 'logged-out':
        server.cookie.unlink()
    elif mode == 'empty':
        server.responses[HISTORY + '1'] = history_page([])
    elif mode == 'failure':
        server.responses[HISTORY + '1'] = SessionError('fixture failure')
    elif mode == 'no-progress':
        del data['video']['watch_progress']
        server.responses[HISTORY + '1'] = history_page([data])
    elif mode in ('invalid-progress', 'overflow-progress'):
        data['video']['watch_progress']['offset'] = True if mode == 'invalid-progress' else 10**400
        invalid_id = row('not-a-uuid')
        server.responses[HISTORY + '1'] = history_page([data, invalid_id])
    else:
        server.responses[HISTORY + '1'] = history_page([data], total=3, size=1)
        server.responses[HISTORY + '2'] = history_page([data], page=2, total=3, size=1)
    browse(plugin, kodi)
    assert kodi.ended[-1]['succeeded'] is passed
    assert kodi.notifications[-1][1] == message
    assert bool(kodi.items) == (mode == 'truncated')
    assert not kodi.playback and not server.commands


@pytest.mark.parametrize('phase', ['first-user', 'history', 'last-user', 'remote-user', 'item'])
def test_account_change_drops_entire_directory_before_emission(plugin, kodi, server, monkeypatch, phase):
    server.responses[HISTORY + '1'] = history_page([row(A)])

    def hook(path):
        if phase == 'first-user' and path == '/users/self' or phase == 'history' and path == HISTORY + '1':
            server.cookie.write_text('fixture-account-two')
        if path == '/users/self' and HISTORY + '1' in server.calls:
            if phase == 'last-user':
                server.cookie.write_text('fixture-account-two')
            elif phase == 'remote-user':
                server.user = 'fixture-account-two'

    server.hook = hook
    if phase == 'item':
        make_item = plugin.xbmcgui.ListItem

        def item(*args, **kwargs):
            if kwargs.get('label', '').startswith('Synthetic'):
                server.cookie.write_text('fixture-account-two')
            return make_item(*args, **kwargs)

        monkeypatch.setattr(plugin.xbmcgui, 'ListItem', item)
    browse(plugin, kodi)
    assert not kodi.items and kodi.ended[-1]['succeeded'] is False
    assert kodi.notifications[-1][1] == '30310'
    if phase == 'first-user':
        assert server.calls == ['/users/self']


@pytest.mark.parametrize('phase', ['before', 'detail', 'hls', 'prompt', 'remote-user'])
def test_selection_cannot_play_with_changed_account(plugin, kodi, server, phase):
    server.responses[HISTORY + '1'] = history_page([row(A)])
    server.responses[DETAIL + A] = {'data': row(A, 103)['video']}
    browse(plugin, kodi)
    [(url, _, _)] = kodi.items
    if phase == 'before':
        server.cookie.write_text('fixture-account-two')
    elif phase == 'remote-user':
        server.user = 'fixture-account-two'
    elif phase == 'prompt':
        kodi.on_select = lambda: server.cookie.write_text('fixture-account-two')
    else:
        def hook(path):
            if path == DETAIL + A + ('/playlist' if phase == 'hls' else ''):
                server.cookie.write_text('fixture-account-two')
        server.hook = hook
    plugin.router(urlsplit(url).query)
    assert [ok for ok, _ in kodi.playback] == [False]
    assert kodi.notifications[-1][1] == '30310'
    if phase in ('before', 'remote-user'):
        assert DETAIL + A not in server.calls


@pytest.mark.parametrize('tail', ['id=invalid', 'after=', f'after={A}', 'selection=invalid'])
def test_ambiguous_or_malformed_selection_does_not_read_video(plugin, kodi, server, tail):
    server.responses[HISTORY + '1'] = history_page([row(A)])
    browse(plugin, kodi)
    [(url, _, _)] = kodi.items
    plugin.router(urlsplit(url).query + '&' + tail)
    assert [ok for ok, _ in kodi.playback] == [False]
    assert DETAIL + A not in server.calls


def proof(server):
    current, following = row(A, 292, True)['video'], row(B, 0)['video']
    current['meta']['position'] = 1
    following['meta'].update(season=current['meta']['season'], position=2)
    following['title'] = 'Synthetic next'
    following['watch_progress'] = None
    server.responses.update({
        HISTORY + '1': history_page([{'video': current, 'offset_end': 300}]),
        DETAIL + A: {'data': current}, DETAIL + B: {'data': following},
        f'/playlists/{SERIES}': {'data': playlist(SERIES, seasonal=True, official=True)},
        SEASONS: {'data': [{'id': SEASON, 'meta': {'playlist_id': SERIES, 'is_public': True}}]},
        SEQUENCE + '1': ordered_page([current, following], 1, 2),
    })
    return current, following


@pytest.mark.parametrize('successor', [False, True])
def test_truncated_detail_response_fails_playback_resolution(plugin, kodi, server, successor):
    if successor:
        proof(server)
    else:
        server.responses[HISTORY + '1'] = history_page([row(A)])
    browse(plugin, kodi)
    [(url, _, _)] = kodi.items
    server.responses[DETAIL + (B if successor else A)] = IncompleteRead(b'{', 80)

    plugin.router(urlsplit(url).query)

    assert [ok for ok, _ in kodi.playback] == [False]
    assert kodi.notifications[-1][1] == '30309'
    assert not kodi.prompts and not any(path.endswith('/playlist') for path in server.calls)


@pytest.mark.parametrize('route', ['continue_play', 'videothek_play'])
def test_truncated_season_after_natural_end_does_not_fail_completed_playback(plugin, kodi, server, monkeypatch, route):
    proof(server)
    if route == 'continue_play':
        browse(plugin, kodi)
        [(url, _, _)] = kodi.items
        query = urlsplit(url).query
    else:
        query = f'action=videothek_play&id={A}&series={SERIES}&season={SEASON}'
        request_json = plugin.GronkhTVSession.request_json
        monkeypatch.setattr(plugin.GronkhTVSession, 'request_json',
                            lambda self, path, **kwargs: request_json(self, path, timeout=2))
    monkeypatch.setattr(plugin.xbmc, 'Monitor', lambda: SimpleNamespace())
    monkeypatch.setattr(plugin, 'watch_end', lambda *_: SimpleNamespace(
        wait=lambda _: True, ready=lambda _: True,
    ))
    reads = []

    def truncated_season(path):
        assert path == SEQUENCE + '1'
        reads.append([ok for ok, _ in kodi.playback])
        raise IncompleteRead(b'{', 80)

    monkeypatch.setattr(api, 'get_json', truncated_season)
    plugin.router(query)

    assert reads == [[True]]
    assert [ok for ok, _ in kodi.playback] == [True]
    assert not kodi.prompts and not kodi.notifications and not server.commands


@pytest.mark.parametrize('fault', ['truncated', 'account-changed', 'auth'])
def test_optional_proof_transport_failure_only_hides_unproved_successor(plugin, kodi, server, fault):
    current, _ = proof(server)
    server.responses[HISTORY + '1'] = history_page([row(B, 77), {'video': current}])
    server.responses[SEQUENCE + '1'] = (AuthenticationError('fixture auth failure') if fault == 'auth'
                                       else IncompleteRead(b'{', 80))
    if fault == 'account-changed':
        server.hook = lambda path: server.cookie.write_text('fixture-account-two') if path == SEQUENCE + '1' else None

    browse(plugin, kodi)

    assert not kodi.playback and not server.commands
    assert kodi.ended[-1]['succeeded'] is (fault == 'truncated')
    if fault == 'truncated':
        [(url, item, _)] = kodi.items
        params = parse_qs(urlsplit(url).query)
        assert params['id'] == [B] and 'after' not in params
        assert item.label == row(B)['video']['title']
    else:
        assert not kodi.items
        assert kodi.notifications[-1][1] == '30310'


def test_optional_successor_proof_cannot_scan_unbounded_season(plugin, kodi, server):
    current, _ = proof(server)
    for number in range(1, 21):
        candidate = row(str(UUID(int=number)))['video']
        candidate['meta']['position'] = number
        server.responses[SEQUENCE + str(number)] = ordered_page([candidate], number, 20, 1)
    browse(plugin, kodi)
    expected = [DETAIL + A, f'/playlists/{SERIES}', SEASONS] + [SEQUENCE + str(n) for n in range(1, 10)]
    assert server.calls == ['/users/self', HISTORY + '1', *expected, '/users/self']
    assert len(server.timeouts[1:]) == 12 and all(0 < timeout <= 2 for timeout in server.timeouts[1:])
    assert not kodi.items and kodi.notifications[-1][1] == '30325'


@pytest.mark.parametrize('change', [None, 'source-reset', 'changed-order', 'already-watched', 'account-changed', 'auth'])
def test_next_offer_is_explicit_and_proof_is_rechecked_on_selection(plugin, kodi, server, change):
    current, following = proof(server)
    browse(plugin, kodi)
    [(url, item, folder)] = kodi.items
    assert parse_qs(urlsplit(url).query)['id'] == [B]
    assert not folder and 'Synthetic next' in item.label
    assert not kodi.playback and not server.commands
    if change == 'source-reset':
        server.responses[DETAIL + A] = {'data': dict(current, watch_progress={'offset': 28, 'marked_as_watched': False})}
    elif change == 'changed-order':
        server.responses[SEQUENCE + '1'] = ordered_page([current], 1, 1)
    elif change == 'already-watched':
        following['watch_progress'] = {'offset': 295, 'marked_as_watched': True}
    elif change == 'auth':
        server.responses[SEQUENCE + '1'] = AuthenticationError('fixture auth failure')
    elif change == 'account-changed':
        def during_sequence(path):
            if path == SEQUENCE + '1':
                server.cookie.write_text('fixture-account-two')
        server.hook = during_sequence
    plugin.router(urlsplit(url).query)
    [(ok, playable)] = kodi.playback
    assert ok == (change is None)
    assert bool(playable.path.endswith(B + '/playlist')) == ok
    assert not kodi.prompts and not server.commands
    if change in ('account-changed', 'auth'):
        assert kodi.notifications[-1][1] == '30310'


@pytest.mark.parametrize('fault', ['flat-without-entry', 'detail-wrong-id', 'detail-wrong-season', 'unofficial',
                                  'wrong-season-owner', 'partial-seasons', 'wrong-ordered-context',
                                  'missing-source', 'duplicate-source', 'last', 'account'])
def test_no_offer_without_complete_provider_proof(plugin, kodi, server, fault):
    current, following = proof(server)
    if fault == 'flat-without-entry':
        del current['meta']['season']
        current['saved_to_playlists'] = [SERIES]
    elif fault == 'detail-wrong-id':
        server.responses[DETAIL + A] = {'data': following}
    elif fault == 'detail-wrong-season':
        server.responses[DETAIL + B] = {'data': dict(following, meta=video(B)['meta'])}
    elif fault == 'unofficial':
        server.responses[f'/playlists/{SERIES}'] = {'data': playlist(SERIES, seasonal=True)}
    elif fault == 'wrong-season-owner':
        server.responses[SEASONS]['data'][0]['meta']['playlist_id'] = SERIES_B
    elif fault == 'partial-seasons':
        seasons = server.responses[SEASONS]['data']
        server.responses[SEASONS] = ordered_page(seasons, 1, 2, per_page=1)
    elif fault == 'wrong-ordered-context':
        wrong = dict(following, meta=dict(following['meta'], season=video(B)['meta']['season']))
        server.responses[SEQUENCE + '1'] = ordered_page([current, wrong], 1, 2)
    elif fault == 'missing-source':
        server.responses[SEQUENCE + '1'] = ordered_page([following], 1, 1)
    elif fault == 'duplicate-source':
        server.responses[SEQUENCE + '1'] = ordered_page([current, following, dict(current, meta=dict(current['meta'], position=3))], 1, 3)
    elif fault == 'last':
        server.responses[SEQUENCE + '1'] = ordered_page([current], 1, 1)
    else:
        server.hook = lambda path: server.cookie.write_text('fixture-account-two') if path == DETAIL + B else None
    browse(plugin, kodi)
    assert not kodi.items and not kodi.playback and not server.commands
    assert kodi.ended[-1]['succeeded'] is (fault != 'account')
    if fault == 'flat-without-entry':
        assert not any(path.startswith('/playlists/') for path in server.calls)
