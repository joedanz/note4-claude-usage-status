import pytest

from note4_claude.readers.usage_reader import is_login_url


def test_login_urls_are_detected():
    assert is_login_url("https://claude.ai/login?returnTo=%2Fnew")
    assert is_login_url("https://claude.ai/logout")


def test_usage_url_is_not_login():
    assert not is_login_url("https://claude.ai/new#settings/usage")
    assert not is_login_url("https://claude.ai/new")


def _args_after(cmd):
    return cmd[cmd.index("--args") + 1:]


def test_login_command_opens_plain_chrome_in_the_gui_session(tmp_path):
    from note4_claude.readers.usage_reader import chrome_login_command

    profile = tmp_path / "profile"
    cmd = chrome_login_command(profile)
    # `open` starts Chrome inside the GUI session even when launched over SSH, where the Keychain is
    # unreachable and Chrome could not save or read its encrypted cookies.
    assert cmd[:2] == ["open", "-n"] and "-W" in cmd and "-g" not in cmd     # new instance, wait, foreground
    assert cmd[cmd.index("-a") + 1] == "Google Chrome"
    args = _args_after(cmd)
    assert f"--user-data-dir={profile}" in args and args[-1] == "https://claude.ai/"
    # a normal browser window: nothing that marks it as driven by automation
    assert not any("remote-debugging" in a or "enable-automation" in a for a in args)


def test_serve_command_is_gui_session_local_only_and_offscreen(tmp_path):
    from note4_claude.readers.usage_reader import chrome_serve_command

    profile = tmp_path / "profile"
    cmd = chrome_serve_command(profile, 9333)
    assert cmd[:2] == ["open", "-n"] and "-g" in cmd and "-W" not in cmd      # background, does not wait
    assert cmd[cmd.index("-a") + 1] == "Google Chrome"
    args = _args_after(cmd)
    assert f"--user-data-dir={profile}" in args
    assert "--remote-debugging-port=9333" in args
    assert "--remote-debugging-address=127.0.0.1" in args      # never exposed beyond this Mac
    assert "--window-position=-3000,0" in args
    assert not any("enable-automation" in a for a in args)


class _Ports:
    """port_open stub that answers from a script, then keeps repeating the last answer."""

    def __init__(self, *answers):
        self.answers = list(answers)

    def __call__(self, port):
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


def test_ensure_chrome_launches_it_detached_when_the_port_is_closed(tmp_path):
    from note4_claude.readers.usage_reader import chrome_serve_command, ensure_chrome

    launched = []
    ensure_chrome(
        tmp_path / "profile", 9333,
        popen=lambda cmd, **kw: launched.append((cmd, kw)),
        port_open=_Ports(False, False, True), sleep=lambda s: None,
    )
    assert len(launched) == 1
    cmd, kw = launched[0]
    assert cmd == chrome_serve_command(tmp_path / "profile", 9333)
    assert kw["start_new_session"] is True                     # survives the daemon restarting


def test_ensure_chrome_does_nothing_when_already_running(tmp_path):
    from note4_claude.readers.usage_reader import ensure_chrome

    launched = []
    ensure_chrome(tmp_path / "p", 9333, popen=lambda *a, **k: launched.append(1),
                  port_open=_Ports(True), sleep=lambda s: None)
    assert launched == []


def test_ensure_chrome_times_out_with_an_actionable_message(tmp_path):
    import pytest

    from note4_claude.models import TransientError
    from note4_claude.readers.usage_reader import ensure_chrome

    with pytest.raises(TransientError, match="Cmd\\+Q"):
        ensure_chrome(tmp_path / "p", 9333, popen=lambda *a, **k: None,
                      port_open=_Ports(False), sleep=lambda s: None, wait_s=1.0)


class _DevTools:
    """devtools stub: answers `list` with the given targets and records every call."""

    def __init__(self, targets):
        self.targets = targets
        self.calls = []

    def __call__(self, port, path, method="GET"):
        self.calls.append((path, method))
        return self.targets if path == "list" else {"type": "page", "url": "about:blank"}


