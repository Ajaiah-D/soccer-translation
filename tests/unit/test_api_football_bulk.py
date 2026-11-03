"""Bulk API-Football pull: a raw store, an ordered plan, and a run that survives refusals."""

from datetime import date

import pytest

from src.ingest.api_football import ApiFootballError, ApiFootballTransientError
from src.ingest.api_football_bulk import (
    Req,
    RawStore,
    plan,
    run_bulk,
)

COVERED = {"players": True, "standings": True, "injuries": True,
           "fixtures": {"events": True, "lineups": True, "statistics_fixtures": True,
                        "statistics_players": True}}
BARE = {"players": False, "standings": False, "injuries": False,
        "fixtures": {"events": False, "lineups": False, "statistics_fixtures": False,
                     "statistics_players": False}}

CFG = {
    "seasons": {"start": 2023, "end": 2024},
    "current_seasons": [2026],
    "current_from": "2026-11-25",
    "priority_league_ids": [39],
    "bundle_size": 2,
    "finished_statuses": ["FT", "AET", "PEN"],
    "excluded_name_pattern": "women|u21",
    "fatal_error_keys": ["requests", "rateLimit", "token", "access", "plan"],
}
NO_CORE = frozenset()
EARLY = date(2026, 11, 1)


def league(lid, name, ltype="League", seasons=(2023, 2024), coverage=None):
    return {"league": {"id": lid, "name": name, "type": ltype},
            "country": {"name": "X"},
            "seasons": [{"year": y, "coverage": coverage or COVERED} for y in seasons]}


def fixture(fid, home=1, away=2, status="FT"):
    return {"fixture": {"id": fid, "status": {"short": status}},
            "teams": {"home": {"id": home}, "away": {"id": away}}}


def ok(response=(), total=1):
    return {"errors": [], "results": len(response), "paging": {"current": 1, "total": total},
            "response": list(response)}


@pytest.fixture
def store(tmp_path):
    s = RawStore(tmp_path / "raw.sqlite")
    yield s
    s.close()


def fake_api(responses=None):
    """Answer from a dict keyed by (endpoint, sorted params); anything else is empty."""
    log = []

    def fetch(endpoint, params):
        log.append(Req(endpoint, dict(params)))
        return (responses or {}).get((endpoint, tuple(sorted(params.items()))), ok())

    fetch.log = log
    return fetch


def test_store_round_trips_a_payload_and_remembers_it(store):
    req = Req("transfers", {"team": 33})
    assert not store.has(req)
    store.put(req, ok([{"player": {"id": 1}}]))
    assert store.has(req)
    assert store.get(req)["response"] == [{"player": {"id": 1}}]


def test_store_survives_reopening(tmp_path):
    s = RawStore(tmp_path / "raw.sqlite")
    s.put(Req("coachs", {"team": 1}), ok())
    s.close()
    again = RawStore(tmp_path / "raw.sqlite")
    assert again.has(Req("coachs", {"team": 1}))
    again.close()


def test_store_param_order_does_not_matter(store):
    store.put(Req("standings", {"league": 1, "season": 2}), ok())
    assert store.has(Req("standings", {"season": 2, "league": 1}))


def test_plan_starts_with_the_league_list_and_stops_if_it_is_missing(store):
    gen = plan(store, EARLY, CFG, NO_CORE)
    assert next(gen) == Req("leagues", {})
    assert list(gen) == []


def test_fixture_lists_come_before_everything_that_depends_on_them(store):
    store.put(Req("leagues", {}), ok([league(39, "Premier League")]))
    reqs = list(plan(store, EARLY, CFG, NO_CORE))
    first_endpoints = [r.endpoint for r in reqs[:3]]
    assert first_endpoints == ["leagues", "fixtures", "fixtures"]
    assert Req("fixtures", {"league": 39, "season": 2024}) in reqs
    assert Req("standings", {"league": 39, "season": 2024}) in reqs
    assert Req("injuries", {"league": 39, "season": 2024}) in reqs


def test_uncovered_league_seasons_skip_coverage_gated_endpoints(store):
    store.put(Req("leagues", {}), ok([league(500, "Regional", coverage=BARE)]))
    endpoints = {r.endpoint for r in plan(store, EARLY, CFG, NO_CORE)}
    assert "standings" not in endpoints and "injuries" not in endpoints
    assert "fixtures" in endpoints


def seeded(store, leagues=None, fixtures=None):
    store.put(Req("leagues", {}), ok(leagues or [league(39, "Premier League", seasons=(2024,))]))
    store.put(Req("fixtures", {"league": 39, "season": 2024}),
              ok(fixtures or [fixture(1), fixture(2), fixture(3), fixture(4, status="NS")]))


def test_bundles_group_only_finished_fixtures(store):
    seeded(store)
    bundles = [r for r in plan(store, EARLY, CFG, NO_CORE) if "ids" in r.params]
    assert [r.params["ids"] for r in bundles] == ["1-2", "3"]


def test_transfers_come_before_match_detail_and_each_team_once(store):
    seeded(store)
    reqs = list(plan(store, EARLY, CFG, NO_CORE))
    transfers = [r for r in reqs if r.endpoint == "transfers"]
    assert [r.params["team"] for r in transfers] == [1, 2]
    first_bundle = next(i for i, r in enumerate(reqs) if "ids" in r.params)
    assert reqs.index(transfers[-1]) < first_bundle


