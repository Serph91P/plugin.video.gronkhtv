import json
import math
from datetime import datetime, timezone
from hashlib import sha256
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlencode, urlsplit
from urllib.request import Request, urlopen
from uuid import UUID

from account import AuthenticationError
from account.progress import ProgressProtocolError, parse_remote_progress

API_BASE = "https://backend.gronkh.tv/v3"
_TIMEOUT = 10
_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
_MAX_URL_DECODE_ROUNDS = 4
_MAX_CHAPTER_ROUTE_OFFSET = 31536000
_CATALOG_PAGE_SIZE = 20
_CATALOG_REQUEST_BUDGET = 5
_RECENT_SEARCH_PAGES = 5
_RECENT_FLAT_PAGES = 20
_HISTORY_PAGES = 2
_HISTORY_MAX_PAGE_SIZE = 100
OFFICIAL_VIEWS_CURSOR = "official-views:"
DEFAULT_HEADERS = {
    "User-Agent": _UA,
    "Accept": "application/json",
}
_account_session = None


def configure_account_session(session):
    global _account_session
    _account_session = session


def get_json(path, method="GET", payload=None):
    path = _relative_api_path(path)
    if _account_session is not None:
        try:
            return _account_session.request_json(path, method=method, payload=payload)
        except AuthenticationError:
            pass

    url = _make_url(path)
    data = None
    headers = dict(DEFAULT_HEADERS)

    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    request = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(request, timeout=_TIMEOUT) as response:
            content = response.read().decode("utf-8")
    except (HTTPError, URLError, TimeoutError) as exc:
        raise RuntimeError(f"GronkhTV API request failed for {url}: {exc}") from exc

    try:
        return json.loads(content)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"GronkhTV API returned invalid JSON for {url}") from exc


def post_json(path, payload):
    return get_json(path, method="POST", payload=payload)


def unwrap_data(payload):
    if isinstance(payload, dict) and "data" in payload:
        return payload["data"]
    return payload


def normalize_video(video):
    if not isinstance(video, dict):
        video = {}

    meta = _mapping(video.get("meta"))
    urls = _mapping(video.get("urls"))

    raw_duration = meta.get("duration")
    duration = 0 if isinstance(raw_duration, bool) else _as_int(raw_duration, 0)
    normalized = {
        "id": video.get("id"),
        "episode": _episode_number(video, meta),
        "title": _text(video.get("title")),
        "created_at": _text(video.get("created_at")),
        "video_length": duration,
        "source_length": duration,
        "source_width": _as_int(meta.get("width"), 0),
        "source_height": _as_int(meta.get("height"), 0),
        "source_fps": _as_int(meta.get("fps"), 0),
        "views": _as_int(video.get("views"), 0),
        "preview_url": _text(urls.get("thumbnail")),
        "playlist_url": _text(urls.get("playlist")),
        "tags": _rows(video.get("tags")),
        "chapters": [],
        "previous": _normalize_related_video(video.get("previous")),
        "next": _normalize_related_video(video.get("next")),
    }
    for row in _rows(video.get("chapters")):
        chapter = normalize_chapter(row)
        if chapter is not None:
            normalized["chapters"].append(chapter)
    progress = _normalize_watch_progress(video.get("watch_progress"))
    if progress is not None:
        normalized["watch_progress"] = progress
    return normalized


def non_negative_seconds(value, name):
    if isinstance(value, bool):
        raise ValueError(f"{name} must be finite non-negative seconds")
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must be finite non-negative seconds") from exc
    if not math.isfinite(parsed) or not 0 <= parsed <= _MAX_CHAPTER_ROUTE_OFFSET:
        raise ValueError(f"{name} must be finite non-negative seconds")
    return parsed


def normalize_chapter(chapter):
    if not isinstance(chapter, dict):
        chapter = {}

    category = _normalize_category(chapter.get("category") or chapter.get("game"))
    title = _text(chapter.get("title")) or category["title"] or "Unbenanntes Kapitel"
    try:
        offset = non_negative_seconds(chapter.get("start_offset", chapter.get("offset", 0)), "chapter offset")
    except ValueError:
        return None
    return {
        "title": title,
        "offset": int(offset),
        "category": category,
        "game": _category_to_legacy_game(category),
    }


