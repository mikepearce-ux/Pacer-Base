"""Is Pacer Base being kept up to date? A plain check anyone can read.

It looks at three things: whether each client's sources have been read lately
(from the round-up's own bookmarks), whether profile changes are sitting
unapproved, and whether Pacer Base's own analysis (the brain) is running. The
result is shown by the connector (``get_health``, and a warning at the top of a
client's context), by ``pacer-base health``, and, when a Slack incoming webhook
is configured (PACER_BASE_ALERT_WEBHOOK), posted on weekday mornings while
anything is wrong. Silence means healthy.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from . import store
from .db import Database

log = logging.getLogger("pacer_base.health")

UK = ZoneInfo("Europe/London")
STALE_HOURS = 100            # four days and a bit: a weekend never trips it
PROPOSAL_DAYS = 3
WATCHED = {"slack", "granola", "drive", "monday", "intelligems", "competitor"}
SYSTEM_NAMES = {
    "slack": "Slack", "granola": "meetings", "drive": "Drive", "monday": "Monday",
    "intelligems": "Intelligems", "competitor": "competitors",
}


def _days(since: datetime, now: datetime) -> int:
    return max(1, round((now - since).total_seconds() / 86400))


async def client_problems(conn, now: datetime | None = None) -> list[str]:
    """What's out of date for one client, as plain sentences."""
    now = now or datetime.now(timezone.utc)
    problems: list[str] = []
    state = await store.sync_state(conn)
    never: dict[str, list[str]] = {}
    stale: dict[str, list[tuple[str, int]]] = {}
    for s in await store.list_sources(conn):
        if s["system"] not in WATCHED or "dormant" in (s["role"] or "").lower():
            continue
        row = state.get(f"{s['system']}:{s['ref']}")
        name = s["name"] or s["ref"]
        if row is None:
            never.setdefault(s["system"], []).append(name)
        elif row["checked_until"] < now - timedelta(hours=STALE_HOURS):
            stale.setdefault(s["system"], []).append((name, _days(row["checked_until"], now)))
    for system, items in stale.items():
        oldest = max(d for _, d in items)
        problems.append(
            f"{SYSTEM_NAMES[system].capitalize()} not read for {oldest} days: " + ", ".join(n for n, _ in items)
        )
    for system, names in never.items():
        problems.append(f"{SYSTEM_NAMES[system].capitalize()} never read: " + ", ".join(names))
    old = await (await conn.execute(
        "SELECT count(*) AS n, min(proposed_at) AS oldest FROM proposals WHERE status = 'pending'"
        " AND proposed_at < %s", (now - timedelta(days=PROPOSAL_DAYS),),
    )).fetchone()
    if old["n"]:
        problems.append(
            f"{old['n']} profile change(s) waiting for approval for more than {PROPOSAL_DAYS} days"
            f" (oldest {_days(old['oldest'], now)} days)"
        )
    return problems


async def brain_problems(db: Database, brain: Any) -> list[str]:
    problems: list[str] = []
    settings = await store.get_settings(db)
    if not brain.configured:
        return ["Pacer Base's own analysis is off: no Claude API key is set on the service."]
    if not settings.get("brain_enabled", True):
        return ["Pacer Base's own analysis is switched off (setting brain_enabled)."]
    pause = await brain.paused()
    if pause:
        since = datetime.fromisoformat(pause["since"])
        problems.append(
            f"Pacer Base's own analysis has been stopped since {since.astimezone(UK).strftime('%-d %b %H:%M')}:"
            f" {pause['reason']}. Connections, flags and client pictures aren't being updated."
        )
    budget = float(settings.get("brain_monthly_budget_usd", 0))
    spend = await brain.month_spend()
    if budget and spend >= budget:
        problems.append(f"The analysis budget for this month is used up (${spend:.0f} of ${budget:.0f}); it restarts next month or when the budget is raised.")
    elif budget and spend >= 0.8 * budget:
        problems.append(f"The analysis budget is nearly used: ${spend:.0f} of ${budget:.0f} this month.")
    return problems


async def report(db: Database, brain: Any, allowed: set[str] | None = None) -> dict:
    now = datetime.now(timezone.utc)
    clients: dict[str, dict] = {}
    for c in await store.list_clients(db, allowed):
        if c["status"] != "active":
            continue
        async with db.client(c["db_name"]) as conn:
            problems = await client_problems(conn, now)
            waiting = len(await brain.pending_entries(conn, 1000)) if brain.configured else 0
        clients[c["slug"]] = {"name": c["name"], "problems": problems, "waiting_for_analysis": waiting}
    service = await brain_problems(db, brain)
    backlog = sum(c["waiting_for_analysis"] for c in clients.values())
    if brain.configured and backlog > 100 and not service:
        service.append(f"{backlog} entries are waiting for analysis; it's catching up.")
    count = len(service) + sum(len(c["problems"]) for c in clients.values())
    return {"checked_at": now.isoformat(), "healthy": count == 0, "problems": count, "service": service, "clients": clients}


def render(rep: dict) -> str:
    if rep["healthy"]:
        return "Pacer Base is healthy: every source has been read in the last four days, nothing is waiting long for approval, and its own analysis is running."
    lines = [f"# Pacer Base health: {rep['problems']} thing(s) need attention", ""]
    if rep["service"]:
        lines += ["## The service"] + [f"- {p}" for p in rep["service"]] + [""]
    for c in rep["clients"].values():
        if c["problems"]:
            lines += [f"## {c['name']}"] + [f"- {p}" for p in c["problems"]] + [""]
    lines.append("_Sources are read by the daily round-up and the competitor sweep; approvals happen in #pacer-base-review._")
    return "\n".join(lines)


def slack_text(rep: dict) -> str:
    lines = [f"*Pacer Base health: {rep['problems']} thing(s) need attention*"]
    lines += [f"• {p}" for p in rep["service"]]
    for c in rep["clients"].values():
        lines += [f"• *{c['name']}:* {p}" for p in c["problems"]]
    return "\n".join(lines)[:3500]


class Monitor:
    """Posts the health report to a Slack incoming webhook on weekday mornings while anything is wrong."""

    def __init__(self, db: Database, brain: Any, webhook: str, transport: httpx.AsyncBaseTransport | None = None):
        self.db, self.brain, self.webhook, self.transport = db, brain, webhook, transport
        self._task: asyncio.Task | None = None

    async def check(self, now: datetime | None = None) -> bool:
        """Post if it's a weekday morning, something is wrong, and today's post hasn't gone. True if posted."""
        now = (now or datetime.now(UK)).astimezone(UK)
        if now.weekday() >= 5 or not 8 <= now.hour < 11:
            return False
        today = now.date().isoformat()
        if (await store.get_state(self.db, "health_alert") or {}).get("date") == today:
            return False
        rep = await report(self.db, self.brain)
        if not rep["healthy"]:
            async with httpx.AsyncClient(timeout=20, transport=self.transport) as c:
                r = await c.post(self.webhook, json={"text": slack_text(rep)})
            if r.status_code >= 300:
                log.warning("health alert: Slack webhook answered %s", r.status_code)
                return False
        await store.set_state(self.db, "health_alert", {"date": today, "problems": rep["problems"]})
        return not rep["healthy"]

    async def _run(self) -> None:
        await asyncio.sleep(120)
        while True:
            try:
                await self.check()
            except Exception:
                log.exception("health check failed")
            await asyncio.sleep(1800)

    def start(self) -> None:
        if self.webhook and self._task is None:
            self._task = asyncio.create_task(self._run(), name="pacer-base-health")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
