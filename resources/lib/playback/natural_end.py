"""Bind Kodi's global playback callbacks to one resolved ListItem."""

from uuid import uuid4


def watch_end(player_class, item):
    if not hasattr(player_class, "getPlayingItem"):
        return None
    key, token = "gronkhtv.playback", uuid4().hex
    item.setProperty(key, token)

    class NaturalEnd(player_class):
        def __init__(self):
            self.state = "pending"
            super().__init__()

        def owns_item(self):
            try:
                return (self.isPlayingVideo()
                        and self.getPlayingItem().getProperty(key) == token)
            except (AttributeError, RuntimeError):
                return False

        def onPlayBackStarted(self):
            if self.state != "pending":
                self.state = "cancelled"

        def onAVStarted(self):
            self.state = "playing" if self.state == "pending" and self.owns_item() else "cancelled"

        def onPlayBackEnded(self):
            if self.state != "ended":
                self.state = "ended" if self.state == "playing" else "cancelled"

        def onPlayBackStopped(self):
            self.state = "cancelled"

        onPlayBackError = onPlayBackStopped

        def wait(self, monitor):
            for _ in range(100):
                if self.state != "pending":
                    break
                if monitor.waitForAbort(0.1):
                    return False
            while self.state == "playing":
                # Kodi pumps queued Python callbacks in waitForAbort, not in abortRequested.
                owned = self.owns_item()
                if monitor.waitForAbort(0.1) or (not owned and self.state == "playing"):
                    return False
            return self.state == "ended"

        def ready(self, monitor):
            if monitor.waitForAbort(0.01):
                return False
            return self.state == "ended" and not monitor.abortRequested() and not self.isPlaying()

    return NaturalEnd()
