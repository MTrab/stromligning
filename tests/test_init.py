"""Public lifecycle and registry compatibility tests using a real HA instance."""

import asyncio
from datetime import UTC
from pathlib import Path
from threading import Barrier
from types import MappingProxyType
from unittest.mock import AsyncMock, Mock, patch

import pytest
import pytest_asyncio
from homeassistant import config_entries, loader
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er, frame
from homeassistant.util import dt as dt_utils
from pystromligning import Stromligning
from pystromligning.exceptions import InvalidAPIResponse, TooManyRequests
from requests.exceptions import RequestException

from custom_components.stromligning.const import DOMAIN
from test_periods import day_records


@pytest_asyncio.fixture
async def integration_hass(tmp_path):
    """Start a real HA config-entry manager with isolated storage."""
    (tmp_path / "custom_components").symlink_to(
        Path(__file__).resolve().parents[1] / "custom_components",
        target_is_directory=True,
    )
    hass = HomeAssistant(str(tmp_path))
    loader.async_setup(hass)
    frame.async_setup(hass)
    hass.config.latitude = 55.6761
    hass.config.longitude = 12.5683
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    hass.config.skip_pip = True
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    await hass.config_entries.async_initialize()
    dr.async_setup(hass)
    await dr.async_load(hass)
    await er.async_load(hass)
    yield hass
    await hass.async_stop()
    await hass.async_block_till_done()


@pytest.fixture
def library(monkeypatch):
    """Mock only the external synchronous API, retaining real integration behavior."""
    calls = Mock()

    def location(client, latitude, longitude):
        calls.location(latitude, longitude)
        client.supplier = {"id": "grid", "companyName": "Grid", "priceArea": "DK2"}
        client.available_companies = [
            {"id": "product", "name": "Provider - Product", "productType": "variable"},
            {"id": "other", "name": "Provider - Product", "productType": "variable"},
        ]

    def update(client, start):
        calls.update()
        midnight = dt_utils.now().replace(hour=0, minute=0, second=0, microsecond=0)
        client.prices = day_records(midnight, client.aggregation)

    monkeypatch.setattr("pystromligning.Stromligning.set_location", location)
    monkeypatch.setattr("pystromligning.Stromligning.update", update)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize("yaml_home", [False, True])
async def test_home_zone_coordinates_across_flows_and_setup(
    integration_hass, library, yaml_home
):
    """Only a YAML home override changes coordinates in every lookup path."""
    from homeassistant.setup import async_setup_component

    hass = integration_hass
    config = {"zone": []}
    if yaml_home:
        config["zone"] = [{"name": "Home", "latitude": 56.0, "longitude": 8.0}]
    assert await async_setup_component(hass, "zone", config)
    home = hass.states.get("zone.home")
    assert home.attributes["editable"] is not yaml_home
    expected = (56.0, 8.0) if yaml_home else (55.6761, 12.5683)

    options = {"company": "product", "aggregation": "1h", "forecasts": False}
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}, data=options
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    entry = result["result"]
    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert library.location.call_count == 2
    assert all(call.args == expected for call in library.location.call_args_list)

    library.location.reset_mock()
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == "form"
    library.location.assert_called_once_with(*expected)


@pytest.mark.asyncio
async def test_home_zone_setup_finishes_before_concurrent_lookups(
    integration_hass, library, monkeypatch
):
    """Concurrent config flows wait for zone setup before looking up suppliers."""
    from homeassistant.components import zone
    from homeassistant.setup import async_setup_component

    hass = integration_hass
    started = asyncio.Event()
    release = asyncio.Event()
    flows_waiting = asyncio.Event()
    original_setup = zone.async_setup
    original_dependencies = config_entries.async_process_deps_reqs
    waiting = 0

    async def delayed_setup(hass, config):
        started.set()
        await release.wait()
        return await original_setup(hass, config)

    async def process_dependencies(hass, config, integration):
        nonlocal waiting
        if integration.domain == DOMAIN:
            waiting += 1
            if waiting == 2:
                flows_waiting.set()
        return await original_dependencies(hass, config, integration)

    monkeypatch.setattr(zone, "async_setup", delayed_setup)
    monkeypatch.setattr(config_entries, "async_process_deps_reqs", process_dependencies)
    setup_task = asyncio.create_task(
        async_setup_component(
            hass,
            "zone",
            {"zone": [{"name": "Home", "latitude": 56.0, "longitude": 8.0}]},
        )
    )
    try:
        async with asyncio.timeout(10):
            await started.wait()
            flows = [
                asyncio.create_task(
                    hass.config_entries.flow.async_init(
                        DOMAIN, context={"source": "user"}
                    )
                )
                for _ in range(2)
            ]
            await flows_waiting.wait()
            assert all(not flow.done() for flow in flows)
            library.location.assert_not_called()
            release.set()
            assert await setup_task
            results = await asyncio.gather(*flows)
        assert all(result["type"] == "form" for result in results)
        assert library.location.call_count == 2
        assert all(call.args == (56.0, 8.0) for call in library.location.call_args_list)
    finally:
        release.set()
        await setup_task


@pytest.mark.asyncio
@pytest.mark.parametrize("editable", [True, None])
async def test_home_zone_without_yaml_marker_uses_config(integration_hass, editable):
    """Different coordinates alone do not identify a YAML-defined home zone."""
    from custom_components.stromligning.location import home_coordinates

    hass = integration_hass
    attrs = {"latitude": 56.0, "longitude": 8.0}
    if editable is not None:
        attrs["editable"] = editable
    hass.states.async_set("zone.home", "0", attrs)
    assert home_coordinates(hass) == (55.6761, 12.5683)
    hass.states.async_remove("zone.home")
    assert home_coordinates(hass) == (55.6761, 12.5683)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state,coordinates",
    [
        ("unavailable", {"latitude": 56.0, "longitude": 8.0}),
        ("unknown", {"latitude": 56.0, "longitude": 8.0}),
        ("0", {"latitude": 56.0}),
        ("0", {"latitude": 91.0, "longitude": 8.0}),
        ("0", {"latitude": 56.0, "longitude": "invalid"}),
        ("0", {"latitude": float("nan"), "longitude": 8.0}),
    ],
)
async def test_invalid_yaml_home_returns_flow_error(
    integration_hass, library, state, coordinates
):
    """An invalid explicit override fails without an API call or silent fallback."""
    from homeassistant.setup import async_setup_component

    hass = integration_hass
    assert await async_setup_component(hass, "zone", {"zone": []})
    hass.states.async_set("zone.home", state, {"editable": False, **coordinates})
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    assert result["type"] == "form"
    assert result["errors"] == {"base": "cannot_connect"}
    library.location.assert_not_called()


def legacy_entry(company="product", forecasts=False, **extra_options):
    """Build an existing version-one config entry including its historical name."""
    return config_entries.ConfigEntry(
        domain=DOMAIN,
        version=1,
        minor_version=1,
        source="user",
        title="My existing prices",
        unique_id="My existing prices_stromligning",
        data={"name": "My existing prices"},
        options={
            "name": "My existing prices",
            "company": company,
            "aggregation": "1h",
            "forecasts": forecasts,
            **extra_options,
        },
        discovery_keys=MappingProxyType({}),
        subentries_data=None,
    )


async def add_entry(hass, entry):
    """Set up through HA's public entry manager."""
    if hass.config_entries.async_get_entry(entry.entry_id) is None:
        await hass.config_entries.async_add(entry)
    else:
        await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


