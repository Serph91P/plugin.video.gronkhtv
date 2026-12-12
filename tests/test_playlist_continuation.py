import pytest

from test_videothek import A, B, SERIES, SERIES_B, SEASON, SEASON_B, api, entry, playlist, video

ZELDA_FINAL = 'Ganondorf, das Triforce, die Prinzessin und... ENDE!'


def ordered_page(rows, number, total, per_page=30):
    start = (number - 1) * per_page
    return {'data': rows, 'meta': {'current_page': number, 'last_page': max(1, (total + per_page - 1) // per_page),
                                  'from': start + 1 if rows else None, 'to': start + len(rows) if rows else None,
                                  'per_page': per_page, 'total': total}}


@pytest.mark.parametrize('context', [{}, {'series': SERIES, 'season': SEASON}])
def test_next_in_season_uses_api_order_from_page_30_to_31(monkeypatch, context):
    rows = [video(f'00000000-0000-0000-0000-{i:012}') for i in range(1, 30)] + [video(A), video(B)]
    rows[-1]['title'] = ZELDA_FINAL
    for index, row in enumerate(rows, 1):
        row['meta'].update(position=index, episode=str(100 - index))
        row['meta']['season'] = {'id': SEASON, 'meta': {'playlist_id': SERIES}}
    start = f'/playlists/{SERIES}/seasons/{SEASON}/videos'
    monkeypatch.setattr(api, 'get_json', {
        f'/playlists/{SERIES}': {'data': playlist(SERIES, seasonal=True, official=True)},
        f'/playlists/{SERIES}/seasons': {'data': [{'id': SEASON, 'title': 'Season',
                                                 'meta': {'playlist_id': SERIES, 'is_public': True}}]},
        f'{start}?page=1': ordered_page(rows[:30], 1, 31),
        f'{start}?page=2': ordered_page(rows[30:], 2, 31),
    }.__getitem__)
    detail = api._catalog_video(rows[-2])
    assert api.catalog_successor(A, context, detail) == (
        ZELDA_FINAL, {'action': 'videothek_play', 'id': B, 'series': SERIES, 'season': SEASON},
    )


@pytest.mark.parametrize('failure', [None, 'wrong-video', 'last', 'entry-ambiguous', 'wrong-playlist',
                                    'position-ambiguous', 'page-failed', 'bad-meta', 'missing-row', 'partial-context'])
def test_next_in_flat_playlist_requires_same_entry_and_contiguous_api_pages(monkeypatch, failure):
    earlier = entry(A, video(A), 1)
    current = entry(SEASON, video(A), 2)
    stream = video(B, kind='stream')
    stream.update(title='Archive stream')
    stream['meta']['episode'] = '1135'
    successor = entry(SEASON_B, stream, 3)
    second = ordered_page([successor], 2, 3, 2)
    if failure == 'entry-ambiguous':
        successor['id'] = SEASON
    if failure == 'position-ambiguous':
        successor['position'] = 2
    if failure == 'wrong-playlist':
        successor['playlist_id'] = SERIES
    if failure == 'bad-meta':
        second['meta']['current_page'] = 1
    if failure == 'missing-row':
        second['data'] = []
    base = f'/playlists/{SERIES_B}'
    responses = {
        base: {'data': playlist(SERIES_B)},
        base + '/videos?order=position&dir=asc&page=1': ordered_page([earlier, current], 1, 3, 2),
        base + '/videos?order=position&dir=asc&page=2': second,
    }

    def get(path):
        if failure == 'page-failed' and path.endswith('page=2'):
            raise RuntimeError('page unavailable')
        return responses[path]

    monkeypatch.setattr(api, 'get_json', get)
    context = {'playlist': SERIES_B, 'entry': SEASON_B if failure == 'last' else SEASON}
    if failure == 'partial-context':
        del context['entry']
    result = api.catalog_successor(B if failure in ('wrong-video', 'last') else A, context,
                                   api._catalog_video(video(A)))
    if failure:
        assert result is None
    else:
        assert result == ('Archive stream', {'action': 'play', 'id': B, 'video': 1135,
                                             'playlist': SERIES_B, 'entry': SEASON_B})


@pytest.mark.parametrize('detail_id, official, season_owner', [(B, True, SERIES), (A, False, SERIES), (A, True, SERIES_B)])
def test_contextless_next_never_guesses_canonical_membership(monkeypatch, detail_id, official, season_owner):
    detail = dict(api._catalog_video(video(A)), id=detail_id, next={'id': B, 'title': 'Must not use legacy next'})
    monkeypatch.setattr(api, 'get_json', {
        f'/playlists/{SERIES}': {'data': playlist(SERIES, seasonal=True, official=official)},
        f'/playlists/{SERIES}/seasons': {'data': [{'id': SEASON, 'meta': {'playlist_id': season_owner,
                                                                        'is_public': True}}]},
    }.__getitem__)
    assert api.catalog_successor(A, {}, detail) is None
