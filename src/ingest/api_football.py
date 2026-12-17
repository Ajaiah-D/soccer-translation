"""API-Football ingest: per-player season stats (minutes, position, shots, key passes,
tackles, interceptions, duels, dribbles, ...) for the scouting-catalog leagues.

The free plan allows 100 requests/day, only seasons 2022-2024, and never a page
beyond 3 (20 players each); seasons and page cap come from settings, which currently
target a paid Pro month (D-028). The catalog is pulled per team: /teams for each
league-season, then /players?league&season&team page by page (any team past the
page cap is flagged as truncated, never silently cut). It is a resumable backfill:
every response is its own cached_pull, a run spends at most the day's
remaining quota (read from /status), and the next run skips everything cached. API
errors (plan, quota, auth) raise and are never cached, so a blocked request is
simply retried on a later day.

Season convention matches ours: season 2023 = the 2023/24 European season, or
calendar 2023 for MLS / Brazil / Argentina.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import pandas as pd
import requests

from src.common.config import data_path, league_registry, load_settings, read_env_var, seasons
from src.common.io import cached_frame, cached_pull
from src.common.logging import get_logger

log = get_logger("ingest.api_football")

SOURCE = "api_football"

# statistics groups that describe context, not performance (flattened separately)
CONTEXT_GROUPS = {"team", "league"}

# (api path, query params) -> decoded JSON payload
Fetch = Callable[[str, dict[str, Any]], dict[str, Any]]


class ApiFootballError(RuntimeError):
    """The API refused a request (plan, quota, auth): stop the run."""


class ApiFootballTransientError(ApiFootballError):
    """A request failed in a way worth retrying (timeout, connection drop, 5xx, 429)."""


@dataclass(frozen=True)
class Target:
    league: str      # canonical code
    league_id: int   # API-Football league id
    season: int


@dataclass
class BackfillResult:
    fetched: int
    complete: bool
    stopped_reason: str | None = None
    # teams (or league-seasons, if their team list failed) left for a later run
    # after a transient failure survived every retry
    skipped: int = 0


def api_football_targets() -> list[Target]:
    """Every configured league with an API-Football id x every configured season."""
    return [Target(code, int(spec["api_football"]), season)
            for code, spec in league_registry().items() if spec.get("api_football")
            for season in seasons("api_football")]


def flatten_players(response: list[dict[str, Any]]) -> pd.DataFrame:
    """One row per player x team stint; nested stat groups become group_field
    columns (tackles_total, passes_key, ...). Missing stays missing, never 0."""
    rows = []
    for item in response:
        player = item.get("player") or {}
        for stat in item.get("statistics") or []:
            row = {
                "player_id": player.get("id"),
                "player_name": player.get("name"),
                "firstname": player.get("firstname"),
                "lastname": player.get("lastname"),
                "birth_date": (player.get("birth") or {}).get("date"),
                "nationality": player.get("nationality"),
                "team_id": (stat.get("team") or {}).get("id"),
                "team_name": (stat.get("team") or {}).get("name"),
                "league_id": (stat.get("league") or {}).get("id"),
            }
            for group, fields in stat.items():
                if group in CONTEXT_GROUPS or not isinstance(fields, dict):
                    continue
                for field, value in fields.items():
                    row[f"{group}_{field}"] = value
            rows.append(row)
    df = pd.DataFrame(rows)
    for col in df.columns:
        if col.startswith(("player_", "firstname", "lastname", "birth_", "nationality",
                           "team_name", "games_position")):
            continue
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return df


def _raise_on_errors(payload: dict[str, Any]) -> None:
    errors = payload.get("errors")
    if errors:
        raise ApiFootballError("; ".join(f"{k}: {v}" for k, v in errors.items())
                               if isinstance(errors, dict) else str(errors))


def parse_page(payload: dict[str, Any]) -> tuple[pd.DataFrame, int]:
    """Rows and total page count from one /players response; raises on API errors."""
    _raise_on_errors(payload)
    total = int((payload.get("paging") or {}).get("total") or 1)
    return flatten_players(payload.get("response") or []), total


def parse_teams(payload: dict[str, Any]) -> pd.DataFrame:
    """Team ids and names from one /teams response; raises on API errors."""
    _raise_on_errors(payload)
    return pd.DataFrame([{"team_id": (item.get("team") or {}).get("id"),
                          "team_name": (item.get("team") or {}).get("name")}
                         for item in payload.get("response") or []],
                        columns=["team_id", "team_name"])


def daily_budget(requests_block: dict[str, Any], reserve: int) -> int:
    """Requests this run may spend: today's remaining quota minus a reserve."""
    return max(0, int(requests_block["limit_day"]) - int(requests_block["current"]) - reserve)