@pytest.mark.asyncio
async def test_upgrade_preserves_registered_identity_and_reload(
    integration_hass, library
):
    """Migrate an existing entry without replacing renamed or disabled entities."""
    hass = integration_hass
    entry = legacy_entry()
    with patch.object(
        hass.config_entries, "async_setup", AsyncMock(return_value=False)
    ):
        await hass.config_entries.async_add(entry)
    registry = er.async_get(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, entry.entry_id)},
        name="My existing prices",
    )
    unique_id = f"current_price_vat_{entry.entry_id}".lower()
    registered = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        unique_id,
        config_entry=entry,
        device_id=device.id,
        suggested_object_id="my_saved_price",
    )
    registry.async_update_entity(registered.entity_id, name="User renamed price")
    disabled = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"current_price_ex_vat_{entry.entry_id}".lower(),
        config_entry=entry,
        device_id=device.id,
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    await add_entry(hass, entry)
    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert entry.version == 2
    assert entry.unique_id == "product:1h:0"
    assert entry.data == {"name": "My existing prices"}
    assert entry.options["name"] == "My existing prices"
    state = hass.states.get(registered.entity_id)
    assert state is not None and state.state not in ("unknown", "unavailable")
    assert registry.async_get(registered.entity_id).name == "User renamed price"
    assert set(state.attributes["prices"][0]) == {"price", "start", "end"}
    original_ids = set(registry.entities)
    for _ in range(2):
        coordinator = entry.runtime_data
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert coordinator._closed
        assert not coordinator._listeners
        assert coordinator._api_unsub is None
        assert coordinator._local_unsub is None
        assert set(registry.entities) == original_ids
        assert registry.async_get(registered.entity_id).device_id == device.id
        assert registry.async_get(registered.entity_id).name == "User renamed price"
        assert (
            registry.async_get(disabled.entity_id).disabled_by
            is er.RegistryEntryDisabler.USER
        )
    assert library.update.call_count == 3
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(registered.entity_id).state == "unavailable"


@pytest.mark.asyncio
async def test_setup_failure_then_success(integration_hass, library):
    """HA retries initial API failure instead of loading empty entities."""
    library.update.side_effect = TooManyRequests
    entry = await add_entry(integration_hass, legacy_entry())
    assert entry.state is config_entries.ConfigEntryState.SETUP_RETRY
    assert entry.runtime_data._closed
    library.update.side_effect = None
    entry.runtime_data.rate_limit_until = dt_utils.utcnow()
    assert await integration_hass.config_entries.async_reload(entry.entry_id)
    await integration_hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.LOADED


@pytest.mark.asyncio
async def test_update_failure_retains_current_and_recovers(integration_hass, library):
    """A missing tomorrow or failed fetch does not invalidate a usable current price."""
    hass = integration_hass
    entry = await add_entry(hass, legacy_entry())
    coordinator = entry.runtime_data
    last_update = coordinator.api.last_update
    library.update.side_effect = TooManyRequests
    await coordinator._fetch(None)
    await hass.async_block_till_done()
    assert not coordinator.last_update_success
    assert coordinator.api.last_update == last_update
    states = [
        state
        for state in hass.states.async_all("sensor")
        if "current_price_vat" in state.entity_id
    ]
    assert len(states) == 1 and states[0].state != "unavailable"
    library.update.side_effect = None
    coordinator.rate_limit_until = dt_utils.utcnow()
    await coordinator._fetch(None)
    assert coordinator.last_update_success


@pytest.mark.asyncio
async def test_unload_uses_all_platform_results(integration_hass, library):
    """A failed platform unload leaves the runtime active for HA to retry."""
    from custom_components.stromligning import async_unload_entry

    hass = integration_hass
    entry = await add_entry(hass, legacy_entry())
    with patch.object(
        hass.config_entries, "async_unload_platforms", return_value=False
    ) as unload:
        assert not await async_unload_entry(hass, entry)
    unload.assert_awaited_once()
    assert not entry.runtime_data._closed


@pytest.mark.asyncio
async def test_config_flow_product_ids_and_duplicates(integration_hass, library):
    """Equal display names retain distinct IDs, and exact variants cannot duplicate."""
    hass = integration_hass
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    assert result["type"] == "form"
    fields = {str(key): value for key, value in result["data_schema"].schema.items()}
    assert "name" not in fields
    assert fields["company"].container == {
        "product": "Provider - Product",
        "other": "Provider - Product",
    }
    assert "production_prices" in fields
    options = {
        "company": "product",
        "aggregation": "15m",
        "forecasts": True,
        "daily_price_sensor": False,
        "production_prices": False,
    }
    result = await hass.config_entries.flow.async_configure(result["flow_id"], options)
    assert result["type"] == "create_entry"
    entry = result["result"]
    assert entry.data == {"name": "Strømligning"}
    assert entry.options == options
    await hass.async_block_till_done()
    duplicate = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}, data=options
    )
    assert duplicate["type"] == "abort"
    assert duplicate["reason"] == "already_configured"
    distinct = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}, data={**options, "company": "other"}
    )
    assert distinct["type"] == "create_entry"
    await hass.async_block_till_done()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,error",
    [
        (TooManyRequests, "too_many_requests"),
        (TimeoutError, "cannot_connect"),
        (ValueError, "cannot_connect"),
        (IndexError, "cannot_connect"),
    ],
)
async def test_flow_lookup_error_and_recovery(
    integration_hass, library, failure, error
):
    """Lookup errors return an editable form and a later attempt can succeed."""
    hass = integration_hass
    library.location.side_effect = failure
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    assert result["errors"] == {"base": error}
    library.location.side_effect = None
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert not result["errors"]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"company": "product", "aggregation": "1h", "forecasts": False},
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,error",
    [(TooManyRequests, "too_many_requests"), (TimeoutError, "cannot_connect")],
)
async def test_flow_price_validation_failure(integration_hass, library, failure, error):
    """Creating an entry requires current usable prices, not just a product list."""
    hass = integration_hass
    library.update.side_effect = failure
    options = {"company": "product", "aggregation": "1h", "forecasts": False}
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}, data=options
    )
    assert result["errors"] == {"base": error}
    assert not hass.config_entries.async_entries(DOMAIN)
    library.update.side_effect = None
    result = await hass.config_entries.flow.async_configure(result["flow_id"], options)
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_options_preserve_name_and_reload_once(integration_hass, library):
    """Saving validated IDs reloads once and retains user names and legacy keys."""
    hass = integration_hass
    entry = await add_entry(hass, legacy_entry())
    old_runtime = entry.runtime_data
    initial_calls = library.update.call_count
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == "form"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"company": "other", "aggregation": "15m", "forecasts": True}
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    assert entry.options["name"] == "My existing prices"
    assert entry.data["name"] == "My existing prices"
    assert entry.unique_id == "other:15m:1"
    assert old_runtime._closed
    assert not old_runtime._listeners
    assert library.update.call_count == initial_calls + 2
    assert not entry.update_listeners


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,error",
    [(TooManyRequests, "too_many_requests"), (TimeoutError, "cannot_connect")],
)
async def test_options_error_recovery(integration_hass, library, failure, error):
    """Failed validation leaves the active configuration intact."""
    hass = integration_hass
    entry = await add_entry(hass, legacy_entry())
    old_options = dict(entry.options)
    library.update.side_effect = failure
    result = await hass.config_entries.options.async_init(
        entry.entry_id,
        data={"company": "other", "aggregation": "1h", "forecasts": False},
    )
    assert result["errors"] == {"base": error}
    assert entry.options == old_options
    library.update.side_effect = None
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"company": "other", "aggregation": "1h", "forecasts": False}
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_legacy_duplicate_configuration_is_not_removed(integration_hass, library):
    """Existing duplicate entries migrate without merging devices or entity IDs."""
    hass = integration_hass
    first = await add_entry(hass, legacy_entry())
    second = await add_entry(hass, legacy_entry())
    assert first.entry_id != second.entry_id
    assert second.unique_id == f"product:1h:0:legacy:{second.entry_id}"
    assert first.state is second.state is config_entries.ConfigEntryState.LOADED
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}, data=dict(first.options)
    )
    assert result["reason"] == "already_configured"
    result = await hass.config_entries.options.async_init(
        second.entry_id, data=dict(first.options)
    )
    assert result["errors"] == {"base": "already_configured"}


