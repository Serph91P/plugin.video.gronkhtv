"""Kodi context-menu labels without Kodi runtime dependencies."""

_DEFAULT_CHAPTER_TITLE = "Unbenanntes Kapitel"


def resume_label(position):
    return f"Fortsetzen bei {position}"


def restart_label():
    return "Von Anfang starten"


def favorite_label(is_favorite):
    if is_favorite:
        return "Aus Favoriten entfernen"
    return "Zu Favoriten hinzufügen"


def chapter_label(position, title):
    return f"{title or _DEFAULT_CHAPTER_TITLE} ({position})"


def details_label():
    return "Stream-Details anzeigen"


def playlist_jumps(context):
    if "playlist" in context:
        return [(30319, "videothek_playlist_videos", {"playlist": context["playlist"]})]
    if "season" in context:
        return [
            (30317, "videothek_videos", context),
            (30318, "videothek_seasons", {"series": context["series"]}),
        ]
    return []