def _teams_params(target: Target) -> dict[str, int]:
    return {"league": target.league_id, "season": target.season}


def _players_params(target: Target, team_id: int, page: int) -> dict[str, int]:
    return {"league": target.league_id, "season": target.season,
            "team": int(team_id), "page": page}


def _page_total(df: pd.DataFrame, page: int) -> int:
    """Total pages recorded on a cached page (an empty page ends its team)."""
    return int(df["paging_total"].iloc[0]) if len(df) else page


class _BudgetSpent(Exception):
    pass


def backfill(fetch: Fetch, targets: list[Target], budget: int,
             max_page: int) -> BackfillResult:
    """Walk targets team by team and page by page, fetching only uncached responses,
    until the catalog is complete, the budget is spent, or the API refuses. A
    transient failure skips only the team it hit (nothing is cached for it, so a later
    run retries it); one slow request never stalls the whole catalog."""
    fetched = skipped = 0

    def get(endpoint: str, params: dict[str, int],
            parse: Callable[[dict[str, Any]], pd.DataFrame]) -> pd.DataFrame:
        nonlocal fetched
        df = cached_frame(SOURCE, endpoint, params)
        if df is not None:
            return df
        if fetched >= budget:
            raise _BudgetSpent
        fetched += 1  # a failed request may still count against the daily quota
        return cached_pull(SOURCE, endpoint, params, lambda: parse(fetch(endpoint, params)))

    def players(payload: dict[str, Any]) -> pd.DataFrame:
        rows, n_pages = parse_page(payload)
        return rows.assign(paging_total=n_pages)

    try:
        for target in targets:
            try:
                teams = get("teams", _teams_params(target), parse_teams)
            except ApiFootballTransientError as exc:
                log.warning("api_football skipping %s for now: %s", target, exc)
                skipped += 1
                continue
            for team_id in teams["team_id"]:
                page, last = 1, None
                try:
                    while last is None or page <= last:
                        df = get("players", _players_params(target, team_id, page), players)
                        if last is None:
                            last = min(_page_total(df, page), max_page)
                        page += 1
                except ApiFootballTransientError as exc:
                    log.warning("api_football skipping %s team %s for now (page %d): %s",
                                target, team_id, page, exc)
                    skipped += 1
    except _BudgetSpent:
        return BackfillResult(fetched, False, "daily budget spent", skipped)
    except ApiFootballError as exc:
        log.warning("api_football stopped after %d requests: %s", fetched, exc)
        return BackfillResult(fetched, False, str(exc), skipped)
    return BackfillResult(fetched, skipped == 0,
                          f"{skipped} skipped after transient failures" if skipped else None,
                          skipped)


def catalog_status(targets: list[Target], max_page: int) -> pd.DataFrame:
    """Per league-season: teams known, teams fully cached, and teams whose squad runs
    past the plan's page cap (truncated). Reads the cache only, never the network."""
    rows = []
    for target in targets:
        teams = cached_frame(SOURCE, "teams", _teams_params(target))
        done = truncated = 0
        for team_id in ([] if teams is None else teams["team_id"]):
            first = cached_frame(SOURCE, "players", _players_params(target, team_id, 1))
            if first is None:
                continue
            total = _page_total(first, 1)
            last = min(total, max_page)
            if all(cached_frame(SOURCE, "players", _players_params(target, team_id, p))
                   is not None for p in range(2, last + 1)):
                done += 1
                truncated += total > max_page
        rows.append({"league": target.league, "league_id": target.league_id,
                     "season": target.season,
                     "teams_total": None if teams is None else len(teams),
                     "teams_done": done, "teams_truncated": truncated})
    out = pd.DataFrame(rows)
    out["teams_total"] = out["teams_total"].astype("Int64")
    return out


