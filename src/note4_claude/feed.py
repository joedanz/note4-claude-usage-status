"""The data claude.ai sends its own usage page, read instead of the page's wording.

The reader only listens to the responses the page asks for. They are undocumented, so everything except
the weekly limit is optional, and the visible page stays the fallback.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta

from note4_claude.models import LimitReset, Money, ParseFailed, Usage, Window, WindowKind

WINDOW_LEN = {
    WindowKind.SESSION_5H: timedelta(hours=5),
    WindowKind.WEEK: timedelta(days=7),
    WindowKind.MODEL_WEEK: timedelta(days=7),
}
TOLERANCE = timedelta(minutes=1)

_ENDPOINTS = {
    "usage": re.compile(r"^https://claude\.ai/api/organizations/[^/?]+/usage(\?|$)"),
    "credits": re.compile(r"^https://claude\.ai/api/organizations/[^/?]+/prepaid/credits(\?|$)"),
    "spend": re.compile(r"^https://claude\.ai/api/organizations/[^/?]+/overage_spend_limit(\?|$)"),
    "app": re.compile(r"^https://claude\.ai/edge-api/bootstrap/[^/?]+/app_start(\?|$)"),
}
PARTS = ("limits", "grants", "credits", "spend", "plan")


def endpoint(url: str) -> str | None:
    """Which of the page's data responses this is, if it is one we read."""
    return next((name for name, pattern in _ENDPOINTS.items() if pattern.match(url)), None)


def _pick(d, *keys) -> dict:
    return {k: d.get(k) for k in keys} if isinstance(d, dict) else {}


def _find(node, key: str):
    """The first non-empty string stored under ``key``, at any depth."""
    if isinstance(node, dict):
        if isinstance(node.get(key), str) and node[key]:
            return node[key]
        node = list(node.values())
    if isinstance(node, list):
        return next((hit for child in node if (hit := _find(child, key))), None)
    return None


class Snapshot:
    """Only the fields the display needs, gathered from several responses. Nothing else is kept or saved."""

    def __init__(self):
        self.data: dict = {}

    def add(self, name: str, body) -> None:
        if not isinstance(body, dict):
            return
        if name == "usage":
            self._add_usage(body)
        elif name == "credits":
            self.data["credits"] = _pick(body, "amount", "currency")
        elif name == "spend":
            self.data["spend"] = _pick(body, "used_credits", "monthly_credit_limit", "currency")
        elif name == "app" and (plan := _find(body, "plan_display_name")):
            self.data["plan"] = plan

    def _add_usage(self, body: dict) -> None:
        if isinstance(limits := body.get("limits"), list):
            self.data["limits"] = [
                {**_pick(x, "kind", "percent", "resets_at"), "model": _model_name(x)} for x in limits if isinstance(x, dict)
            ]
        for key in ("five_hour", "seven_day"):
            if isinstance(body.get(key), dict):
                self.data[key] = _pick(body[key], "utilization", "resets_at")
        if title := _find(body.get("pace"), "title"):
            self.data["headline"] = title
        if isinstance(rows := (body.get("seven_day_breakdown") or {}).get("rows"), list):
            self.data["products"] = [_pick(r, "display_name", "percent") for r in rows]
        # The section holding the free resets has a code name, so it is found by its shape.
        for section in body.values():
            if isinstance(section, dict) and isinstance(grants := section.get("grants"), list):
                self.data["grants"] = [_pick(g, "resets_left", "ends_at", "clears") for g in grants]

    @property
    def complete(self) -> bool:
        return all(part in self.data for part in PARTS)

    def to_text(self) -> str:
        return json.dumps(self.data)


def _model_name(limit: dict) -> str | None:
    scope = limit.get("scope")
    model = scope.get("model") if isinstance(scope, dict) else None
    return model.get("display_name") if isinstance(model, dict) else None


def is_feed(text: str) -> bool:
    return text.startswith("{")


def _when(value, now: datetime) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError(f"no time zone in {value!r}")
    return dt.astimezone(now.tzinfo)