@pytest.mark.asyncio
async def test_unmigrated_entry_duplicate(integration_hass, library):
    """An unloaded version-one entry participates in duplicate detection."""
    hass = integration_hass
    entry = legacy_entry()
    with patch.object(
        hass.config_entries, "async_setup", AsyncMock(return_value=False)
    ):
        await hass.config_entries.async_add(entry)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}, data=dict(entry.options)
    )
    assert result["reason"] == "already_configured"


@pytest.mark.asyncio
async def test_empty_lookup_and_missing_product(integration_hass, library, monkeypatch):
    """Empty location results can be retried and a disappeared product cannot save."""
    hass = integration_hass
    with patch("pystromligning.Stromligning.set_location"):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
    assert result["errors"] == {"base": "cannot_connect"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    with patch("pystromligning.Stromligning.set_company"):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"company": "product", "aggregation": "1h", "forecasts": False},
        )
    assert result["errors"] == {"base": "cannot_connect"}


@pytest.mark.asyncio
async def test_concurrent_options_do_not_create_duplicate(
    integration_hass, library, monkeypatch
):
    """Validation finishing concurrently cannot save the same configuration twice."""
    from pystromligning import Stromligning

    hass = integration_hass
    first = await add_entry(hass, legacy_entry())
    second = await add_entry(hass, legacy_entry("other"))
    original = Stromligning.set_location

    def location(client, latitude, longitude):
        original(client, latitude, longitude)
        client.available_companies.append({"id": "target", "name": "Target"})

    monkeypatch.setattr(Stromligning, "set_location", location)
    barrier = Barrier(2)
    initial_calls = library.update.call_count

    def wait_for_other_validation():
        if library.update.call_count <= initial_calls + 2:
            barrier.wait(timeout=10)

    library.update.side_effect = wait_for_other_validation
    options = {"company": "target", "aggregation": "1h", "forecasts": False}
    results = await asyncio.gather(
        hass.config_entries.options.async_init(first.entry_id, data=options),
        hass.config_entries.options.async_init(second.entry_id, data=options),
    )
    assert sorted(result["type"] for result in results) == ["create_entry", "form"]
    rejected = next(result for result in results if result["type"] == "form")
    assert rejected["errors"] == {"base": "already_configured"}
    await hass.async_block_till_done()
    assert sum(entry.options["company"] == "target" for entry in (first, second)) == 1


@pytest.mark.asyncio
async def test_setup_rate_limit_guard_and_newer_version(integration_hass, library):
    """HA setup retries respect the cooldown and unsupported entry versions fail."""
    from custom_components.stromligning import async_migrate_entry, async_setup_entry
    from homeassistant.exceptions import ConfigEntryNotReady

    hass = integration_hass
    library.update.side_effect = TooManyRequests
    entry = await add_entry(hass, legacy_entry())
    calls = library.update.call_count
    with pytest.raises(ConfigEntryNotReady):
        await async_setup_entry(hass, entry)
    assert library.update.call_count == calls
    hass.config_entries.async_update_entry(entry, version=3)
    assert not await async_migrate_entry(hass, entry)


@pytest.mark.asyncio
@pytest.mark.parametrize("forecast_tomorrow", [False, True])
async def test_public_tomorrow_and_forecast_attributes(
    integration_hass, library, monkeypatch, forecast_tomorrow
):
    """Preserve public price intervals, at, available_at and forecast_data."""
    from datetime import timedelta
    from pystromligning import Stromligning

    original = Stromligning.update

    def update(client, start):
        original(client, start)
        midnight = dt_utils.now().replace(hour=0, minute=0, second=0, microsecond=0)
        client.prices.extend(
            day_records(
                midnight + timedelta(days=1), client.aggregation, forecast_tomorrow
            )
        )
        client.prices.extend(
            day_records(midnight + timedelta(days=2), client.aggregation, True)
        )

    monkeypatch.setattr(Stromligning, "update", update)
    hass = integration_hass
    entry = await add_entry(hass, legacy_entry(forecasts=True))
    binary = hass.states.get("binary_sensor.my_existing_prices_tomorrow_available_vat")
    assert binary.state == ("off" if forecast_tomorrow else "on")
    assert binary.attributes["forecast_data"] is forecast_tomorrow
    assert binary.attributes[
        "available_at"
    ] == entry.runtime_data.api.get_next_update().strftime("%H:%M:%S")
    assert binary.attributes["prices"][0]["price"] == -5
    assert set(binary.attributes["prices"][0]) == {"price", "start", "end"}
    forecast = hass.states.get("sensor.my_existing_prices_forecasts_vat")
    assert forecast.attributes["prices"][0]["price"] == -5
    assert set(forecast.attributes["prices"][0]) == {"price", "start", "end"}
    minimum = hass.states.get("sensor.my_existing_prices_tomorrow_min_vat")
    assert minimum.attributes["at"] == (None if forecast_tomorrow else "00:00:00")
    assert minimum.state == ("unknown" if forecast_tomorrow else "-5.0")
    refresh = hass.states.get("sensor.my_existing_prices_next_data_refresh")
    assert (
        dt_utils.parse_datetime(refresh.state)
        == entry.runtime_data.api.get_next_update()
    )


