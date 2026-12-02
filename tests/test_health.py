"""The health check: stale sources, slow approvals, and the Slack alert."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

from conftest import admin_headers, auth, make_token


def _client(api):
    api.post("/api/clients", json={"name": "Acme"}, headers=admin_headers())
    api.put("/api/clients/acme/sources", headers=admin_headers(), json={"sources": [
        {"system": "slack", "ref": "C1", "name": "#acme"},
        {"system": "slack", "ref": "C2", "name": "#acme-old", "role": "shared with client (dormant)"},
        {"system": "monday", "ref": "99", "name": "Acme board"},
        {"system": "competitor", "ref": "rival.example", "name": "Rival"},
        {"system": "other", "ref": "https://acme.example", "name": "Portal"},
    ]})


def _run(api, coro_fn):
    return api.portal.call(coro_fn) if hasattr(api, "portal") else asyncio.run(coro_fn())


def test_report_names_stale_and_unread_sources_and_old_proposals(api):
    from pacer_base import store

    _client(api)
    tok = make_token(api)
    now = datetime.now(timezone.utc)

    async def mark():
        db = api.app.state.db
        c = await store.resolve_client(db, "acme", None)
        async with db.client(c["db_name"]) as conn:
            await store.mark_checked(conn, "slack:C1", now - timedelta(hours=20), "t")
            await store.mark_checked(conn, "competitor:rival.example", now - timedelta(days=8), "t")
            await conn.execute("UPDATE proposals SET proposed_at = now() - interval '5 days'")

    api.post("/api/clients/acme/proposals", headers=auth(tok), json={
        "section": "numbers", "proposed_content": "CVR 2%", "change_summary": "first"})
    _run(api, mark)

    rep = api.get("/api/health/report", headers=auth(tok)).json()
    problems = rep["clients"]["acme"]["problems"]
    assert not rep["healthy"]
    assert "Competitors not read for 8 days: Rival" in problems
    assert "Monday never read: Acme board" in problems
    assert any(p.startswith("1 profile change(s) waiting for approval") for p in problems)
    # Fresh, dormant and reference-only sources aren't problems.
    assert not any("#acme" in p or "Portal" in p for p in problems)
    # No API key in this test app, and that's said once, plainly.
    assert rep["service"] == ["Pacer Base's own analysis is off: no Claude API key is set on the service."]


def test_slack_alert_once_on_weekday_mornings_only_when_unhealthy(api):
    from pacer_base import health

    _client(api)
    posts = []

    def handler(request: httpx.Request) -> httpx.Response:
        posts.append(request.content.decode())
        return httpx.Response(200, text="ok")

    monitor = health.Monitor(api.app.state.db, api.app.state.brain, "https://hooks.slack.example/x", httpx.MockTransport(handler))
    uk = ZoneInfo("Europe/London")
    assert _run(api, lambda: monitor.check(datetime(2026, 12, 5, 9, 0, tzinfo=uk))) is False   # Saturday
    assert _run(api, lambda: monitor.check(datetime(2026, 12, 7, 15, 0, tzinfo=uk))) is False  # afternoon
    assert _run(api, lambda: monitor.check(datetime(2026, 12, 7, 9, 0, tzinfo=uk))) is True
    assert _run(api, lambda: monitor.check(datetime(2026, 12, 7, 10, 0, tzinfo=uk))) is False  # already posted today
    assert len(posts) == 1 and "Acme" in posts[0] and "never read" in posts[0]