def _window(label: str, kind: WindowKind, percent, resets_at, now: datetime) -> Window:
    pct = round(float(percent))
    if not 0 <= pct <= 100:
        raise ParseFailed(f"percent out of range for {label!r}: {pct}")
    at = _when(resets_at, now)
    if at is None:
        if pct > 0:
            raise ParseFailed(f"no reset time for active window {label!r}")
        return Window(label, kind, pct, None, None)
    length = WINDOW_LEN[kind]
    remaining = at.timestamp() - now.timestamp()
    if not 0 < remaining <= (length + TOLERANCE).total_seconds():
        raise ParseFailed(f"reset for {label!r} outside its window: {timedelta(seconds=remaining)}")
    return Window(label, kind, pct, at, min(1.0, max(0.0, 1 - remaining / length.total_seconds())))


def _windows(data: dict, now: datetime) -> tuple[Window, ...]:
    out = []
    session = data.get("five_hour")
    if session and session.get("utilization") is not None:
        out.append(_window("5-hour", WindowKind.SESSION_5H, session["utilization"], session["resets_at"], now))
    limits = [x for x in data.get("limits") or [] if x.get("percent") is not None]
    weekly = next((x for x in limits if x["kind"] == "weekly_all"), None)
    if weekly:
        out.append(_window("Weekly", WindowKind.WEEK, weekly["percent"], weekly["resets_at"], now))
    elif (week := data.get("seven_day")) and week.get("utilization") is not None:
        out.append(_window("Weekly", WindowKind.WEEK, week["utilization"], week["resets_at"], now))
    else:
        raise ParseFailed("missing required weekly window")
    for x in limits:
        if x["kind"] == "weekly_scoped" and x.get("model"):
            out.append(_window(x["model"], WindowKind.MODEL_WEEK, x["percent"], x["resets_at"], now))
    return tuple(out)


def _resets(data: dict, now: datetime, windows: tuple[Window, ...]) -> tuple[LimitReset, ...]:
    """Free resets left, one entry per gauge they refill, with the soonest expiry."""
    models = [w.label for w in windows if w.kind == WindowKind.MODEL_WEEK]
    model = models[0] if len(models) == 1 else "Model"
    shown = {w.label for w in windows}
    found: dict[str, list] = {}
    for g in data.get("grants") or []:
        left, ends = int(g.get("resets_left") or 0), _when(g.get("ends_at"), now)
        if left <= 0 or (ends and ends <= now):
            continue
        clears = g.get("clears") or []
        kind = "Weekly" if "seven_day" in clears else "5-hour" if "five_hour" in clears else model
        found.setdefault(kind, []).append((left, ends))
    return tuple(
        LimitReset(
            kind,
            sum(n for n, _ in grants),
            min((e for _, e in grants if e), default=None),
            kind if kind in shown else None,
        )
        for kind, grants in found.items()
    )


def _usd(section: dict | None, key: str) -> float | None:
    """An amount in cents as dollars. The display only prints "$", so other currencies are left out."""
    if not section or section.get(key) is None or section.get("currency") != "USD":
        return None
    return section[key] / 100


def parse_feed(text: str, now: datetime) -> Usage:
    try:
        data = json.loads(text)
        windows = _windows(data, now)
        return Usage(
            plan=data.get("plan") or "",
            pace_headline=data.get("headline"),
            windows=windows,
            money=Money(
                usage_credits_usd=_usd(data.get("credits"), "amount"),
                month_spend_usd=_usd(data.get("spend"), "used_credits"),
                month_cap_usd=_usd(data.get("spend"), "monthly_credit_limit"),
            ),
            product_split={
                r["display_name"]: round(r["percent"])
                for r in data.get("products") or []
                if r.get("display_name") and r.get("percent") is not None
            },
            captured_at=now,
            resets=_resets(data, now, windows),
        )
    except (ValueError, TypeError, KeyError, AttributeError) as e:
        raise ParseFailed(f"usage data has an unexpected shape: {e!r}") from e
