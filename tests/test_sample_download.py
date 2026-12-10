"""The Enron download button: downloads once, carries on after a stop, keeps the file, refuses a non-archive."""
import gzip
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from backend import reset, sample_download

ARCHIVE = gzip.compress(os.urandom(3 * 1024 * 1024))     # about 3 MB, a real gzip header


class Server:
    def __init__(self, body: bytes):
        self.body, self.hits, self.ranges = body, 0, []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                outer.hits += 1
                rng = self.headers.get("Range")
                outer.ranges.append(rng)
                start = int(rng.split("=")[1].rstrip("-")) if rng else 0
                part = outer.body[start:]
                self.send_response(206 if rng else 200)
                self.send_header("Content-Length", str(len(part)))
                self.end_headers()
                self.wfile.write(part)

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_port}/{sample_download.ENRON_NAME}"

    def close(self):
        self.httpd.shutdown()


@pytest.fixture(autouse=True)
def no_proxy(monkeypatch):
    for k in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(k, raising=False)


def test_downloads_once_and_keeps_the_file(tmp_path):
    srv = Server(ARCHIVE)
    seen = []
    try:
        path = sample_download.download(lambda d, t: seen.append((d, t)), base=tmp_path, url=srv.url)
        assert path.read_bytes() == ARCHIVE
        assert seen[-1] == (len(ARCHIVE), len(ARCHIVE))
        again = sample_download.download(base=tmp_path, url=srv.url)      # second press: no download
        assert again == path and srv.hits == 1
        st = sample_download.status(tmp_path)
        assert st["present"] and st["size"] == len(ARCHIVE) and st["partial"] == 0
        assert any("Enron" in k for k in reset.plan(tmp_path)["keep"])  # a full reset keeps it
    finally:
        srv.close()


def test_stop_keeps_the_part_and_the_next_press_carries_on(tmp_path):
    srv = Server(ARCHIVE)
    try:
        calls = {"n": 0}

        def stop():
            calls["n"] += 1
            return calls["n"] > 2          # stop after two pieces
        with pytest.raises(sample_download.DownloadStopped):
            sample_download.download(stop=stop, base=tmp_path, url=srv.url)
        part = sample_download.status(tmp_path)["partial"]
        assert 0 < part < len(ARCHIVE) and not sample_download.downloaded(tmp_path)
        path = sample_download.download(base=tmp_path, url=srv.url)
        assert srv.ranges[-1] == f"bytes={part}-"
        assert path.read_bytes() == ARCHIVE
    finally:
        srv.close()


def test_a_file_that_is_not_an_archive_is_refused(tmp_path):
    srv = Server(b"<html>not found</html>")
    try:
        with pytest.raises(RuntimeError, match="not the Enron archive"):
            sample_download.download(base=tmp_path, url=srv.url)
        st = sample_download.status(tmp_path)
        assert not st["present"] and st["partial"] == 0
    finally:
        srv.close()
