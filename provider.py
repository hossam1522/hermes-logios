"""Fully local extraction with trafilatura, Chromium, and markdownify."""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from agent.web_search_provider import WebSearchProvider

VENDOR_SITE_PACKAGES = os.environ.get(
    "LOGIOS_SITE_PACKAGES", f"/opt/data/venv-extract/lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
)
if VENDOR_SITE_PACKAGES and VENDOR_SITE_PACKAGES not in sys.path:
    sys.path.insert(0, VENDOR_SITE_PACKAGES)

# Keep the remaining local tiers available if an optional dependency fails.
try:
    from curl_cffi import requests
except Exception:
    requests = None
try:
    import trafilatura
except Exception:
    trafilatura = None
try:
    from markdownify import markdownify
except Exception:
    markdownify = None

try:
    import websockets
except Exception:
    websockets = None

MIN_CONTENT_CHARS = 200
RAW_BLOCK_PATTERNS = tuple(
    re.compile(rf"<{tag}\b[^>]*>.*?</{tag}\s*>", re.DOTALL | re.IGNORECASE)
    for tag in ("script", "style", "noscript", "svg", "iframe")
)
BLOCK_MARKERS = (
    "prove your humanity", "just a moment", "checking your browser",
    "verify you are human", "captcha", "access denied", "attention required",
)
LARGE_HTML_CHARS = 50_000
LARGE_HTML_RATIO = 0.01
FETCH_TIMEOUT_S = 15
RENDER_TIMEOUT_S = 30
RENDER_MAX_CONCURRENCY = 2
_chromium_identity_cache = None
_chromium_identity_lock = threading.Lock()
_render_semaphore = threading.BoundedSemaphore(RENDER_MAX_CONCURRENCY)
MAX_WORKERS = 4

def chromium_exe() -> Optional[str]:
    """Find a local Chromium binary in override, PATH, then system order."""
    candidates = [os.environ.get("LOGIOS_CHROMIUM"),
                  os.environ.get("CHROMIUM_BIN"), shutil.which("chromium"),
                  "/usr/bin/chromium"]
    for candidate in candidates:
        if candidate and Path(candidate).expanduser().is_file():
            return str(Path(candidate).expanduser())
    return None


def _chromium_identity(chromium: str, deadline: float) -> dict:
    """Discover the installed version once, including concurrent first renders."""
    global _chromium_identity_cache
    remaining = max(0, deadline - time.monotonic())
    if not _chromium_identity_lock.acquire(timeout=remaining):
        raise TimeoutError("Chromium version discovery timed out")
    try:
        if _chromium_identity_cache is None:
            version = subprocess.run(
                [chromium, "--version"], capture_output=True, text=True,
                encoding="utf-8", errors="replace", check=True,
                timeout=max(0.001, deadline - time.monotonic()),
            ).stdout
            match = re.search(r"Chromium (\d+\.\d+\.\d+\.\d+)", version)
            if not match:
                raise ValueError("unrecognized Chromium version")
            full = match.group(1)
            major = full.split(".")[0]
            _chromium_identity_cache = {
                "userAgent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                             f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36",
                "acceptLanguage": "en-US,en;q=0.9", "platform": "Linux x86_64",
                "userAgentMetadata": {
                    "brands": [{"brand": brand, "version": major}
                               for brand in ("Chromium", "Google Chrome")]
                              + [{"brand": "Not-A.Brand", "version": "24"}],
                    "fullVersionList": [{"brand": brand, "version": full}
                                        for brand in ("Chromium", "Google Chrome")],
                    "platform": "Linux", "platformVersion": "", "architecture": "x86",
                    "model": "", "mobile": False, "bitness": "64", "wow64": False,
                },
            }
        return _chromium_identity_cache
    finally:
        _chromium_identity_lock.release()


