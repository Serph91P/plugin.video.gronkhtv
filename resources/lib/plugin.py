import sys
from urllib.parse import urlencode, parse_qsl, quote_plus, urlsplit
import xbmc
import xbmcaddon
import xbmcgui
import xbmcplugin
from urllib.request import build_opener, install_opener
import json
import math
import threading
from datetime import datetime
from functools import lru_cache
from hashlib import sha256
from http.client import HTTPException
from uuid import uuid4
import time
import xbmcvfs
import os
import inputstreamhelper

from account import AuthenticationError, GronkhTVSession, SessionError
from account.progress import ProgressClient
from account.progress_sync import ProgressSync
from account.session import verified_user
from account.operation_lock import progress_operation
from account.resume_start import ResumeStartController
from account.sync_store import SyncStore
from context_menu import (
    chapter_label,
    details_label,
    favorite_label,
    playlist_jumps,
    restart_label,
    resume_label,
)
from gronkhtv_api import (
    API_BASE,
    OFFICIAL_VIEWS_CURSOR,
    _optional_uuid,
    catalog_official_views,
    catalog_playlist,
    catalog_playlist_path,
    catalog_playlist_videos,
    catalog_playlists,
    catalog_recent_uploads,
    catalog_season_context,
    catalog_seasons,
    catalog_series,
    catalog_successor,
    catalog_tags,
    catalog_video_by_id,
    catalog_videos,
    catalog_watch_history,
    category_videos,
    configure_account_session,
    discovery,
    live_streams,
    playlist_url_for_episode,
    search_categories,
    search_videos,
    video_by_episode,
)
from gronkhtv_api import non_negative_seconds as _non_negative_finite
from live import twitch_plugin_entries, twitch_plugin_url
from playback import configure_authenticated_hls
from playback.natural_end import watch_end
from resume_store import is_completed, read_record, remove_record, write_record
from watched_store import read_marker, remove_marker, write_marker

# Plugin constants
_URL = sys.argv[0]
_HANDLE = int(sys.argv[1])
_addon = xbmcaddon.Addon(id=_URL[9:-1])
_plugin = _addon.getAddonInfo("name")
_version = _addon.getAddonInfo("version")

xbmc.log(f"[PLUGIN] {_plugin}: version {_version} initialized", xbmc.LOGINFO)
xbmc.log(f"[PLUGIN] {_plugin}: addon {_addon}", xbmc.LOGINFO)

# Kategorien - erweitert um neue Features
_CATEGORIES = [
    _addon.getLocalizedString(30001),  # Neuste Streams
    _addon.getLocalizedString(30002),  # Meist gesehen
    _addon.getLocalizedString(30003),  # Alle Streams
    _addon.getLocalizedString(30004),  # Suche
    "Nach Spielen",  # Neu: Spiele-Filter
    "Live-Streams",
    "Favoriten",
    _addon.getLocalizedString(30200),  # Konto
]

_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
_SEARCH_PAGE_SIZE = 20

# Addon data paths
_ADDON_DATA = xbmcvfs.translatePath(
    "special://profile/addon_data/plugin.video.gronkhtv/"
)
_RESUME_DIR = os.path.join(_ADDON_DATA, "resume_points")
_WATCHED_DIR = os.path.join(_ADDON_DATA, "watched_episodes")
_FAVORITES_FILE = os.path.join(_ADDON_DATA, "favorites.json")
_ACCOUNT_COOKIE_FILE = os.path.join(_ADDON_DATA, "account", "cookies.txt")
_PROGRESS_SYNC_FILE = os.path.join(_ADDON_DATA, "account", "progress-sync.sqlite3")
_WATCHED_READBACK = "gronkhtv.confirmed-watched"
_WATCHED_LIST_INSTANCE = "gronkhtv.watched-list-instance"
_WATCHED_REFRESH_INSTANCE = "gronkhtv.watched-refresh-instance"
_RESUME_RESET_TARGET = "gronkhtv.resume-reset-target"
_CONTINUE_SELECTION = "gronkhtv.continue-selection"


def _sync_account_indicator_from_storage():
    """Initialize the settings UI from the persisted session marker.

    Kodi may open add-on settings without routing through ``handle_open_settings``.
    A cookie file is therefore the only local, non-blocking startup signal that
    can keep Logout reachable until the session is validated by a controller.
    """
    session_present = os.path.exists(_ACCOUNT_COOKIE_FILE)
    _addon.setSetting("account_session_present", "true" if session_present else "false")
    # A persisted cookie makes account controls available, but is not proof that
    # the backend still accepts the session.
    _addon.setSetting("account_logged_in", "false")
    # Never display an old account name while the saved cookie is unverified.
    _addon.setSetting("account_status", _addon.getLocalizedString(30228 if session_present else 30209))


_account_session = GronkhTVSession(_ACCOUNT_COOKIE_FILE)
configure_account_session(
    _account_session if os.path.exists(_ACCOUNT_COOKIE_FILE) else None
)
_sync_account_indicator_from_storage()

chapter_cache = {}
video_info_cache = {}
_PLAYBACK_GENERATION = 0
_PLAYLIST_CONTEXT_KEYS = ("playlist", "entry", "series", "season")
_LEGACY_LOOKUP_SEMAPHORE = threading.BoundedSemaphore(value=1)


@lru_cache(maxsize=100)
def get_video_info(episode):
    """Holt erweiterte Video-Informationen inkl. next/previous"""
    xbmc.log(f"[Gronkh.tv] Fetching video info for episode {episode}", xbmc.LOGINFO)
    if episode in video_info_cache:
        return video_info_cache[episode]

    try:
        info = video_by_episode(episode)
        video_info_cache[episode] = info
        return info
    except Exception as e:
        xbmc.log(f"[Gronkh.tv] Error fetching video info: {str(e)}", xbmc.LOGERROR)
        return None


@lru_cache(maxsize=100)
def get_chapters(episode):
    xbmc.log(f"[Gronkh.tv] Fetching chapters for episode {episode}", xbmc.LOGINFO)
    info = get_video_info(episode)
    if info and "chapters" in info:
        return info["chapters"]

    if episode in chapter_cache:
        xbmc.log(
            f"[Gronkh.tv] Chapters found in cache for episode {episode}", xbmc.LOGINFO
        )
        return chapter_cache[episode]

    return []


# ============== Favoriten-System ==============
def get_favorites():
    """Lädt die Favoritenliste"""
    try:
        if xbmcvfs.exists(_FAVORITES_FILE):
            with xbmcvfs.File(_FAVORITES_FILE) as f:
                content = f.read()
                return json.loads(content) if content else []
    except Exception as e:
        xbmc.log(f"[Gronkh.tv] Error loading favorites: {str(e)}", xbmc.LOGERROR)
    return []


def save_favorites(favorites):
    """Speichert die Favoritenliste"""
    try:
        if not xbmcvfs.exists(_ADDON_DATA):
            xbmcvfs.mkdirs(_ADDON_DATA)
        with xbmcvfs.File(_FAVORITES_FILE, "w") as f:
            f.write(json.dumps(favorites, indent=2))
    except Exception as e:
        xbmc.log(f"[Gronkh.tv] Error saving favorites: {str(e)}", xbmc.LOGERROR)


def add_to_favorites(episode, video_data):
    """Fügt ein Video zu den Favoriten hinzu"""
    favorites = get_favorites()
    # Prüfen ob schon vorhanden
    if not any(f.get("episode") == episode for f in favorites):
        favorites.append(video_data)
        save_favorites(favorites)
        xbmcgui.Dialog().notification(
            _plugin,
            f"'{video_data.get('title', episode)}' zu Favoriten hinzugefügt",
            xbmcgui.NOTIFICATION_INFO,
        )
    else:
        xbmcgui.Dialog().notification(
            _plugin, "Bereits in Favoriten", xbmcgui.NOTIFICATION_WARNING
        )


def remove_from_favorites(episode):
    """Entfernt ein Video aus den Favoriten"""
    favorites = get_favorites()
    favorites = [f for f in favorites if f.get("episode") != int(episode)]
    save_favorites(favorites)
    xbmcgui.Dialog().notification(
        _plugin, "Aus Favoriten entfernt", xbmcgui.NOTIFICATION_INFO
    )
    xbmc.executebuiltin("Container.Refresh")


def is_favorite(episode):
    """Prüft ob ein Video in den Favoriten ist"""
    favorites = get_favorites()
    return any(f.get("episode") == episode for f in favorites)


# ============== Spiele-Sammlung ==============
def _archive_game_page(page):
    categories = search_categories(page=page)
    return {category["slug"]: category for category in categories
            if isinstance(category["slug"], str) and category["slug"] and category["title"]
            and category["videos_count"] > 0}, categories.has_more


def _category_thumbnail(category):
    urls = category.get("urls") or {}
    boxarts = urls.get("boxarts") or {}
    if isinstance(boxarts, dict):
        return boxarts.get("url") or boxarts.get("thumbnail") or urls.get("cover") or ""
    if isinstance(boxarts, str):
        return boxarts
    return ""


def get_url(**kwargs):
    return "{}?{}".format(_URL, urlencode(kwargs))


def _saved_playlist_params(target):
    if not isinstance(target, str) or not target.startswith(_URL + "?") or "#" in target:
        return None
    try:
        pairs = parse_qsl(urlsplit(target).query, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return None
    params = dict(pairs)
    action = params.pop("action", None)
    id_keys = {
        "videothek_seasons": ("series",),
        "videothek_playlist_videos": ("playlist",),
        "videothek_videos": ("series", "season"),
    }.get(action)
    if id_keys is None or len(params) + 1 != len(pairs):
        return None
    page = params.pop("page", "1")
    if (set(params) != set(id_keys) or not page.isascii() or not page.isdecimal()
            or page.startswith("0")):
        return None
    ids = {key: _optional_uuid(params[key]) for key in id_keys}
    if not all(ids.values()):
        return None
    return dict(action=action, **ids, **({"page": page} if page != "1" else {}))


def _list_kodi_playlist_favorites():
    try:
        response = json.loads(xbmc.executeJSONRPC(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "Favourites.GetFavourites",
            "params": {"type": "window", "properties": ["windowparameter"]},
        })))
        favorites = response["result"].get("favourites", [])
    except (AttributeError, KeyError, TypeError, ValueError):
        return False
    seen = set()
    for favorite in favorites if isinstance(favorites, list) else ():
        if not isinstance(favorite, dict) or favorite.get("type") != "window":
            continue
        params = _saved_playlist_params(favorite.get("windowparameter"))
        title = favorite.get("title")
        if not params or not isinstance(title, str) or not title:
            continue
        url = get_url(**params)
        if url not in seen:
            _videothek_folder(title, **params)
            seen.add(url)
    return bool(seen)


def get_categories():
    return _CATEGORIES


def get_playlist_url(episode):
    return playlist_url_for_episode(episode)


def _configure_authenticated_playback(list_item, playlist_url, *, require_cookie=False, session=None):
    if not _setting_enabled("use_account_playlists", True):
        return False
    if not os.path.exists(_ACCOUNT_COOKIE_FILE):
        return False

    helper = inputstreamhelper.Helper("hls")
    if not helper.check_inputstream():
        xbmc.log(
            "[Gronkh.tv] InputStream Adaptive is unavailable",
            xbmc.LOGWARNING,
        )
        return False

    headers = (session if session is not None else _account_session).request_headers(playlist_url)
    if require_cookie and not headers.get("Cookie"):
        raise AuthenticationError("GronkhTV playback cookie is unavailable")
    configure_authenticated_hls(list_item, headers, helper.inputstream_addon)
    return True


def _play_direct(playlist_url, player=None):
    player = player or xbmc.Player()
    list_item = xbmcgui.ListItem(path=playlist_url)
    list_item.setProperty("IsPlayable", "true")
    _configure_authenticated_playback(list_item, playlist_url)
    player.play(playlist_url, list_item)
    return player


def _setting_enabled(setting_id, default=False):
    value = _addon.getSetting(setting_id)
    if value == "":
        return default
    return value.lower() == "true"


def _account_name(user):
    if not isinstance(user, dict):
        return ""
    return (
        user.get("displayname")
        or user.get("login")
        or user.get("usertag")
        or user.get("email")
        or ""
    )


def _set_account_status(status):
    _addon.setSetting("account_status", status)


def _account_progress_enabled():
    return _setting_enabled("sync_watch_progress") and os.path.exists(_ACCOUNT_COOKIE_FILE)


