import copy
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from note4_claude.feed import Snapshot, endpoint
from note4_claude.models import LimitReset, ParseFailed, WindowKind
from note4_claude.parser import parse
from note4_claude.render.usage_page import render_usage

NY = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 22, 19, 4, tzinfo=NY)
WEEK_END = "2026-12-25T07:00:00+00:00"

# The shape seen on 2026-12-22, cut to a few keys; ids and amounts are made up.
USAGE = {
    "five_hour": None,
    "seven_day": {"utilization": 33.0, "resets_at": WEEK_END},
    "pace": {"state": "on_track", "notice": {"title": "On track. You have room to spare this week."}},
    "limits": [
        {"kind": "weekly_all", "percent": 33, "resets_at": WEEK_END, "scope": None},
        {"kind": "weekly_scoped", "percent": 30, "resets_at": WEEK_END, "scope": {"model": {"display_name": "Fable"}}},
    ],
    "seven_day_breakdown": {"rows": [{"display_name": "Claude Code", "percent": 51}, {"display_name": "Cowork", "percent": 49}]},
}
RESETS = {
    "limits": USAGE["limits"],
    "pace": None,
    "some_code_name": {"grants": [
        {"id": "secret-id", "resets_left": 1, "ends_at": "2026-12-25T07:59:00+00:00", "clears": ["seven_day", "seven_day_overage_included"]},
        {"resets_left": 0, "ends_at": "2027-03-09T07:59:00+00:00", "clears": ["seven_day_overage_included"]},
        {"resets_left": 2, "ends_at": "2027-03-09T07:59:00+00:00", "clears": ["seven_day_overage_included"]},
        {"resets_left": 1, "ends_at": "2026-12-01T07:59:00+00:00", "clears": ["seven_day_overage_included"]},
    ]},
}
CREDITS = {"amount": 820, "currency": "USD"}
SPEND = {"used_credits": 340, "monthly_credit_limit": 5000, "currency": "USD", "organization_uuid": "secret-org"}
APP = {"account": {"memberships": [{"organization": {"plan_display_name": "Ultra"}}]}, "email": "secret-email"}


def snapshot(usage=USAGE, *others):
    s = Snapshot()
    s.add("usage", usage)
    for name, body in others or (("usage", RESETS), ("credits", CREDITS), ("spend", SPEND), ("app", APP)):
        s.add(name, body)
    return s


def changed(**kw):
    return {**copy.deepcopy(USAGE), **kw}


def test_everything_on_the_display_comes_from_the_feed():
    s = snapshot()
    assert s.complete
    u = parse(s.to_text(), NOW)
    assert u.plan == "Ultra" and u.pace_headline.startswith("On track.")
    assert [(w.kind, w.label, w.pct) for w in u.windows] == [
        (WindowKind.WEEK, "Weekly", 33), (WindowKind.MODEL_WEEK, "Fable", 30),
    ]
    assert u.windows[0].resets_at == datetime(2026, 12, 25, 2, 0, tzinfo=NY)
    assert u.windows[0].elapsed_fraction == pytest.approx(1 - 54.933 / 168, abs=0.001)
    # used-up and expired grants are left out
    assert u.resets == (
        LimitReset("Weekly", 1, datetime(2026, 12, 25, 2, 59, tzinfo=NY), refills="Weekly"),
        LimitReset("Fable", 2, datetime(2027, 3, 9, 2, 59, tzinfo=NY), refills="Fable"),
    )
    assert (u.money.usage_credits_usd, u.money.month_spend_usd, u.money.month_cap_usd) == (8.2, 3.4, 50.0)
    assert u.product_split == {"Claude Code": 51, "Cowork": 49}


def test_only_displayed_fields_are_kept():
    assert "secret" not in snapshot().to_text()


def test_a_five_hour_limit_and_an_idle_one():
    u = parse(snapshot(changed(five_hour={"utilization": 12.4, "resets_at": "2026-12-23T02:00:00+00:00"})).to_text(), NOW)
    assert (u.windows[0].kind, u.windows[0].pct) == (WindowKind.SESSION_5H, 12)
    u = parse(snapshot(changed(five_hour={"utilization": 0, "resets_at": None})).to_text(), NOW)
    assert u.windows[0].resets_at is None


def test_only_the_weekly_limit_is_required():
    u = parse(snapshot({"seven_day": USAGE["seven_day"]}, ("credits", {})).to_text(), NOW)
    assert [w.pct for w in u.windows] == [33]
    assert (u.plan, u.resets, u.product_split, u.money.usage_credits_usd) == ("", (), {}, None)
    assert render_usage(u, now=NOW)


@pytest.mark.parametrize("bad", [
    {"seven_day": None, "limits": []},
    {"limits": [{"kind": "weekly_all", "percent": 140, "resets_at": WEEK_END}]},
    {"limits": [{"kind": "weekly_all", "percent": "lots", "resets_at": WEEK_END}]},
    {"limits": [{"kind": "weekly_all", "percent": 5, "resets_at": None}]},
    {"limits": [{"kind": "weekly_all", "percent": 5, "resets_at": "2027-02-01T00:00:00+00:00"}]},
    {"limits": [{"kind": "weekly_all", "percent": 5, "resets_at": "Friday"}]},
])
def test_an_unexpected_shape_is_a_parse_failure(bad):
    with pytest.raises(ParseFailed):
        parse(snapshot(changed(**bad), ("credits", {})).to_text(), NOW)


