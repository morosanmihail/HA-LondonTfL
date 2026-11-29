"""Route filters, as reviewed on the upstream PR:

- they apply to timetabled departures as well as live trains,
- a half-downloaded set of route data (one direction failing) is not used,
- the config form accepts exactly the combinations the sensor can show trains for.
"""

import itertools
import json
from pathlib import Path

import pytest
from freezegun import freeze_time

from custom_components.london_tfl import routes as routes_module
from custom_components.london_tfl import tfl_data
from custom_components.london_tfl.config_flow import _route_values
from custom_components.london_tfl.const import (
    CONF_CALLING_AT,
    CONF_DIRECTION,
    CONF_METHOD,
)
from custom_components.london_tfl.routes import LineRoutes, get_line_routes
from custom_components.london_tfl.tfl_data import TfLData, clear_timetable_cache

FIXTURES = Path(__file__).parent.parent / "custom_components" / "london_tfl" / "test"
ACTON_TOWN = "940GZZLUACT"
NOW = "2026-10-21T16:17:00Z"  # as in test_timetables: Wednesday afternoon at Acton Town

# The District through Acton Town with real stop ids, cut down to the stops that matter.
STOPS = {
    "EBY": (51.515, -0.302), "ACT": (51.503, -0.280), "HSD": (51.492, -0.223), "ECT": (51.492, -0.195),
    "VIC": (51.497, -0.144), "TWH": (51.510, -0.077), "BKG": (51.539, 0.081), "DGE": (51.544, 0.166),
    "UPM": (51.559, 0.251), "HSK": (51.501, -0.192), "ERC": (51.520, -0.168), "RMD": (51.463, -0.301),
    "WBT": (51.487, -0.196), "WIM": (51.421, -0.206), "KOY": (51.498, -0.210),
}
DISTRICT = [
    ["EBY", "ACT", "HSD", "ECT", "VIC", "TWH", "BKG", "DGE", "UPM"],
    ["EBY", "ACT", "HSD", "ECT", "HSK", "ERC"],
    ["KOY", "ECT", "HSK", "ERC"],
    ["RMD", "HSD", "ECT", "VIC", "TWH", "BKG", "DGE", "UPM"],
    ["RMD", "HSD", "ECT", "HSK", "ERC"],
    ["WIM", "WBT", "ECT", "VIC", "TWH", "BKG", "DGE", "UPM"],
    ["WIM", "WBT", "ECT", "HSK", "ERC"],
]


def z(code: str) -> str:
    return f"940GZZLU{code}"


def sequence(route_list) -> dict:
    stops = sorted({s for r in route_list for s in r})
    return {
        "stopPointSequences": [
            {"stopPoint": [{"id": z(s), "name": s, "lat": STOPS[s][0], "lon": STOPS[s][1]} for s in stops]}
        ],
        "orderedLineRoutes": [{"naptanIds": [z(s) for s in r]} for r in route_list],
    }


OUTBOUND = sequence(DISTRICT)
INBOUND = sequence([list(reversed(r)) for r in DISTRICT])


@pytest.fixture
def district() -> LineRoutes:
    return LineRoutes.from_json([OUTBOUND, INBOUND])


# ── Timetabled departures ────────────────────────────────────────────────────


@pytest.fixture
def acton_town_timetables(monkeypatch):
    clear_timetable_cache()
    base = f"https://api.tfl.gov.uk/Line/district/Timetable/{ACTON_TOWN}"
    responses = {
        base: "timetable_district_940GZZLUACT_menu.json",
        base + "?direction=inbound": "timetable_district_940GZZLUACT_inbound.json",
        base + "?direction=outbound": "timetable_district_940GZZLUACT_outbound.json",
    }

    async def fake_request(url):
        return (FIXTURES / responses[url]).read_text() if url in responses else None

    monkeypatch.setattr(tfl_data, "request", fake_request)
    yield
    clear_timetable_cache()


async def _scheduled(routes: LineRoutes, **filters) -> list[str]:
    stop = TfLData(method="tube", line="district", station=ACTON_TOWN, **filters)
    stop.set_routes(routes)
    stop.populate([], "")
    assert await stop.fetch_timetable(None)
    return [d["destination_id"] for d in stop._get_scheduled_departures_today()]


@freeze_time(NOW)
async def test_timetable_is_filtered_by_calling_at(acton_town_timetables, district) -> None:
    # In the next two hours the timetable has Ealing Broadway trains one way and Upminster, Barking and Tower Hill
    # trains the other.
    everything = await _scheduled(district)
    assert {z("EBY"), z("UPM"), z("BKG")} <= set(everything)

    via_victoria = await _scheduled(district, calling_at=z("VIC"))
    assert via_victoria
    assert set(via_victoria) <= {z(s) for s in ("VIC", "TWH", "BKG", "DGE", "UPM")}
    assert len(via_victoria) == len([d for d in everything if d != z("EBY")])


