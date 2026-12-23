from __future__ import annotations

import json
import logging
import socket
import subprocess
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import Error as PWError
from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

from note4_claude import feed
from note4_claude.models import NotLoggedIn, ParseFailed, TransientError
from note4_claude.parser import METERS_HEADING, with_meters

log = logging.getLogger("note4_claude")
USAGE_URL = "https://claude.ai/new#settings/usage"
HOME_URL = "https://claude.ai/"
LIGHT_URL = "https://claude.ai/robots.txt"     # a few lines of text on claude.ai: a tab to ask for data from, no app to load
FULL_LOAD_EVERY_S = 24 * 3600.0
CHROME_APP = "Google Chrome"
CDP_PORT = 9333
DIALOG = '[role="dialog"]'
WEEK_TOGGLE = f'{DIALOG} :is([data-testid="pace-week-toggle"], button[aria-expanded]:has-text("This week"))'
WEEK_PANEL_OPEN_JS = (
    "() => { const d = document.querySelector('[role=\"dialog\"]');"
    " const b = d && (d.querySelector('[data-testid=\"pace-week-toggle\"]')"
    " || [...d.querySelectorAll('button[aria-expanded]')].find(e => e.innerText.includes('This week')));"
    " const p = b && document.getElementById(b.getAttribute('aria-controls') || '');"
    " return !!p && p.innerText.trim().length > 0; }"
)
HAS_USAGE_JS = (
    "() => { const d = document.querySelector('[role=\"dialog\"]');"
    " return !!d && (!!d.querySelector('[role=\"meter\"][aria-valuetext*=\"%\"]') || d.innerText.includes('% used')); }"
)
# Each percentage bar as [label, value]. Bars that count dollars (credits) are not limits and have no "%" in their text.
METERS_JS = (
    "() => [...document.querySelectorAll('[role=\"dialog\"] [role=\"meter\"][aria-valuetext*=\"%\"]')].map(m => ["
    " m.getAttribute('aria-label') || (m.getAttribute('aria-labelledby') || '').split(' ')"
    ".map(id => document.getElementById(id)?.innerText || '').join(' '),"
    " m.getAttribute('aria-valuenow') || ''])"
)


def is_login_url(url: str) -> bool:
    path = urlparse(url).path
    return path.startswith("/login") or path.startswith("/logout")


def _open_chrome(args: list[str], *, wait: bool, background: bool) -> list[str]:
    """Start Chrome through macOS `open` so it runs inside the user's GUI session.

    A Chrome exec'd directly from an SSH session cannot reach the login Keychain, so it cannot save or
    read its encrypted cookies and every sign-in is lost. `open` asks LaunchServices to start it in the
    GUI session instead, even when the command is issued over SSH. `-n` forces a separate instance so the
    dedicated profile never attaches to the user's everyday Chrome.
    """
    cmd = ["open", "-n"]
    if background:
        cmd.append("-g")
    if wait:
        cmd.append("-W")
    return cmd + ["-a", CHROME_APP, "--args", *args]


def chrome_login_command(profile_dir: Path) -> list[str]:
    """A regular Chrome window on the dedicated profile, with no automation attached.

    Signing in here (instead of inside a Playwright-driven browser) lets Joe pass any
    "verify you are human" check normally. `-W` makes the command wait until Chrome quits.
    """
    return _open_chrome(
        [f"--user-data-dir={profile_dir}", "--no-first-run", "--no-default-browser-check", HOME_URL],
        wait=True,
        background=False,
    )


def chrome_serve_command(profile_dir: Path, port: int = CDP_PORT) -> list[str]:
    """The collector's Chrome: a normal, minimized-offscreen browser on the dedicated profile.

    Playwright only *attaches* to it over a debugging port bound to 127.0.0.1. A browser that
    Playwright launches itself is flagged as automated and loops on the human check, and it
    cannot decrypt the profile's cookies either (Playwright uses a mock Keychain).
    """
    return _open_chrome(
        [
            f"--user-data-dir={profile_dir}",
            f"--remote-debugging-port={port}",
            "--remote-debugging-address=127.0.0.1",
            "--no-first-run",
            "--no-default-browser-check",
            "--window-position=-3000,0",
            "about:blank",
        ],
        wait=False,
        background=True,
    )


def _port_open(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) == 0