@pytest.mark.asyncio
async def test_daily_price_sensor_config_and_options(integration_hass, library):
    """Save the opt-in during setup and use it to add or remove the entity."""
    hass = integration_hass
    form = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    options = form["data_schema"]({"company": "product"})
    assert options["daily_price_sensor"] is False
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], {**options, "daily_price_sensor": True}
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    entry = result["result"]
    registry = er.async_get(hass)
    unique_id = f"daily_prices_{entry.entry_id}".lower()
    entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
    assert hass.states.get(entity_id) is not None
    net_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"daily_prices_ex_vat_{entry.entry_id}".lower()
    )
    assert (
        registry.async_get(net_id).disabled_by is er.RegistryEntryDisabler.INTEGRATION
    )
    assert hass.states.get(net_id) is None
    entry_unique_id = entry.unique_id

    for enabled in (False, True):
        options = await hass.config_entries.options.async_init(entry.entry_id)
        assert options["data_schema"]({"company": "product"})["daily_price_sensor"] is (
            not enabled
        )
        result = await hass.config_entries.options.async_configure(
            options["flow_id"], {**entry.options, "daily_price_sensor": enabled}
        )
        assert result["type"] == "create_entry"
        await hass.async_block_till_done()
        assert entry.unique_id == entry_unique_id
        state = hass.states.get(entity_id)
        assert ("raw_today" in state.attributes) is enabled
        if not enabled:
            assert state.state == "unavailable"
            assert state.attributes["restored"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sensor_key", "vat", "first_price", "published_price"),
    [("daily_prices", True, -5, 2.5), ("daily_prices_ex_vat", False, -4, 2)],
)
@pytest.mark.parametrize(
    ("aggregation", "forecasts", "tomorrow_count"),
    [("1h", False, 25), ("15m", True, 100)],
)
async def test_daily_prices_refresh_and_rollover(
    integration_hass,
    library,
    monkeypatch,
    aggregation,
    forecasts,
    tomorrow_count,
    sensor_key,
    vat,
    first_price,
    published_price,
):
    """Switch sources after a completed refresh and rebucket across midnight."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    hass = integration_hass
    now = datetime(2026, 10, 24, 12, tzinfo=ZoneInfo("Europe/Copenhagen"))
    monkeypatch.setattr(dt_utils, "now", lambda: now)
    monkeypatch.setattr(
        "custom_components.stromligning.coordinator.async_track_point_in_utc_time",
        Mock(return_value=Mock()),
    )
    published = False
    original = Stromligning.update

    def update(client, start):
        original(client, start)
        if published or client.forecast:
            midnight = now.replace(hour=0) + timedelta(days=1)
            records = day_records(midnight, aggregation, forecast=not published)
            if published:
                records[0]["price"] = {"total": 2.5, "value": 2}
            client.prices.extend(records)

    monkeypatch.setattr(Stromligning, "update", update)
    entry = legacy_entry(
        forecasts=forecasts, aggregation=aggregation, daily_price_sensor=True
    )
    if not vat:
        with patch.object(
            hass.config_entries, "async_setup", AsyncMock(return_value=True)
        ):
            await hass.config_entries.async_add(entry)
        er.async_get(hass).async_get_or_create(
            "sensor",
            DOMAIN,
            f"{sensor_key}_{entry.entry_id}".lower(),
            config_entry=entry,
            suggested_object_id=f"my_existing_prices_{sensor_key}",
            disabled_by=None,
        )
    await add_entry(hass, entry)
    coordinator = entry.runtime_data
    entity_id = f"sensor.my_existing_prices_{sensor_key}"
    state = hass.states.get(entity_id)
    initial = state.attributes
    assert float(state.state) == coordinator.api.get_current(vat=vat)
    assert initial["today"][0] == first_price
    assert initial["raw_today"][0]["value"] == first_price
    assert "today_forecast" not in initial
    assert initial["tomorrow_valid"] is False
    assert initial["forecast_data"] is forecasts
    assert (
        len(initial["tomorrow"])
        == len(initial["raw_tomorrow"])
        == (tomorrow_count if forecasts else 0)
    )
    if forecasts:
        assert initial["tomorrow"][0] == first_price
        assert initial["raw_tomorrow"][0]["value"] == first_price

    entered, release = asyncio.Event(), asyncio.Event()
    original_fetch = coordinator.api.update_prices

    async def delayed_fetch():
        entered.set()
        await release.wait()
        await original_fetch()

    monkeypatch.setattr(coordinator.api, "update_prices", delayed_fetch)
    published = True
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        tasks.create_task(coordinator._fetch(now))
        await entered.wait()
        local = tasks.create_task(coordinator._local_update(now))
        await asyncio.sleep(0)
        assert not local.done()
        assert hass.states.get(entity_id).attributes == initial
        release.set()

    updated = hass.states.get(entity_id).attributes
    assert updated["tomorrow_valid"] is True
    assert updated["forecast_data"] is False
    assert updated["tomorrow"][0] == published_price
    raw = updated["raw_tomorrow"]
    assert updated["tomorrow"] == [period["value"] for period in raw]
    assert len(raw) == tomorrow_count
    interval = timedelta(days=1, hours=1) / tomorrow_count
    for previous, current in zip(raw, raw[1:]):
        assert set(previous) == {"start", "end", "value"}
        assert previous["end"].astimezone(UTC) == current["start"].astimezone(UTC)
        assert (
            previous["end"].astimezone(UTC) - previous["start"].astimezone(UTC)
            == interval
        )

    now = now.replace(hour=0) + timedelta(days=1)
    await coordinator._local_update(now)
    rolled = hass.states.get(entity_id).attributes
    assert rolled["raw_today"] == raw
    assert rolled["raw_tomorrow"] == []
    assert rolled["tomorrow_valid"] is rolled["forecast_data"] is False
    assert library.update.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("aggregation", ["1h", "15m"])
async def test_refresh_entity_tracks_missing_price_retries(
    integration_hass, library, monkeypatch, aggregation
):
    """The refresh sensor and availability attribute follow the actual timer."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    now = datetime(2026, 11, 11, 12, tzinfo=ZoneInfo("Europe/Copenhagen"))
    monkeypatch.setattr(dt_utils, "now", lambda: now)
    monkeypatch.setattr("custom_components.stromligning.randint", Mock(return_value=34))
    track = Mock(return_value=Mock())
    monkeypatch.setattr(
        "custom_components.stromligning.coordinator.async_track_point_in_utc_time",
        track,
    )
    publish_tomorrow = False
    original_update = Stromligning.update

    def update(client, start):
        original_update(client, start)
        if publish_tomorrow:
            midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
            client.prices.extend(
                day_records(midnight + timedelta(days=1), client.aggregation)
            )

    monkeypatch.setattr(Stromligning, "update", update)
    hass = integration_hass
    entry = await add_entry(hass, legacy_entry(aggregation=aggregation))
    coordinator = entry.runtime_data

    def check_deadline(expected):
        refresh = hass.states.get("sensor.my_existing_prices_next_data_refresh")
        binary = hass.states.get(
            "binary_sensor.my_existing_prices_tomorrow_available_vat"
        )
        assert dt_utils.parse_datetime(refresh.state) == expected
        assert binary.attributes["available_at"] == expected.strftime("%H:%M:%S")
        assert track.call_args.args[2] == dt_utils.as_utc(expected)

    check_deadline(now.replace(hour=13, minute=5, second=34))
    for minute in (5, 7):
        now = now.replace(hour=13, minute=minute, second=34)
        await coordinator._fetch(now)
        await hass.async_block_till_done()
        check_deadline(now + timedelta(minutes=2))

    now = now.replace(minute=9)
    publish_tomorrow = True
    await coordinator._fetch(now)
    await hass.async_block_till_done()
    check_deadline((now + timedelta(days=1)).replace(minute=5))
    assert (
        hass.states.get("binary_sensor.my_existing_prices_tomorrow_available_vat").state
        == "on"
    )


@pytest.mark.asyncio
async def test_daily_fetch_is_spread_over_seconds_only(
    integration_hass, library, monkeypatch
):
    """The daily fetch starts at 13:05 with only a random second."""
    random_second = Mock(return_value=34)
    monkeypatch.setattr("custom_components.stromligning.randint", random_second)
    entry = await add_entry(integration_hass, legacy_entry())
    random_second.assert_called_once_with(0, 59)
    assert entry.runtime_data.api.next_update == "13:5:34"


@pytest.fixture
def fixed_library(library, monkeypatch):
    """Add fixed products without relying on display names or catalogue prices."""
    from pystromligning import Stromligning

    original_location = Stromligning.set_location
    original_update = Stromligning.update
    library.net_prices = []

    def location(client, latitude, longitude):
        original_location(client, latitude, longitude)
        client.available_companies.extend(
            {
                "id": product,
                "name": "Agreement",
                "productType": "fixed",
                "fixedPrice": 99,
            }
            for product in ("fixed", "second_fixed")
        )
        client.available_companies.append(
            {
                "id": "monthly",
                "name": "Monthly",
                "productType": "fixed",
                "fixedPriceKind": "period",
            }
        )

    def update(client, start):
        library.net_prices.append(client.electricity_price)
        original_update(client, start)

    monkeypatch.setattr(Stromligning, "set_location", location)
    monkeypatch.setattr(Stromligning, "update", update)
    return library


