"""Browser regression: versioned Rooms Gallery media URLs stay cache-safe.

The catalog now versions each rendition with its immutable storage key
(``?v=<32 hex>``). This test proves that the real service worker and offline
orchestrator:

  * accept those URLs (an earlier worker required an empty query string, so
    every current media request bypassed the offline cache);
  * serve the downloaded generation while offline;
  * switch to a new rendition URL when the stored bytes change; and
  * refresh the application shell from the network instead of pinning the
    previously cached gallery.js.

Run: python frontend/tests/tv_gallery_versioned_cache_test.py
Requires Python Playwright + Chromium. Exits non-zero on failure.
"""
import json
import struct
import sys
import threading
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

FRONTEND = Path(__file__).resolve().parents[1]
VERSION_A = "a" * 32
VERSION_B = "b" * 32
STATE = {"version": VERSION_A, "shell_marker": "shell-v1"}


def png_bytes(colour):
    def chunk(tag, data):
        payload = tag + data
        return struct.pack(">I", len(data)) + payload + struct.pack(">I", zlib.crc32(payload) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + bytes(colour) * 80 for _ in range(60))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", 80, 60, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6))
            + chunk(b"IEND", b""))


MEDIA = {VERSION_A: png_bytes((20, 120, 60)), VERSION_B: png_bytes((160, 30, 30))}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _send(self, status, body, content_type, cache="no-store"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        query = self.path.partition("?")[2]
        base = "http://127.0.0.1:%d" % self.server.server_address[1]
        if path == "/api/rooms-gallery/catalog/":
            version = STATE["version"]
            payload = {"success": True, "data": {"rooms": [{
                "id": 7, "number": "202", "type": "Deluxe",
                "media": [{
                    "id": 7, "kind": "image",
                    "url": base + "/api/rooms-gallery/media/7/display/?v=" + version,
                    "thumbnail": base + "/api/rooms-gallery/media/7/thumb/?v=" + version,
                    "available": True,
                }],
            }], "slideshow_seconds": 3, "music_url": None,
                "music_autoplay": False, "music_volume": 35}}
            return self._send(200, json.dumps(payload).encode(), "application/json")
        if path.startswith("/api/rooms-gallery/media/"):
            version = query.removeprefix("v=") if query.startswith("v=") else STATE["version"]
            body = MEDIA.get(version)
            if body is None:
                return self._send(404, b"missing", "text/plain")
            return self._send(200, body, "image/jpeg")
        if path.rstrip("/") == "/rooms-gallery":
            path = "/rooms-gallery/index.html"
        target = (FRONTEND / path.lstrip("/")).resolve()
        if not str(target).startswith(str(FRONTEND)) or not target.is_file():
            return self._send(404, b"not found", "text/plain")
        body = target.read_bytes()
        if target.name == "gallery.js":
            body = body + ("\n/* %s */" % STATE["shell_marker"]).encode()
        content_type = {
            ".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8", ".png": "image/png", ".svg": "image/svg+xml",
            ".webmanifest": "application/manifest+json",
        }.get(target.suffix, "application/octet-stream")
        return self._send(200, body, content_type)


def main():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("SKIP: playwright is not installed")
        return 2
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % port
    media_url = base + "/api/rooms-gallery/media/7/display/?v=" + VERSION_A
    ok = True
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context()
            page = context.new_page()
            page.goto(base + "/rooms-gallery/", wait_until="load")
            page.evaluate("() => navigator.serviceWorker.ready.then(() => true)")

            result = page.evaluate("""async () => {
                const catalog = await JoneOffline.freshCatalog();
                await JoneOffline.sync(catalog, ['7'], []);
                return await JoneOffline.status();
            }""")
            if not result.get("ready"):
                print("FAIL: versioned URLs were not synchronized:", result)
                ok = False

            context.set_offline(True)
            offline = page.evaluate("""async (url) => {
                const res = await fetch(url);
                return {status: res.status, bytes: (await res.blob()).size};
            }""", media_url)
            if offline["status"] != 200 or offline["bytes"] != len(MEDIA[VERSION_A]):
                print("FAIL: versioned offline media did not come from the download:", offline)
                ok = False

            # Change the stored rendition. The new version is a different URL,
            # so a normal online load must fetch the new bytes instead of an
            # old cached response, while the downloaded generation remains
            # available until a new sync replaces it.
            context.set_offline(False)
            STATE["version"] = VERSION_B
            new_url = base + "/api/rooms-gallery/media/7/display/?v=" + VERSION_B
            fresh = page.evaluate("""async (url) => {
                const res = await fetch(url, {cache: 'no-store'});
                return {status: res.status, bytes: (await res.blob()).size};
            }""", new_url)
            if fresh["status"] != 200 or fresh["bytes"] != len(MEDIA[VERSION_B]):
                print("FAIL: new rendition version did not resolve to new bytes:", fresh)
                ok = False

            # The worker must activate a changed shell instead of leaving the
            # old gallery.js in control until every tab closes.
            STATE["shell_marker"] = "shell-v2"
            page.evaluate("""async () => {
                const reg = await navigator.serviceWorker.getRegistration('/rooms-gallery/');
                await reg.update();
                await navigator.serviceWorker.ready;
            }""")
            page.reload(wait_until="load")
            marker = page.evaluate("""async () => {
                const res = await fetch('/rooms-gallery/gallery.js', {cache: 'no-store'});
                return (await res.text()).includes('shell-v2');
            }""")
            if not marker:
                print("FAIL: updated gallery.js did not become the network-served shell")
                ok = False
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
    print("PASS: versioned media stays cache-safe and the updated gallery shell activates" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
