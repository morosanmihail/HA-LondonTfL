"""Shared test set-up."""

import pytest

from custom_components.london_tfl import routes, strikes


@pytest.fixture(autouse=True)
def _no_unmocked_tfl_route_or_strike_calls(monkeypatch, request):
    """Fail any test that reaches TfL's route or strike API without mocking it.

    Without this, an unmocked call fails quietly where there is no network (the code treats it as TfL being
    unreachable) but fetches real data, and changes what the test sees, where there is. Tests that need these calls
    patch routes.request / strikes.request themselves, which replaces this guard for them.
    """
    calls = []

    async def unmocked(url):
        calls.append(url)
        return None

    routes.clear_route_cache()
    monkeypatch.setattr(routes, "request", unmocked)
    monkeypatch.setattr(strikes, "request", unmocked)
    yield
    routes.clear_route_cache()
    if calls:
        pytest.fail(f"{request.node.nodeid} made unmocked TfL calls: {calls}")