@pytest.mark.asyncio
@pytest.mark.parametrize("price,net", [(0, 0), (1.25, 1), (1.54321, 1.234568)])
async def test_fixed_price_setup_and_reload(
    integration_hass, fixed_library, price, net
):
    """Require an explicit price and use the same VAT conversion after reload."""
    hass = integration_hass
    options = {"company": "fixed", "aggregation": "1h", "forecasts": False}
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}, data=options
    )
    assert result["step_id"] == "fixed_price"
    assert result["data_schema"]({"electricity_price": price}) == {
        "electricity_price": price
    }
    key = next(iter(result["data_schema"].schema))
    import voluptuous as vol

    assert key.default is vol.UNDEFINED
    fixed_library.update.assert_not_called()
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"electricity_price": price}
    )
    assert result["type"] == "create_entry"
    entry = result["result"]
    assert entry.options == {**options, "electricity_price": price}
    await hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert fixed_library.net_prices == [net, net]
    await hass.config_entries.async_reload(entry.entry_id)
    assert fixed_library.net_prices == [net, net, net]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,error",
    [(TimeoutError, "cannot_connect"), (TooManyRequests, "too_many_requests")],
)
async def test_fixed_price_lookup_failure_keeps_step(
    integration_hass, fixed_library, failure, error
):
    """A failed price lookup can be retried without repeating discovery."""
    hass = integration_hass
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "user"},
        data={"company": "fixed", "aggregation": "1h", "forecasts": False},
    )
    location_calls = fixed_library.location.call_count
    fixed_library.update.side_effect = failure
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"electricity_price": 1.25}
    )
    assert result["step_id"] == "fixed_price"
    assert result["errors"] == {"base": error}
    assert not hass.config_entries.async_entries(DOMAIN)
    assert fixed_library.location.call_count == location_calls
    fixed_library.update.side_effect = None
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"electricity_price": 1.25}
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()


@pytest.mark.asyncio
@pytest.mark.parametrize("price", [float("nan"), float("inf")])
async def test_fixed_price_nonfinite_input(integration_hass, fixed_library, price):
    """Non-finite selector values return a field error without an API call."""
    hass = integration_hass
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "user"},
        data={"company": "fixed", "aggregation": "1h", "forecasts": False},
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"electricity_price": price}
    )
    assert result["step_id"] == "fixed_price"
    assert result["errors"] == {"electricity_price": "invalid_price"}
    fixed_library.update.assert_not_called()


@pytest.mark.asyncio
async def test_fixed_price_options_and_product_switch(integration_hass, fixed_library):
    """Retain a price only for the same product, and clear it for variable pricing."""
    import voluptuous as vol

    hass = integration_hass
    entry = legacy_entry("fixed")
    with patch.object(
        hass.config_entries, "async_setup", AsyncMock(return_value=False)
    ):
        await hass.config_entries.async_add(entry)
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "electricity_price": 1.25}
    )
    await add_entry(hass, entry)
    options = {"company": "fixed", "aggregation": "1h", "forecasts": False}
    result = await hass.config_entries.options.async_init(entry.entry_id, data=options)
    key = next(iter(result["data_schema"].schema))
    assert key.default() == 1.25
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"electricity_price": 2.5}
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    assert entry.options["electricity_price"] == 2.5
    assert fixed_library.net_prices[-2:] == [2, 2]
    result = await hass.config_entries.options.async_init(
        entry.entry_id, data={**options, "company": "second_fixed"}
    )
    key = next(iter(result["data_schema"].schema))
    assert key.default is vol.UNDEFINED
    hass.config_entries.options.async_abort(result["flow_id"])
    result = await hass.config_entries.options.async_init(
        entry.entry_id, data={**options, "company": "product"}
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    assert "electricity_price" not in entry.options
    assert entry.options["name"] == "My existing prices"
    assert fixed_library.net_prices[-2:] == [None, None]


@pytest.mark.asyncio
async def test_period_fixed_price_needs_no_price(integration_hass, fixed_library):
    """A price that is the same for every customer comes from the API."""
    hass = integration_hass
    options = {"company": "monthly", "aggregation": "1h", "forecasts": False}
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}, data=options
    )
    assert result["type"] == "create_entry"
    entry = result["result"]
    assert "electricity_price" not in entry.options
    await hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert fixed_library.net_prices == [None, None]


@pytest.mark.asyncio
async def test_period_fixed_price_ignores_saved_price(integration_hass, fixed_library):
    """A price saved before the API knew the period price is no longer used."""
    from homeassistant.helpers import issue_registry as ir

    hass = integration_hass
    entry = legacy_entry("monthly")
    with patch.object(
        hass.config_entries, "async_setup", AsyncMock(return_value=False)
    ):
        await hass.config_entries.async_add(entry)
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "electricity_price": 1.84}
    )
    await add_entry(hass, entry)
    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert fixed_library.net_prices[-1] is None
    issue_id = f"fixed_price_required_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    result = await hass.config_entries.options.async_init(
        entry.entry_id,
        data={"company": "monthly", "aggregation": "1h", "forecasts": False},
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    assert "electricity_price" not in entry.options


@pytest.mark.asyncio
@pytest.mark.parametrize("remove", [False, True])
async def test_existing_fixed_entry_repair(integration_hass, fixed_library, remove):
    """Missing prices stop setup and the repair clears on correction or removal."""
    from homeassistant.helpers import issue_registry as ir

    hass = integration_hass
    entry = await add_entry(hass, legacy_entry("fixed"))
    assert entry.state is config_entries.ConfigEntryState.SETUP_ERROR
    fixed_library.update.assert_not_called()
    registry = ir.async_get(hass)
    issue_id = f"fixed_price_required_{entry.entry_id}"
    assert registry.async_get_issue(DOMAIN, issue_id) is not None
    if remove:
        await hass.config_entries.async_remove(entry.entry_id)
    else:
        result = await hass.config_entries.options.async_init(
            entry.entry_id,
            data={"company": "fixed", "aggregation": "1h", "forecasts": False},
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"electricity_price": 1.25}
        )
        assert result["type"] == "create_entry"
        await hass.async_block_till_done()
        assert entry.state is config_entries.ConfigEntryState.LOADED
    assert registry.async_get_issue(DOMAIN, issue_id) is None


@pytest.mark.asyncio
async def test_fixed_price_concurrent_options(integration_hass, fixed_library):
    """Two price steps completing together cannot save the same product twice."""
    hass = integration_hass
    entries = [
        await add_entry(hass, legacy_entry(product)) for product in ("product", "other")
    ]
    flows = [
        await hass.config_entries.options.async_init(
            entry.entry_id,
            data={"company": "fixed", "aggregation": "1h", "forecasts": False},
        )
        for entry in entries
    ]
    barrier = Barrier(2)
    initial_calls = fixed_library.update.call_count

    def wait_for_validation():
        if fixed_library.update.call_count <= initial_calls + 2:
            barrier.wait(timeout=10)

    fixed_library.update.side_effect = wait_for_validation
    results = await asyncio.gather(
        *(
            hass.config_entries.options.async_configure(
                flow["flow_id"], {"electricity_price": price}
            )
            for flow, price in zip(flows, (1.25, 2.5), strict=True)
        )
    )
    assert sorted(result["type"] for result in results) == ["create_entry", "form"]
    rejected = next(result for result in results if result["type"] == "form")
    assert rejected["step_id"] == "fixed_price"
    assert rejected["errors"] == {"base": "already_configured"}
    await hass.async_block_till_done()
    assert sum(entry.options["company"] == "fixed" for entry in entries) == 1