def video_by_episode(episode):
    episode = _positive_int(episode, "episode")
    video = normalize_video(unwrap_data(get_json(f"/videos/episode/{episode}")))
    if video["episode"] != episode:
        raise ValueError("GronkhTV returned an invalid stream episode")
    return video


def playlist_url_for_video(video):
    normalized = normalize_video(video)
    if normalized["playlist_url"]:
        return _v3_url(normalized["playlist_url"])
    video_id = normalized.get("id")
    if not video_id:
        return ""
    try:
        video_id = str(UUID(str(video_id)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError("Playlist URL must use the GronkhTV v3 origin") from exc
    return f"{API_BASE}/videos/{video_id}/playlist"


def playlist_url_for_episode(episode):
    return playlist_url_for_video(video_by_episode(episode))


def discovery(kind):
    return _stream_rows(get_json(f"/videos/discovery/{kind}"))


def search_videos(query=None, page=None):
    payload = _search_payload(query=query, page=page)
    return _stream_rows(post_json("/videos/search", payload), page)


def search_categories(query=None, page=None):
    payload = _search_payload(query=query, page=page)
    response = post_json("/categories/search", payload)
    return _PagedRows((_normalize_category(row) for row in _rows(unwrap_data(response))),
                      _next_page(response, page or 1) is not None)


def category_videos(slug, page=None):
    path = f"/categories/{slug}/videos"
    if page is not None:
        path = f"{path}?{urlencode({'page': page})}"
    return _stream_rows(get_json(path), page)


class _PagedRows(list):
    """Keep server paging independent of the number of usable rows."""

    def __init__(self, videos, has_more):
        super().__init__(videos)
        self.has_more = has_more


def _stream_rows(payload, page=None):
    videos = (normalize_video(row) for row in _rows(unwrap_data(payload)))
    meta = _mapping(_mapping(payload).get("meta"))
    has_more = _next_page(payload, page) is not None if page and "last_page" in meta else None
    return _PagedRows((video for video in videos if video["episode"] is not None), has_more)


def _rows(value):
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _text(value):
    return value if isinstance(value, str) else ""


def _episode_number(video, meta):
    if meta.get("type", "stream") != "stream":
        return None
    for value in (meta.get("episode"), video.get("episode")):
        try:
            return _positive_int(value, "episode")
        except ValueError:
            continue
    return None


def live_streams():
    return [
        normalize_live_stream(stream)
        for stream in unwrap_data(get_json("/promoted/streams")) or []
    ]


def _uuid(value):
    canonical = str(UUID(str(value)))
    if not isinstance(value, str) or value.lower() != canonical:
        raise ValueError("GronkhTV requires a video or series UUID")
    return canonical


def _optional_uuid(value):
    try:
        return _uuid(value)
    except ValueError:
        return None


def _catalog_video(row, *, streams=False):
    meta = _mapping(row.get("meta"))
    video_id = _optional_uuid(row.get("id"))
    kind = meta.get("type")
    if not video_id or (kind != "letsplay" and not (streams and kind == "stream")):
        return None
    video = normalize_video(row)
    if kind == "stream" and video["episode"] is None:
        return None
    video["id"] = video_id
    season = _mapping(meta.get("season"))
    video["series_id"] = _optional_uuid(_mapping(season.get("meta")).get("playlist_id"))
    video["season_id"] = _optional_uuid(season.get("id"))
    video["series_title"] = _text(season.get("title"))
    video["description"] = _text(row.get("description"))
    return video


def _next_page(response, page):
    meta = _mapping(_mapping(response).get("meta"))
    current = _as_int(meta.get("current_page"), 0)
    last = _as_int(meta.get("last_page"), 0)
    return current + 1 if current == page and current < last else None


def catalog_videos(page=1, query=None, tag=None, order="relevancy", series=None, season=None, cursor=None):
    page = _positive_int(page, "page")
    if tag is not None:
        tag = _positive_int(tag, "tag")
    if order not in ("relevancy", "views"):
        raise ValueError("Unsupported catalog order")
    if series or season:
        series, season = _uuid(series), _uuid(season)
        response = get_json(f"/playlists/{series}/seasons/{season}/videos?page={page}")
        return list(_catalog_matches(response, tag)), _next_page(response, page)

    payload = _search_payload(query=query)
    payload.update(order=order, dir="desc")
    if tag is not None:
        payload["tags"] = [str(tag)]
    context = sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]
    seen = set()
    if cursor:
        key, _, ids = cursor.partition(":")
        if key != context:
            raise ValueError("Video catalog cursor belongs to a different search")
        if ids:
            seen.update(_uuid(value) for value in ids.split(","))

    def continuation():
        return {"page": page, "cursor": context + ":" + ",".join(sorted(seen))}

    videos = []
    for _ in range(_CATALOG_REQUEST_BUDGET):
        response = post_json("/videos/search", dict(payload, page=page))
        for video in _catalog_matches(response, tag):
            if video["id"] in seen:
                continue
            if len(videos) == _CATALOG_PAGE_SIZE:
                # Resume this raw page; IDs already displayed are skipped on re-fetch.
                return videos, continuation()
            seen.add(video["id"])
            videos.append(video)
        page = _next_page(response, page)
        if page is None:
            return videos, None
        if len(videos) == _CATALOG_PAGE_SIZE:
            break
    return videos, continuation()


def _catalog_matches(response, tag):
    for row in _rows(unwrap_data(response)):
        # The search API also returns unrelated rows when tags are supplied.
        if tag is not None and not any(type(t.get("tag_id")) is int and t["tag_id"] == tag
                                       for t in _rows(row.get("tags"))):
            continue
        video = _catalog_video(row)
        if video:
            yield video


def catalog_official_views(page=1, cursor=None):
    """Rank episodes from the official website's Let's Plays collection."""
    page = _positive_int(page, "page")
    deadline = monotonic() + 8
    requests_left = 12  # The current public collection takes seven requests.

    def fetch(request, *args):
        nonlocal requests_left
        if not requests_left or monotonic() >= deadline:
            raise RuntimeError("Official Let's Plays catalog exceeded its loading budget")
        requests_left -= 1
        response = request(*args)
        if not isinstance(response, dict) or not isinstance(response.get("data"), list):
            raise ValueError("Invalid official Let's Plays response")
        return response

    def pages(request, arguments):
        number = 1
        while number:
            response = fetch(request, *arguments(number))
            meta = _mapping(response.get("meta"))
            if meta.get("current_page") != number or _as_int(meta.get("last_page"), 0) < number:
                raise ValueError("Invalid official Let's Plays pagination")
            yield from _rows(response["data"])
            number = _next_page(response, number)

    videos = {}
    playlists = pages(post_json, lambda n: ("/playlists/search", {"letsplays": True, "page": n}))
    for row in playlists:
        series = _optional_uuid(row.get("id"))
        if not (series and _public_playlist(row) and row["is_season_mode"] and row.get("is_official") is True):
            continue
        seasons = fetch(get_json, f"/playlists/{series}/seasons")
        for season_row in _rows(seasons["data"]):
            season = _optional_uuid(season_row.get("id"))
            meta = _mapping(season_row.get("meta"))
            if not (season and meta.get("is_public") is True and _optional_uuid(meta.get("playlist_id")) == series):
                continue
            path = f"/playlists/{series}/seasons/{season}/videos"
            for entry in pages(get_json, lambda n: (f"{path}?page={n}",)):
                video = _catalog_video(entry)
                if video and type(entry.get("views")) is int and video["views"] >= 0:
                    video.update(series_id=series, season_id=season)
                    previous = videos.setdefault(video["id"], video)
                    if video["views"] > previous["views"]:
                        videos[video["id"]] = video

    ranked = sorted(videos.values(), key=lambda row: (-row["views"], row["id"]))
    # Refetch bounded public data rather than persisting account-derived rows.
    # If the ordered IDs change, an old cursor must not skip or duplicate rows.
    fingerprint = sha256(",".join(row["id"] for row in ranked).encode()).hexdigest()[:16]
    if page > 1 and cursor != f"{OFFICIAL_VIEWS_CURSOR}{page}:{fingerprint}":
        return None, None  # The directory offers a restart at the new ranking.
    start = (page - 1) * _CATALOG_PAGE_SIZE
    stop = start + _CATALOG_PAGE_SIZE
    more = None
    if stop < len(ranked):
        more = {"page": page + 1, "cursor": f"{OFFICIAL_VIEWS_CURSOR}{page + 1}:{fingerprint}"}
    return ranked[start:stop], more


def catalog_series(page):
    page = _positive_int(page, "page")
    response = get_json(f"/playlists?page={page}")
    try:
        raw, last, _ = _ordered_page(response, page, None)
        complete = page == last == 1 and all(isinstance(row, dict) for row in raw)
    except ValueError:
        complete = False
    series = {}
    for row in _rows(unwrap_data(response)):
        series_id = _optional_uuid(row.get("id"))
        title = _text(row.get("title"))
        if (type(row.get("access_type")) is not int or any(type(row.get(key)) is not bool for key in
                ("is_watch_later", "is_season_mode", "is_official"))):
            complete = False
        if not (_public_playlist(row) and row["is_season_mode"] and row.get("is_official") is True):
            continue
        category = _normalize_category(row.get("category"))
        count = _mapping(row.get("meta")).get("season_count")
        slug = _text(category["slug"])
        if (type(count) is not int or count < 0
                or count and (not slug or not series_id or not title or series_id in series)):
            complete = False
        if not series_id or not title or _as_int(count, 0) <= 0:
            continue
        series.setdefault(series_id, {
            "id": series_id, "title": title, "game": category["title"], "slug": slug, "season_count": count,
        })
    return list(series.values()), _next_page(response, page), complete


def _public_playlist(row):
    return (type(row.get("access_type")) is int and row["access_type"] == 0
            and row.get("is_watch_later") is False and type(row.get("is_season_mode")) is bool)


def _public_playlists(rows):
    playlists = {}
    for row in _rows(rows):
        if _public_playlist(row) and _text(row.get("title")) and (playlist := _optional_uuid(row.get("id"))):
            playlists.setdefault(playlist, (row["title"], row["is_season_mode"]))
    return playlists


def catalog_playlists(page):
    page = _positive_int(page, "page")
    response = get_json(f"/playlists?page={page}")
    return _public_playlists(unwrap_data(response)), _next_page(response, page)


def catalog_playlist(playlist, *, get=None):
    playlist = _uuid(playlist)
    row = _mapping(unwrap_data((get or get_json)(f"/playlists/{playlist}")))
    if _optional_uuid(row.get("id")) != playlist or not _public_playlist(row):
        raise ValueError("GronkhTV did not return the requested public playlist")
    return row


def _flat_playlist_path(playlist, page):
    return f"/playlists/{_uuid(playlist)}/videos?order=position&dir=asc&page={page}"


def _flat_playlist_video(row, playlist):
    entry = _optional_uuid(row.get("id"))
    video = _catalog_video(_mapping(row.get("video")), streams=True)
    if entry and video and _optional_uuid(row.get("playlist_id")) == playlist:
        return dict(video, entry=entry)
    return None


def catalog_playlist_videos(playlist, page=1):
    playlist, page = _uuid(playlist), _positive_int(page, "page")
    response = get_json(_flat_playlist_path(playlist, page))
    return [video for row in _rows(unwrap_data(response))
            if (video := _flat_playlist_video(row, playlist))], _next_page(response, page)


def _recent_series_link(row, video):
    season = _mapping(row.get("meta")).get("season")
    if not season:
        return None
    if _mapping(_mapping(season).get("meta")).get("is_public") is True:
        return video["series_id"], video["season_id"]
    return None, None  # Explicit but unverified series evidence is not a flat fallback.


def _recent_flat_links(playlists, candidates):
    series_links, flat_links = {}, {}
    requests_left = _RECENT_FLAT_PAGES
    for playlist, (_, seasonal) in playlists.items():
        if seasonal:
            continue
        page = last = 1
        layout = None
        seen_entries = set()
        while page <= last:
            if not requests_left:
                # A partial scan cannot establish that a flat membership is unique.
                return {}, {}
            requests_left -= 1
            rows, last, layout = _ordered_page(get_json(_flat_playlist_path(playlist, page)), page, layout)
            for entry in _rows(rows):
                if entry_id := _optional_uuid(entry.get("id")):
                    if entry_id in seen_entries:
                        return {}, {}  # Repeated entries can hide unseen memberships.
                    seen_entries.add(entry_id)
                row = _mapping(entry.get("video"))
                video_id = _optional_uuid(row.get("id"))
                if video_id not in candidates or _mapping(row.get("meta")).get("type") != "letsplay":
                    continue
                if video := _flat_playlist_video(entry, playlist):
                    flat_links.setdefault(video_id, set()).add((playlist, video["entry"]))
                    if (link := _recent_series_link(row, video)) is not None:
                        series_links.setdefault(video_id, set()).add(link)
            page += 1
    return series_links, flat_links


def catalog_recent_uploads():
    """Group a bounded upload search by verified public catalogue identities."""
    payload = dict(_search_payload(), order="uploaded", dir="desc")
    uploads, series_links = {}, {}
    for page in range(1, _RECENT_SEARCH_PAGES + 1):
        response = post_json("/videos/search", dict(payload, page=page))
        rows = _mapping(response).get("data")
        meta = _mapping(_mapping(response).get("meta"))
        if not isinstance(rows, list) or meta.get("current_page") != page or _as_int(meta.get("last_page"), 0) < page:
            raise ValueError("Invalid upload search page")
        for row in _rows(rows):
            video = _catalog_video(row)
            if not video:
                continue
            video_id = video["id"]
            if (link := _recent_series_link(row, video)) is not None:
                series_links.setdefault(video_id, set()).add(link)
            try:
                uploaded = datetime.fromisoformat(video["created_at"].replace("Z", "+00:00"))
                if uploaded.tzinfo is None:
                    continue
                uploaded = uploaded.astimezone(timezone.utc)
            except (ValueError, OverflowError):
                continue
            if video_id not in uploads or uploaded > uploads[video_id][0]:
                uploads[video_id] = (uploaded, video)
        if _next_page(response, page) is None:
            break
    if not uploads:
        return {}

    rows, last, _ = _ordered_page(get_json("/playlists?page=1"), 1, None)
    playlists = _public_playlists(rows)
    candidates = uploads.keys() - series_links.keys()
    flat_links = {}
    if candidates and last == 1:
        embedded_series, flat_links = _recent_flat_links(playlists, candidates)
        series_links.update(embedded_series)

    groups = {}
    for uploaded, video in sorted(uploads.values(), key=lambda item: (item[0], item[1]["id"]), reverse=True):
        video_id = video["id"]
        links = series_links.get(video_id)
        if links:
            if len(links) != 1:
                continue
            group, season = next(iter(links))
            if not season or not playlists.get(group, (None, False))[1]:
                continue
            context = {"series": group, "season": season}
        else:
            entries = flat_links.get(video_id, ())
            if len(entries) != 1:
                continue
            group, entry = next(iter(entries))
            context = {"playlist": group, "entry": entry}
        video.update(upload_date=uploaded.date().isoformat(), playback_context=context)
        groups.setdefault(group, (playlists[group][0], []))[1].append(video)
    return groups


def catalog_seasons(series, *, single=False):
    series = _uuid(series)
    response = get_json(f"/playlists/{series}/seasons")
    rows = unwrap_data(response)
    if single:
        # This endpoint returns the whole season array without pagination.
        if (not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict)
                or not isinstance(response, dict) or "meta" in response or "links" in response):
            return []
        meta = _mapping(rows[0].get("meta"))
        if (meta.get("is_public") is not True or _optional_uuid(meta.get("playlist_id")) != series
                or type(meta.get("video_count")) is not int or meta["video_count"] <= 0):
            return []
    return [{"id": season, "title": _text(row.get("title"))}
            for row in _rows(rows)
            if (season := _optional_uuid(row.get("id")))]