def _session_file_identity():
    try:
        stat = os.stat(_ACCOUNT_COOKIE_FILE)
        return (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    except OSError:
        return None


def _account_progress_sync():
    """Bind a private API snapshot to a freshly validated account, not SQLite."""
    if not _account_progress_enabled():
        return None
    try:
        identity = _session_file_identity()
        session = GronkhTVSession(_ACCOUNT_COOKIE_FILE)
        user = session.current_user(timeout=2)
        return _bound_progress_sync(session, user, identity)
    except Exception as exc:
        xbmc.log(f"[Gronkh.tv] Account progress unavailable ({type(exc).__name__})", xbmc.LOGWARNING)
        return None


def _bound_progress_sync(session, user, identity):
    def is_active():
        return identity is not None and _account_progress_enabled() and _session_file_identity() == identity

    account_id = _account_id(user)
    if account_id is None or not is_active():
        return None
    try:
        return ProgressSync(SyncStore(_PROGRESS_SYNC_FILE), ProgressClient(session), account_id, is_active=is_active)
    except Exception as exc:
        xbmc.log(f"[Gronkh.tv] Account progress unavailable ({type(exc).__name__})", xbmc.LOGWARNING)
        return None


def _account_id(user):
    if not isinstance(user, dict):
        return None
    account_id = user.get("id")
    if isinstance(account_id, bool):
        return None
    if isinstance(account_id, int):
        return str(account_id)
    if isinstance(account_id, str) and account_id.strip():
        return account_id
    return None


def _account_resume_offset(progress_sync, video_id, local_offset, explicit_offset=None, duration=0):
    """Only a server GET can supply account resume, never a private fallback."""
    if explicit_offset is not None:
        return explicit_offset
    if progress_sync is None or not video_id:
        return 0 if _account_progress_enabled() else local_offset
    result = ResumeStartController(progress_sync, video_id).resolve(
        local_offset=0,
        timeout_seconds=3,
        aborted=xbmc.Monitor().abortRequested,
    )
    return 0 if _account_watched(result, duration) else result.get("offset") or 0


def _account_watched(progress, duration):
    """Project server state onto Kodi's user-approved 95% watched indicator."""
    return progress.get("state") == "valid" and (
        progress.get("marked_as_watched") is True
        or is_completed({"position": progress.get("offset"), "duration": duration})
    )


def _listing_account_progress(videos, timeout_seconds=2.25, maximum_reads=None, *, uuid_only=False):
    """Read this page's account state with four workers and a shared deadline.

    The progress adapter has a per-request timeout; this additional shared
    deadline prevents a long page from serially blocking Kodi's directory
    renderer. Only the authenticated coordinator is used here. Reads are
    transient; there is no local account-progress cache or upload from browsing.
    """
    progress_sync = _account_progress_sync()
    if progress_sync is None:
        return {}
    deadline = time.monotonic() + timeout_seconds
    confirmed = _watched_readback(videos)
    results = ({(video["id"] if uuid_only else video.get("episode")): confirmed["progress"]
                for video in videos if isinstance(video, dict) and _matches_watched_readback(video, confirmed)}
               if confirmed else {})
    candidates = []
    attempted_items = 0
    for video in videos:
        if (maximum_reads is not None and attempted_items >= maximum_reads) or time.monotonic() >= deadline:
            break
        if not isinstance(video, dict):
            continue
        if (video.get("id") if uuid_only else video.get("episode")) in results:
            continue  # Do not lose the action's server readback to this page's deadline.
        if uuid_only:
            video_id = _optional_uuid(video.get("id"))
            if video_id:
                attempted_items += 1
                candidates.append((video_id, video_id))
            continue
        episode = video.get("episode")
        if episode is None:
            continue
        attempted_items += 1
        video_id = video.get("id")
        if not video_id:
            # Legacy metadata has only an episode number.  Keep its lookup out
            # of the renderer thread, wait no longer than the shared budget,
            # and permit only one outstanding lookup across list renders.
            if not _LEGACY_LOOKUP_SEMAPHORE.acquire(blocking=False):
                break
            lookup_done = threading.Event()
            resolved = [None]

            def resolve_legacy_id():
                try:
                    info = get_video_info(episode)
                    if isinstance(info, dict):
                        resolved[0] = info.get("id")
                except Exception:
                    pass
                finally:
                    _LEGACY_LOOKUP_SEMAPHORE.release()
                    lookup_done.set()

            threading.Thread(target=resolve_legacy_id, daemon=True).start()
            lookup_done.wait(max(0, deadline - time.monotonic()))
            if not lookup_done.is_set() or time.monotonic() >= deadline:
                break
            video_id = resolved[0]
        if video_id and time.monotonic() < deadline:
            candidates.append((episode, video_id))
    lock = threading.Lock()
    done = threading.Event()
    work = iter(candidates)
    remaining = [min(4, len(candidates))]

    def read():
        try:
            while time.monotonic() < deadline:
                with lock:
                    candidate = next(work, None)
                if candidate is None:
                    return
                key, video_id = candidate
                try:
                    result = progress_sync.prepare_playback(video_id)
                except Exception:
                    continue
                with lock:
                    if time.monotonic() < deadline and result.get("state") in {"valid", "absent"}:
                        results[key] = result
        finally:
            with lock:
                remaining[0] -= 1
                if remaining[0] == 0:
                    done.set()

    for _ in range(remaining[0]):
        threading.Thread(target=read, daemon=True).start()
    if candidates:
        done.wait(max(0, deadline - time.monotonic()))
    with lock:
        if (uuid_only or confirmed) and not progress_sync.is_active():
            return {}
        return dict(results)


def _playback_sync_context(episode):
    """Return the bound sync queue, backend identifier and catalog duration."""
    progress_sync = _account_progress_sync()
    if progress_sync is None:
        return None, None, 0
    try:
        info = get_video_info(episode)
    except Exception as exc:
        xbmc.log(f"[Gronkh.tv] Could not resolve backend video for sync: {exc}", xbmc.LOGWARNING)
        return None, None, 0
    info = info if isinstance(info, dict) else {}
    return progress_sync, info.get("id"), info.get("source_length", 0)


def _monitor_episode(episode, progress_sync, video_id, duration):
    """Keep guest playback on its legacy monitor call shape."""
    if progress_sync is not None and video_id:
        return monitor_playback(episode, progress_sync=progress_sync, video_id=video_id, provider_duration=duration)
    return monitor_playback(episode)


def _account_playback_event(previous, current, duration, speed):
    """Classify explicit player state without inventing completion metadata."""
    if speed == 0:
        return "pause"
    if previous is not None and abs(current - previous) > 5:
        return "seek"
    return "tick"


def _player_speed(player, *, check_kodi_pause=False):
    """Kodi versions without getSpeed are treated as normally playing."""
    getter = getattr(player, "getSpeed", None)
    if getter is None:
        # Kodi Omega exposes pause state as an infobool, not Player.getSpeed().
        if check_kodi_pause and xbmc.getCondVisibility("Player.Paused"):
            return 0
        return 1
    try:
        return getter()
    except Exception:
        return 1


def _begin_playback_generation():
    """Invalidate every older monitor before assigning a new media identity."""
    global _PLAYBACK_GENERATION
    _PLAYBACK_GENERATION += 1
    return _PLAYBACK_GENERATION


def _is_current_playback_generation(generation):
    return generation == _PLAYBACK_GENERATION


def _page_from_offset(offset):
    try:
        offset = int(offset)
    except (TypeError, ValueError):
        offset = 0
    return (offset // _SEARCH_PAGE_SIZE) + 1


def get_videos(category, offset=0, search_str="", game_id=None):
    videos = []
    if game_id:  # Videos für ein bestimmtes Spiel
        return category_videos(game_id, page=_page_from_offset(offset)), ""
    elif category == _CATEGORIES[0]:  # Neuste Streams
        videos = discovery("newest")
    elif category == _CATEGORIES[1]:  # Meist gesehen
        videos = discovery("most-viewed")
    elif category == _CATEGORIES[2]:  # Alle Streams
        videos = search_videos(page=_page_from_offset(offset))
    elif category == _CATEGORIES[3]:  # Suche
        search_query = (
            search_str
            if search_str != ""
            else xbmcgui.Dialog().input("Suche", type=xbmcgui.INPUT_ALPHANUM)
        )
        while len(search_query) < 3:
            if search_query == "":
                return videos, ""
            xbmcgui.Dialog().ok(_plugin, _addon.getLocalizedString(30101))
            if search_str:
                return videos, ""
            search_query = xbmcgui.Dialog().input("Suche", type=xbmcgui.INPUT_ALPHANUM)
        videos = search_videos(query=search_query, page=_page_from_offset(offset))
    elif category == _CATEGORIES[6]:  # Favoriten
        videos = get_favorites()
    return videos, search_query if category == _CATEGORIES[3] else ""


def list_categories():
    xbmcplugin.setPluginCategory(_HANDLE, _plugin)
    for label, route, arguments in (
        (30312, "videothek", {}), (30313, "stream_archive", {}),
        (30314, "videothek_playlists", {}), (30315, "listing", {"category": _CATEGORIES[5]}),
        (30316, "listing", {"category": _CATEGORIES[6]}), (30323, "continue_watching", {}),
        (30328, "recent_uploads", {}),
        (30200, "listing", {"category": _CATEGORIES[7]}),
    ):
        _videothek_folder(_addon.getLocalizedString(label), route, **arguments)
    xbmcplugin.addSortMethod(_HANDLE, xbmcplugin.SORT_METHOD_NONE)
    xbmcplugin.endOfDirectory(_HANDLE)


def _stream_archive(_params):
    xbmcplugin.setPluginCategory(_HANDLE, _addon.getLocalizedString(30313))
    for category, label in zip(get_categories()[:5], (30001, 30002, 30003, 30004, 30321)):
        _videothek_folder(_addon.getLocalizedString(label), "listing", category=category)
    xbmcplugin.addSortMethod(_HANDLE, xbmcplugin.SORT_METHOD_NONE)
    xbmcplugin.endOfDirectory(_HANDLE)



def list_games(offset=0):
    """Zeigt alle verfügbaren Spiele an"""
    xbmcplugin.setPluginCategory(_HANDLE, "Nach Spielen")
    xbmcplugin.setContent(_HANDLE, "videos")

    try:
        games, has_more = _archive_game_page(_page_from_offset(offset))
    except (RuntimeError, ValueError, HTTPException, SessionError):
        _videothek_notice(30309)
        xbmcplugin.endOfDirectory(_HANDLE, succeeded=False, cacheToDisc=False)
        return

    # Nach Anzahl der Videos sortieren
    sorted_games = sorted(
        games.values(), key=lambda x: x.get("videos_count", 0), reverse=True
    )

    for game in sorted_games:
        video_count = game.get("videos_count", 0)
        list_item = xbmcgui.ListItem(label=f"{game['title']} ({video_count} Streams)")

        thumbnail = _category_thumbnail(game)
        if thumbnail:
            list_item.setArt(
                {
                    "thumb": thumbnail,
                    "poster": thumbnail,
                    "icon": thumbnail,
                }
            )

        tag = list_item.getVideoInfoTag()
        tag.setTitle(game["title"])
        tag.setPlot(f"{video_count} Streams mit diesem Spiel")
        tag.setMediaType("video")

        url = get_url(
            action="list_game_videos", game_id=game["slug"], game_title=game["title"]
        )
        xbmcplugin.addDirectoryItem(_HANDLE, url, list_item, True)

    if has_more:
        add_more_item(_CATEGORIES[4], offset)
    xbmcplugin.addSortMethod(_HANDLE, xbmcplugin.SORT_METHOD_NONE)
    xbmcplugin.endOfDirectory(_HANDLE)


def list_live_streams():
    """Zeigt aktuell beworbene Live-Streams an."""
    xbmcplugin.setPluginCategory(_HANDLE, "Live-Streams")
    xbmcplugin.setContent(_HANDLE, "videos")

    try:
        streams = live_streams()
    except Exception as e:
        xbmc.log(f"[Gronkh.tv] Error fetching live streams: {str(e)}", xbmc.LOGERROR)
        xbmcgui.Dialog().notification(
            _plugin, "Live-Streams nicht verfügbar", xbmcgui.NOTIFICATION_ERROR
        )
        streams = []

    stream_entries = twitch_plugin_entries(streams)
    skipped_streams = len(streams) - len(stream_entries)
    if skipped_streams:
        xbmc.log(
            f"[Gronkh.tv] Skipped {skipped_streams} live streams without a Twitch channel",
            xbmc.LOGWARNING,
        )

    if not stream_entries:
        list_item = xbmcgui.ListItem(label="Aktuell keine Live-Streams")
        tag = list_item.getVideoInfoTag()
        tag.setTitle("Aktuell keine Live-Streams")
        tag.setPlot("Derzeit meldet GronkhTV keine beworbenen Twitch-Livestreams.")
        tag.setMediaType("video")
        xbmcplugin.addDirectoryItem(_HANDLE, "", list_item, False)
    else:
        for stream, url in stream_entries:
            user_name = stream.get("user_name") or stream.get("user_login") or "Twitch"
            title = stream.get("title") or user_name
            game_name = stream.get("game_name") or "Unbekannt"
            viewer_count = stream.get("viewer_count", 0)
            started_at = stream.get("started_at", "")

            list_item = xbmcgui.ListItem(label=f"{user_name}: {title}")
            thumbnail_url = stream.get("thumbnail_url", "")
            if thumbnail_url:
                list_item.setArt(
                    {
                        "thumb": thumbnail_url,
                        "poster": thumbnail_url,
                        "fanart": thumbnail_url,
                        "icon": thumbnail_url,
                    }
                )

            plot_parts = [
                f"Kanal: {user_name}",
                f"Kategorie: {game_name}",
                f"Zuschauer: {viewer_count:,}",
            ]
            if started_at:
                plot_parts.append(f"Live seit: {started_at}")
            plot_parts.extend(
                [
                    "",
                    "Wiedergabe und Twitch-Kontovorteile laufen ueber das Twitch-Addon.",
                ]
            )

            tag = list_item.getVideoInfoTag()
            tag.setTitle(title)
            tag.setPlot("\n".join(plot_parts))
            tag.setGenres(["Live-Streams", game_name])
            tag.setMediaType("video")
            list_item.setProperty("IsPlayable", "true")

            xbmcplugin.addDirectoryItem(_HANDLE, url, list_item, False)

    xbmcplugin.addSortMethod(_HANDLE, xbmcplugin.SORT_METHOD_NONE)
    xbmcplugin.endOfDirectory(_HANDLE)


def _read_account_user(timeout=None):
    if not os.path.exists(_ACCOUNT_COOKIE_FILE):
        _addon.setSetting("account_session_present", "false")
        _addon.setSetting("account_logged_in", "false")
        _set_account_status(_addon.getLocalizedString(30209))
        return None
    identity = _session_file_identity()
    try:
        user = (
            _account_session.current_user(timeout=timeout)
            if timeout is not None
            else _account_session.current_user()
        )
        user = verified_user(user)
    except (AuthenticationError, SessionError):
        # Keep persisted credentials available for an explicit retry or Logout.
        # Rendering/opening account controls must never destroy session data.
        configure_account_session(None)
        _addon.setSetting("account_session_present", "true")
        _addon.setSetting("account_logged_in", "false")
        _set_account_status(_addon.getLocalizedString(30210))
        return None

    if not os.path.exists(_ACCOUNT_COOKIE_FILE) or _session_file_identity() != identity:
        return None

    name = _account_name(user)
    status = (
        f"{_addon.getLocalizedString(30211)}: {name}"
        if name
        else _addon.getLocalizedString(30211)
    )
    _addon.setSetting("account_session_present", "true")
    _addon.setSetting("account_logged_in", "true")
    _set_account_status(status)
    return user


def _add_account_entry(label, action, icon):
    list_item = xbmcgui.ListItem(label=label)
    list_item.setArt({"icon": icon})
    tag = list_item.getVideoInfoTag()
    tag.setTitle(label)
    tag.setMediaType("video")
    xbmcplugin.addDirectoryItem(
        _HANDLE,
        get_url(action=action),
        list_item,
        False,
    )


def list_account():
    xbmcplugin.setPluginCategory(_HANDLE, _addon.getLocalizedString(30200))
    xbmcplugin.setContent(_HANDLE, "videos")
    user = _read_account_user()
    status = _addon.getSetting("account_status") or _addon.getLocalizedString(30209)

    _add_account_entry(
        f"{_addon.getLocalizedString(30202)}: {status}",
        "account_status",
        "DefaultUser.png",
    )
    if user:
        _add_account_entry(
            _addon.getLocalizedString(30205),
            "account_logout",
            "DefaultAddonService.png",
        )
    else:
        _add_account_entry(
            _addon.getLocalizedString(30203),
            "account_login",
            "DefaultAddonService.png",
        )
        _add_account_entry(
            _addon.getLocalizedString(30205),
            "account_logout",
            "DefaultAddonService.png",
        )
    _add_account_entry(
        _addon.getLocalizedString(30212),
        "open_settings",
        "DefaultAddonHelper.png",
    )
    _add_account_entry(
        _addon.getLocalizedString(30208),
        "open_twitch_settings",
        "DefaultAddonService.png",
    )

    xbmcplugin.addSortMethod(_HANDLE, xbmcplugin.SORT_METHOD_NONE)
    xbmcplugin.endOfDirectory(_HANDLE)


def list_videos(category, offset=0, search_str="", game_id=None):
    xbmcplugin.setPluginCategory(_HANDLE, category)
    xbmcplugin.setContent(_HANDLE, "videos")

    if not game_id and category == _CATEGORIES[7]:  # Konto
        list_account()
        return

    # Spezialfall: Spiele-Kategorie zeigt Spiele-Liste
    if not game_id and category == _CATEGORIES[4]:  # "Nach Spielen"
        list_games(offset)
        return

    if not game_id and category == _CATEGORIES[5]:  # Live-Streams
        list_live_streams()
        return

    try:
        videos, query = get_videos(category, offset, search_str, game_id)
    except (RuntimeError, ValueError, HTTPException, SessionError):
        _videothek_notice(30309)
        xbmcplugin.endOfDirectory(_HANDLE, succeeded=False, cacheToDisc=False)
        return
    favorites_view = not game_id and category == _CATEGORIES[6]
    has_playlist_favorites = favorites_view and _list_kodi_playlist_favorites()
    session = _session_file_identity() if _account_progress_enabled() else None
    account_progress = _listing_account_progress(videos)
    account_mode = _account_progress_enabled()
    instance = uuid4().hex if account_mode else None
    if account_mode:
        xbmcplugin.setProperty(_HANDLE, _WATCHED_LIST_INSTANCE, instance)

    for video in videos:
        list_item = xbmcgui.ListItem(label=video["title"])
        ep = video["episode"]
        video_duration = video.get("video_length", 0)

        # Thumbnails/Artwork setzen
        preview_url = video.get("preview_url", "")
        if preview_url:
            list_item.setArt(
                {
                    "thumb": preview_url,
                    "poster": preview_url,
                    "fanart": preview_url,
                    "icon": preview_url,
                }
            )

        cm = []
        chapters = get_chapters(ep)
        chapters_content = []
        games_in_stream = []

        for c in chapters:
            title, chapter_offset = _chapter_values(c)
            position = seconds_to_time(chapter_offset)
            cm.append(
                (
                    chapter_label(position, title),
                    f"RunPlugin(plugin://plugin.video.gronkhtv/?action=jump_to_chapter&episode={ep}&offset={chapter_offset:g})",
                )
            )
            chapters_content.append(f"[{position}]: {title}")
            # Spiele sammeln
            game = c.get("game")
            if game and game.get("title") and game.get("title") not in games_in_stream:
                games_in_stream.append(game.get("title"))

        # Kontextmenü für Resume hinzufügen
        if account_mode:
            remote = account_progress.get(ep, {})
            resume_point = remote.get("offset") or 0
            resume_duration = video_duration
            watched = _account_watched(remote, video_duration)
            if watched:
                resume_point = 0
        else:
            resume_record = get_resume_record(ep, legacy_duration=video_duration)
            resume_point = resume_record["position"] if resume_record else 0
            resume_duration = resume_record["duration"] if resume_record else video_duration
            watched = is_watched(ep)
        if resume_point > 60:  # Nur anzeigen wenn mehr als 1 Minute geschaut
            cm.insert(
                0,
                (
                    resume_label(seconds_to_time(int(resume_point))),
                    f"RunPlugin(plugin://plugin.video.gronkhtv/?action=play_resume&episode={ep})",
                ),
            )
            cm.insert(
                1,
                (
                    restart_label(),
                    f"RunPlugin(plugin://plugin.video.gronkhtv/?action=play_from_start&episode={ep})",
                ),
            )

        if account_mode and not watched:
            cm.append(_mark_watched_menu(episode=ep, video_id=video.get("id")))

        if account_mode and (reset := _resume_reset_menu(list_item, remote, video_duration,
                                                        ep, video.get("id"), session, instance)):
            cm.append(reset)

        # Favoriten-Menü
        if is_favorite(ep):
            cm.append(
                (
                    favorite_label(True),
                    f"RunPlugin(plugin://plugin.video.gronkhtv/?action=remove_favorite&episode={ep})",
                )
            )
        else:
            # Video-Daten für Favoriten serialisieren
            video_json = quote_plus(
                json.dumps(
                    {
                        "id": video.get("id"),
                        "episode": ep,
                        "title": video["title"],
                        "preview_url": preview_url,
                        "video_length": video.get("video_length", 0),
                        "views": video.get("views", 0),
                        "created_at": video.get("created_at", ""),
                        "tags": video.get("tags", []),
                    }
                )
            )
            cm.append(
                (
                    favorite_label(False),
                    f"RunPlugin(plugin://plugin.video.gronkhtv/?action=add_favorite&episode={ep}&video_data={video_json})",
                )
            )

        # Video-Details anzeigen
        cm.append(
            (
                details_label(),
                f"RunPlugin(plugin://plugin.video.gronkhtv/?action=show_details&episode={ep})",
            )
        )

        list_item.addContextMenuItems(cm)

        # Tags als Genres nutzen
        tags = video.get("tags", [])
        genres = ["Streams und Let's Plays"] + [
            t["title"] for t in tags
            if isinstance(t, dict) and isinstance(t.get("title"), str) and t["title"]
        ]

        # Erweiterter Plot mit mehr Infos (ohne Emojis für Kodi-Kompatibilität)
        views = video.get("views", 0)
        duration_str = seconds_to_time(video.get("video_length", 0))

        plot_parts = []
        if account_mode and not remote:
            plot_parts.append(_addon.getLocalizedString(30231))
        if views:
            plot_parts.append(f"Aufrufe: {views:,}")
        plot_parts.append(f"Dauer: {duration_str}")
        if games_in_stream:
            plot_parts.append(f"Spiele: {', '.join(games_in_stream)}")
        plot_parts.append("")  # Leerzeile
        plot_parts.append("Kapitel:")
        plot_parts.extend(chapters_content)

        plot = "\n".join(plot_parts)

        tag = list_item.getVideoInfoTag()
        tag.setMediaType("video")
        tag.setTitle(video["title"])
        tag.setGenres(genres)
        tag.setDuration(video.get("video_length", 0))
        tag.setEpisode(ep)
        tag.setDateAdded(video.get("created_at", ""))
        tag.setPremiered(video.get("created_at", ""))
        tag.setFirstAired(video.get("created_at", ""))
        tag.setPlot(plot)
        tag.setPlaycount(int(watched))
        if account_mode:
            list_item.setProperty("OverrideInfotag", "true")

        # Resume-Fortschritt setzen für Fortschrittsbalken
        if resume_point > 0:
            tag.setResumePoint(resume_point, resume_duration)

        list_item.setProperty("IsPlayable", "true")
        url = get_url(action="play", video=video["episode"])
        xbmcplugin.addDirectoryItem(_HANDLE, url, list_item, False)

    has_more = getattr(videos, "has_more", None)
    if game_id:
        if has_more or (has_more is None and len(videos) == _SEARCH_PAGE_SIZE):
            add_more_game_item(game_id, category, offset)
    elif category == _CATEGORIES[2] and (
        has_more or (has_more is None and len(videos) == _SEARCH_PAGE_SIZE and videos[-1]["episode"] != 1)
    ):
        add_more_item(category, offset)
    elif category == _CATEGORIES[3]:
        if has_more:
            add_more_item(category, offset, query)
        if videos or not has_more:
            handle_search_results(videos, query)
    elif favorites_view and not (videos or has_playlist_favorites):
        # Leere Favoriten-Liste
        list_item = xbmcgui.ListItem(label="Noch keine Favoriten")
        tag = list_item.getVideoInfoTag()
        tag.setTitle("Noch keine Favoriten")
        tag.setPlot("Füge Videos über das Kontextmenü zu deinen Favoriten hinzu.")
        tag.setMediaType("video")
        xbmcplugin.addDirectoryItem(_HANDLE, "", list_item, False)

    xbmcplugin.addSortMethod(_HANDLE, xbmcplugin.SORT_METHOD_NONE)
    if account_mode or favorites_view:
        xbmcplugin.endOfDirectory(_HANDLE, cacheToDisc=False)
    else:
        xbmcplugin.endOfDirectory(_HANDLE)


def add_more_item(category, offset, query=""):
    list_item = xbmcgui.ListItem(label="... mehr")
    tag = list_item.getVideoInfoTag()
    tag.setTitle("... mehr")
    tag.setGenres(["Streams und Let's Plays"])
    tag.setMediaType("video")
    url = get_url(
        action="listing", category=category, offset=int(offset) + _SEARCH_PAGE_SIZE, search_str=query
    )
    xbmcplugin.addDirectoryItem(_HANDLE, url, list_item, True)


def add_more_game_item(game_id, game_title, offset):
    list_item = xbmcgui.ListItem(label="... mehr")
    tag = list_item.getVideoInfoTag()
    tag.setTitle("... mehr")
    tag.setGenres(["Streams und Let's Plays"])
    tag.setMediaType("video")
    url = get_url(
        action="list_game_videos",
        game_id=game_id,
        game_title=game_title,
        offset=int(offset) + _SEARCH_PAGE_SIZE,
    )
    xbmcplugin.addDirectoryItem(_HANDLE, url, list_item, True)


def handle_search_results(videos, query):
    if not videos:
        xbmc.log(
            f'[gronkh.tv] Kein Titel bei der Suche nach "{query}" gefunden',
            xbmc.LOGINFO,
        )
        list_item = xbmcgui.ListItem(label=f'Kein Titel unter "{query}" gefunden')
        tag = list_item.getVideoInfoTag()
        tag.setTitle(f'Kein Titel bei der Suche nach "{query}" gefunden')
        tag.setGenres(["Streams und Let's Plays"])
        tag.setMediaType("video")
        url = get_url(action="listing", category=_CATEGORIES[3])
        xbmcplugin.addDirectoryItem(_HANDLE, url, list_item, True)
    else:
        xbmcplugin.addSortMethod(_HANDLE, xbmcplugin.SORT_METHOD_DATEADDED)


def show_video_details(episode):
    """Zeigt erweiterte Video-Details in einem Dialog"""
    info = get_video_info(episode)
    if not info:
        xbmcgui.Dialog().notification(
            _plugin, "Details nicht verfügbar", xbmcgui.NOTIFICATION_ERROR
        )
        return

    # Informationen sammeln
    title = info.get("title", f"Episode {episode}")
    duration = seconds_to_time(info.get("source_length", 0))
    views = info.get("views", 0)
    created = info.get("created_at", "")[:10]  # Nur Datum
    resolution = f"{info.get('source_width', '?')}x{info.get('source_height', '?')}"
    fps = info.get("source_fps", "?")

    # Spiele aus Kapiteln
    games = []
    chapters = info.get("chapters", [])
    for ch in chapters:
        game = ch.get("game", {})
        if game.get("title") and game.get("title") not in games:
            games.append(game.get("title"))

    # Previous/Next
    prev_ep = info.get("previous", {})
    next_ep = info.get("next", {})

    # Dialog-Text erstellen
    details = [
        f"[B]Titel:[/B] {title}",
        f"[B]Episode:[/B] {episode}",
        f"[B]Datum:[/B] {created}",
        f"[B]Dauer:[/B] {duration}",
        f"[B]Aufrufe:[/B] {views:,}",
        f"[B]Auflösung:[/B] {resolution} @ {fps}fps",
        "",
        f"[B]Gespielte Spiele ({len(games)}):[/B]",
        ", ".join(games) if games else "Keine Spiele",
        "",
        f"[B]Kapitel ({len(chapters)}):[/B]",
    ]
    for ch in chapters:
        title, chapter_offset = _chapter_values(ch)
        offset = seconds_to_time(chapter_offset)
        details.append(f"  [{offset}] {title}")

    if prev_ep:
        details.append(f"\n[B]Vorherige Episode:[/B] {prev_ep.get('title', '?')}")
    if next_ep:
        details.append(f"[B]Nächste Episode:[/B] {next_ep.get('title', '?')}")

    xbmcgui.Dialog().textviewer(
        f"Stream-Details: Episode {episode}", "\n".join(details)
    )


def play_video(path, episode, start_offset=0, *, context=None, expected_id=None):
    """Resolve an archive stream through the existing playback pathway."""
    start_offset = _non_negative_finite(start_offset, "offset")
    xbmc.log(f"[Gronkh.tv] Playing video: {path}, episode: {episode}", xbmc.LOGINFO)

    info = get_video_info(episode)
    video_length = info.get("source_length", 0) if info else 0
    backend_video_id = info.get("id") if isinstance(info, dict) else None
    if expected_id is not None and (expected_id != _optional_uuid(backend_video_id)
                                    or path != API_BASE + catalog_playlist_path(expected_id)):
        xbmcplugin.setResolvedUrl(_HANDLE, False, listitem=xbmcgui.ListItem())
        return
    session_identity = _session_file_identity() if context else None

    play_item = xbmcgui.ListItem(path=path)
    play_item.setProperty("IsPlayable", "true")
    _configure_authenticated_playback(play_item, path)

    # Thumbnail setzen
    preview_url = info.get("preview_url", "") if info else ""
    if preview_url:
        play_item.setArt(
            {"thumb": preview_url, "poster": preview_url, "fanart": preview_url}
        )

    # Video-Info Tag setzen (Kodi 21 Style)
    tag = play_item.getVideoInfoTag()
    tag.setTitle(
        info.get("title", f"Episode {episode}") if info else f"Episode {episode}"
    )
    tag.setDuration(video_length)
    tag.setEpisode(int(episode))
    tag.setMediaType("video")

    progress_sync = _account_progress_sync()
    account_mode = progress_sync is not None or _account_progress_enabled()
    resume_record = None if account_mode else get_resume_record(episode, legacy_duration=video_length)
    resume_point = resume_record["position"] if resume_record else 0
    if start_offset == 0 and progress_sync is not None and backend_video_id:
        resume_point = _account_resume_offset(progress_sync, backend_video_id, resume_point, duration=video_length)
    xbmc.log(f"[Gronkh.tv] Resume point: {resume_point}", xbmc.LOGINFO)

    # Start-Offset (für Kapitel-Sprung oder Resume)
    if start_offset > 0:
        play_item.setProperty("StartOffset", str(start_offset))
    elif resume_point > 0:
        tag.setResumePoint(resume_point, video_length)

    watcher = watch_end(xbmc.Player, play_item) if context else None
    xbmcplugin.setResolvedUrl(_HANDLE, True, listitem=play_item)

    if not context:
        monitor_playback(episode, progress_sync=progress_sync, video_id=backend_video_id,
                         provider_duration=video_length)
    if watcher is not None:
        monitor_playback(episode, progress_sync=progress_sync, video_id=backend_video_id,
                         provider_duration=video_length,
                         media_matches=lambda _player: watcher.owns_item())
        _offer_successor(watcher, expected_id, context, None, session_identity)


def monitor_playback(
    episode, progress_sync=None, video_id=None, generation=None, *, media_matches=None, provider_duration=0
):
    args = (episode, progress_sync, video_id, generation, media_matches, provider_duration)
    if progress_sync is not None or _account_progress_enabled():
        while True:
            with progress_operation(_PROGRESS_SYNC_FILE) as acquired:
                if acquired:
                    return _monitor_playback(*args)
            if xbmc.Monitor().waitForAbort(0.1):
                return
    return _monitor_playback(*args)


def _monitor_playback(
    episode, progress_sync=None, video_id=None, generation=None, media_matches=None, provider_duration=0
):
    """Überwacht die Wiedergabe und speichert Fortschritt."""
    global _PLAYBACK_GENERATION
    if generation is None:
        generation = _begin_playback_generation()
    elif generation > _PLAYBACK_GENERATION:
        _PLAYBACK_GENERATION = generation
    if not _is_current_playback_generation(generation):
        return
    player = xbmc.Player()
    monitor = xbmc.Monitor()

    for _ in range(100):
        if player.isPlayingVideo() and (media_matches is None or media_matches(player)):
            break
        if monitor.waitForAbort(0.1):
            return
    else:
        xbmc.log("[Gronkh.tv] Playback did not start", xbmc.LOGWARNING)
        return

    try:
        media_path = player.getPlayingFile()
    except (AttributeError, RuntimeError):
        media_path = None
    latest = None
    previous_position = None
    next_save = time.monotonic() + 5
    was_paused = False
    account_mode = progress_sync is not None or _account_progress_enabled()

    try:
        while player.isPlayingVideo() and not monitor.abortRequested():
            if not _is_current_playback_generation(generation):
                return
            try:
                if media_matches is not None:
                    if progress_sync is not None and not progress_sync.is_active():
                        return
                    if not media_matches(player):
                        return
                elif media_path and player.getPlayingFile() != media_path:
                    return
                current_time = _non_negative_finite(player.getTime(), "player time")
                total_time = _non_negative_finite(
                    player.getTotalTime(), "player duration"
                )
                speed = _player_speed(player, check_kodi_pause=media_matches is not None)
                if media_matches is not None and not media_matches(player):
                    return  # Kodi may switch items between path and time reads.
                if latest and total_time == 0 and latest["duration"] > 0:
                    total_time = latest["duration"]
                if media_matches is not None and not (0 < total_time and current_time <= total_time):
                    raise ValueError("Video time is not ready")
                latest = {"position": current_time, "duration": total_time}

                event = _account_playback_event(
                    previous_position,
                    current_time,
                    total_time,
                    speed,
                )
                previous_position = current_time
                now = time.monotonic()
                if latest and not account_mode and now >= next_save:
                    save_resume_point(
                        episode, latest["position"], latest["duration"]
                    )
                    next_save = now + 5
                if (
                    latest
                    and progress_sync is not None
                    and video_id
                    and event == "pause" and not was_paused
                ):
                    state = progress_sync.record_position(
                        video_id,
                        latest["position"],
                        provider_duration,
                        event=event,
                    )
                    if state == "synchronized" and media_matches is not None:
                        _refresh_videothek_listing()
                    elif state != "synchronized":
                        xbmc.log(f"[Gronkh.tv] Account progress upload: {state}", xbmc.LOGWARNING)
                was_paused = event == "pause"
            except Exception as exc:
                xbmc.log(
                    f"[Gronkh.tv] Error in playback monitor: {exc}",
                    xbmc.LOGWARNING,
                )
            if monitor.waitForAbort(1):
                break
    finally:
        if latest and _is_current_playback_generation(generation):
            if not account_mode:
                save_resume_point(episode, latest["position"], latest["duration"])
            if progress_sync is not None and video_id and (media_matches is None or progress_sync.is_active()):
                try:
                    state = progress_sync.record_position(
                        video_id,
                        latest["position"],
                        provider_duration,
                        event="stop",
                    )
                    if state == "synchronized":
                        if media_matches is None:
                            progress_sync.flush_pending(exclude_video_id=video_id)
                            xbmc.executebuiltin("Container.Refresh")
                        else:
                            _refresh_videothek_listing()
                    else:
                        xbmc.log(f"[Gronkh.tv] Account progress upload: {state}", xbmc.LOGWARNING)
                except Exception as exc:
                    xbmc.log(
                        f"[Gronkh.tv] Could not queue account progress: {exc}",
                        xbmc.LOGWARNING,
                    )
            if not account_mode:
                xbmc.log(
                    "[Gronkh.tv] Final local resume point saved: "
                    f"{latest['position']}/{latest['duration']}", xbmc.LOGINFO,
                )


def _resume_path(episode):
    episode = _positive_int(episode, "episode")
    return os.path.join(_RESUME_DIR, f"{episode}.txt")


def _watched_path(episode):
    episode = _positive_int(episode, "episode")
    return os.path.join(_WATCHED_DIR, f"{episode}.json")


def is_watched(episode):
    try:
        return read_marker(xbmcvfs, _watched_path(episode))
    except Exception as exc:
        xbmc.log(
            f"[Gronkh.tv] Error reading watched state for episode {episode}: {exc}",
            xbmc.LOGERROR,
        )
        return False


def mark_watched(episode):
    try:
        write_marker(xbmcvfs, _WATCHED_DIR, _watched_path(episode))
        return True
    except Exception as exc:
        xbmc.log(
            f"[Gronkh.tv] Error saving watched state for episode {episode}: {exc}",
            xbmc.LOGERROR,
        )
        return False


def clear_watched(episode):
    try:
        return remove_marker(xbmcvfs, _watched_path(episode))
    except Exception as exc:
        xbmc.log(
            f"[Gronkh.tv] Error deleting watched state for episode {episode}: {exc}",
            xbmc.LOGERROR,
        )
        return False


def get_resume_record(episode, legacy_duration=0):
    path = _resume_path(episode)
    try:
        record = read_record(xbmcvfs, path, legacy_duration=legacy_duration)
        if record and is_completed(record):
            if not mark_watched(episode):
                return record
            if not remove_record(xbmcvfs, path):
                xbmc.log(
                    f"[Gronkh.tv] Could not remove completed resume record: {path}",
                    xbmc.LOGERROR,
                )
            return None
        return record
    except Exception as e:
        xbmc.log(
            f"[Gronkh.tv] Error getting resume record for episode {episode}: {str(e)}",
            xbmc.LOGERROR,
        )
        return None


def get_resume_point(episode, legacy_duration=0):
    record = get_resume_record(episode, legacy_duration=legacy_duration)
    return record["position"] if record else 0


def save_resume_point(episode, current_time, total_time):
    path = _resume_path(episode)
    try:
        record = {
            "position": _non_negative_finite(current_time, "resume position"),
            "duration": _non_negative_finite(total_time, "resume duration"),
        }
        existing = get_resume_record(episode, legacy_duration=record["duration"])
        if existing and existing["position"] > 0 and record["position"] == 0:
            return False
        if is_completed(record):
            return mark_watched(episode) and remove_record(xbmcvfs, path)
        write_record(
            xbmcvfs,
            _RESUME_DIR,
            path,
            record["position"],
            record["duration"],
        )
        return True
    except Exception as e:
        xbmc.log(
            f"[Gronkh.tv] Error saving resume point for episode {episode}: {str(e)}",
            xbmc.LOGERROR,
        )
        return False


def get_total_time(episode):
    try:
        with xbmcvfs.File(
            f"special://profile/addon_data/plugin.video.gronkhtv/total_times/{episode}.txt"
        ) as f:
            return float(f.read() or "0")
    except Exception as e:
        xbmc.log(
            f"[Gronkh.tv] Error getting total time for episode {episode}: {str(e)}",
            xbmc.LOGERROR,
        )
        return 0


def jump_to_chapter(params):
    episode = _positive_int(params.get("episode"), "episode")
    offset = _non_negative_finite(params.get("offset"), "offset")
    xbmc.log(
        f"[Gronkh.tv] Jumping to chapter in episode {episode} at offset {offset}",
        xbmc.LOGINFO,
    )
    player = xbmc.Player()
    progress_sync, video_id, duration = _playback_sync_context(episode)
    url = get_playlist_url(episode)
    xbmc.log(f"[Gronkh.tv] Starting playback of {url}", xbmc.LOGINFO)
    _play_direct(url, player)

    if _seek_to_offset(player, offset, expected_path=url):
        _monitor_episode(episode, progress_sync, video_id, duration)
        return True
    _stop_failed_playback(player)
    _report_seek_failure("Kapitelsprung fehlgeschlagen")
    return False


def router(paramstring):
    pairs = parse_qsl(paramstring, keep_blank_values=True)
    private = ("action", "continue_play") in pairs
    xbmc.log(f"[Gronkh.tv] Router called with params: {'continue_play' if private else paramstring}", xbmc.LOGINFO)
    params = {}
    for key, value in pairs:
        if key in _PLAYLIST_CONTEXT_KEYS or (private and key in ("id", "selection", "after")):
            params[key] = "" if key in params else value
        elif value:
            params[key] = value

    action_handlers = {
        "listing": handle_listing,
        "stream_archive": _stream_archive,
        "continue_watching": _continue_directory,
        "recent_uploads": _videothek_directory,
        "continue_play": _videothek_play,
        "play": handle_play,
        "play_resume": handle_play_resume,
        "play_from_start": handle_play_from_start,
        "mark_watched": handle_mark_watched,
        "reset_resume": handle_reset_resume,
        "reset_account_resume": handle_reset_account_resume,
        "jump_to_chapter": jump_to_chapter,
        "add_favorite": handle_add_favorite,
        "remove_favorite": handle_remove_favorite,
        "show_details": handle_show_details,
        "show_live_stream": handle_show_live_stream,
        "list_game_videos": handle_list_game_videos,
        "videothek": _videothek_directory,
        "videothek_videos": _videothek_directory,
        "videothek_search": _videothek_search,
        "videothek_tags": _videothek_directory,
        "videothek_series": _videothek_directory,
        "videothek_games": _videothek_directory,
        "videothek_seasons": _videothek_directory,
        "videothek_playlists": _videothek_directory,
        "videothek_playlist_videos": _videothek_directory,
        "videothek_details": _videothek_details,
        "videothek_play": _videothek_play,
        "account_login": handle_account_login,
        "account_logout": handle_account_logout,
        "account_status": handle_account_status,
        "open_settings": handle_open_settings,
        "open_twitch_settings": handle_open_twitch_settings,
    }

    try:
        if params:
            action = params.get("action")
            if action in action_handlers:
                action_handlers[action](params)
            else:
                raise ValueError(f"Invalid action: {action}")
        else:
            list_categories()
    except Exception as e:
        xbmc.log(f"[Gronkh.tv] Error in router: {str(e)}", xbmc.LOGERROR)
        import traceback

        xbmc.log(f"[Gronkh.tv] Traceback: {traceback.format_exc()}", xbmc.LOGERROR)

    xbmc.log("[Gronkh.tv] Router finished", xbmc.LOGINFO)


def _videothek_folder(label, action, *, is_folder=True, **params):
    xbmcplugin.addDirectoryItem(_HANDLE, get_url(action=action, **params),
                                xbmcgui.ListItem(label=label), is_folder)


def _videothek_notice(message):
    xbmcgui.Dialog().notification(_plugin, _addon.getLocalizedString(message), xbmcgui.NOTIFICATION_WARNING)


class _ContinueAccount:
    def __init__(self):
        self.identity = _session_file_identity()
        self.check_file()
        self.session = GronkhTVSession(_ACCOUNT_COOKIE_FILE)
        self.check_file()
        self.user = self.session.current_user(timeout=2)
        self.account_id = _account_id(self.user)
        if self.account_id is None:
            raise AuthenticationError("GronkhTV login required")
        self.check_file()
        self.remaining = 12
        self.deadline = time.monotonic() + 6
        self.limited = False

    def check_file(self):
        if self.identity is None or self.identity != _session_file_identity():
            raise AuthenticationError("GronkhTV login changed")

    def verify(self):
        self.check_file()
        if _account_id(self.session.current_user(timeout=2)) != self.account_id:
            raise AuthenticationError("GronkhTV login changed")
        self.check_file()

    def read(self, path, timeout=2):
        self.check_file()
        try:
            return self.session.request_json(path, timeout=timeout)
        finally:
            self.check_file()

    def read_proof(self, path):
        timeout = min(2, self.deadline - time.monotonic())
        if self.remaining == 0 or timeout <= 0:
            self.limited = True
            raise RuntimeError("Successor request budget exhausted")
        self.remaining -= 1
        return self.read(path, timeout)

    def selection(self, requested=None):
        # Kodi re-invokes the plugin on selection. Keep the account binding only in RAM.
        window = xbmcgui.Window(10000)
        fingerprint = sha256(repr((self.identity, self.account_id)).encode()).hexdigest()
        saved, _, nonce = window.getProperty(_CONTINUE_SELECTION).partition(":")
        if requested is not None:
            if saved != fingerprint or not nonce or requested != nonce:
                raise AuthenticationError("GronkhTV selection expired")
        elif saved != fingerprint or not nonce:
            nonce = uuid4().hex
            self.check_file()
            window.setProperty(_CONTINUE_SELECTION, f"{fingerprint}:{nonce}")
        return nonce


def _continue_successor(read, source, expected=None):
    detail = catalog_video_by_id(source, get=read, history=True)
    if detail["episode"] is not None or not _account_watched(detail["account_progress"], detail["video_length"]):
        return None
    # History doesn't establish a flat playlist entry. Only the canonical season may be proved.
    result = catalog_successor(source, {}, detail, get=read)
    if result is None:
        return None
    _, route = result
    if expected is not None and route["id"] != expected:
        return None
    target = catalog_video_by_id(route["id"], get=read, history=True)
    progress = target["account_progress"]
    if (target["episode"] is not None or target["series_id"] != route["series"]
            or target["season_id"] != route["season"] or not target["title"].strip()
            or progress["state"] == "unavailable" or _account_watched(progress, target["video_length"])):
        return None
    return target, _playback_context(route)


def _continue_directory(_params):
    xbmcplugin.setPluginCategory(_HANDLE, _addon.getLocalizedString(30323))
    xbmcplugin.setContent(_HANDLE, "videos")
    succeeded = False
    try:
        account = _ContinueAccount()
        # History can exceed the normal read timeout; pagination still caps it at two GETs.
        history, more = catalog_watch_history(lambda path: account.read(path, timeout=6))
        major = xbmc.getInfoLabel("System.BuildVersion").partition(".")[0]
        native_bookmark = major.isdecimal() and int(major) >= 21
        selection = account.selection()
        items = {}
        for video in history:
            after = None
            progress = video["account_progress"]
            duration = video["video_length"]
            if _account_watched(progress, duration):
                if video["episode"] is not None or not video["series_id"] or not video["season_id"]:
                    continue
                after = video["id"]
                try:
                    successor = _continue_successor(account.read_proof, after)
                except AuthenticationError:
                    raise
                except (RuntimeError, ValueError, HTTPException):
                    continue  # An unproved successor must not hide independent resume entries.
                if successor is None:
                    continue
                video, _ = successor
                progress = video["account_progress"]
                duration = video["video_length"]
            elif progress["state"] != "valid" or not (0 < progress["offset"] < duration):
                continue
            video_id = video["id"]
            if video_id in items:
                continue
            label = _addon.getLocalizedString(30327).format(title=video["title"]) if after else video["title"]
            item = xbmcgui.ListItem(label=label)
            item.setProperty("IsPlayable", "false")
            item.setProperty("OverrideInfotag", "true")
            if video["preview_url"]:
                item.setArt({"thumb": video["preview_url"]})
            tag = _videothek_tag(item, video)
            if not native_bookmark:
                tag.setResumePoint(0, max(1, duration))
            offset = _videothek_apply_progress(tag, progress, duration, resume=native_bookmark)
            if offset and not native_bookmark:
                item.setProperty("WatchedProgress", str(max(1, int(100 * offset / duration))))
            route = dict(action="continue_play", id=video_id, selection=selection)
            if after:
                route["after"] = after
            items[video_id] = get_url(**route), item

        account.verify()
        for url, item in items.values():
            account.check_file()
            xbmcplugin.addDirectoryItem(_HANDLE, url, item, False)
        account.check_file()
        if more or account.limited:
            _videothek_notice(30325)
        elif not items:
            _videothek_notice(30326 if history else 30324)
        succeeded = True
    except AuthenticationError:
        _videothek_notice(30310)
    except (RuntimeError, ValueError, HTTPException):
        _videothek_notice(30309)
    finally:
        xbmcplugin.addSortMethod(_HANDLE, xbmcplugin.SORT_METHOD_NONE)
        xbmcplugin.endOfDirectory(_HANDLE, succeeded=succeeded, cacheToDisc=False)


def _videothek_directory(params):
    action = params["action"]
    xbmcplugin.setPluginCategory(_HANDLE, _addon.getLocalizedString(
        30329 if action == "recent_uploads" else
        30314 if action in ("videothek_playlists", "videothek_playlist_videos") else 30312))
    xbmcplugin.setContent(_HANDLE, "videos")
    succeeded = False
    try:
        if action == "videothek":
            for label, route, arguments in (
                (30301, "videothek_videos", {}),
                (30302, "videothek_videos", {"order": "views"}),
                (30303, "videothek_search", {}),
                (30304, "videothek_tags", {}),
                (30305, "videothek_series", {}),
                (30306, "videothek_games", {}),
            ):
                _videothek_folder(_addon.getLocalizedString(label), route,
                                  is_folder=route != "videothek_search", **arguments)
        elif action == "videothek_tags":
            for tag, title in catalog_tags():
                _videothek_folder(title, "videothek_videos", tag=tag)
        elif action in ("videothek_games", "videothek_series"):
            rows, more, complete = catalog_series(params.get("page", 1))
            game = params.get("game")
            if action == "videothek_games":
                games = {}
                for row in rows:
                    if row["slug"]:
                        games.setdefault(row["slug"], []).append(row)
                for slug, matches in games.items():
                    title = next((row["game"] for row in reversed(matches) if row["game"]), "")
                    if not title:
                        continue
                    if complete and len(matches) == 1 and matches[0]["season_count"] == 1:
                        series = matches[0]["id"]
                        try:
                            seasons = catalog_seasons(series, single=True)
                        except (RuntimeError, ValueError, HTTPException):
                            seasons = []
                        if seasons:
                            _videothek_folder(title, "videothek_videos", series=series, season=seasons[0]["id"])
                            continue
                    # Start at page 1: matching series can precede this page.
                    _videothek_folder(title, "videothek_series", game=slug)
            else:
                for row in rows:
                    if not game or row["slug"] == game:
                        _videothek_folder(row["title"], "videothek_seasons", series=row["id"])
            _videothek_more(params, more)
        elif action == "recent_uploads":
            groups = catalog_recent_uploads()
            if "group" in params:
                _, rows = groups.get(_optional_uuid(params["group"]), (None, []))
                _list_videothek_videos(params, recent_rows=rows)
            else:
                for group, (title, _) in groups.items():
                    _videothek_folder(title, action, group=group)
                if not groups:
                    _videothek_notice(30308)
        elif action == "videothek_playlists":
            playlists, more = catalog_playlists(params.get("page", 1))
            for playlist, (title, seasonal) in playlists.items():
                if seasonal:
                    _videothek_folder(title, "videothek_seasons", series=playlist)
                else:
                    _videothek_folder(title, "videothek_playlist_videos", playlist=playlist)
            _videothek_more(params, more)
        elif action in ("videothek_seasons", "videothek_playlist_videos"):
            playlist = catalog_playlist(params.get("series") if action == "videothek_seasons" else params.get("playlist"))
            playlist_id = playlist["id"]
            if playlist["is_season_mode"]:
                for season in catalog_seasons(playlist_id):
                    _videothek_folder(season["title"], "videothek_videos", series=playlist_id, season=season["id"])
            else:
                _list_videothek_videos(dict(action="videothek_playlist_videos", playlist=playlist_id,
                                            page=params.get("page", 1)))
        else:
            _list_videothek_videos(params)
        succeeded = True
    except (SessionError, RuntimeError, ValueError, HTTPException):
        _videothek_notice(30309)
    finally:
        if action == "recent_uploads" and "group" in params:
            # Keep the dated row label instead of Kodi's default VideoInfoTag title.
            xbmcplugin.addSortMethod(_HANDLE, xbmcplugin.SORT_METHOD_NONE, labelMask="%L")
        else:
            xbmcplugin.addSortMethod(_HANDLE, xbmcplugin.SORT_METHOD_NONE)
        xbmcplugin.endOfDirectory(_HANDLE, succeeded=succeeded, cacheToDisc=False)


def _videothek_more(params, page):
    if page is not None:
        next_params = page if isinstance(page, dict) else {"page": page}
        _videothek_folder(_addon.getLocalizedString(30307), **{**params, **next_params})


def _videothek_search(_params):
    query = xbmcgui.Dialog().input(_addon.getLocalizedString(30303), type=xbmcgui.INPUT_ALPHANUM).strip()
    if query:
        # Kodi can reopen the results path after playback without prompting again.
        xbmc.executebuiltin(f'Container.Update({get_url(action="videothek_videos", query=query)})')


def _refresh_videothek_listing():
    base, _, query = xbmc.getInfoLabel("Container.FolderPath").partition("?")
    if base == _URL and dict(parse_qsl(query)).get("action") in (
        "videothek_videos", "videothek_playlist_videos", "videothek_seasons", "recent_uploads",
    ):
        xbmc.executebuiltin("Container.Refresh")


def _list_videothek_videos(params, *, recent_rows=None):
    playlist = _optional_uuid(params.get("playlist"))
    cursor = params.get("cursor", "")
    # Keep stored raw search continuations valid; only the menu entry starts the new ranking.
    ranked = (recent_rows is None and params.get("order") == "views"
              and not any(k in params for k in ("query", "tag", "series", "season", "playlist"))
              and (cursor.startswith(OFFICIAL_VIEWS_CURSOR) or not cursor and str(params.get("page", 1)) == "1"))
    if recent_rows is not None:
        rows, more = recent_rows, None
    elif playlist:
        rows, more = catalog_playlist_videos(playlist, params.get("page", 1))
    elif ranked:
        xbmcplugin.setPluginCategory(_HANDLE, _addon.getLocalizedString(30302))
        rows, more = catalog_official_views(params.get("page", 1), cursor)
        if rows is None:
            _videothek_folder(_addon.getLocalizedString(30322), "videothek_videos", order="views")
            return
    else:
        rows, more = catalog_videos(**{key: params[key] for key in ("page", "query", "tag", "order", "series", "season", "cursor")
                                       if key in params})
    series, season = _optional_uuid(params.get("series")), _optional_uuid(params.get("season"))
    session = _session_file_identity() if _account_progress_enabled() else None
    progress = _listing_account_progress(rows, uuid_only=True) if rows else {}
    account_mode = _account_progress_enabled()
    instance = uuid4().hex if account_mode else None
    if account_mode:
        xbmcplugin.setProperty(_HANDLE, _WATCHED_LIST_INSTANCE, instance)
    major = xbmc.getInfoLabel("System.BuildVersion").partition(".")[0]
    # Nexus opens the native resume menu even on non-playable plugin rows.
    native_bookmark = major.isdecimal() and int(major) >= 21

    @lru_cache(maxsize=None)
    def verified_jump(series_id, season_id):
        try:
            return catalog_season_context(series_id, season_id) or {}
        except (RuntimeError, ValueError, HTTPException):
            return {}

    for video in rows:
        video_id = video["id"]
        duration = video["video_length"]
        remote = progress.get(video_id)
        label = f'{video["upload_date"]} · {video["title"]}' if recent_rows is not None else video["title"]
        item = xbmcgui.ListItem(label=label)
        # A playable listing bookmark lets Kodi ask before we can read fresh progress.
        item.setProperty("IsPlayable", "false")
        item.setProperty("OverrideInfotag", "true")
        if video["preview_url"]:
            item.setArt({"thumb": video["preview_url"]})
        tag = _videothek_tag(item, video)
        if not native_bookmark:
            # Nexus treats a zero bookmark with a positive total as set: no DB fallback, no native prompt.
            tag.setResumePoint(0, max(1, duration))
        offset = _videothek_apply_progress(tag, remote, duration, resume=native_bookmark)
        if offset and not native_bookmark:
            item.setProperty("WatchedProgress", str(max(1, int(100 * offset / duration))))
        if account_mode and not remote:
            plot = video["series_title"] or video["description"]
            tag.setPlot("\n\n".join(filter(None, (_addon.getLocalizedString(30231), plot))))
        episode = video["episode"]
        playback_context = {}
        if recent_rows is not None:
            playback_context = video["playback_context"]
        elif playlist:
            playback_context = {"playlist": playlist, "entry": video["entry"]}
        elif series and season:
            playback_context = {"series": series, "season": season}
        details = (get_url(action="show_details", episode=episode) if episode is not None
                   else get_url(action="videothek_details", id=video_id))
        context = [(details_label(), f"RunPlugin({details})")]
        if account_mode and not _account_watched(remote or {}, duration):
            context.append(_mark_watched_menu(episode=episode, video_id=video_id))
        if account_mode and (reset := _resume_reset_menu(item, remote or {}, duration,
                                                        episode, video_id, session, instance)):
            context.append(reset)
        jump_context = playback_context
        if ranked:
            jump_context = {"series": video["series_id"], "season": video["season_id"]}
        elif not jump_context and video["series_id"]:
            try:
                detail = catalog_video_by_id(video_id)
            except (RuntimeError, ValueError, HTTPException):
                pass  # An optional context menu must not break the listing.
            else:
                if detail["series_id"] and detail["season_id"]:
                    jump_context = verified_jump(detail["series_id"], detail["season_id"])
        for label, action, target in playlist_jumps(jump_context):
            context.append((_addon.getLocalizedString(label), f"Container.Update({get_url(action=action, **target)})"))
        item.addContextMenuItems(context)
        if recent_rows is not None and "playlist" in playback_context:
            playback_context = {}  # Flat membership is for navigation, not continuation.
        if episode is None:
            route = get_url(action="videothek_play", id=video_id, **playback_context)
        else:
            route = get_url(action="play", video=episode, id=video_id, **playback_context)
            item.setProperty("IsPlayable", "true")
        xbmcplugin.addDirectoryItem(_HANDLE, route, item, False)
    _videothek_more(params, more)
    if not rows and more is None:
        _videothek_notice(30308)


def _videothek_session():
    if not os.path.exists(_ACCOUNT_COOKIE_FILE):
        raise AuthenticationError("GronkhTV login required")
    _account_session.current_user()
    return _account_session


def _videothek_details(params):
    try:
        video = catalog_video_by_id(params.get("id"), _videothek_session())
        details = "\n\n".join(text for text in (video["series_title"], video["description"]) if text)
        xbmcgui.Dialog().textviewer(video["title"], details)
    except AuthenticationError:
        _videothek_notice(30310)
    except (SessionError, ValueError):
        _videothek_notice(30309)


def _videothek_tag(item, video):
    tag = item.getVideoInfoTag()
    tag.setTitle(video["title"])
    tag.setMediaType("video")
    tag.setDuration(video["video_length"])
    tag.setPlot(video["series_title"] or video["description"])
    return tag


def _videothek_apply_progress(tag, progress, duration, *, resume=True):
    if not progress or progress.get("state") != "valid":
        return 0
    watched = _account_watched(progress, duration)
    tag.setPlaycount(int(watched))
    if not watched and duration > 0 and progress["offset"] > 0:
        if resume:
            tag.setResumePoint(progress["offset"], duration)
        return progress["offset"]
    return 0


def _playback_context(params):
    return {key: params[key] for key in _PLAYLIST_CONTEXT_KEYS if key in params}


def _offer_successor(watcher, video_id, context, detail, session_identity):
    monitor = xbmc.Monitor()

    def valid():
        return watcher.ready(monitor) and _session_file_identity() == session_identity

    try:
        if not watcher.wait(monitor) or not valid():
            return
        successor = catalog_successor(video_id, context, detail, valid=valid)
        if successor and valid():
            title, route = successor
            message = _addon.getLocalizedString(30320).format(title=title)
            if not xbmcgui.Dialog().yesno(_plugin, message):
                return
            # Kodi can show the confirmation while the queued listing refresh is still busy.
            while xbmc.getCondVisibility("Window.IsActive(busydialog)"):
                if monitor.waitForAbort(0.1) or not valid():
                    return
            if valid():
                xbmc.executebuiltin(f"PlayMedia({get_url(**route)},noresume)")
    except (RuntimeError, ValueError, HTTPException) as exc:
        # This optional lookup cannot invalidate playback that already resolved.
        xbmc.log(f"[Gronkh.tv] Continuation unavailable ({type(exc).__name__})", xbmc.LOGWARNING)


def _videothek_media_matches(player, url, video_id, context):
    try:
        path = player.getPlayingFile().partition("|")[0]
        if path == url:
            return True
        base, _, query = path.partition("?")
        route = dict(context, action="videothek_play", id=video_id)
        return base == _URL and sorted(parse_qsl(query, keep_blank_values=True)) == sorted(route.items())
    except (AttributeError, RuntimeError, ValueError):
        return False


def _videothek_play(params):
    continuing = params.get("action") == "continue_play"
    try:
        path = catalog_playlist_path(params.get("id"))
        video_id = _optional_uuid(params["id"])
        context = {} if continuing else _playback_context(params)
        after = None
        if continuing:
            selection = params.get("selection", "")
            if len(selection) != 32 or not all(char in "0123456789abcdef" for char in selection):
                raise AuthenticationError("GronkhTV selection expired")
            if "after" in params:
                after = _optional_uuid(params["after"])
                if after is None or after == video_id:
                    raise ValueError("Invalid continuation source")
        if _HANDLE == -1:
            # Non-playable plugin rows run as scripts. Resolve the same UUID on
            # a fresh item without the listing bookmark or a native resume menu.
            route_params = dict(action="continue_play" if continuing else "videothek_play", id=video_id, **context)
            if continuing:
                route_params["selection"] = selection
                if after:
                    route_params["after"] = after
            route = get_url(**route_params)
            xbmc.executebuiltin(f"PlayMedia({route},noresume)")
            return
        if continuing:
            account = _ContinueAccount()
            account.selection(selection)
            session, user, identity = account.session, account.user, account.identity
            if after:
                successor = _continue_successor(account.read_proof, after, expected=video_id)
                account.check_file()
                if successor is None:
                    raise ValueError("Continuation no longer available")
                video, context = successor
            else:
                video = catalog_video_by_id(video_id, get=account.read, history=True)
            account.verify()
        else:
            identity = _session_file_identity()
            if identity is None:
                raise AuthenticationError("GronkhTV login required")
            session = GronkhTVSession(_ACCOUNT_COOKIE_FILE)
            user = session.current_user()
            video = catalog_video_by_id(params.get("id"), session)
            video_id = video["id"]
        url = API_BASE + path
        item = xbmcgui.ListItem(label=video["title"], path=url)
        if preview_url := video["preview_url"]:
            item.setArt({"thumb": preview_url, "landscape": preview_url})
        if not _configure_authenticated_playback(item, url, require_cookie=True, session=session):
            _videothek_notice(30311)
        elif session.request_bytes(path).startswith(b"#EXTM3U"):
            progress = None
            progress_sync = _bound_progress_sync(session, user, identity)
            if continuing:
                account.check_file()
                progress = video["account_progress"]
            elif progress_sync is not None:
                progress = ResumeStartController(progress_sync, video_id).resolve(
                    local_offset=0, aborted=xbmc.Monitor().abortRequested,
                )

            watcher = None

            def media_matches(player):
                if watcher is not None:
                    return watcher.owns_item()
                return _videothek_media_matches(player, url, video_id, context)

            if progress_sync is None or not progress_sync.is_active():
                progress_sync = None
                if not continuing:
                    progress = None
            duration = video["video_length"]
            choice = None
            if ((continuing or progress_sync is not None) and progress and progress.get("state") == "valid" and duration > 0
                    and progress["offset"] > 0 and not _account_watched(progress, duration)):
                position = seconds_to_time(int(progress["offset"]))
                choice = xbmcgui.Dialog().select(video["title"], [
                    xbmc.getLocalizedString(12022).format(position),
                    xbmc.getLocalizedString(12021),
                ])
                if choice not in (0, 1):
                    xbmcplugin.setResolvedUrl(_HANDLE, False, listitem=xbmcgui.ListItem())
                    return
            # A same-item replay is ambiguous while Kodi still plays the old item.
            player = xbmc.Player() if progress_sync is not None else None
            already_playing = player is not None and player.isPlayingVideo() and media_matches(player)
            if progress_sync is not None and not progress_sync.is_active():
                if choice is not None:
                    xbmcplugin.setResolvedUrl(_HANDLE, False, listitem=xbmcgui.ListItem())
                    return
                progress = progress_sync = None
            resume = choice == 0
            _videothek_apply_progress(_videothek_tag(item, video), progress, duration, resume=resume)
            if not resume:
                # Kodi applies StartPercent before following its Resume sentinel to a local bookmark.
                item.setProperty("StartPercent", "0")
            item.setProperty("IsPlayable", "true")
            if continuing:
                account.verify()
            if _session_file_identity() != identity:
                raise AuthenticationError("GronkhTV login changed before playback")
            watcher = watch_end(xbmc.Player, item) if context or (video["series_id"] and video["season_id"]) else None
            xbmcplugin.setResolvedUrl(_HANDLE, True, listitem=item)
            if progress_sync is not None and not already_playing:
                monitor_playback(None, progress_sync=progress_sync, video_id=video_id,
                                 media_matches=media_matches, provider_duration=duration)
            if watcher is not None:
                _offer_successor(watcher, video_id, context, video, identity)
            return
        else:
            _videothek_notice(30309)
    except AuthenticationError:
        _videothek_notice(30310)
    except (SessionError, ValueError, RuntimeError, HTTPException):
        _videothek_notice(30309)
    if _HANDLE != -1:
        xbmcplugin.setResolvedUrl(_HANDLE, False, listitem=xbmcgui.ListItem())


def handle_listing(params):
    category = params.get("category", "")
    list_videos(category, params.get("offset", "0"), params.get("search_str", ""))


def handle_play(params):
    episode = _positive_int(params.get("video"), "episode")
    context = _playback_context(params)
    if context:
        video_id = _optional_uuid(params.get("id"))
        if not video_id:
            xbmcplugin.setResolvedUrl(_HANDLE, False, listitem=xbmcgui.ListItem())
            return
        play_video(get_playlist_url(episode), episode, context=context, expected_id=video_id)
    else:
        play_video(get_playlist_url(episode), episode)


def handle_add_favorite(params):
    """Fügt ein Video zu den Favoriten hinzu"""
    episode = _positive_int(params.get("episode"), "episode")
    video_data_str = params.get("video_data", "")
    if video_data_str:
        from urllib.parse import unquote

        video_data = json.loads(unquote(video_data_str))
    else:
        # Fallback: Video-Info holen
        info = get_video_info(episode)
        video_data = {
            "episode": episode,
            "title": info.get("title", f"Episode {episode}")
            if info
            else f"Episode {episode}",
            "preview_url": info.get("preview_url", "") if info else "",
            "video_length": info.get("source_length", 0) if info else 0,
            "views": info.get("views", 0) if info else 0,
            "created_at": info.get("created_at", "") if info else "",
            "tags": info.get("tags", []) if info else [],
        }
    add_to_favorites(episode, video_data)


def handle_remove_favorite(params):
    """Entfernt ein Video aus den Favoriten"""
    episode = _positive_int(params.get("episode"), "episode")
    remove_from_favorites(episode)


def handle_show_details(params):
    """Zeigt Video-Details an"""
    episode = _positive_int(params.get("episode"), "episode")
    show_video_details(episode)


def handle_show_live_stream(params):
    """Starts a promoted channel through plugin.video.twitch."""
    stream_url = twitch_plugin_url(params)
    xbmc.executebuiltin(f"PlayMedia({stream_url})")


def handle_account_login(params=None):
    existing_user = _read_account_user()
    if existing_user:
        xbmc.executebuiltin("Container.Refresh")
        return

    dialog = xbmcgui.Dialog()
    saved_login = _addon.getSetting("account_email")
    login = dialog.input(
        _addon.getLocalizedString(30201),
        defaultt=saved_login,
        type=xbmcgui.INPUT_ALPHANUM,
    ).strip()
    if not login:
        return

    password = dialog.input(
        _addon.getLocalizedString(30213),
        type=xbmcgui.INPUT_ALPHANUM,
        option=xbmcgui.ALPHANUM_HIDE_INPUT,
    )
    if not password:
        return

    try:
        result = _account_session.login(login, password)
        if result.requires_two_factor:
            code = dialog.input(
                _addon.getLocalizedString(30214),
                type=xbmcgui.INPUT_ALPHANUM,
            ).strip()
            if not code:
                _account_session.clear()
                configure_account_session(None)
                _addon.setSetting("account_session_present", "false")
                _addon.setSetting("account_logged_in", "false")
                _set_account_status(_addon.getLocalizedString(30209))
                dialog.notification(
                    _plugin,
                    _addon.getLocalizedString(30215),
                    xbmcgui.NOTIFICATION_WARNING,
                )
                return
            result = _account_session.login(
                login,
                password,
                two_factor_code=code,
            )

        if not result.authenticated:
            raise AuthenticationError(_addon.getLocalizedString(30216))
        configure_account_session(_account_session)
        _addon.setSetting("account_email", login)
        _addon.setSetting("account_session_present", "true")
        _addon.setSetting("account_logged_in", "true")
        name = _account_name(result.user)
        status = (
            f"{_addon.getLocalizedString(30211)}: {name}"
            if name
            else _addon.getLocalizedString(30211)
        )
        _set_account_status(status)
        dialog.notification(
            _plugin,
            status,
            xbmcgui.NOTIFICATION_INFO,
        )
        xbmc.executebuiltin("Container.Refresh")
    except (AuthenticationError, SessionError, ValueError) as exc:
        _account_session.clear()
        configure_account_session(None)
        _addon.setSetting("account_session_present", "false")
        _addon.setSetting("account_logged_in", "false")
        _set_account_status(_addon.getLocalizedString(30209))
        diagnostic = (
            exc.auth_diagnostic()
            if isinstance(exc, SessionError)
            else "unavailable"
        )
        xbmc.log(
            f"[Gronkh.tv] Account login failed: {diagnostic}",
            xbmc.LOGWARNING,
        )
        message = _addon.getLocalizedString(30216)
        if diagnostic != "unavailable":
            message = f"{message} ({diagnostic})"
        dialog.notification(
            _plugin,
            message,
            xbmcgui.NOTIFICATION_ERROR,
        )


def handle_account_logout(params=None):
    dialog = xbmcgui.Dialog()
    if not dialog.yesno(_plugin, _addon.getLocalizedString(30217)):
        return
    try:
        _account_session.logout()
    except SessionError:
        # logout() already removed its old local state before dispatch.
        xbmc.log("[Gronkh.tv] Remote logout failed", xbmc.LOGWARNING)
    if os.path.exists(_ACCOUNT_COOKIE_FILE):
        # A newer invocation saved a session while the old logout was in flight.
        # Do not erase its cookie or overwrite its confirmed account indicator.
        xbmc.executebuiltin("Container.Refresh")
        return
    configure_account_session(None)
    _addon.setSetting("account_session_present", "false")
    _addon.setSetting("account_logged_in", "false")
    _set_account_status(_addon.getLocalizedString(30209))
    dialog.notification(
        _plugin,
        _addon.getLocalizedString(30218),
        xbmcgui.NOTIFICATION_INFO,
    )
    xbmc.executebuiltin("Container.Refresh")


def handle_account_status(params=None):
    user = _read_account_user()
    if not _setting_enabled("sync_watch_progress"):
        status = _addon.getLocalizedString(30220)
    elif not user:
        status = _addon.getLocalizedString(30223)
    else:
        try:
            state = SyncStore(_PROGRESS_SYNC_FILE).display_status(_account_id(user))
        except Exception:
            state = "pending"
        labels = {
            "synchronized": 30221,
            "pending": 30222,
            "authentication_required": 30223,
        }
        status = _addon.getLocalizedString(labels.get(state, 30222))
    notification = xbmcgui.NOTIFICATION_INFO if user else xbmcgui.NOTIFICATION_WARNING
    xbmcgui.Dialog().notification(_plugin, status, notification)


def handle_open_settings(params=None):
    _read_account_user()
    _addon.openSettings()


def handle_open_twitch_settings(params=None):
    xbmc.executebuiltin("Addon.OpenSettings(plugin.video.twitch)")


def handle_list_game_videos(params):
    """Zeigt alle Videos für ein bestimmtes Spiel"""
    game_id = params["game_id"]
    game_title = params.get("game_title", "Spiel")

    list_videos(game_title, params.get("offset", "0"), game_id=game_id)


def handle_play_resume(params):
    """Video an gespeicherter Position fortsetzen"""
    episode = _positive_int(params.get("episode"), "episode")
    progress_sync, video_id, duration = _playback_sync_context(episode)
    if progress_sync is not None and video_id:
        resume_point = _account_resume_offset(progress_sync, video_id, 0, duration=duration)
    elif _account_progress_enabled():
        _report_seek_failure("Kontofortschritt nicht verfügbar")
        return False
    else:
        resume_record = get_resume_record(episode)
        resume_point = resume_record["position"] if resume_record else 0
    url = get_playlist_url(episode)
    player = _play_direct(url)

    if resume_point == 0 or _seek_to_offset(player, resume_point, expected_path=url):
        _monitor_episode(episode, progress_sync, video_id, duration)
        return True
    _stop_failed_playback(player)
    _report_seek_failure("Fortsetzen fehlgeschlagen")
    return False


def _watched_listing_key(url):
    base, _, query = url.partition("?")
    params = parse_qsl(query, keep_blank_values=True)
    if base != _URL or dict(params).get("action") not in {
        "listing", "list_game_videos", "videothek_videos", "videothek_playlist_videos", "videothek_seasons",
    }:
        return None
    return sha256(urlencode(sorted(params)).encode()).hexdigest()


def _invoked_watched_listing():
    return _watched_listing_key(_URL + sys.argv[2]) if len(sys.argv) > 2 else None


def _matches_watched_readback(video, confirmed):
    if video.get("id"):
        return video["id"] == confirmed["id"]
    return confirmed["episode"] is not None and video.get("episode") == confirmed["episode"]


def _watched_readback(videos):
    """Share the server read during GUI dispatch; directory readers never consume it."""
    listing = _invoked_watched_listing()
    if not listing:
        return None
    window = xbmcgui.Window(xbmcgui.getCurrentWindowId())
    value = window.getProperty(_WATCHED_READBACK)
    if not value:
        return None
    confirmed = json.loads(value)
    if (confirmed["expires"] >= time.monotonic()
            and tuple(confirmed["session"]) == _session_file_identity()
            and listing == confirmed["listing"]
            and listing == _watched_listing_key(xbmc.getInfoLabel("Container.FolderPath"))
            and any(isinstance(video, dict) and _matches_watched_readback(video, confirmed) for video in videos)):
        return confirmed
    return None


def _refresh_watched_listing(window_id, instance, confirmed):
    window = xbmcgui.Window(window_id)
    home = xbmcgui.Window(10000)
    # The dialog's unload action checks the live instance and refreshes in the
    # same GUI-thread turn. A Python check followed by a builtin cannot do that.
    dispatch = xbmcgui.WindowXMLDialog("gronkhtv-watched-refresh.xml", _addon.getAddonInfo("path"), "Default")
    dispatch.setProperty(_WATCHED_REFRESH_INSTANCE, instance)
    window.setProperty(_WATCHED_READBACK, json.dumps(confirmed))
    try:
        dispatch.show()
        dialog_id = xbmcgui.getCurrentWindowDialogId()
        if (dialog_id <= 0 or xbmcgui.Window(dialog_id).getProperty(_WATCHED_REFRESH_INSTANCE) != instance
                or not _account_progress_enabled() or confirmed["session"] != _session_file_identity()):
            dispatch.close()
            return
        home.setProperty(_WATCHED_REFRESH_INSTANCE, instance)
        # A synchronous WindowXMLDialog.close() holds the GIL while the GUI
        # reloads the Python directory. Queue only the close, not the refresh.
        xbmc.executebuiltin(f"Dialog.Close({dialog_id},true)")
        monitor = xbmc.Monitor()
        while (home.getProperty(_WATCHED_REFRESH_INSTANCE) == instance
               and time.monotonic() < confirmed["expires"] and not monitor.waitForAbort(0.05)):
            pass
    finally:
        home.clearProperty(_WATCHED_REFRESH_INSTANCE)
        window.clearProperty(_WATCHED_READBACK)


def _mark_watched_menu(*, episode, video_id):
    params = {"episode": episode} if episode is not None else {}
    if _optional_uuid(video_id):
        params["id"] = video_id
    if origin := _invoked_watched_listing():
        params["origin"] = origin
    return _addon.getLocalizedString(30227), f"RunPlugin({get_url(action='mark_watched', **params)})"


def _can_reset_account_resume(progress, duration):
    # The published web client only writes offsets. Do not use zero to unset
    # an explicit watched flag or to silently erase a completed video's offset.
    return (duration > 0 and progress.get("state") == "valid"
            and progress.get("marked_as_watched") is False and (progress.get("offset") or 0) > 0
            and not _account_watched(progress, duration))


def _resume_reset_target(listing, instance, session, episode, video_id):
    return sha256(json.dumps([listing, instance, session, episode, video_id]).encode()).hexdigest()


def _resume_reset_confirmed(before, after):
    # A missing row or a zero from the same revision does not prove a reset.
    if (after.get("state") != "valid" or after.get("offset") != 0
            or after.get("marked_as_watched") is not False
            or "updated_at" not in before or "updated_at" not in after):
        return False
    return (datetime.fromisoformat(after["updated_at"].replace("Z", "+00:00"))
            > datetime.fromisoformat(before["updated_at"].replace("Z", "+00:00")))


def _resume_reset_menu(item, progress, duration, episode, video_id, session, instance):
    if not (session and session == _session_file_identity() and _can_reset_account_resume(progress, duration)):
        return None
    listing, video_id = _invoked_watched_listing(), _optional_uuid(video_id)
    if not listing or not video_id:
        return None
    target = _resume_reset_target(listing, instance, session, episode, video_id)
    item.setProperty(_RESUME_RESET_TARGET, target)
    params = {} if episode is None else {"episode": episode}
    url = get_url(action="reset_account_resume", id=video_id, target=target, **params)
    return _addon.getLocalizedString(30236), f"RunPlugin({url})"


def handle_reset_account_resume(params):
    dialog = xbmcgui.Dialog()
    message = 30235
    try:
        listing = _watched_listing_key(xbmc.getInfoLabel("Container.FolderPath"))
        instance_label = f"Container.Property({_WATCHED_LIST_INSTANCE})"
        instance = xbmc.getInfoLabel(instance_label)
        window_id = xbmcgui.getCurrentWindowId()
        session = _session_file_identity()
        video_id = _optional_uuid(params.get("id"))
        episode = _positive_int(params["episode"], "episode") if "episode" in params else None
        target = _resume_reset_target(listing, instance, session, episode, video_id)

        def same_session():
            return session is not None and _account_progress_enabled() and session == _session_file_identity()

        def same_listing():
            return (window_id == xbmcgui.getCurrentWindowId() and instance == xbmc.getInfoLabel(instance_label)
                    and listing == _watched_listing_key(xbmc.getInfoLabel("Container.FolderPath")))

        def still_selected():
            return (same_session() and same_listing()
                    and target == xbmc.getInfoLabel(f"ListItem.Property({_RESUME_RESET_TARGET})"))

        if not (listing and instance and video_id and target == params.get("target") and still_selected()):
            raise ValueError("Invalid or stale resume reset target")
        if not dialog.yesno(_plugin, _addon.getLocalizedString(30237)):
            return False
        with progress_operation(_PROGRESS_SYNC_FILE) as acquired:
            if not acquired or xbmc.Player().isPlayingVideo():
                message = 30234
            elif still_selected():
                sync = _account_progress_sync()
                if sync is None:
                    message = 30223
                else:
                    info = get_video_info(episode) if episode is not None else catalog_video_by_id(video_id)
                    if not isinstance(info, dict) or _optional_uuid(info.get("id")) != video_id:
                        raise ValueError("Video identity changed")
                    duration = _non_negative_finite(info.get("source_length"), "duration")
                    before = sync.prepare_playback(video_id, require_id=True)
                    monitor = xbmc.Monitor()

                    def can_write():
                        return still_selected() and not xbmc.Player().isPlayingVideo() and not monitor.abortRequested()

                    if _can_reset_account_resume(before, duration) and sync.reset_resume(video_id, can_write) == "synchronized":
                        deadline = time.monotonic() + 4.5
                        for attempt in range(2):
                            after = sync.prepare_playback(video_id, require_id=True)
                            if time.monotonic() >= deadline or not same_session() or not sync.is_active() or monitor.abortRequested():
                                break
                            if _resume_reset_confirmed(before, after):
                                if same_listing():
                                    with progress_operation(_PROGRESS_SYNC_FILE + ".watched-refresh") as refresh:
                                        if refresh and same_session() and same_listing():
                                            _refresh_watched_listing(window_id, instance, {
                                                "listing": listing, "session": session, "id": video_id,
                                                "episode": episode, "progress": after, "expires": time.monotonic() + 15,
                                            })
                                return True
                            if (attempt or not _can_reset_account_resume(after, duration)
                                    or time.monotonic() + 0.25 >= deadline or monitor.waitForAbort(0.25)
                                    or not same_session()):
                                break
    except Exception as exc:
        xbmc.log(f"[Gronkh.tv] Account resume reset failed ({type(exc).__name__})", xbmc.LOGWARNING)
    dialog.notification(_plugin, _addon.getLocalizedString(message), xbmcgui.NOTIFICATION_WARNING)
    return False


def handle_mark_watched(params):
    """Explicit account command; never replace it with a private Kodi marker."""
    message = 30223
    if _account_progress_enabled():
        listing = _watched_listing_key(xbmc.getInfoLabel("Container.FolderPath"))
        instance = xbmc.getInfoLabel(f"Container.Property({_WATCHED_LIST_INSTANCE})")
        window_id = xbmcgui.getCurrentWindowId()
        session = _session_file_identity()
        progress_sync = _account_progress_sync()
        if progress_sync is not None:
            def same_session():
                return session and session == _session_file_identity() and progress_sync.is_active()

            def same_listing():
                return (listing and instance and params.get("origin", listing) == listing
                        and window_id == xbmcgui.getCurrentWindowId()
                        and listing == _watched_listing_key(xbmc.getInfoLabel("Container.FolderPath"))
                        and instance == xbmc.getInfoLabel(f"Container.Property({_WATCHED_LIST_INSTANCE})"))

            try:
                expected_id = _optional_uuid(params.get("id"))
                if "id" in params and not expected_id:
                    raise ValueError("Invalid video identity")
                episode = _positive_int(params["episode"], "episode") if "episode" in params else None
                info = get_video_info(episode) if episode is not None else catalog_video_by_id(expected_id)
                video_id = _optional_uuid(info.get("id")) if isinstance(info, dict) else None
                if not video_id or (expected_id and video_id != expected_id):
                    raise ValueError("Video identity unavailable")
                duration = _non_negative_finite(info.get("source_length"), "duration")
                state = progress_sync.mark_watched(video_id, duration)
                if state == "synchronized":
                    # Two GETs at most (2 s socket timeout each), allowing one
                    # short wait for a successful POST to become visible.
                    deadline = time.monotonic() + 4.5
                    confirmed = progress_sync.prepare_playback(video_id) if same_session() else {}
                    monitor = None
                    if (confirmed.get("state") in {"absent", "valid"} and not _account_watched(confirmed, duration)
                            and time.monotonic() + 0.25 < deadline and same_session() and same_listing()):
                        monitor = xbmc.Monitor()
                        if (not monitor.waitForAbort(0.25) and time.monotonic() < deadline
                                and same_session() and same_listing()):
                            confirmed = progress_sync.prepare_playback(video_id)
                    if (time.monotonic() < deadline and same_session()
                            and (monitor is None or not monitor.abortRequested())
                            and _account_watched(confirmed, duration)):
                        if same_listing():
                            # Keep the transient GUI confirmation slot single-writer.
                            with progress_operation(_PROGRESS_SYNC_FILE + ".watched-refresh") as acquired:
                                if acquired and same_session() and same_listing():
                                    _refresh_watched_listing(window_id, instance, {
                                        "listing": listing, "session": session, "id": video_id, "episode": episode,
                                        "progress": confirmed, "expires": time.monotonic() + 15,
                                    })
                        return True
                    message = 30230
                else:
                    message = {"pending": 30222, "authentication_required": 30223}.get(state, 30229)
            except Exception as exc:
                xbmc.log(f"[Gronkh.tv] Account mark watched failed ({type(exc).__name__})", xbmc.LOGWARNING)
                message = 30229
    xbmcgui.Dialog().notification(_plugin, _addon.getLocalizedString(message), xbmcgui.NOTIFICATION_WARNING)
    return False


def handle_reset_resume(params):
    """Explicit non-playing reset; a queued zero is not a completed reset."""
    episode = _positive_int(params.get("episode"), "episode")
    dialog = xbmcgui.Dialog()
    if not dialog.yesno(_plugin, _addon.getLocalizedString(30233)):
        return False
    with progress_operation(_PROGRESS_SYNC_FILE) as acquired:
        if acquired:
            return _reset_account_progress(episode, dialog)
    dialog.notification(_plugin, _addon.getLocalizedString(30234), xbmcgui.NOTIFICATION_WARNING)
    return False


def _reset_account_progress(episode, dialog):
    message = 30223
    if xbmc.Player().isPlayingVideo():
        message = 30234
    elif _account_progress_enabled():
        progress_sync = _account_progress_sync()
        if progress_sync is not None:
            try:
                info = get_video_info(episode)
                video_id = info.get("id") if isinstance(info, dict) else None
                if not video_id:
                    raise ValueError("Video identity unavailable")
                state = progress_sync.record_position(video_id, 0, event="stop")
                if state == "synchronized":
                    remote = progress_sync.prepare_playback(video_id)
                    if (remote.get("state") == "valid" and remote.get("offset") == 0
                            and not remote.get("marked_as_watched")):
                        removed = remove_record(xbmcvfs, _resume_path(episode))
                        cleared = clear_watched(episode) if removed else False
                        xbmc.executebuiltin("Container.Refresh")
                        if removed and cleared:
                            return True
                    message = 30235
                else:
                    message = {"pending": 30222, "authentication_required": 30223}.get(state, 30235)
            except Exception as exc:
                xbmc.log(f"[Gronkh.tv] Account reset failed ({type(exc).__name__})", xbmc.LOGWARNING)
                message = 30235
    dialog.notification(_plugin, _addon.getLocalizedString(message), xbmcgui.NOTIFICATION_WARNING)
    return False


def handle_play_from_start(params):
    """Start playback explicitly; a real account reset is a separate action."""
    episode = _positive_int(params.get("episode"), "episode")
    if not _account_progress_enabled():
        try:
            remove_record(xbmcvfs, _resume_path(episode))
            clear_watched(episode)
        except Exception as e:
            xbmc.log(f"[Gronkh.tv] Error deleting resume point: {str(e)}", xbmc.LOGERROR)

    url = get_playlist_url(episode)
    _play_direct(url)
    progress_sync, video_id, duration = _playback_sync_context(episode)
    _monitor_episode(episode, progress_sync, video_id, duration)


def seconds_to_time(s):
    h = int(s / 60 / 60)
    m = int((s / 60) % 60)
    s = int(s % 60)
    return f"{h}:{m:02d}:{s:02d}"


def _positive_int(value, name):
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a positive integer") from exc
    if parsed <= 0 or str(value).strip() not in {str(parsed), f"+{parsed}"}:
        raise ValueError(f"{name} must be a positive integer")
    return parsed


def _chapter_values(chapter):
    category = chapter.get("category") or chapter.get("game") or {}
    title = chapter.get("title") or category.get("title") or "Unbenanntes Kapitel"
    offset = chapter.get("start_offset", chapter.get("offset", 0))
    return title, _non_negative_finite(offset, "chapter offset")


def _seek_to_offset(player, offset, timeout=10, tolerance=3, expected_path=None):
    offset = _non_negative_finite(offset, "offset")
    deadline = time.monotonic() + timeout
    attempts = 0
    next_attempt = 0

    while time.monotonic() < deadline:
        try:
            if player.isPlayingVideo():
                if expected_path and player.getPlayingFile() != expected_path:
                    xbmc.sleep(100)
                    continue
                duration = float(player.getTotalTime())
                if math.isfinite(duration) and duration > 0 and offset > duration:
                    xbmc.log(
                        f"[Gronkh.tv] Offset {offset} exceeds duration {duration}",
                        xbmc.LOGWARNING,
                    )
                    return False
                position = float(player.getTime())
                seekable = (
                    math.isfinite(duration)
                    and duration > 0
                    and math.isfinite(position)
                    and position >= 0
                )
                if seekable and abs(position - offset) <= tolerance:
                    return True
                if seekable and attempts < 2 and time.monotonic() >= next_attempt:
                    xbmc.log(
                        f"[Gronkh.tv] Seeking to offset {offset} (attempt {attempts + 1})",
                        xbmc.LOGINFO,
                    )
                    player.seekTime(offset)
                    attempts += 1
                    next_attempt = time.monotonic() + 0.5
        except Exception as exc:
            xbmc.log(
                f"[Gronkh.tv] Player not seekable yet: {exc}", xbmc.LOGWARNING
            )
        xbmc.sleep(100)

    xbmc.log(
        f"[Gronkh.tv] Could not verify seek to offset {offset}", xbmc.LOGERROR
    )
    return False


def _stop_failed_playback(player):
    try:
        player.stop()
    except Exception as exc:
        xbmc.log(f"[Gronkh.tv] Could not stop failed playback: {exc}", xbmc.LOGERROR)


def _report_seek_failure(message):
    xbmc.log(f"[Gronkh.tv] {message}", xbmc.LOGERROR)
    xbmcgui.Dialog().notification(
        _plugin, message, xbmcgui.NOTIFICATION_ERROR
    )


def run():
    """Main entry point, sets up opener and runs router."""
    opener = build_opener()
    opener.addheaders = [
        ("User-Agent", _UA),
        ("Accept-Encoding", "identity"),
        ("Accept-Charset", "utf-8"),
    ]
    install_opener(opener)

    router(sys.argv[2][1:])