@pytest.mark.asyncio
async def test_fixed_price_setup_rechecks_duplicates(integration_hass, fixed_library):
    """An entry saved while the price form is open prevents duplicate creation."""
    hass = integration_hass
    options = {"company": "fixed", "aggregation": "1h", "forecasts": False}
    pending = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}, data=options
    )
    entry = await add_entry(hass, legacy_entry("product"))
    result = await hass.config_entries.options.async_init(entry.entry_id, data=options)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"electricity_price": 1.25}
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    result = await hass.config_entries.flow.async_configure(
        pending["flow_id"], {"electricity_price": 2.5}
    )
    assert result["type"] == "abort"
    assert result["reason"] == "already_configured"
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


@pytest.mark.asyncio
async def test_fixed_price_options_failure_preserves_saved_price(
    integration_hass, fixed_library
):
    """A failed validation does not change the running entry's agreed price."""
    hass = integration_hass
    entry = await add_entry(hass, legacy_entry("product"))
    options = {"company": "fixed", "aggregation": "1h", "forecasts": False}
    result = await hass.config_entries.options.async_init(entry.entry_id, data=options)
    fixed_library.update.side_effect = TimeoutError
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"electricity_price": 1.25}
    )
    assert result["step_id"] == "fixed_price"
    assert result["errors"] == {"base": "cannot_connect"}
    assert entry.options["company"] == "product"
    assert "electricity_price" not in entry.options
    fixed_library.update.side_effect = None
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"electricity_price": 2.5}
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    assert entry.options["electricity_price"] == 2.5


@pytest.mark.asyncio
@pytest.mark.parametrize("forecasts", [False, True])
async def test_spot_forecast_setup(integration_hass, library, forecasts):
    """Create spot forecasts only when enabled, with the existing VAT defaults."""
    hass = integration_hass
    entry = await add_entry(hass, legacy_entry(forecasts=forecasts))
    registry = er.async_get(hass)
    for suffix, disabled in [
        ("vat", None),
        ("ex_vat", er.RegistryEntryDisabler.INTEGRATION),
    ]:
        entity_id = f"sensor.my_existing_prices_forecasts_spotprice_{suffix}"
        registered = registry.async_get(entity_id)
        if not forecasts:
            assert registered is None
            assert hass.states.get(entity_id) is None
            continue
        assert (
            registered.unique_id
            == f"forecasts_spotprice_{suffix}_{entry.entry_id}".lower()
        )
        assert registered.disabled_by is disabled
    if forecasts:
        state = hass.states.get("sensor.my_existing_prices_forecasts_spotprice_vat")
        assert dt_utils.parse_datetime(
            state.state
        ) == entry.runtime_data.api.last_update.replace(microsecond=0)
        assert state.attributes["prices"] == []
    library.update.assert_called_once()


@pytest.mark.asyncio
async def test_spot_forecasts_during_fetch_and_rollover(
    integration_hass, library, monkeypatch
):
    """Publish both VAT variants from a completed fetch before a local rollover."""
    from datetime import timedelta
    from pystromligning import Stromligning

    hass = integration_hass
    original = Stromligning.update
    spot = 0.4

    def update(client, start):
        original(client, start)
        midnight = dt_utils.now().replace(hour=0, minute=0, second=0, microsecond=0)
        records = day_records(midnight + timedelta(days=2), client.aggregation, True)
        for record in records:
            record["details"]["electricity"] = {"value": spot, "total": spot * 1.25}
        client.prices.extend(records)

    monkeypatch.setattr(Stromligning, "update", update)
    entry = legacy_entry(forecasts=True)
    with patch.object(hass.config_entries, "async_setup", AsyncMock(return_value=True)):
        await hass.config_entries.async_add(entry)
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"forecasts_spotprice_ex_vat_{entry.entry_id}".lower(),
        config_entry=entry,
        suggested_object_id="export_forecast",
        disabled_by=None,
    )
    await add_entry(hass, entry)
    coordinator = entry.runtime_data
    vat_id = "sensor.my_existing_prices_forecasts_spotprice_vat"
    ex_id = "sensor.export_forecast"
    assert hass.states.get(vat_id).attributes["prices"][0]["price"] == 0.5
    assert hass.states.get(ex_id).attributes["prices"][0]["price"] == 0.4

    entered = asyncio.Event()
    release = asyncio.Event()
    original_fetch = coordinator.api.update_prices

    async def delayed_fetch():
        entered.set()
        await release.wait()
        await original_fetch()

    monkeypatch.setattr(coordinator.api, "update_prices", delayed_fetch)
    spot = -0.2
    fetch = asyncio.create_task(coordinator._fetch(None))
    local = None
    try:
        async with asyncio.timeout(10):
            await entered.wait()
            local = asyncio.create_task(coordinator._local_update(None))
            await asyncio.sleep(0)
            assert not local.done()
            assert hass.states.get(vat_id).attributes["prices"][0]["price"] == 0.5
            assert hass.states.get(ex_id).attributes["prices"][0]["price"] == 0.4
            release.set()
            await asyncio.gather(fetch, local)
    finally:
        release.set()
        await asyncio.gather(fetch, *([local] if local else []))
    assert hass.states.get(vat_id).attributes["prices"][0]["price"] == -0.25
    assert hass.states.get(ex_id).attributes["prices"][0]["price"] == -0.2
    total = hass.states.get("sensor.my_existing_prices_forecasts_vat")
    assert total.attributes["prices"][0]["price"] == -5
    assert set(total.attributes["prices"][0]) == {"price", "start", "end"}
    assert library.update.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [False, True])
async def test_agreement_description_preserves_names(
    integration_hass, library, existing
):
    """Keep agreement details in the model without changing device or entity names."""
    hass = integration_hass
    options = {"company": "product", "aggregation": "1h", "forecasts": False}
    if existing:
        entry = legacy_entry()
        with patch.object(
            hass.config_entries, "async_setup", AsyncMock(return_value=False)
        ):
            await hass.config_entries.async_add(entry)
        hass.config_entries.async_update_entry(
            entry, title="Strømligning", data={"name": "Strømligning"}
        )
        dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, "unrelated-device")},
            name="Unrelated device",
        )
        dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, entry.entry_id)},
            name="Strømligning",
        )
        await add_entry(hass, entry)
    else:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}, data=options
        )
        assert result["title"] == "Strømligning"
        entry = result["result"]
        await hass.async_block_till_done()
    devices = dr.async_get(hass)
    device = devices.async_get_device_by_identifier(
        (DOMAIN, entry.entry_id), entry.entry_id
    )
    assert device.name == "Strømligning"
    assert device.model == "Provider - Product (1h, forecasts disabled)"
    assert entry.title == device.name
    registry = er.async_get(hass)
    original_ids = set(registry.entities)
    for entity in registry.entities.values():
        assert entity.device_id == device.id
        assert "provider_product" not in entity.entity_id

    result = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {**options, "aggregation": "15m", "forecasts": True}
    )
    await hass.async_block_till_done()
    updated = devices.async_get(device.id)
    assert updated.name == device.name
    assert updated.model == "Provider - Product (15m, forecasts enabled)"
    assert entry.title == device.name
    assert original_ids <= set(registry.entities)

    devices.async_update_device(device.id, name_by_user="My electricity")
    hass.config_entries.async_update_entry(entry, title="My integration")
    original_location = Stromligning.set_location

    def changed_product(client, latitude, longitude):
        original_location(client, latitude, longitude)
        client.available_companies[1]["name"] = "Another agreement"

    with patch("pystromligning.Stromligning.set_location", changed_product):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        await hass.config_entries.options.async_configure(
            result["flow_id"], {**options, "company": "other"}
        )
        await hass.async_block_till_done()
    updated = devices.async_get(device.id)
    assert updated.name == device.name
    assert updated.name_by_user == "My electricity"
    assert entry.title == "My integration"
    assert updated.model == "Another agreement (1h, forecasts disabled)"
    assert original_ids <= set(registry.entities)