def test_ensure_window_opens_a_tab_when_chrome_has_none():
    # A windowless Chrome on macOS still answers on the port but has unloaded its profile,
    # so every attach fails until something opens a tab again.
    from note4_claude.readers.usage_reader import ensure_window

    devtools = _DevTools([{"type": "browser_ui", "url": "chrome://omnibox-popup.top-chrome/"}])
    ensure_window(9333, devtools=devtools)
    assert devtools.calls == [("list", "GET"), ("new?about:blank", "PUT")]


def test_ensure_window_leaves_an_existing_tab_alone():
    from note4_claude.readers.usage_reader import ensure_window

    devtools = _DevTools([{"type": "page", "url": "about:blank"}])
    ensure_window(9333, devtools=devtools)
    assert devtools.calls == [("list", "GET")]


def test_ensure_window_reports_an_unreachable_devtools_as_transient():
    import pytest

    from note4_claude.models import TransientError
    from note4_claude.readers.usage_reader import ensure_window

    def refused(port, path, method="GET"):
        raise OSError("connection refused")

    with pytest.raises(TransientError, match="connection refused"):
        ensure_window(9333, devtools=refused)


def test_login_refuses_while_the_collectors_chrome_is_running(tmp_path):
    from note4_claude.readers.usage_reader import login

    ran = []
    assert login(tmp_path / "p", port_open=lambda port: True, run=lambda *a, **k: ran.append(1)) is False
    assert ran == []


def test_login_opens_plain_chrome_when_nothing_is_running(tmp_path):
    from note4_claude.readers.usage_reader import chrome_login_command, login

    import subprocess

    ran = []
    assert login(tmp_path / "p", port_open=lambda port: False, run=lambda cmd, **k: ran.append((cmd, k))) is True
    cmd, kw = ran[0]
    assert cmd == chrome_login_command(tmp_path / "p")
    # Chrome's own log chatter must not flood the terminal
    assert kw["stdout"] is subprocess.DEVNULL and kw["stderr"] is subprocess.DEVNULL


SETTLED = "Your usage\nMax (20x)\nCurrent session\nResets at 5:00 PM\n4% used\nUsage credits\n$12.40"
LOADING = "Your usage\nMax (20x)\nCurrent session\nResets at 5:00 PM\n4% used\nUsage credits\nLoading\nLoading"


class FakePage:
    def __init__(self, *texts):
        self.texts = list(texts)
        self.reads = 0
        self.waited_ms = 0

    def evaluate(self, js):
        return []

    def inner_text(self, selector):
        self.reads += 1
        return self.texts.pop(0) if len(self.texts) > 1 else self.texts[0]

    def wait_for_timeout(self, ms):
        self.waited_ms += ms


def test_is_settled_needs_percent_and_no_loading_placeholders():
    from note4_claude.readers.usage_reader import is_settled

    assert is_settled(SETTLED)
    assert not is_settled(LOADING)                       # credits still loading
    assert not is_settled("Your usage\nMax (20x)")       # nothing rendered yet


def test_read_settled_waits_for_lazy_sections_then_returns_promptly():
    from note4_claude.readers.usage_reader import _read_settled

    page = FakePage(LOADING, LOADING, SETTLED)
    assert _read_settled(page, settle_ms=12000, poll_ms=500) == SETTLED
    assert page.reads == 3


def test_read_settled_gives_up_and_returns_partial_text_instead_of_hanging():
    from note4_claude.readers.usage_reader import _read_settled

    page = FakePage(LOADING)                             # the credits call never finishes
    assert _read_settled(page, settle_ms=2000, poll_ms=500) == LOADING
    assert page.waited_ms == 2000                        # bounded wait, then return


class _Toggle:
    """Stub for the "This week" toggle locator and the page it lives on."""

    def __init__(self, expanded: str | None, click_error: Exception | None = None):
        self.expanded, self.click_error = expanded, click_error
        self.clicks, self.waited = 0, 0

    # page side
    def locator(self, selector):
        assert "pace-week-toggle" in selector and "This week" in selector
        return self

    def wait_for_function(self, js, timeout):
        self.waited += 1

    # locator side
    def count(self):
        return 0 if self.expanded is None else 1

    @property
    def first(self):
        return self

    def get_attribute(self, name):
        assert name == "aria-expanded"
        return self.expanded

    def click(self, timeout):
        if self.click_error:
            raise self.click_error
        self.clicks += 1
        self.expanded = "true"


