"""Exchange prices from Energy-Charts as the price source (v3.2.0)."""
from datetime import date

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.surplus_pilot.const import DOMAIN, EPEX_URL
from custom_components.surplus_pilot.sources import async_epex_prices, epex_end

from .test_integration import DATA, set_world


def _rows(start_ts: int, n: int, mwh=lambda i: 100.0 + i):
    return {"unix_seconds": [start_ts + 900 * i for i in range(n)], "price": [mwh(i) for i in range(n)],
            "unit": "EUR / MWh"}


async def test_exchange_price_becomes_the_tariff(hass: HomeAssistant, aioclient_mock):
    await hass.config.async_set_time_zone("Europe/Berlin")
    t0 = int(dt_util.parse_datetime("2026-12-10T00:00:00+01:00").timestamp())
    aioclient_mock.get(EPEX_URL, json=_rows(t0, 4, lambda i: [100.0, None, -20.0, 300.0][i]))
    slots = await async_epex_prices(hass, "DE-LU", 1.19, 0.17163,
                                    dt_util.parse_datetime("2026-12-10T00:00:00+01:00"),
                                    dt_util.parse_datetime("2026-12-10T01:00:00+01:00"))
    assert [round(s.price, 5) for s in slots] == [0.29063, 0.14783, 0.52863]    # missing value skipped
    assert slots[0].start.isoformat() == "2026-12-10T00:00:00+01:00"
    assert (slots[0].end - slots[0].start).total_seconds() == 1800              # gap -> slot reaches the next
    assert aioclient_mock.mock_calls[0][1].query["bzn"] == "DE-LU"


async def test_exchange_failure_gives_none(hass: HomeAssistant, aioclient_mock):
    aioclient_mock.get(EPEX_URL, status=500)
    now = dt_util.now()
    assert await async_epex_prices(hass, "DE-LU", 1.0, 0.0, now, now) is None


async def test_until_means_including_that_day(hass: HomeAssistant):
    await hass.config.async_set_time_zone("Europe/Berlin")
    end = epex_end("2026-12-20")
    assert dt_util.as_local(end).isoformat().startswith("2026-12-21T00:00:00")
    assert epex_end(date(2026, 12, 20)) == end
    assert epex_end(None) is None and epex_end("") is None and epex_end("kaputt") is None


async def test_pilot_plans_with_exchange_prices_until_the_last_day(hass: HomeAssistant, freezer, aioclient_mock):
    """Tibber gone on 07.12.2026, Octopus from 21.12.: until and including
    20.12. the tariff is EPEX x 1.19 + 0.17163; the first fetch also fills the
    archive for the cheap threshold."""
    await hass.config.async_set_time_zone("Europe/Berlin")
    freezer.move_to("2026-12-20T10:07:00+01:00")
    t0 = int(dt_util.parse_datetime("2026-11-20T00:00:00+01:00").timestamp())
    n = 32 * 96                                                     # 20.11. to 21.12. 23:45
    aioclient_mock.get(EPEX_URL, json=_rows(t0, n, lambda i: 50.0 + (i % 96)))
    set_world(hass, pv=0.5, load=0.6, soc=50)
    for e in ("switch.car_charge", "switch.miner", "switch.pump", "climate.pool"):
        hass.states.async_set(e, "off")
    data = dict(DATA, price_source="epex", epex_zone="DE-LU", epex_factor=1.19, epex_offset=0.17163,
                epex_until="2026-12-20")
    entry = MockConfigEntry(domain=DOMAIN, data=data)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    co = hass.data[DOMAIN][entry.entry_id]

    q = aioclient_mock.mock_calls[0][1].query
    assert q["start"].startswith("2026-11-20")                     # 30 days back for the archive
    assert co._prices and max(p.start for p in co._prices) < epex_end("2026-12-20")
    now_slot = next(p for p in co._prices if p.start <= dt_util.now() < p.end)
    assert round(now_slot.price, 5) == round(1.19 * (50 + 40) / 1000 + 0.17163, 5)   # 10:00 = 40th quarter hour
    assert co._price_stats["now"] == now_slot.price
    assert co._price_stats["threshold"] is not None
    arch = co.store.data["price_archive"]
    assert "2026-11-21T03:00:00+01:00" in arch and "2026-12-21T00:00:00+01:00" not in arch

    # the next fetch only reaches back one hour
    freezer.move_to("2026-12-20T10:45:00+01:00")
    set_world(hass, pv=0.6, load=0.7, soc=51)                      # fresh readings
    await co.async_refresh()
    assert aioclient_mock.mock_calls[-1][1].query["start"].startswith("2026-12-20T08:45")

    # from 21.12. no exchange prices any more
    freezer.move_to("2026-12-21T00:01:00+01:00")
    set_world(hass, pv=0.0, load=0.8, soc=52)
    calls = aioclient_mock.call_count
    await co.async_refresh()
    assert co.status.get("daten_ok") is not False                  # the cycle really ran
    assert co._prices == [] and aioclient_mock.call_count == calls
    assert co._price_stats["now"] is None


async def test_fixed_price_after_the_last_exchange_day(hass: HomeAssistant, freezer, aioclient_mock):
    """Octopus from 21.12.: 30.56 ct around the clock, known ahead, not in
    the archive of the cheap threshold."""
    await hass.config.async_set_time_zone("Europe/Berlin")
    freezer.move_to("2026-12-20T10:07:00+01:00")
    t0 = int(dt_util.parse_datetime("2026-11-20T00:00:00+01:00").timestamp())
    aioclient_mock.get(EPEX_URL, json=_rows(t0, 32 * 96, lambda i: 100.0))
    set_world(hass, pv=0.5, load=0.6, soc=50)
    for e in ("switch.car_charge", "switch.miner", "switch.pump", "climate.pool"):
        hass.states.async_set(e, "off")
    data = dict(DATA, price_source="epex", epex_zone="DE-LU", epex_factor=1.19, epex_offset=0.17163,
                epex_until="2026-12-20", epex_after_price=0.3056)
    entry = MockConfigEntry(domain=DOMAIN, data=data)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    co = hass.data[DOMAIN][entry.entry_id]
    fixed = [p for p in co._prices if p.fixed]
    assert fixed[0].start == epex_end("2026-12-20") and {p.price for p in fixed} == {0.3056}
    assert all(p.start < fixed[0].start for p in co._prices if not p.fixed)
    assert not any(k >= "2026-12-21" for k in co.store.data["price_archive"])

    freezer.move_to("2026-12-21T00:01:00+01:00")
    set_world(hass, pv=0.0, load=0.8, soc=52)
    await co.async_refresh()
    assert co._price_stats["now"] == 0.3056 and all(p.fixed for p in co._prices)
    assert not any(k >= "2026-12-21" for k in co.store.data["price_archive"])
