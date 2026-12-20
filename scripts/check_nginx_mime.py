import os
import re
from collections import deque
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlparse
from urllib.request import Request, urlopen

BASE_URL = os.environ.get("NGINX_BASE_URL", "http://127.0.0.1:18081").rstrip("/")
MODULE_SCRIPT_RE = re.compile(r"<script\b[^>]*type=[\"']module[\"'][^>]*>", re.IGNORECASE)
SOURCE_RE = re.compile(r"\bsrc=[\"']([^\"']+)[\"']", re.IGNORECASE)
IMPORT_RE = re.compile(r"(?:\bfrom\s*|\bimport\s*\(\s*)[\"']([^\"']+)[\"']")
SIDE_EFFECT_IMPORT_RE = re.compile(r"^\s*import\s*[\"']([^\"']+)[\"']", re.MULTILINE)
JAVASCRIPT_MIME_TYPES = {"application/javascript", "text/javascript"}
CSP = (
    "default-src 'self'; script-src 'self' https://telegram.org; style-src 'self' 'unsafe-inline'; "
    "connect-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; "
    "base-uri 'none'; form-action 'self';"
)
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": CSP,
}


def check_headers(response, expected_mime: set[str], cache_control: str | None) -> None:
    url = response.url
    expected_headers = SECURITY_HEADERS.copy()
    if cache_control is not None:
        expected_headers["Cache-Control"] = cache_control
    for name, value in expected_headers.items():
        actual = response.headers.get_all(name)
        if actual != [value]:
            raise SystemExit(f"{url}: expected exactly one {name}: {value!r}, got {actual!r}")
    content_type = response.headers.get_content_type()
    if content_type not in expected_mime:
        raise SystemExit(f"{url}: unexpected Content-Type {content_type!r}")


def fetch(
    url: str, expected_mime: set[str], cache_control: str | None = "no-store",
    *, status: int = 200, identity: str | None = None, sse: bool = False,
) -> str:
    request = Request(url, headers={"X-Telegram-Init-Data": identity} if identity else {})
    try:
        try:
            response = urlopen(request, timeout=10)
        except HTTPError as exc:
            response = exc
        with response:
            if response.status != status:
                raise SystemExit(f"{url}: expected HTTP {status}, got {response.status}")
            check_headers(response, expected_mime, cache_control)
            if cache_control == "no-cache" and response.headers.get_all("X-Accel-Buffering") != ["no"]:
                raise SystemExit(f"{url}: expected X-Accel-Buffering: no")
            if sse:
                frame = response.readline() + response.readline() + response.readline()
                if frame != b"event: ping\ndata: {}\n\n":
                    raise SystemExit(f"{url}: invalid SSE frame {frame!r}")
                return frame.decode("utf-8")
            return response.read().decode("utf-8")
    except (URLError, TimeoutError) as exc:
        raise SystemExit(f"Request failed for {url}: {exc}") from exc


def main() -> None:
    page_url = f"{BASE_URL}/miniapp/"
    html = fetch(page_url, {"text/html"})
    fetch(f"{BASE_URL}/miniapp/styles.css", {"text/css"})
    queue = deque(
        urljoin(page_url, source.group(1))
        for tag in MODULE_SCRIPT_RE.findall(html)
        if (source := SOURCE_RE.search(tag)) is not None
    )
    if not queue:
        raise SystemExit("No JavaScript module entry point found in the served Mini App")

    origin = urlparse(BASE_URL).netloc
    visited: set[str] = set()
    while queue:
        module_url = queue.popleft()
        if module_url in visited:
            continue
        if urlparse(module_url).netloc != origin:
            raise SystemExit(f"Unexpected external module import: {module_url}")

        visited.add(module_url)
        module_source = fetch(module_url, JAVASCRIPT_MIME_TYPES)

        imports = IMPORT_RE.findall(module_source) + SIDE_EFFECT_IMPORT_RE.findall(module_source)
        queue.extend(urljoin(module_url, specifier) for specifier in imports)

    download_url = urljoin(page_url, "download.html")
    download_html = fetch(download_url, {"text/html"})
    scripts = re.findall(r"<script\b[^>]*>", download_html, re.IGNORECASE)
    sources = [SOURCE_RE.search(tag) for tag in scripts]
    if len(sources) != 1 or sources[0] is None or sources[0].group(1) != "./js/download.js":
        raise SystemExit("Expected only the local document download script on download.html")
    if "telegram.org" in download_html or "download-status" not in download_html:
        raise SystemExit("Unexpected content on download.html")
    fetch(urljoin(download_url, sources[0].group(1)), JAVASCRIPT_MIME_TYPES)
    fetch(urljoin(download_url, "download.css"), {"text/css"})

    for status, identity in ((401, None), (403, "forbidden"), (200, "test-admin")):
        fetch(f"{BASE_URL}/api/admin/me", {"application/json"}, status=status, identity=identity)
    fetch(f"{BASE_URL}/api/admin/events", {"text/event-stream"}, "no-cache", sse=True)
    fetch(f"{BASE_URL}/api/admin/events?denied=1", {"application/json"}, "no-cache", status=403)
    fetch(f"{BASE_URL}/not-found", {"text/html"}, None, status=404)
    print(f"Verified HTML, CSS, {len(visited)} modules, API errors and SSE through Nginx")


if __name__ == "__main__":
    main()