def test_player_pages_follow_the_paging_total_the_api_reports(store):
    seeded(store, fixtures=[fixture(1, home=7, away=8)])
    fetch = fake_api({("players", (("league", 39), ("page", 1), ("season", 2024), ("team", 7))):
                      ok([{"player": {"id": 1}}], total=2)})
    run_bulk(fetch, store, 1000, EARLY, CFG, NO_CORE)
    pages = [r.params["page"] for r in fetch.log
             if r.endpoint == "players" and r.params.get("team") == 7]
    assert pages == [1, 2]


def test_profile_pages_are_walked(store):
    seeded(store)
    fetch = fake_api({("players/profiles", (("page", 1),)): ok([{}], total=3)})
    run_bulk(fetch, store, 1000, EARLY, CFG, NO_CORE)
    assert [r.params["page"] for r in fetch.log if r.endpoint == "players/profiles"] == [1, 2, 3]


def test_catalog_already_held_is_not_pulled_again(store):
    seeded(store, fixtures=[fixture(1, home=7, away=8)])
    reqs = list(plan(store, EARLY, CFG, frozenset({(39, 2024)})))
    assert not [r for r in reqs if r.endpoint == "players"]
    assert [r for r in reqs if "ids" in r.params]  # match detail is new data either way


def test_priority_leagues_outrank_others_and_excluded_names_come_last(store):
    store.put(Req("leagues", {}), ok([
        league(900, "FA WSL Women", seasons=(2024,)),
        league(500, "Some League", seasons=(2024,)),
        league(39, "Premier League", seasons=(2024,)),
    ]))
    lists = [r.params["league"] for r in plan(store, EARLY, CFG, NO_CORE)
             if r.endpoint == "fixtures" and "league" in r.params]
    assert lists == [39, 500, 900]


def test_newer_seasons_come_first_within_a_rank(store):
    store.put(Req("leagues", {}), ok([league(39, "Premier League")]))
    seasons = [r.params["season"] for r in plan(store, EARLY, CFG, NO_CORE)
               if r.endpoint == "fixtures"]
    assert seasons == [2024, 2023]


def test_running_season_waits_until_the_end_of_the_month(store):
    store.put(Req("leagues", {}), ok([league(39, "Premier League", seasons=(2024, 2026))]))
    early = [r for r in plan(store, EARLY, CFG, NO_CORE) if r.params.get("season") == 2026]
    late = list(plan(store, date(2026, 11, 26), CFG, NO_CORE))
    assert early == []
    assert late[1] == Req("fixtures", {"league": 39, "season": 2026})


def test_run_resumes_without_repeating_a_request(store):
    seeded(store)
    first = fake_api()
    run_bulk(first, store, 1000, EARLY, CFG, NO_CORE)
    assert first.log
    second = fake_api()
    result = run_bulk(second, store, 1000, EARLY, CFG, NO_CORE)
    assert second.log == [] and result.complete


def test_budget_stops_the_run_and_the_next_run_continues(store):
    seeded(store)
    fetch = fake_api()
    result = run_bulk(fetch, store, 2, EARLY, CFG, NO_CORE)
    assert len(fetch.log) == 2 and not result.complete
    assert result.stopped_reason == "daily budget spent"
    later = fake_api()
    run_bulk(later, store, 1000, EARLY, CFG, NO_CORE)
    assert later.log and not set(map(repr, fetch.log)) & set(map(repr, later.log))


def test_quota_refusal_stops_the_run_and_stores_nothing(store):
    seeded(store)

    def fetch(endpoint, params):
        return {"errors": {"requests": "You have reached the request limit"}, "response": []}

    result = run_bulk(fetch, store, 1000, EARLY, CFG, NO_CORE)
    assert "request limit" in result.stopped_reason and result.fetched == 1
    assert not store.has(Req("standings", {"league": 39, "season": 2024}))


def test_a_plan_refusal_also_stops_the_run(store):
    seeded(store)

    def fetch(endpoint, params):
        return {"errors": {"plan": "Free plans do not have access"}, "response": []}

    assert "Free plans" in run_bulk(fetch, store, 1000, EARLY, CFG, NO_CORE).stopped_reason


def test_a_bad_request_error_is_recorded_and_the_run_moves_on(store):
    seeded(store)
    bad = Req("standings", {"league": 39, "season": 2024})

    def fetch(endpoint, params):
        if Req(endpoint, dict(params)) == bad:
            return {"errors": {"season": "bad season"}, "response": []}
        return ok()

    result = run_bulk(fetch, store, 1000, EARLY, CFG, NO_CORE)
    assert result.complete and result.errors_recorded == 1
    assert store.has(bad)


def test_an_http_refusal_stops_the_run(store):
    seeded(store)

    def fetch(endpoint, params):
        raise ApiFootballError("request refused: HTTP 403")

    assert "403" in run_bulk(fetch, store, 1000, EARLY, CFG, NO_CORE).stopped_reason


def test_a_transient_failure_skips_one_request_and_is_retried_later(store):
    seeded(store)
    target = Req("standings", {"league": 39, "season": 2024})

    def flaky(endpoint, params):
        if Req(endpoint, dict(params)) == target:
            raise ApiFootballTransientError("timeout")
        return ok()

    result = run_bulk(flaky, store, 1000, EARLY, CFG, NO_CORE)
    assert result.skipped == 1 and not result.complete and not store.has(target)
    run_bulk(fake_api(), store, 1000, EARLY, CFG, NO_CORE)
    assert store.has(target)