def catalog_tags():
    return [(row["tag_id"], row["title"]) for row in _rows(unwrap_data(get_json("/tags")))
            if type(row.get("tag_id")) is int and row["tag_id"] > 0 and _text(row.get("title"))]


def _account_progress_snapshot(row):
    try:
        progress = parse_remote_progress(row["watch_progress"])
    except (KeyError, ValueError, OverflowError, ProgressProtocolError):
        return {"state": "unavailable"}
    return {"state": progress.status, "offset": progress.offset, "marked_as_watched": progress.marked_as_watched}


def catalog_watch_history(get):
    """Use the first occurrence of each video, in provider order, without following links."""
    videos = {}
    layout = None
    for number in range(1, _HISTORY_PAGES + 1):
        response = get(f"/watched/history?page={number}")
        rows, last, layout = _ordered_page(response, number, layout)
        links = _mapping(response.get("links"))
        next_link = links.get("next")
        more = number < last
        if (layout[0] > _HISTORY_MAX_PAGE_SIZE or "next" not in links
                or (more and (not isinstance(next_link, str) or not next_link.strip()))
                or (not more and next_link is not None)):
            raise ValueError("Invalid history pagination")
        for row in rows:
            raw = _mapping(_mapping(row).get("video"))
            video_id = _optional_uuid(raw.get("id"))
            if video_id and video_id not in videos:
                video = _catalog_video(raw, streams=True)
                videos[video_id] = (dict(video, account_progress=_account_progress_snapshot(raw))
                                    if video and video["title"].strip() else None)
        if not more:
            break
    result = [video for video in videos.values() if video]
    if not result and layout[1]:
        raise ValueError("No valid video in nonempty history")
    return result, more