def test_expand_weekly_opens_the_collapsed_toggle_and_waits_for_its_panel():
    from note4_claude.readers.usage_reader import _expand_weekly

    page = _Toggle("false")
    _expand_weekly(page)
    assert (page.clicks, page.waited) == (1, 1)


def test_expand_weekly_leaves_an_open_or_missing_toggle_alone():
    from note4_claude.readers.usage_reader import _expand_weekly

    for state in ("true", None):
        page = _Toggle(state)
        _expand_weekly(page)
        assert page.clicks == 0


def test_expand_weekly_never_fails_the_read():
    # Model limits are optional: a toggle that won't open just means no model gauge.
    from playwright.sync_api import TimeoutError as PWTimeout

    from note4_claude.readers.usage_reader import _expand_weekly

    _expand_weekly(_Toggle("false", click_error=PWTimeout("covered by an overlay")))


@pytest.fixture(scope="module")
def chrome_page():
    """A blank page in a throwaway headless Chrome, to run the reader's page scripts for real."""
    from playwright.sync_api import Error, sync_playwright

    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="chrome")
        except Error:
            pytest.skip("Google Chrome is not available")
        yield browser.new_page()
        browser.close()


DEC_DIALOG = """<div role="dialog"><p>Your usage</p><p>Ultra</p>
<span id="w"><button aria-expanded="false" onclick="this.setAttribute('aria-expanded','true');
this.setAttribute('aria-controls','panel');document.getElementById('panel').innerHTML=
'<span id=f>Fable</span><p>Up to 50% of your weekly limit</p><p>Resets Friday 2:00 AM</p><div role=meter aria-valuenow=28 aria-valuetext=\\'28% of Fable limit\\' aria-labelledby=f></div>'">This week</button></span>
<p>Resets Friday 2:00 AM</p><p>29%</p>
<div role="meter" aria-valuenow="29" aria-valuetext="29% used" aria-labelledby="w"></div><div id="panel"></div>
<span id="c"><button aria-expanded="false">Claude Duet credit</button></span>
<div role="meter" aria-valuenow="9.5" aria-valuetext="$47.50 / $500 used" aria-labelledby="c"></div></div>"""


def test_page_scripts_find_the_meters_and_open_the_weekly_panel(chrome_page):
    from note4_claude.readers.usage_reader import HAS_USAGE_JS, _expand_weekly, _read_settled

    chrome_page.set_content(DEC_DIALOG)
    assert chrome_page.evaluate(HAS_USAGE_JS)
    _expand_weekly(chrome_page)
    text = _read_settled(chrome_page, settle_ms=0)
    # the dollar meter is not a limit
    assert text.endswith("Usage meters\n29 This week\n28 Fable")


def test_a_dialog_without_meters_or_percentages_is_not_usage_yet(chrome_page):
    from note4_claude.readers.usage_reader import HAS_USAGE_JS

    chrome_page.set_content('<div role="dialog">Your usage<br>Ultra<br>29%</div>')
    assert not chrome_page.evaluate(HAS_USAGE_JS)


def test_timeout_on_an_unrecognized_usage_page_is_a_parse_failure_with_its_text(chrome_page):
    from note4_claude.models import ParseFailed, TransientError
    from note4_claude.readers.usage_reader import _timeout_error

    chrome_page.set_content('<div role="dialog">Your usage<br>Ultra<br>29%</div>')
    err = _timeout_error(chrome_page)
    assert isinstance(err, ParseFailed) and "29%" in err.text
    chrome_page.set_content('<div role="dialog">Loading</div>')
    assert isinstance(_timeout_error(chrome_page), TransientError)
    chrome_page.set_content("<p>offline</p>")
    assert isinstance(_timeout_error(chrome_page), TransientError)