@pytest.fixture
def production_library(library, monkeypatch):
    """Return sale prices for the configured grid supplier."""

    def update_production(client, start):
        library.update_production(start)
        midnight = dt_utils.now().replace(hour=0, minute=0, second=0, microsecond=0)
        client.production_prices = [
            {"date": record["date"], "price": {"value": value, "total": value + 0.25}}
            for value, record in enumerate(day_records(midnight, client.aggregation))
        ]

    monkeypatch.setattr(Stromligning, "update_production", update_production)
    return library


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_production_price_setup(integration_hass, production_library, enabled):
    """Create sale price sensors and request them only when enabled."""
    hass = integration_hass
    entry = await add_entry(hass, legacy_entry(production_prices=enabled))
    assert entry.state is config_entries.ConfigEntryState.LOADED
    registry = er.async_get(hass)
    for suffix, disabled in [
        ("vat", None),
        ("ex_vat", er.RegistryEntryDisabler.INTEGRATION),
    ]:
        entity_id = f"sensor.my_existing_prices_production_price_{suffix}"
        registered = registry.async_get(entity_id)
        if not enabled:
            assert registered is None
            continue
        assert (
            registered.unique_id
            == f"production_price_{suffix}_{entry.entry_id}".lower()
        )
        assert registered.disabled_by is disabled
    if not enabled:
        production_library.update_production.assert_not_called()
        return
    production_library.update_production.assert_called_once()
    api = entry.runtime_data.api
    current = api._find_period(api.production_today, dt_utils.utcnow())
    state = hass.states.get("sensor.my_existing_prices_production_price_vat")
    assert float(state.state) == current["price"]["total"]
    assert api.get_production(False) == current["price"]["value"]
    assert len(state.attributes["prices"]) == len(api.production_today)
    assert state.attributes["prices"][0]["price"] == 0.25


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [InvalidAPIResponse, TooManyRequests, TimeoutError, RequestException]
)
async def test_production_failure_preserves_consumption(
    integration_hass, production_library, error
):
    """An optional endpoint failure leaves consumption usable and retries sale prices."""
    hass = integration_hass
    production_library.update_production.side_effect = error
    entry = await add_entry(hass, legacy_entry(production_prices=True))
    assert entry.state is config_entries.ConfigEntryState.LOADED
    consumption = "sensor.my_existing_prices_current_price_vat"
    production = "sensor.my_existing_prices_production_price_vat"
    assert hass.states.get(consumption).state not in ("unknown", "unavailable")
    assert hass.states.get(production).state == "unavailable"
    coordinator = entry.runtime_data
    retry = coordinator.api.production_retry_at
    assert retry is not None
    assert coordinator.api.scheduled_update <= retry
    await coordinator.async_refresh()
    production_library.update_production.assert_called_once()

    production_library.update_production.side_effect = None
    coordinator.api.production_retry_at = dt_utils.utcnow()
    await coordinator.async_refresh()
    assert coordinator.api.production_retry_at is None
    assert float(hass.states.get(production).state) == coordinator.api.get_production()
    assert hass.states.get(consumption).state not in ("unknown", "unavailable")

    price = hass.states.get(production).state
    production_library.update_production.side_effect = error
    await coordinator.async_refresh()
    assert hass.states.get(production).state == price
    assert coordinator.last_update_success


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid", ["empty", "duplicate", "naive", "nonfinite", "boolean", "missing_price"]
)
async def test_malformed_production_does_not_block_setup(
    integration_hass, production_library, monkeypatch, invalid
):
    """Reject malformed sale datasets without rejecting valid consumption data."""
    original_update = Stromligning.update_production

    def update(client, start):
        original_update(client, start)
        prices = client.production_prices
        if invalid == "empty":
            prices.clear()
        elif invalid == "duplicate":
            prices.append(prices[0])
        elif invalid == "naive":
            prices[0]["date"] = "2026-02-24T00:00:00"
        elif invalid == "nonfinite":
            prices[0]["price"]["value"] = float("nan")
        elif invalid == "boolean":
            prices[0]["price"]["total"] = True
        elif invalid == "missing_price":
            del prices[0]["price"]

    monkeypatch.setattr(Stromligning, "update_production", update)
    hass = integration_hass
    entry = await add_entry(hass, legacy_entry(production_prices=True))
    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert hass.states.get("sensor.my_existing_prices_current_price_vat").state not in (
        "unknown",
        "unavailable",
    )
    assert (
        hass.states.get("sensor.my_existing_prices_production_price_vat").state
        == "unavailable"
    )
    assert entry.runtime_data.api.production_retry_at is not None
    assert entry.runtime_data.api._production_snapshot == []


@pytest.mark.asyncio
@pytest.mark.parametrize("aggregation", ["1h", "15m"])
async def test_cached_production_expires_at_period_boundary(
    integration_hass, production_library, monkeypatch, aggregation
):
    """A failed optional refresh retains the current sale interval until it expires."""
    from datetime import timedelta

    hass = integration_hass
    entry = await add_entry(
        hass, legacy_entry(production_prices=True, aggregation=aggregation)
    )
    coordinator = entry.runtime_data
    api = coordinator.api
    current = api._find_period(api.production_today, dt_utils.utcnow())
    api._production_snapshot = [current]
    production_library.update_production.side_effect = TimeoutError
    await coordinator.async_refresh()
    assert api._production_snapshot == [current]
    production = "sensor.my_existing_prices_production_price_vat"
    assert float(hass.states.get(production).state) == current["price"]["total"]

    later = current["date"] + api.period_length + timedelta(seconds=1)
    monkeypatch.setattr(dt_utils, "now", lambda: later)
    monkeypatch.setattr(dt_utils, "utcnow", lambda: dt_utils.as_utc(later))
    requests = production_library.update_production.call_count
    await coordinator._local_update(None)
    assert hass.states.get(production).state == "unavailable"
    assert hass.states.get("sensor.my_existing_prices_current_price_vat").state not in (
        "unknown",
        "unavailable",
    )
    assert production_library.update_production.call_count == requests


@pytest.fixture
def keyed_library(library, monkeypatch):
    """Reject the key "bad" during lookups and price updates, like HTTP 401."""
    from pystromligning.exceptions import InvalidAPIKey

    location, update = Stromligning.set_location, Stromligning.update

    def check(client):
        if client._headers().get("Authorization") == "Bearer bad":
            raise InvalidAPIKey("rejected")

    def keyed_location(client, latitude, longitude):
        check(client)
        location(client, latitude, longitude)

    def keyed_update(client, start):
        check(client)
        update(client, start)

    monkeypatch.setattr(Stromligning, "set_location", keyed_location)
    monkeypatch.setattr(Stromligning, "update", keyed_update)
    return library