async def _cdp_render(url: str, port: int, proc, identity: dict, deadline: float) -> str:
    startup_deadline = min(deadline, time.monotonic() + 15)
    while True:
        if proc.poll() is not None:
            raise RuntimeError(f"Chromium exited with status {proc.returncode}")
        remaining = startup_deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Chromium debugging endpoint timed out")
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/json/version", timeout=min(1, remaining)
            ) as response:
                endpoint = json.load(response)["webSocketDebuggerUrl"]
            break
        except (OSError, ValueError, KeyError):
            await asyncio.sleep(0.2)

    async with websockets.connect(endpoint, max_size=None, close_timeout=1) as ws:
        message_id = 0

        async def call(method, params=None, session=None):
            nonlocal message_id
            message_id += 1
            message = {"id": message_id, "method": method, "params": params or {}}
            if session:
                message["sessionId"] = session
            await ws.send(json.dumps(message))
            while True:
                reply = json.loads(await ws.recv())
                if reply.get("id") == message_id:
                    if "error" in reply:
                        raise RuntimeError(f"{method}: {reply['error']}")
                    return reply["result"]

        target = None
        try:
            target = (await call("Target.createTarget", {"url": "about:blank"}))["targetId"]
            session = (await call("Target.attachToTarget", {
                "targetId": target, "flatten": True}))["sessionId"]
            await call("Page.enable", session=session)
            await call("Emulation.setUserAgentOverride", identity, session)
            await call("Page.addScriptToEvaluateOnNewDocument", {
                "source": "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
            }, session)
            navigation = await call("Page.navigate", {"url": url}, session)
            if navigation.get("errorText"):
                raise RuntimeError(navigation["errorText"])

            async def evaluate(expression):
                result = await call("Runtime.evaluate", {
                    "expression": expression, "returnByValue": True}, session)
                if "exceptionDetails" in result:
                    raise RuntimeError("Chromium JavaScript evaluation failed")
                return result["result"].get("value", "")

            poll_deadline = min(deadline, time.monotonic() + 10)
            previous = None
            stable_since = time.monotonic()
            while time.monotonic() < poll_deadline:
                state = await evaluate(
                    "document.readyState + '|' + document.title + '|' + "
                    "(document.body ? document.body.innerText.length : 0)")
                visible = await evaluate("document.body ? document.body.innerText : ''")
                now = time.monotonic()
                if state != previous:
                    stable_since = now
                blocked = any(marker in visible.lower() for marker in BLOCK_MARKERS)
                if (state.startswith("complete|") and state == previous
                        and now - stable_since >= 0.8 and not blocked):
                    break
                previous = state
                await asyncio.sleep(0.4)
            return await evaluate("document.documentElement.outerHTML")
        finally:
            if target is not None:
                try:
                    await asyncio.wait_for(call("Target.closeTarget", {"targetId": target}),
                                           timeout=0.5)
                except Exception:
                    pass  # Process cleanup remains authoritative if CDP is unavailable.


async def _bounded_cdp_render(*args, deadline):
    return await asyncio.wait_for(_cdp_render(*args, deadline),
                                  timeout=max(0.001, deadline - time.monotonic()))


def _render_html(url: str) -> tuple[str, str]:
    """Fetch one DOM with a shared 30s startup/navigation budget, then reap Chromium."""
    try:
        chromium = chromium_exe()
        if not chromium:
            return "", "chromium not found"
        if websockets is None:
            return "", "missing render dependency: websockets"
        with _render_semaphore:
            deadline = time.monotonic() + RENDER_TIMEOUT_S
            identity = _chromium_identity(chromium, deadline)
            with tempfile.TemporaryDirectory(prefix="logios-") as profile:
                with socket.socket() as sock:
                    sock.bind(("127.0.0.1", 0))
                    port = sock.getsockname()[1]
                proc = subprocess.Popen(
                    [chromium, "--headless=new", "--no-sandbox", "--disable-gpu",
                     "--disable-dev-shm-usage", "--hide-scrollbars",
                     f"--remote-debugging-port={port}", "--remote-debugging-address=127.0.0.1",
                     f"--user-data-dir={profile}", "--window-size=1366,900",
                     "--no-first-run", "about:blank"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
                )
                try:
                    html = asyncio.run(_bounded_cdp_render(
                        url, port, proc, identity, deadline=deadline))
                finally:
                    try:
                        proc.terminate()
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
                    finally:
                        # Only this render's isolated process group, including child renderers.
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        proc.wait()
            if not isinstance(html, str) or not html.strip():
                return "", "Chromium returned empty HTML"
            return html, ""
    except (TimeoutError, subprocess.TimeoutExpired):
        return "", f"Chromium timed out after {RENDER_TIMEOUT_S}s"
    except Exception as exc:
        return "", _short_exception("render", exc)


def _valid_url(url: Any) -> bool:
    if not isinstance(url, str) or not url or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url):
        return False
    try:
        url.encode("utf-8")
        parsed = urlsplit(url)
        return parsed.scheme.lower() in ("http", "https") and bool(parsed.hostname) and parsed.port != 0
    except (ValueError, UnicodeError):
        return False


def _empty_result(url: Any) -> dict:
    return {"url": url, "title": "", "content": "", "raw_content": "",
            "metadata": {"sourceURL": url}}


def _short_exception(stage: str, exc: Exception) -> str:
    return f"{stage} {type(exc).__name__}: {exc}"[:300]