def catalog_video_by_id(video_id, session=None, *, get=None, history=False):
    video_id = _uuid(video_id)
    path = f"/videos/{video_id}"
    get = get or (session.request_json if session is not None else get_json)
    raw = _mapping(unwrap_data(get(path)))
    video = _catalog_video(raw, streams=history)
    if not video or video["id"] != video_id:
        raise ValueError("GronkhTV returned a different video")
    if history:
        video["account_progress"] = _account_progress_snapshot(raw)
    return video


def canonical_season(video_id, detail, *, get=None):
    if not detail or detail.get("id") != video_id or not detail.get("series_id") or not detail.get("season_id"):
        return None
    return catalog_season_context(detail["series_id"], detail["season_id"], get=get)


def catalog_season_context(series, season, *, get=None):
    playlist = catalog_playlist(series, get=get)
    if playlist.get("is_official") is not True or not playlist["is_season_mode"]:
        return None
    rows = (get or get_json)(f"/playlists/{_uuid(series)}/seasons")
    if get is not None and (not isinstance(rows, dict) or "meta" in rows or "links" in rows):
        return None  # The canonical seasons endpoint must return a complete, unpaged array.
    matches = [row for row in _rows(unwrap_data(rows)) if _optional_uuid(row.get("id")) == season]
    if len(matches) == 1:
        meta = _mapping(matches[0].get("meta"))
        if _optional_uuid(meta.get("playlist_id")) == series and meta.get("is_public") is True:
            return {"series": series, "season": season}
    return None


