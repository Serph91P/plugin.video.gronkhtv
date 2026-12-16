"""Run the pinned Kodi checker using officially listed HTTPS mirrors."""

import sys
import zlib
from functools import partial
from types import SimpleNamespace
from xml.etree.ElementTree import ParseError, fromstring


# https://mirrors.kodi.tv/lastupdate?mirrorlist (Princeton and XMission)
INDEX_URL = "https://mirror.math.princeton.edu/pub/xbmc/addons/{branch}/addons.xml.gz"
FALLBACK_INDEX_URL = "https://mirrors.xmission.com/kodi/addons/{branch}/addons.xml.gz"


def load_repository(repository, branch, url):
    for index_url in (url, FALLBACK_INDEX_URL.format(branch=branch)):
        try:
            repo = repository(branch, index_url)
        except (OSError, EOFError, zlib.error, ParseError) as error:
            print(f"Invalid Kodi index for {branch}: {index_url}: {error}", file=sys.stderr)
            continue

        # The pinned loader can swallow a request error and leave .addons unset.
        addons = getattr(repo, "addons", None)
        if addons and all(addon.id and addon.version for addon in addons):
            print(f"{branch}: {len(addons)} add-ons from {index_url}", flush=True)
            return repo
        print(f"Missing or unusable Kodi index for {branch}: {index_url}", file=sys.stderr)

    raise SystemExit(f"No usable Kodi index for {branch}")


def parse_index(content):
    root = fromstring(content)
    if root.tag != "addons":
        raise ParseError("Expected <addons> as the Kodi index root")
    return root


def main():
    import kodi_addon_checker.addons.Repository as repository_module
    from kodi_addon_checker import check_addon
    from kodi_addon_checker.__main__ import main as checker_main

    # Validate at the pinned loader's parse point without changing the add-on XML parser.
    repository_module.ET = SimpleNamespace(fromstring=parse_index)
    check_addon.ROOT_URL = INDEX_URL
    check_addon.Repository = partial(load_repository, check_addon.Repository)
    return checker_main()


if __name__ == "__main__":
    raise SystemExit(main())