def ensure_chrome(
    profile_dir: Path,
    port: int = CDP_PORT,
    *,
    popen=subprocess.Popen,
    port_open=_port_open,
    sleep=time.sleep,
    wait_s: float = 20.0,
) -> None:
    """Make sure the collector's Chrome is up, starting it (detached) if it is not."""
    if port_open(port):
        return
    profile_dir.mkdir(parents=True, exist_ok=True)
    profile_dir.chmod(0o700)
    popen(
        chrome_serve_command(profile_dir, port),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    waited = 0.0
    while waited < wait_s:
        if port_open(port):
            return
        sleep(0.5)
        waited += 0.5
    raise TransientError(
        "Chrome did not open its debugging port. If a Chrome is already running on the "
        "dedicated profile without it, quit that Chrome (Cmd+Q) and try again."
    )


def _devtools(port: int, path: str, method: str = "GET"):
    req = urllib.request.Request(f"http://127.0.0.1:{port}/json/{path}", method=method)
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.load(resp)


def ensure_window(port: int = CDP_PORT, *, devtools=_devtools) -> None:
    """Give the collector's Chrome a tab if it has none.

    On macOS, Chrome keeps running after its last window closes but unloads the profile: the port
    still answers, yet every attach fails with "Browser context management is not supported", so
    the reads would stay stale for good. Keeping a tab of our own also means closing the reader's
    page never closes the last window.
    """
    try:
        if not any(t.get("type") == "page" for t in devtools(port, "list")):
            devtools(port, "new?about:blank", "PUT")
    except (OSError, ValueError) as e:  # refused, timed out, or not JSON
        raise TransientError(f"could not reach Chrome's DevTools: {e}") from e


def is_settled(text: str) -> bool:
    """True once the percentages are rendered and no section still shows a 'Loading' placeholder."""
    loading = any(ln.strip().lower().startswith("loading") for ln in text.splitlines())
    return ("% used" in text or METERS_HEADING in text) and not loading


def _dialog_text(page) -> str:
    return with_meters(page.inner_text(DIALOG), page.evaluate(METERS_JS))


def _read_settled(page, *, settle_ms: int = 12000, poll_ms: int = 500) -> str:
    """Modal text once its lazily loaded sections (credits, spend) have finished.

    The percentages render first; credits and spend fill in a moment later. Wait a bounded time
    for them, then return whatever is there: those fields are optional, so a section that never
    loads must not hang or fail the read.
    """
    text = _dialog_text(page)
    waited = 0
    while not is_settled(text) and waited < settle_ms:
        page.wait_for_timeout(poll_ms)
        waited += poll_ms
        text = _dialog_text(page)
    return text


def _expand_weekly(page, *, timeout_ms: int = 5000) -> None:
    """Open the "This week" toggle, where claude.ai nests model limits such as Fable.

    It starts collapsed on every load. Model limits are optional, so a missing or stuck toggle
    leaves the read without them instead of failing it.
    """
    toggle = page.locator(WEEK_TOGGLE)
    try:
        if toggle.count() and toggle.first.get_attribute("aria-expanded") == "false":
            toggle.first.click(timeout=timeout_ms)
            page.wait_for_function(WEEK_PANEL_OPEN_JS, timeout=timeout_ms)
    except PWError:
        pass


def _looks_logged_out(page) -> bool:
    if is_login_url(page.url):
        return True
    return (
        page.get_by_text("Continue with Google").count() > 0
        or page.locator('input[type="email"]').count() > 0
    )


def _timeout_error(page) -> Exception:
    """Why no usage appeared: a usage page we no longer recognize (it needs a code change), or just a slow load."""
    try:
        dialog = page.locator(DIALOG)
        text = dialog.first.inner_text(timeout=2000) if dialog.count() else ""
    except PWError:
        text = ""
    if "Your usage" in text:
        return ParseFailed("the usage page has no percentages the reader recognizes", text=text)
    return TransientError("usage modal did not appear in time")


class DataRequests:
    """The data requests the full usage page made, to repeat from a nearly blank tab.

    Forgotten after a day, so one full load a day picks up a changed plan, address or section.
    """

    def __init__(self, *, clock=time.monotonic):
        self._clock = clock
        self._learned_at = 0.0
        self.urls: list[tuple[str, str]] = []
        self.plan: str | None = None

    def learn(self, urls: list[tuple[str, str]], plan: str | None) -> None:
        # The plan comes from the app's own start-up data, too much to fetch again every time.
        self.urls = [u for u in dict.fromkeys(urls) if u[0] != "app"]
        self.plan, self._learned_at = plan, self._clock()

    @property
    def usable(self) -> bool:
        return bool(self.urls) and self._clock() - self._learned_at < FULL_LOAD_EVERY_S


# Each URL's JSON, or null for anything but a plain success (signed out, refused, changed, timed out).
FETCH_JS = """urls => Promise.all(urls.map(async u => {
  try {
    const r = await fetch(u, {signal: AbortSignal.timeout(15000)});
    return r.ok ? await r.json() : null;
  } catch { return null; }
}))"""


def _light_tab(ctx):
    """The collector's own idle tab, on a tiny claude.ai page. It stays open between reads."""
    page = next((p for p in ctx.pages if p.url == LIGHT_URL), None)
    if page is None:
        page = next((p for p in ctx.pages if p.url == "about:blank"), None) or ctx.new_page()
        page.goto(LIGHT_URL, wait_until="domcontentloaded", timeout=15000)
    return page


def _read_light(ctx, known: DataRequests) -> str | None:
    """The usage data without loading the usage page, or None if the page has to be loaded after all."""
    try:
        bodies = _light_tab(ctx).evaluate(FETCH_JS, [url for _, url in known.urls])
    except PWError as e:
        log.info("light read failed, loading the usage page: %s", e)
        return None
    snap = feed.Snapshot()
    if known.plan:
        snap.data["plan"] = known.plan
    for (name, _), body in zip(known.urls, bodies):
        snap.add(name, body)
    return _checked(snap, "loading the usage page")


def _checked(snap: feed.Snapshot, otherwise: str) -> str | None:
    """The snapshot as text if it parses. If not, the log says what happens instead."""
    text = snap.to_text()
    try:
        feed.parse_feed(text, datetime.now().astimezone())
    except ParseFailed as e:
        log.warning("usage data not usable, %s instead: %s", otherwise, e)
        return None
    return text


def _read_feed(page, responses: list, known: DataRequests | None = None, *, timeout_ms: int, settle_ms: int = 8000, poll_ms: int = 250) -> str | None:
    """The usage data among the page's own responses, or None if it never came or is not what we know.

    ``responses`` fills up while the page loads. Once the limits are in, the optional parts get a bounded wait.
    """
    snap, waited, limits_at = feed.Snapshot(), 0, None
    urls: list[tuple[str, str]] = []
    while not snap.complete and waited < timeout_ms:
        if is_login_url(page.url):
            return None
        page.wait_for_timeout(poll_ms)
        waited += poll_ms
        while responses:
            name, response = responses.pop(0)
            try:
                if response.ok:
                    snap.add(name, response.json())
                    urls.append((name, response.url))
            except (PWError, ValueError) as e:      # the body is gone, or not JSON
                log.info("could not read the %s response: %s", name, e)
        if limits_at is None and "limits" in snap.data:
            limits_at = waited
        if limits_at is not None and waited - limits_at >= settle_ms:
            break
    text = _checked(snap, "reading the page")
    if text and known is not None:
        known.learn(urls, snap.data.get("plan"))
    return text


def read_usage_text(
    profile_dir: Path,
    *,
    timeout_ms: int = 30000,
    screenshot_to: Path | None = None,
    port: int = CDP_PORT,
    known: DataRequests | None = None,
) -> str:
    """The usage data, or failing that the visible text of the usage page, from the collector's Chrome.

    With ``known`` filled by an earlier read, only the data is requested. Otherwise the usage page is loaded.
    """
    ensure_chrome(profile_dir, port)
    ensure_window(port)
    with sync_playwright() as p:
        try:
            browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
        except PWError as e:
            raise TransientError(f"could not attach to Chrome: {e}") from e
        page = None
        try:
            ctx = browser.contexts[0] if browser.contexts else browser.new_context()
            if known is not None and known.usable and (text := _read_light(ctx, known)):
                return text
            page = ctx.new_page()
            responses: list = []
            page.on("response", lambda r: responses.append((name, r)) if (name := feed.endpoint(r.url)) else None)
            try:
                page.goto(USAGE_URL, wait_until="domcontentloaded", timeout=timeout_ms)
                if text := _read_feed(page, responses, known, timeout_ms=timeout_ms // 2):
                    return text
                page.wait_for_selector(DIALOG, timeout=timeout_ms)
                page.wait_for_function(HAS_USAGE_JS, timeout=timeout_ms)
            except PWTimeout as e:
                if screenshot_to is not None:
                    page.screenshot(path=str(screenshot_to))
                if _looks_logged_out(page):
                    raise NotLoggedIn("claude.ai shows the login page") from e
                raise _timeout_error(page) from e
            except PWError as e:
                raise TransientError(str(e)) from e
            _expand_weekly(page)
            if screenshot_to is not None:
                page.screenshot(path=str(screenshot_to))
            return _read_settled(page)
        finally:
            try:
                if page is not None:
                    page.close()
            except PWError:
                pass
            browser.close()  # disconnects; the Chrome itself keeps running


def login(
    profile_dir: Path,
    *,
    port: int = CDP_PORT,
    port_open=_port_open,
    run=subprocess.run,
) -> bool:
    """Open a plain Chrome on the dedicated profile so Joe can sign in once.

    Returns False without opening anything if the collector's Chrome is already running:
    a second launch on the same profile would just hand off to it.
    """
    if port_open(port):
        print(
            "The collector's Chrome is already running on the dedicated profile.\n"
            "Stop the daemon (`note4-claude uninstall`) and quit that Chrome (Cmd+Q), then run "
            "login again.",
            flush=True,
        )
        return False
    profile_dir.mkdir(parents=True, exist_ok=True)
    profile_dir.chmod(0o700)
    print(
        "Opening Chrome on the dedicated profile. Sign in to claude.ai, then quit Chrome "
        "(Cmd+Q) to finish, so the session is saved.",
        flush=True,
    )
    run(
        chrome_login_command(profile_dir),
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return True