@pytest.mark.asyncio
@pytest.mark.parametrize("key,expected", [(None, None), (" good ", "Bearer good")])
async def test_setup_sends_user_agent_and_optional_key(
    integration_hass, keyed_library, key, expected
):
    """Requests identify the integration and HA, and carry a saved key."""
    from homeassistant.const import __version__ as ha_version
    from pystromligning import LIBRARY_USER_AGENT

    options = {} if key is None else {"api_key": key.strip()}
    entry = await add_entry(integration_hass, legacy_entry(**options))
    assert entry.state is config_entries.ConfigEntryState.LOADED
    headers = entry.runtime_data.api._data._headers()
    version = loader.async_get_loaded_integration(integration_hass, DOMAIN).version
    assert headers["User-Agent"] == (
        f"HomeAssistant-Stromligning/{version} HomeAssistant/{ha_version} "
        f"{LIBRARY_USER_AGENT}"
    )
    assert headers.get("Authorization") == expected


@pytest.mark.asyncio
async def test_config_flow_api_key(integration_hass, keyed_library):
    """A rejected key keeps the form; a valid key is saved without whitespace."""
    hass = integration_hass
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    fields = {str(key): key for key in result["data_schema"].schema}
    assert "api_key" in fields
    options = {"company": "product", "aggregation": "1h", "forecasts": False}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**options, "api_key": "bad"}
    )
    assert result["type"] == "form"
    assert result["errors"] == {"base": "invalid_api_key"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"api_key": " good "}
    )
    assert result["type"] == "form"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**options, "api_key": " good "}
    )
    assert result["type"] == "create_entry"
    assert result["result"].options == {
        **options,
        "daily_price_sensor": False,
        "production_prices": False,
        "api_key": "good",
    }
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_options_clear_api_key(integration_hass, keyed_library):
    """Leaving the key empty in the options removes the saved key."""
    hass = integration_hass
    entry = await add_entry(hass, legacy_entry(api_key="good"))
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"company": "product", "aggregation": "1h", "forecasts": False},
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    assert "api_key" not in entry.options
    assert "Authorization" not in entry.runtime_data.api._data._headers()


@pytest.mark.asyncio
async def test_rejected_key_starts_reauth(integration_hass, keyed_library):
    """A rejected key fails setup with reauth, and a new key reloads the entry."""
    hass = integration_hass
    entry = await add_entry(hass, legacy_entry(api_key="bad"))
    assert entry.state is config_entries.ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == ["reauth"]
    flow_id = flows[0]["flow_id"]
    result = await hass.config_entries.flow.async_configure(flow_id, {"api_key": "bad"})
    assert result["errors"] == {"base": "invalid_api_key"}
    result = await hass.config_entries.flow.async_configure(
        flow_id, {"api_key": "good"}
    )
    assert result["type"] == "abort"
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.options["api_key"] == "good"
    assert entry.options["company"] == "product"
    assert entry.state is config_entries.ConfigEntryState.LOADED


@pytest.fixture
def price_key_library(library, monkeypatch):
    """Allow discovery but reject a bad key when current prices are requested."""
    from pystromligning.exceptions import InvalidAPIKey

    original_update = Stromligning.update

    def update(client, start):
        library.price_options = (
            client.company["id"],
            client.aggregation,
            client.forecast,
            client.electricity_price,
        )
        if client._headers().get("Authorization") == "Bearer bad":
            library.rejected_prices()
            raise InvalidAPIKey("rejected")
        original_update(client, start)

    monkeypatch.setattr(Stromligning, "update", update)
    return library


@pytest.mark.asyncio
@pytest.mark.parametrize("company", ["product", "fixed"])
@pytest.mark.parametrize("replacement", ["good", "", None])
async def test_reauth_validates_prices_before_saving(
    integration_hass, fixed_library, price_key_library, company, replacement
):
    """A prices-only rejection keeps saved options until a usable key is tested."""
    hass = integration_hass
    entry = await add_entry(
        hass, legacy_entry(company, api_key="bad", electricity_price=1.25)
    )
    original_options = dict(entry.options)
    flow = hass.config_entries.flow.async_progress_by_handler(DOMAIN)[0]
    price_key_library.rejected_prices.reset_mock()
    location_calls = price_key_library.location.call_count
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"api_key": "bad"}
    )
    assert result["type"] == "form"
    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {"base": "invalid_api_key"}
    assert dict(entry.options) == original_options
    assert entry.state is config_entries.ConfigEntryState.SETUP_ERROR
    assert price_key_library.location.call_count == location_calls + 1
    price_key_library.rejected_prices.assert_called_once()
    assert price_key_library.price_options == (
        company,
        "1h",
        False,
        1 if company == "fixed" else None,
    )
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {} if replacement is None else {"api_key": replacement}
    )
    assert result["type"] == "abort"
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    expected = dict(original_options)
    expected.pop("api_key")
    if replacement:
        expected["api_key"] = replacement
    assert dict(entry.options) == expected
    assert entry.state is config_entries.ConfigEntryState.LOADED


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["user", "options"])
@pytest.mark.parametrize("replacement", ["good", ""])
async def test_fixed_price_rejected_key_returns_to_settings(
    integration_hass, fixed_library, price_key_library, source, replacement
):
    """Both fixed-price flows let users replace or remove a rejected key."""
    hass = integration_hass
    options = {
        "company": "fixed",
        "aggregation": "1h",
        "forecasts": False,
        "api_key": "bad",
    }
    entry = None
    if source == "options":
        entry = await add_entry(hass, legacy_entry(api_key="old"))
        original_options = dict(entry.options)
        manager = hass.config_entries.options
        result = await manager.async_init(entry.entry_id, data=options)
    else:
        manager = hass.config_entries.flow
        result = await manager.async_init(
            DOMAIN, context={"source": "user"}, data=options
        )
    assert result["step_id"] == "fixed_price"
    result = await manager.async_configure(
        result["flow_id"], {"electricity_price": 1.25}
    )
    assert result["type"] == "form"
    assert result["step_id"] == ("init" if source == "options" else "user")
    assert result["errors"] == {"base": "invalid_api_key"}
    assert "api_key" in {str(key) for key in result["data_schema"].schema}
    if entry:
        assert dict(entry.options) == original_options
    else:
        assert not hass.config_entries.async_entries(DOMAIN)
    result = await manager.async_configure(
        result["flow_id"], {**options, "api_key": replacement}
    )
    assert result["step_id"] == "fixed_price"
    result = await manager.async_configure(
        result["flow_id"], {"electricity_price": 1.25}
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    if entry is None:
        entry = result["result"]
    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert entry.options.get("api_key") == (replacement or None)
    assert entry.options["company"] == "fixed"
    assert entry.options["electricity_price"] == 1.25


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", ["good", ""])
async def test_production_rejected_key_requires_reauth(
    integration_hass, production_library, monkeypatch, replacement
):
    """A production-only 401 validates the replacement key before reloading."""
    from pystromligning.exceptions import InvalidAPIKey

    original_update = Stromligning.update_production

    def update(client, start):
        if client._headers().get("Authorization") == "Bearer bad":
            raise InvalidAPIKey("rejected")
        original_update(client, start)

    monkeypatch.setattr(Stromligning, "update_production", update)
    hass = integration_hass
    entry = await add_entry(hass, legacy_entry(production_prices=True, api_key="bad"))
    assert entry.state is config_entries.ConfigEntryState.SETUP_ERROR
    flow = hass.config_entries.flow.async_progress_by_handler(DOMAIN)[0]
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"api_key": "bad"}
    )
    assert result["type"] == "form"
    assert result["errors"] == {"base": "invalid_api_key"}
    assert entry.options["api_key"] == "bad"
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"api_key": replacement}
    )
    assert result["type"] == "abort"
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert entry.options.get("api_key") == (replacement or None)
    assert hass.states.get(
        "sensor.my_existing_prices_production_price_vat"
    ).state not in ("unknown", "unavailable")