def test_other_currencies_are_not_shown_as_dollars():
    u = parse(snapshot(USAGE, ("credits", {"amount": 820, "currency": "EUR"})).to_text(), NOW)
    assert u.money.usage_credits_usd is None


def test_endpoints():
    org = "https://claude.ai/api/organizations/abc"
    assert endpoint(f"{org}/usage?via=plan&pace=1") == endpoint(f"{org}/usage") == "usage"
    assert endpoint(f"{org}/prepaid/credits") == "credits"
    assert endpoint(f"{org}/overage_spend_limit") == "spend"
    assert endpoint("https://claude.ai/edge-api/bootstrap/abc/app_start?x=1") == "app"
    assert endpoint(f"{org}/usage_report") is None
    assert endpoint("https://example.com/api/organizations/abc/usage") is None


# --- The reader's side: responses as they arrive ---------------------------------------------------

class Response:
    def __init__(self, body, ok=True, url="https://claude.ai/u"):
        self.body, self.ok, self.url = body, ok, url

    def json(self):
        if isinstance(self.body, Exception):
            raise self.body
        return self.body


class Page:
    def __init__(self, url="https://claude.ai/new"):
        self.url, self.waited = url, 0

    def wait_for_timeout(self, ms):
        self.waited += ms


@pytest.fixture
def live_usage(monkeypatch):
    """The reader checks reset times against the real clock, so give it a week that contains now."""
    from datetime import timedelta, timezone

    body = json.loads(json.dumps(USAGE).replace(WEEK_END, (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()))
    return body


def test_reader_returns_as_soon_as_every_part_is_in(live_usage):
    from note4_claude.readers.usage_reader import _read_feed

    page = Page()
    parts = [("usage", Response(live_usage)), ("usage", Response({k: v for k, v in RESETS.items() if k != "limits"})),
             ("credits", Response(CREDITS)), ("spend", Response(SPEND)), ("app", Response(APP))]
    text = _read_feed(page, parts, timeout_ms=15000)
    assert parse(text, datetime.now().astimezone()).windows[0].pct == 33
    assert page.waited == 250


def test_reader_does_not_wait_forever_for_optional_parts(live_usage):
    from note4_claude.readers.usage_reader import _read_feed

    page = Page()
    assert _read_feed(page, [("usage", Response(live_usage)), ("credits", Response(ValueError("not JSON")))],
                      timeout_ms=60000, settle_ms=1000)
    assert page.waited == 1250


def test_reader_falls_back_when_the_data_is_missing_refused_or_changed():
    from note4_claude.readers.usage_reader import _read_feed

    for responses in ([], [("usage", Response(USAGE, ok=False))], [("usage", Response({"limits": "gone"}))]):
        assert _read_feed(Page(), responses, timeout_ms=500) is None
    page = Page("https://claude.ai/login")
    assert _read_feed(page, [], timeout_ms=15000) is None and page.waited == 0


# --- Light reads: the same requests again, without the page ----------------------------------------

class Tab(Page):
    def __init__(self, url, bodies=None):
        super().__init__(url)
        self.bodies, self.gotos, self.asked = bodies or {}, [], None

    def goto(self, url, **kw):
        self.gotos.append(url)
        self.url = url

    def evaluate(self, js, urls):
        self.asked = urls
        return [self.bodies.get(u) for u in urls]


class Context:
    def __init__(self, *pages):
        self.pages = list(pages)

    def new_page(self):
        raise AssertionError("no new tab should be opened")


def learned(live_usage):
    from note4_claude.readers.usage_reader import DataRequests, _read_feed

    known = DataRequests()
    assert not known.usable
    _read_feed(Page(), [("usage", Response(live_usage, url="u1")), ("usage", Response(RESETS["some_code_name"], url="u1")),
                        ("credits", Response(CREDITS, url="c")), ("spend", Response({}, ok=False, url="s")),
                        ("app", Response(APP, url="a"))], known, timeout_ms=9000, settle_ms=250)
    return known


def test_a_full_load_teaches_the_requests_that_worked(live_usage):
    known = learned(live_usage)
    assert known.usable and known.plan == "Ultra"
    assert known.urls == [("usage", "u1"), ("credits", "c")]      # no repeats, refusals or start-up data


def test_a_light_read_reuses_the_blank_tab_and_keeps_it(live_usage):
    from note4_claude.readers.usage_reader import LIGHT_URL, _read_light

    tab = Tab("about:blank", {"u1": live_usage, "c": CREDITS})
    for _ in range(2):
        u = parse(_read_light(Context(tab), learned(live_usage)), datetime.now().astimezone())
        assert (u.plan, u.windows[0].pct, u.money.usage_credits_usd) == ("Ultra", 33, 8.2)
    assert tab.gotos == [LIGHT_URL] and tab.asked == ["u1", "c"]


def test_a_refused_light_read_asks_for_the_full_page(live_usage):
    from note4_claude.readers.usage_reader import LIGHT_URL, _read_light

    assert _read_light(Context(Tab(LIGHT_URL)), learned(live_usage)) is None


def test_learned_requests_expire_after_a_day():
    from note4_claude.readers.usage_reader import FULL_LOAD_EVERY_S, DataRequests

    now = [1000.0]
    known = DataRequests(clock=lambda: now[0])
    known.learn([("usage", "u")], "Ultra")
    now[0] += FULL_LOAD_EVERY_S - 1
    assert known.usable
    now[0] += 1
    assert not known.usable