def _local_extract(url: str) -> tuple[str, str, str]:
    """Return title, markdown, and a short failure reason."""
    if requests is None or trafilatura is None:
        missing = [name for name, module in
                   (("curl_cffi", requests), ("trafilatura", trafilatura)) if module is None]
        return "", "", "missing extraction dependency: " + ", ".join(missing)
    try:
        response = requests.get(url, impersonate="chrome", timeout=FETCH_TIMEOUT_S,
                                allow_redirects=True)
        if not 200 <= response.status_code < 300:
            return "", "", f"fetch HTTP {response.status_code}"
        content_type = response.headers.get("content-type", "").lower()
        if content_type and not any(kind in content_type for kind in ("html", "xml")):
            return "", "", f"unsupported content-type: {content_type}"[:300]
        html = response.text
        final_url = str(response.url or url)
    except Exception as exc:
        return "", "", _short_exception("fetch", exc)
    return _extract_html(html, final_url)


def _extract_html(html: str, final_url: str) -> tuple[str, str, str]:
    """Shared markdown usability and best-effort title extraction."""
    if trafilatura is None:
        return "", "", "missing extraction dependency: trafilatura"
    try:
        markdown = trafilatura.extract(
            html, url=final_url, output_format="markdown",
            include_links=True, include_formatting=True,
        )
        content = markdown.strip() if isinstance(markdown, str) else ""
        if not content:
            return "", "", "empty extraction"
        if len(content) < MIN_CONTENT_CHARS:
            return "", "", f"too short ({len(content)} chars)"
        if len(html) >= LARGE_HTML_CHARS and len(content) < len(html) * LARGE_HTML_RATIO:
            return "", "", f"thin extraction ({len(content)} chars from {len(html)} HTML)"
    except Exception as exc:
        return "", "", _short_exception("extract", exc)
    title = ""
    try:
        metadata = trafilatura.extract_metadata(html, default_url=final_url)
        if metadata is not None and isinstance(metadata.title, str):
            title = metadata.title.strip()
    except Exception:
        pass  # Title discovery must never discard usable content.
    return title, content, ""


def _raw_markdown(html: str) -> tuple[str, str]:
    """Convert the rendered DOM, rejecting short output and challenge pages."""
    if markdownify is None:
        return "", "missing extraction dependency: markdownify"
    try:
        body_start = html.lower().find("<body")
        if body_start != -1:
            html = html[body_start:]
        # markdownify's strip option removes tags but retains their contents.
        for pattern in RAW_BLOCK_PATTERNS:
            html = pattern.sub("", html)
        content = markdownify(
            html, heading_style="ATX",
            strip=["script", "style", "noscript", "svg", "iframe"],
        ).strip()
        # Inline image payloads must not hide markers or inflate usable text.
        content = re.sub(r"data:image/[^,\s()<>\"']*;base64,[^\s()<>\"']*",
                         "[image]", content, flags=re.IGNORECASE)
        prefix = content[:2000].lower()
        for marker in BLOCK_MARKERS:
            if marker in prefix:
                return "", f"block marker: {marker}"
        if len(content) < MIN_CONTENT_CHARS:
            return "", f"too short ({len(content)} chars)"
        return content, ""
    except Exception as exc:
        return "", _short_exception("raw", exc)


def _extract_one(url: Any) -> dict:
    out = _empty_result(url)
    if not _valid_url(url):
        out["error"] = "Invalid URL: expected an absolute HTTP(S) URL"
        return out
    try:
        title, content, reason = _local_extract(url)
    except Exception as exc:
        reason = _short_exception("local", exc)
    else:
        if not reason:
            out.update(title=title, content=content, raw_content=content)
            return out
    html = ""
    try:
        html, render_reason = _render_html(url)
        if not render_reason:
            title, content, render_reason = _extract_html(html, url)
    except Exception as exc:
        render_reason = _short_exception("render", exc)
    else:
        if not render_reason:
            out.update(title=title, content=content, raw_content=content)
            out["metadata"].update(rescued_from="local-render", backend_error=reason)
            return out
    backend_reason = f"static: {reason}; render: {render_reason}"
    if html:
        content, raw_reason = _raw_markdown(html)
        if not raw_reason:
            out.update(content=content, raw_content=content)
            out["metadata"].update(rescued_from="local-render-raw", backend_error=backend_reason)
            return out
    else:
        raw_reason = "no rendered HTML"
    out["error"] = f"{backend_reason}; raw: {raw_reason}"
    return out


class LogiosProvider(WebSearchProvider):
    """Extract-only provider; each input retains its original result slot."""

    @property
    def name(self) -> str:
        return "logios"

    @property
    def display_name(self) -> str:
        return "Logios (local extract)"

    def is_available(self) -> bool:
        return True

    def is_keyless_available(self) -> bool:
        return False

    def supports_search(self) -> bool:
        return False

    def supports_extract(self) -> bool:
        return True

    def extract(self, urls: list[str], **kwargs: Any) -> list[dict]:
        # Context-manager shutdown joins every worker; each renderer cleans up
        # its subprocess before returning.
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            return list(pool.map(_extract_one, urls))