@freeze_time(NOW)
async def test_timetable_is_filtered_by_direction(acton_town_timetables, district) -> None:
    eastbound = await _scheduled(district, direction="Eastbound")
    westbound = await _scheduled(district, direction="Westbound")
    assert eastbound and westbound
    assert not set(eastbound) & set(westbound)
    assert z("UPM") in eastbound and z("EBY") in westbound


@freeze_time(NOW)
async def test_timetable_shows_nothing_without_route_data(acton_town_timetables) -> None:
    assert await _scheduled(LineRoutes(), direction="Eastbound") == []


@freeze_time(NOW)
async def test_scheduled_sensor_mode_uses_the_filter(acton_town_timetables, district) -> None:
    stop = TfLData(method="tube", line="district", station=ACTON_TOWN, calling_at=z("VIC"))
    stop.set_routes(district)
    stop.populate([], "")
    stop.sort_data(10)
    await stop.fetch_timetable(None)
    departures = stop.get_departures("scheduled")
    assert departures
    assert all("Edgware" not in d["destination"] and "Kensington" not in d["destination"] for d in departures)


# ── Half a download ──────────────────────────────────────────────────────────


def _route_api(replies: dict):
    calls = []

    async def fake_request(url):
        calls.append(url)
        reply = replies.get(url.rsplit("/", 1)[-1])
        return json.dumps(reply) if reply is not None else None

    return fake_request, calls


async def test_one_direction_failing_is_a_failed_download(monkeypatch) -> None:
    fake, calls = _route_api({"outbound": OUTBOUND, "inbound": None})
    monkeypatch.setattr(routes_module, "request", fake)
    assert not await get_line_routes("district")
    assert len(calls) == 2
    # Not retried on every refresh: it waits before asking again.
    assert not await get_line_routes("district")
    assert len(calls) == 2


async def test_a_later_partial_failure_keeps_the_last_complete_copy(monkeypatch) -> None:
    fake, _ = _route_api({"outbound": OUTBOUND, "inbound": INBOUND})
    monkeypatch.setattr(routes_module, "request", fake)
    complete = await get_line_routes("district")
    assert complete.directions_from(z("ECT")) == ["Eastbound", "Westbound"]

    fake, _ = _route_api({"outbound": OUTBOUND, "inbound": None})
    monkeypatch.setattr(routes_module, "request", fake)
    after = await get_line_routes("district", force=True)
    assert after.routes == complete.routes  # both directions still known, not just outbound


async def test_an_empty_reply_for_one_direction_is_a_failed_download(monkeypatch) -> None:
    fake, _ = _route_api({"outbound": OUTBOUND, "inbound": {"orderedLineRoutes": []}})
    monkeypatch.setattr(routes_module, "request", fake)
    assert not await get_line_routes("district")


# ── Form and sensor agree ────────────────────────────────────────────────────


def _form_accepts(routes: LineRoutes, station: str, direction: str, via: str) -> bool:
    stop = {CONF_METHOD: "tube"}
    _, errors = _route_values({CONF_DIRECTION: direction, CONF_CALLING_AT: via}, routes, station, stop)
    return not errors


def _sensor_shows_trains(routes: LineRoutes, station: str, direction: str, via: str) -> bool:
    feed = [{"destinationNaptanId": stop, "naptanId": station} for stop in routes.reachable(station)]
    data = TfLData(method="tube", line="district", station=station, direction=direction, calling_at=via)
    data.set_routes(routes)
    return any(data._keeps_by_route(item) for item in feed)


def test_form_accepts_a_combination_the_old_check_refused(district) -> None:
    # From Wimbledon, Upminster trains count as eastbound and call at Earl's Court, though Earl's Court itself lies
    # north: checking the direction to the calling-at station refused this; the sensor would show those trains.
    assert district.direction_of(z("WIM"), z("ECT")) != "Eastbound"
    assert _sensor_shows_trains(district, z("WIM"), "Eastbound", z("ECT"))
    assert _form_accepts(district, z("WIM"), "Eastbound", z("ECT"))


def test_form_refuses_a_combination_no_train_passes(district) -> None:
    assert not _sensor_shows_trains(district, z("ECT"), "Westbound", z("VIC"))
    assert not _form_accepts(district, z("ECT"), "Westbound", z("VIC"))


def _elizabeth() -> LineRoutes:
    return LineRoutes.from_json(
        [json.loads((FIXTURES / f"route_sequence_elizabeth_{d}.json").read_text()) for d in ("outbound", "inbound")]
    )


@pytest.mark.parametrize("name", ["district", "elizabeth"])
def test_form_and_sensor_agree_everywhere(name, district) -> None:
    """Every station, every offered direction, every calling-at station: the form accepts exactly what shows trains."""
    routes = district if name == "district" else _elizabeth()
    stations = sorted({s for route in routes.routes for s in route})
    checked = 0
    for station in stations:
        directions = routes.directions_from(station)
        vias = list(routes.stops_after(station))
        for direction, via in itertools.product(directions, vias):
            assert _form_accepts(routes, station, direction, via) == _sensor_shows_trains(
                routes, station, direction, via
            ), (station, direction, via)
            checked += 1
    assert checked > 100
