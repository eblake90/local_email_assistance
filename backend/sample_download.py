"""Downloads the public Enron email archive (Carnegie Mellon University's copy) for a demo import, so nobody has to
look for it online.

Plain code, no LLM. The archive (about 420 MB) is saved once in <data folder>/downloads/ and reused on the next
import. A stopped download (Cancel, a lost connection) is kept as a .part file and carries on from where it stopped.
The file is only read by the importer, like a dropped file; the agents never see the folder.
"""
from __future__ import annotations

import shutil
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable

from . import config

ENRON_URL = "https://www.cs.cmu.edu/~enron/enron_mail_20150507.tar.gz"
ENRON_NAME = "enron_mail_20150507.tar.gz"
ENRON_PAGE = "https://www.cs.cmu.edu/~enron/"
CHUNK = 256 * 1024
TIMEOUT = 60


class DownloadStopped(Exception):
    """Cancel was pressed. The part already downloaded is kept, so the next try carries on from there."""


def folder(base: Path | None = None) -> Path:
    d = Path(base or config.data_dir()) / "downloads"
    d.mkdir(parents=True, exist_ok=True)
    return d


def downloaded(base: Path | None = None) -> Path | None:
    """The archive, if a finished download is on this computer."""
    p = folder(base) / ENRON_NAME
    return p if p.is_file() and p.stat().st_size > 0 else None


def status(base: Path | None = None) -> dict:
    """For the Setup tab: is the archive here already, and how far a stopped download got."""
    d = folder(base)
    done, part = d / ENRON_NAME, d / (ENRON_NAME + ".part")
    return {"name": ENRON_NAME, "page": ENRON_PAGE,
            "present": done.is_file(), "size": done.stat().st_size if done.is_file() else 0,
            "partial": part.stat().st_size if part.is_file() else 0}


def _is_gzip(path: Path) -> bool:
    with path.open("rb") as f:
        return f.read(2) == b"\x1f\x8b"


def download(progress: Callable[[int, int], None] | None = None, stop: Callable[[], bool] | None = None,
             base: Path | None = None, url: str = ENRON_URL) -> Path:
    """Downloads the archive unless it is here already, and returns its path. progress(done, total) is called after
    each piece (total 0 = size unknown). stop() returning True stops it (DownloadStopped); the part is kept."""
    have = downloaded(base)
    if have:
        if progress:
            progress(have.stat().st_size, have.stat().st_size)
        return have
    d = folder(base)
    part, final = d / (ENRON_NAME + ".part"), d / ENRON_NAME
    start = part.stat().st_size if part.is_file() else 0
    req = urllib.request.Request(url, headers={"User-Agent": "email-assistant/1.0"})
    if start:
        req.add_header("Range", f"bytes={start}-")
    try:
        resp = urllib.request.urlopen(req, timeout=TIMEOUT)
    except urllib.error.HTTPError as exc:
        if exc.code == 416 and start:          # the part is already complete
            resp = None
        else:
            raise RuntimeError(f"The download failed: the server answered {exc.code} {exc.reason}.") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise RuntimeError(f"The download failed: {reason}. Check the internet connection and try again.") from exc
    if resp is not None:
        with resp:
            if start and resp.status != 206:    # the server ignored the range: start again from the top
                start = 0
            length = int(resp.headers.get("Content-Length") or 0)
            total = start + length if length else 0
            done = start
            with part.open("ab" if start else "wb") as f:
                while True:
                    if stop and stop():
                        raise DownloadStopped()
                    try:
                        chunk = resp.read(CHUNK)
                    except (TimeoutError, OSError) as exc:
                        raise RuntimeError(f"The download stopped part way ({exc}). Press the button again to "
                                           "carry on from where it stopped.") from exc
                    if not chunk:
                        break
                    f.write(chunk)
                    done += len(chunk)
                    if progress:
                        progress(done, total)
            if total and done < total:
                raise RuntimeError("The download stopped part way. Press the button again to carry on from where "
                                   "it stopped.")
    if not _is_gzip(part):
        part.unlink(missing_ok=True)
        raise RuntimeError("The downloaded file is not the Enron archive (it is not a .tar.gz). It was deleted; "
                           "try again later, or download it by hand from " + ENRON_PAGE)
    shutil.move(str(part), str(final))
    return final