def _get(key: str, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = load_settings()["api_football"]
    try:
        resp = requests.get(f"{cfg['base_url']}/{path}", params=params,
                            headers={"x-apisports-key": key},
                            timeout=float(cfg["timeout_seconds"]))
    except requests.RequestException as exc:
        raise ApiFootballTransientError(f"{path} request failed: {exc}") from exc
    if resp.status_code == 429 or resp.status_code >= 500:
        raise ApiFootballTransientError(f"{path} request failed: HTTP {resp.status_code}")
    if resp.status_code >= 400:
        raise ApiFootballError(f"{path} request refused: HTTP {resp.status_code}")
    try:
        return resp.json()
    except ValueError as exc:
        raise ApiFootballTransientError(f"{path} returned invalid JSON: {exc}") from exc


def with_retries(fetch: Fetch, attempts: int,
                 backoff: Callable[[int], None]) -> Fetch:
    """Retry transient failures up to `attempts` tries in total, calling backoff(n)
    after failed try n. Plan/quota/auth refusals are raised at once."""
    def wrapped(path: str, params: dict[str, Any]) -> dict[str, Any]:
        for attempt in range(1, attempts + 1):
            try:
                return fetch(path, params)
            except ApiFootballTransientError as exc:
                if attempt == attempts:
                    raise
                log.info("api_football %s %s attempt %d failed (%s); retrying",
                         path, params, attempt, exc)
                backoff(attempt)
        raise AssertionError("unreachable")

    return wrapped


def live_fetcher(key: str) -> Fetch:
    """Network fetcher, spaced to stay under the per-minute cap, with retries on
    transient failures (ingest.max_retries tries, exponential backoff)."""
    delay = float(load_settings()["api_football"]["request_delay_seconds"])
    ingest = load_settings()["ingest"]

    def fetch(path: str, params: dict[str, Any]) -> dict[str, Any]:
        time.sleep(delay)
        return _get(key, path, params)

    def backoff(attempt: int) -> None:
        time.sleep(float(ingest["backoff_base_seconds"]) * 2 ** attempt)

    return with_retries(fetch, int(ingest["max_retries"]), backoff)


def write_catalog_report(status: pd.DataFrame, result: BackfillResult | None) -> Path:
    complete = status["teams_total"].notna() & (status["teams_done"] == status["teams_total"])
    lines = [
        "# API-Football catalog progress",
        "",
        f"- league-seasons complete: {int(complete.sum())} of {len(status)}",
        f"- teams cached: {int(status['teams_done'].sum())}"
        f" of {int(status['teams_total'].sum())} known"
        f" ({int(status['teams_total'].isna().sum())} league-seasons not started)",
        f"- teams with squads past the page cap: {int(status['teams_truncated'].sum())}"
        " (players beyond page cap missing for these teams)",
    ]
    if result is not None:
        lines.append(f"- last run: {result.fetched} requests; "
                     + ("catalog complete" if result.complete
                        else f"stopped: {result.stopped_reason}"))
    lines += ["", "| league | season | teams done | teams total | truncated |",
              "|---|---|---|---|---|"]
    for r in status.itertuples():
        total = "?" if pd.isna(r.teams_total) else int(r.teams_total)
        lines.append(f"| {r.league} | {r.season} | {r.teams_done} | {total} | "
                     f"{r.teams_truncated} |")
    out = data_path("data_outputs") / "api_football_catalog.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def write_plan_status(response: dict[str, Any], path: Path,
                      now: datetime | None = None) -> Path:
    """Save the plan, subscription end and daily limit from a /status response (atomic
    write), so other tools (soccer-data, the Scouting Hub) can see when Pro returns."""
    sub, req = response.get("subscription") or {}, response.get("requests") or {}
    data = {
        "checked_at": (now or datetime.now(timezone.utc)).isoformat(),
        "plan": sub.get("plan"),
        "subscription_end": sub.get("end"),
        "active": sub.get("active"),
        "limit_day": req.get("limit_day"),
        "requests_today": req.get("current"),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def plan_status_path() -> Path:
    """api_football_plan.json next to the bulk store (~/soccer-data, outside the repo)."""
    store = Path(load_settings()["api_football_bulk"]["store_path"]).expanduser()
    return store.with_name("api_football_plan.json")


def run_backfill() -> BackfillResult:
    """CLI entry: spend today's remaining quota on uncached responses, then report."""
    cfg = load_settings()["api_football"]
    key = read_env_var(cfg["key_env_var"])
    if not key:
        raise SystemExit(f"{cfg['key_env_var']} is not set (add it to .env)")
    status_payload = _get(key, "status")
    if status_payload.get("errors"):
        raise SystemExit(f"api_football status check failed: {status_payload['errors']}")
    # the /status call above is the run's only status call: this saves its answer, no
    # extra request
    plan_path = write_plan_status(status_payload["response"], plan_status_path())
    sub = status_payload["response"].get("subscription") or {}
    log.info("api_football: plan %s (ends %s), %s requests a day; saved to %s",
             sub.get("plan"), sub.get("end"),
             (status_payload["response"].get("requests") or {}).get("limit_day"), plan_path)
    budget = daily_budget(status_payload["response"]["requests"], int(cfg["daily_reserve"]))
    log.info("api_football: %d requests available this run", budget)
    targets, max_page = api_football_targets(), int(cfg["max_page"])
    result = backfill(live_fetcher(key), targets, budget, max_page)
    report = write_catalog_report(catalog_status(targets, max_page), result)
    log.info("api_football: %d requests, %s; progress at %s", result.fetched,
             "catalog complete" if result.complete else f"stopped ({result.stopped_reason})",
             report)
    return result
