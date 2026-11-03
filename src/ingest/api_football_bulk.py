"""Bulk API-Football pull for the paid month: grab raw responses now, decide what to build
from them later (D-029).

This sits beside the pipeline on purpose. Nothing in phases 1-5 reads it, its leagues are
not in config/leagues.yaml, and it does not touch data/raw or the manifest. Responses are
kept whole, as gzipped JSON in one SQLite file outside the synced repo folder, because
hundreds of thousands of small files would swamp the sync client and the shape of the
final product is not known yet.

plan() yields requests in value order and reads the store as it goes, so a later stage can
depend on what an earlier one fetched: fixture lists give the team ids and fixture ids that
transfers, /players and match bundles need. run_bulk() walks that plan until the day's
budget is spent, skipping whatever is already stored, so every run resumes by itself.

/fixtures?ids= returns events, lineups, team stats and player stats for up to 20 matches
in one request, which is why match detail is affordable at all.
"""

from __future__ import annotations

import gzip
import json
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from src.common.config import load_settings, read_env_var
from src.common.logging import get_logger
from src.ingest.api_football import (
    ApiFootballError,
    ApiFootballTransientError,
    Fetch,
    _get,
    api_football_targets,
    daily_budget,
    live_fetcher,
)

log = get_logger("ingest.api_football_bulk")

# league ranks: pulled in this order within each stage
PRIORITY, MEN_LEAGUE, MEN_CUP, OTHER = 0, 1, 2, 3


@dataclass
class Req:
    endpoint: str
    params: dict[str, Any]


@dataclass(frozen=True)
class LeagueSeason:
    league_id: int
    name: str
    season: int
    rank: int
    coverage: dict[str, Any] = field(hash=False, compare=False)

    @property
    def params(self) -> dict[str, int]:
        return {"league": self.league_id, "season": self.season}

    def covers_match_detail(self) -> bool:
        detail = self.coverage.get("fixtures") or {}
        return any(detail.get(k) for k in ("events", "lineups", "statistics_fixtures",
                                           "statistics_players"))


@dataclass
class BulkResult:
    fetched: int
    complete: bool
    stopped_reason: str | None = None
    skipped: int = 0
    errors_recorded: int = 0
    by_endpoint: Counter = field(default_factory=Counter)


def _params_key(params: dict[str, Any]) -> str:
    return json.dumps(params, sort_keys=True)


class RawStore:
    """Whole API responses, gzipped, keyed by endpoint and params."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS responses (
                endpoint TEXT NOT NULL, params TEXT NOT NULL, pulled_at TEXT NOT NULL,
                results INTEGER, paging_total INTEGER, errors TEXT, payload BLOB NOT NULL,
                PRIMARY KEY (endpoint, params));
            CREATE TABLE IF NOT EXISTS fixture_index (
                league INTEGER NOT NULL, season INTEGER NOT NULL, fixture_id INTEGER NOT NULL,
                status TEXT, home_id INTEGER, away_id INTEGER,
                PRIMARY KEY (league, season, fixture_id));
        """)
        self._keys = {(e, p) for e, p in self.db.execute("SELECT endpoint, params FROM responses")}

    def close(self) -> None:
        self.db.close()

    def has(self, req: Req) -> bool:
        return (req.endpoint, _params_key(req.params)) in self._keys

    def put(self, req: Req, payload: dict[str, Any]) -> None:
        key = _params_key(req.params)
        errors = payload.get("errors")
        body = gzip.compress(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO responses VALUES (?, ?, ?, ?, ?, ?, ?)",
                (req.endpoint, key, datetime.now(timezone.utc).isoformat(),
                 payload.get("results"), (payload.get("paging") or {}).get("total"),
                 json.dumps(errors) if errors else None, body))
            if req.endpoint == "fixtures" and "league" in req.params:
                self._index_fixtures(req, payload)
        self._keys.add((req.endpoint, key))

    def _index_fixtures(self, req: Req, payload: dict[str, Any]) -> None:
        rows = [(req.params["league"], req.params["season"], item["fixture"]["id"],
                 ((item["fixture"].get("status") or {}).get("short")),
                 item["teams"]["home"]["id"], item["teams"]["away"]["id"])
                for item in payload.get("response") or []]
        self.db.executemany("INSERT OR REPLACE INTO fixture_index VALUES (?, ?, ?, ?, ?, ?)", rows)

    def get(self, req: Req) -> dict[str, Any] | None:
        row = self.db.execute("SELECT payload FROM responses WHERE endpoint = ? AND params = ?",
                              (req.endpoint, _params_key(req.params))).fetchone()
        return None if row is None else json.loads(gzip.decompress(row[0]))

    def paging_total(self, req: Req) -> int:
        row = self.db.execute("SELECT paging_total FROM responses WHERE endpoint = ? AND params = ?",
                              (req.endpoint, _params_key(req.params))).fetchone()
        return int(row[0]) if row and row[0] else 1

    def finished_fixtures(self, ls: LeagueSeason, statuses: list[str]) -> list[int]:
        marks = ",".join("?" * len(statuses))
        return [r[0] for r in self.db.execute(
            f"SELECT fixture_id FROM fixture_index WHERE league = ? AND season = ? "
            f"AND status IN ({marks}) ORDER BY fixture_id",
            (ls.league_id, ls.season, *statuses))]

    def teams(self, ls: LeagueSeason) -> list[int]:
        return [r[0] for r in self.db.execute(
            "SELECT home_id FROM fixture_index WHERE league = ?1 AND season = ?2 "
            "UNION SELECT away_id FROM fixture_index WHERE league = ?1 AND season = ?2 "
            "ORDER BY 1", (ls.league_id, ls.season))]

    def summary(self) -> list[tuple[str, int, int, int]]:
        """endpoint, responses, responses that carried an API error, gzipped bytes."""
        return list(self.db.execute(
            "SELECT endpoint, COUNT(*), COUNT(errors), SUM(LENGTH(payload)) FROM responses "
            "GROUP BY endpoint ORDER BY endpoint"))