def _ordered_page(response, page, last_layout):
    rows = _mapping(response).get("data")
    meta = _mapping(_mapping(response).get("meta"))
    current, last, size, total = (meta.get(key) for key in ("current_page", "last_page", "per_page", "total"))
    if (any(type(value) is not int for value in (current, last, size, total))
            or size < 1 or total < 0 or current != page or page > last
            or last != max(1, (total + size - 1) // size)
            or (last_layout is not None and last_layout != (size, total))):
        raise ValueError("Invalid playlist pagination")
    start = (page - 1) * size
    count = min(size, total - start)
    first, end = meta.get("from"), meta.get("to")
    if (not isinstance(rows, list) or len(rows) != count
            or (count and (type(first) is not int or type(end) is not int or (first, end) != (start + 1, start + count)))
            or (not count and (first is not None or end is not None))):
        raise ValueError("Incomplete playlist page")
    return rows, last, (size, total)


def catalog_successor(video_id, context, detail=None, *, valid=lambda: True, get=None):
    """Use a complete, unambiguous API sequence, never metadata's legacy 'next'."""
    try:
        video_id = _uuid(video_id)
        if not context:
            context = canonical_season(video_id, detail, get=get)
        if not context:
            return None
        if set(context) == {"playlist", "entry"}:
            playlist = _uuid(context["playlist"])
            target = _uuid(context["entry"])
            if catalog_playlist(playlist, get=get)["is_season_mode"]:
                return None
            path = _flat_playlist_path(playlist, "{page}")
            scope = {"playlist": playlist}
        elif set(context) == {"series", "season"}:
            playlist = None
            series, season = _uuid(context["series"]), _uuid(context["season"])
            path = f"/playlists/{series}/seasons/{season}/videos?page={{page}}"
            target, scope = video_id, {"series": series, "season": season}
        else:
            return None

        page = 1
        layout = previous = successor = None
        seen = set()
        found = False
        last = 1
        while page <= last and valid():
            rows, last, layout = _ordered_page((get or get_json)(path.format(page=page)), page, layout)
            for row in rows:
                row = _mapping(row)
                if playlist:
                    video = _flat_playlist_video(row, playlist)
                    position = row.get("position")
                else:
                    video = _catalog_video(row)
                    position = _mapping(row.get("meta")).get("position")
                    if get is not None and video and any(
                        video[key] not in (None, expected)
                        for key, expected in (("series_id", series), ("season_id", season))
                    ):
                        return None
                if not video or type(position) is not int or (previous is not None and position <= previous):
                    return None
                identity = video["entry"] if playlist else video["id"]
                if identity in seen:
                    return None
                seen.add(identity)
                previous = position
                if found and successor is None:
                    successor = video
                if identity == target:
                    if video["id"] != video_id:
                        return None
                    found = True
            page += 1
        if page <= last or not successor or not successor["title"].strip() or not valid():
            return None
        if playlist:
            scope["entry"] = successor["entry"]
        route = dict(scope, action="videothek_play", id=successor["id"])
        if successor["episode"] is not None:
            route.update(action="play", video=successor["episode"])
        return successor["title"], route
    except AuthenticationError:
        raise
    except (RuntimeError, ValueError):
        return None


def catalog_playlist_path(video_id):
    return f"/videos/{_uuid(video_id)}/playlist"


def normalize_live_stream(stream):
    if not isinstance(stream, dict):
        stream = {}

    user_login = stream.get("user_login", "")
    return {
        "user_id": str(stream.get("user_id") or ""),
        "user_login": user_login,
        "user_name": stream.get("user_name", ""),
        "game_name": stream.get("game_name", ""),
        "title": stream.get("title", ""),
        "viewer_count": _as_int(stream.get("viewer_count"), 0),
        "started_at": stream.get("started_at", ""),
        "thumbnail_url": _thumbnail_from_stream(stream),
        "url": f"https://www.twitch.tv/{user_login}" if user_login else "",
    }


def _make_url(path):
    path = _relative_api_path(path)
    return f"{API_BASE}{path}"


def _relative_api_path(path):
    if not isinstance(path, str) or not path:
        raise ValueError("GronkhTV requests require a relative API path")
    parsed = urlsplit(path)
    decoded_path = _repeated_unquote(parsed.path)
    if (
        parsed.scheme
        or parsed.netloc
        or parsed.fragment
        or "#" in path
        or "\\" in decoded_path
        or "//" in decoded_path
        or decoded_path.count("/") != parsed.path.count("/")
        or any(part == ".." for part in decoded_path.split("/"))
    ):
        raise ValueError("GronkhTV requests require a relative API path")
    normalized_path = parsed.path if parsed.path.startswith("/") else f"/{parsed.path}"
    return normalized_path + (f"?{parsed.query}" if parsed.query else "")


def _v3_url(url):
    if not isinstance(url, str):
        raise ValueError("Playlist URL must use the GronkhTV v3 origin")
    parsed = urlsplit(url)
    decoded_path = _repeated_unquote(parsed.path)
    if (
        parsed.scheme != "https"
        or parsed.netloc != "backend.gronkh.tv"
        or "?" in url
        or "#" in url
        or parsed.fragment
        or "\\" in decoded_path
        or "//" in decoded_path
        or decoded_path.count("/") != parsed.path.count("/")
        or any(part == ".." for part in decoded_path.split("/"))
    ):
        raise ValueError("Playlist URL must use the GronkhTV v3 origin")
    parts = parsed.path.split("/")
    if (
        len(parts) != 5
        or parts[:3] != ["", "v3", "videos"]
        or parts[4] != "playlist"
    ):
        raise ValueError("Playlist URL must use the GronkhTV v3 origin")
    try:
        video_id = str(UUID(parts[3]))
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError("Playlist URL must use the GronkhTV v3 origin") from exc
    return f"{API_BASE}/videos/{video_id}/playlist"


def _repeated_unquote(value):
    for _ in range(_MAX_URL_DECODE_ROUNDS):
        decoded = unquote(value)
        if decoded == value:
            break
        value = decoded
    return value


def _positive_int(value, name):
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must be a positive integer") from exc
    if parsed <= 0 or str(value).strip() not in {str(parsed), f"+{parsed}"}:
        raise ValueError(f"{name} must be a positive integer")
    return parsed


def _search_payload(query=None, page=None):
    payload = {}
    if query:
        payload["query"] = query
    if page is not None:
        payload["page"] = page
    return payload


def _normalize_related_video(video):
    if not isinstance(video, dict):
        return None

    meta = _mapping(video.get("meta"))
    urls = _mapping(video.get("urls"))
    return {
        "id": video.get("id"),
        "episode": _episode_number(video, meta),
        "title": _text(video.get("title")),
        "created_at": _text(video.get("created_at")),
        "video_length": _as_int(meta.get("duration"), 0),
        "source_length": _as_int(meta.get("duration"), 0),
        "source_width": _as_int(meta.get("width"), 0),
        "source_height": _as_int(meta.get("height"), 0),
        "source_fps": _as_int(meta.get("fps"), 0),
        "views": _as_int(video.get("views"), 0),
        "preview_url": urls.get("thumbnail", ""),
        "playlist_url": urls.get("playlist", ""),
        "tags": _rows(video.get("tags")),
        "chapters": [],
        "previous": None,
        "next": None,
    }


def _normalize_category(category):
    if not isinstance(category, dict):
        category = {}
    urls = _mapping(category.get("urls"))
    meta = _mapping(category.get("meta"))
    return {
        "id": category.get("id"),
        "title": _text(category.get("title")),
        "slug": meta.get("slug") or category.get("slug"),
        "urls": urls,
        "videos_count": _as_int(meta.get("videos_count", category.get("videos_count")), 0),
        "chapters_count": _as_int(meta.get("chapters_count", category.get("chapters_count")), 0),
    }


def _category_to_legacy_game(category):
    thumbnail = ""
    urls = _mapping(category.get("urls"))
    boxarts = urls.get("boxarts") or {}
    if isinstance(boxarts, dict):
        thumbnail = boxarts.get("url") or boxarts.get("thumbnail") or ""
    elif isinstance(boxarts, str):
        thumbnail = boxarts

    return {
        "id": category.get("id") or category.get("slug"),
        "title": category.get("title", ""),
        "slug": category.get("slug"),
        "twitch_details": {"thumbnail_url": thumbnail or _text(urls.get("cover"))},
    }


def _thumbnail_from_stream(stream):
    thumbnail_url = stream.get("thumbnail_url") or stream.get("thumbnail")
    if thumbnail_url:
        return thumbnail_url

    thumbnail_urls = stream.get("thumbnail_urls") or {}
    if isinstance(thumbnail_urls, dict):
        for key in ("lg", "md", "sm", "xs", "url", "thumbnail", "base"):
            thumbnail_url = thumbnail_urls.get(key)
            if thumbnail_url:
                return thumbnail_url.replace("{width}", "1280").replace(
                    "{height}", "720"
                )
        return ""
    if isinstance(thumbnail_urls, list):
        return next((url for url in thumbnail_urls if url), "")
    if isinstance(thumbnail_urls, str):
        return thumbnail_urls
    return ""


def _normalize_watch_progress(progress):
    if not isinstance(progress, dict):
        return None
    offset = progress.get("offset")
    if isinstance(offset, bool) or not isinstance(offset, (int, float)):
        return None
    try:
        if not math.isfinite(offset) or offset < 0:
            return None
    except OverflowError:
        return None
    normalized = {"offset": offset}
    for field in ("updated_at", "marked_as_watched", "percentage"):
        if field in progress:
            normalized[field] = progress[field]
    return normalized


def _as_int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        try:
            return int(float(value))
        except (TypeError, ValueError, OverflowError):
            return default