def _league_seasons(store: RawStore, years: set[int], cfg: dict[str, Any]) -> list[LeagueSeason]:
    """Covered league-seasons, best first: rank, then newest, then league id."""
    payload = store.get(Req("leagues", {}))
    priority = set(cfg["priority_league_ids"])
    excluded = re.compile(cfg["excluded_name_pattern"], re.I)
    found = []
    for item in (payload or {}).get("response") or []:
        lid, name = item["league"]["id"], item["league"]["name"]
        rank = (PRIORITY if lid in priority else OTHER if excluded.search(name)
                else MEN_LEAGUE if item["league"].get("type") == "League" else MEN_CUP)
        found += [LeagueSeason(lid, name, s["year"], rank, s.get("coverage") or {})
                  for s in item["seasons"] if s["year"] in years]
    return sorted(found, key=lambda ls: (ls.rank, -ls.season, ls.league_id))


def _bundles(store: RawStore, league_seasons: list[LeagueSeason],
             cfg: dict[str, Any]) -> Iterator[Req]:
    size = int(cfg["bundle_size"])
    for ls in league_seasons:
        if not ls.covers_match_detail():
            continue
        ids = store.finished_fixtures(ls, cfg["finished_statuses"])
        for i in range(0, len(ids), size):
            yield Req("fixtures", {"ids": "-".join(map(str, ids[i:i + size]))})


def _player_pages(store: RawStore, league_seasons: list[LeagueSeason],
                  held: frozenset[tuple[int, int]]) -> Iterator[Req]:
    for ls in league_seasons:
        if not ls.coverage.get("players") or (ls.league_id, ls.season) in held:
            continue
        for team in store.teams(ls):
            page, last = 1, 1
            while page <= last:
                req = Req("players", {**ls.params, "team": team, "page": page})
                yield req
                last = max(last, store.paging_total(req))
                page += 1


def _paged(store: RawStore, endpoint: str) -> Iterator[Req]:
    page, last = 1, 1
    while page <= last:
        req = Req(endpoint, {"page": page})
        yield req
        last = max(last, store.paging_total(req))
        page += 1


def _per_team(store: RawStore, endpoint: str,
              league_seasons: list[LeagueSeason]) -> Iterator[Req]:
    seen: set[int] = set()
    for ls in league_seasons:
        for team in store.teams(ls):
            if team not in seen:
                seen.add(team)
                yield Req(endpoint, {"team": team})


def _lists(league_seasons: list[LeagueSeason]) -> Iterator[Req]:
    for ls in league_seasons:
        yield Req("fixtures", ls.params)
    for ls in league_seasons:
        if ls.coverage.get("standings"):
            yield Req("standings", ls.params)
        if ls.coverage.get("injuries"):
            yield Req("injuries", ls.params)


def plan(store: RawStore, today: date, cfg: dict[str, Any],
         held: frozenset[tuple[int, int]]) -> Iterator[Req]:
    """Requests in value order. The order is the product decision: every stage is worth
    more per request than the one after it, so running out of month costs the least."""
    leagues = Req("leagues", {})
    yield leagues
    if not store.has(leagues):
        return

    # the running season is left until its data is as complete as the month allows
    if today >= date.fromisoformat(cfg["current_from"]):
        current = _league_seasons(store, set(cfg["current_seasons"]), cfg)
        yield from _lists(current)
        yield from _bundles(store, [ls for ls in current if ls.rank <= MEN_LEAGUE], cfg)

    span = cfg["seasons"]
    done = _league_seasons(store, set(range(int(span["start"]), int(span["end"]) + 1)), cfg)
    by_rank = {r: [ls for ls in done if ls.rank == r]
               for r in (PRIORITY, MEN_LEAGUE, MEN_CUP, OTHER)}
    competitive = by_rank[PRIORITY] + by_rank[MEN_LEAGUE]

    yield from _lists(done)
    yield from _paged(store, "players/profiles")
    yield from _per_team(store, "transfers", competitive)
    for rank in (PRIORITY, MEN_LEAGUE):
        yield from _bundles(store, by_rank[rank], cfg)
        yield from _player_pages(store, by_rank[rank], held)
    yield from _bundles(store, by_rank[MEN_CUP] + by_rank[OTHER], cfg)
    yield from _per_team(store, "transfers", by_rank[MEN_CUP] + by_rank[OTHER])
    yield from _player_pages(store, by_rank[MEN_CUP] + by_rank[OTHER], held)
    yield from _per_team(store, "coachs", done)


def _fatal(errors: Any, fatal_keys: list[str]) -> str | None:
    """A refusal of the account (quota, plan, auth) as text; None if only this request failed."""
    if isinstance(errors, dict) and set(errors) & set(fatal_keys):
        return "; ".join(f"{k}: {v}" for k, v in errors.items())
    return None


def run_bulk(fetch: Fetch, store: RawStore, budget: int, today: date, cfg: dict[str, Any],
             held: frozenset[tuple[int, int]],
             progress: Callable[[BulkResult], None] | None = None) -> BulkResult:
    """Walk the plan until it ends, the budget is spent, or the API refuses the account.
    A refusal stores nothing, so that request is simply asked again on a later run."""
    result = BulkResult(0, False)
    for req in plan(store, today, cfg, held):
        if store.has(req):
            continue
        if result.fetched >= budget:
            result.stopped_reason = "daily budget spent"
            return result
        result.fetched += 1
        try:
            payload = fetch(req.endpoint, req.params)
        except ApiFootballTransientError as exc:
            log.warning("api_football bulk skipping %s for now: %s", req, exc)
            result.skipped += 1
            continue
        except ApiFootballError as exc:
            result.stopped_reason = str(exc)
            return result
        errors = payload.get("errors")
        refusal = _fatal(errors, cfg["fatal_error_keys"])
        if refusal:
            result.stopped_reason = refusal
            return result
        result.errors_recorded += bool(errors)
        result.by_endpoint[req.endpoint] += 1
        store.put(req, payload)
        if progress and result.fetched % 500 == 0:
            progress(result)
    result.complete = result.skipped == 0
    if result.skipped:
        result.stopped_reason = f"{result.skipped} skipped after transient failures"
    return result


def store_path() -> Path:
    return Path(load_settings()["api_football_bulk"]["store_path"]).expanduser()


def held_catalog() -> frozenset[tuple[int, int]]:
    """League-seasons whose /players are already in data/raw from the core backfill."""
    return frozenset((t.league_id, t.season) for t in api_football_targets())


def run() -> BulkResult:
    """CLI entry: spend today's remaining quota on the plan."""
    settings = load_settings()
    cfg, api = settings["api_football_bulk"], settings["api_football"]
    key = read_env_var(api["key_env_var"])
    if not key:
        raise SystemExit(f"{api['key_env_var']} is not set (add it to .env)")
    status = _get(key, "status")
    if status.get("errors"):
        raise SystemExit(f"api_football status check failed: {status['errors']}")
    budget = daily_budget(status["response"]["requests"], int(api["daily_reserve"]))
    log.info("api_football bulk: %d requests available, plan %s until %s", budget,
             status["response"]["subscription"]["plan"], status["response"]["subscription"]["end"])

    def progress(r: BulkResult) -> None:
        log.info("api_football bulk: %d requests so far %s", r.fetched, dict(r.by_endpoint))

    store = RawStore(store_path())
    try:
        result = run_bulk(live_fetcher(key), store, budget, date.today(), cfg, held_catalog(),
                          progress)
    finally:
        store.close()
    log.info("api_football bulk: %d requests %s, %d skipped, %d errors recorded; %s",
             result.fetched, dict(result.by_endpoint), result.skipped, result.errors_recorded,
             "plan complete" if result.complete else f"stopped ({result.stopped_reason})")
    return result


def print_status() -> None:
    path = store_path()
    if not path.exists():
        print(f"no store yet at {path}")
        return
    store = RawStore(path)
    try:
        rows = store.summary()
    finally:
        store.close()
    print(f"{path} ({path.stat().st_size / 1e9:.2f} GB)")
    for endpoint, count, errors, size in rows:
        print(f"  {endpoint:18} {count:>8,} responses  {errors:>5} errors  {size / 1e6:>9,.1f} MB")
