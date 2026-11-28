"""Box Zones inside a real Home Assistant."""

from homeassistant import config_entries
from homeassistant.core import HomeAssistant, State
import pytest

from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry, mock_restore_cache

from custom_components.box_zones.config_flow import tracker_subentry
from custom_components.box_zones.const import CONF_TRACKERS, DOMAIN

CAR = "device_tracker.car"
OURS = "device_tracker.car_box_zones"
BOX = {"name": "Parking", "lat": 52.5163, "lon": 13.3777, "width_m": 100, "height_m": 40, "rotation_deg": 0}
HOME = (52.5200, 13.4050)


def car_at(hass: HomeAssistant, lat: float, lon: float, **extra) -> None:
    hass.states.async_set(CAR, "not_home", {"latitude": lat, "longitude": lon, "gps_accuracy": 5,
                                            "friendly_name": "Car", **extra})


async def setup(hass: HomeAssistant, trackers=(CAR,)) -> MockConfigEntry:
    hass.config.latitude, hass.config.longitude = HOME
    assert await async_setup_component(hass, "zone", {})
    entry = MockConfigEntry(
        domain=DOMAIN, title="Box Zones", data={}, version=1, minor_version=2,
        subentries_data=[tracker_subentry(hass, t) for t in trackers],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_config_flow_creates_entry(hass: HomeAssistant) -> None:
    car_at(hass, 0, 0)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_TRACKERS: [CAR]})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert [(s.subentry_type, dict(s.data), s.title) for s in entry.subentries.values()] == [
        ("tracker", {"entity_id": CAR}, "Car")
    ]
    await hass.async_block_till_done()
    assert hass.states.get(OURS) is not None
    # Only one Box Zones can be set up.
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.ABORT


async def test_state_follows_boxes_and_zones(hass: HomeAssistant, hass_ws_client) -> None:
    car_at(hass, 52.5163, 13.3777)
    await setup(hass)
    assert hass.states.get(OURS).state == "not_home"  # no boxes yet

    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": "box_zones/save_zone", "zone": BOX})
    msg = await client.receive_json()
    assert msg["success"], msg
    zone_id = msg["result"]["zone"]["id"]
    await hass.async_block_till_done()
    state = hass.states.get(OURS)
    assert state.state == "Parking"
    assert state.attributes["box_zone"] == "Parking"
    assert state.attributes["box_zone_id"] == zone_id
    assert state.attributes["source_entity"] == CAR
    assert state.attributes["latitude"] == 52.5163
    assert state.attributes["friendly_name"] == "Car (Box Zones)"

    # Drive home: Home Assistant's own zone takes over.
    car_at(hass, *HOME)
    await hass.async_block_till_done()
    assert hass.states.get(OURS).state == "home"
    assert hass.states.get(OURS).attributes["box_zone"] is None

    car_at(hass, 52.5163, 13.3777)
    await hass.async_block_till_done()
    assert hass.states.get(OURS).state == "Parking"

    # Renaming the box updates the entity at once.
    await client.send_json_auto_id({"type": "box_zones/save_zone", "zone": {**BOX, "id": zone_id, "name": "Parking spot"}})
    assert (await client.receive_json())["success"]
    await hass.async_block_till_done()
    assert hass.states.get(OURS).state == "Parking spot"

    await client.send_json_auto_id({"type": "box_zones/delete_zone", "zone_id": zone_id})
    msg = await client.receive_json()
    assert msg["success"] and msg["result"]["zones"] == []
    await hass.async_block_till_done()
    assert hass.states.get(OURS).state == "not_home"


async def test_unavailable_source(hass: HomeAssistant) -> None:
    await setup(hass)
    assert hass.states.get(OURS).state == "unavailable"  # the car isn't there yet
    car_at(hass, 1, 1)
    await hass.async_block_till_done()
    assert hass.states.get(OURS).state == "not_home"
    # Once the car has had a position, it keeps its last known one (see below).
    hass.states.async_set(CAR, "unavailable", {})
    await hass.async_block_till_done()
    assert hass.states.get(OURS).state == "not_home"
    assert hass.states.get(OURS).attributes["last_known_position"] is True


async def parked_in_box(hass: HomeAssistant, hass_ws_client) -> MockConfigEntry:
    car_at(hass, 52.5163, 13.3777)
    entry = await setup(hass)
    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": "box_zones/save_zone", "zone": BOX})
    assert (await client.receive_json())["success"]
    await hass.async_block_till_done()
    assert hass.states.get(OURS).state == "Parking"
    assert hass.states.get(OURS).attributes["last_known_position"] is False
    return entry


# A sleeping Tesla stops reporting its position: HA's Tesla integrations turn the
# tracker unavailable, others keep not_home without latitude/longitude.
ASLEEP = {
    "unavailable": ("unavailable", {}),
    "unknown": ("unknown", {"friendly_name": "Car"}),
    # What a sleeping Tesla (Tesla Fleet, HA 2026.10+) really shows.
    "tesla_asleep": ("unknown", {"tracking_type": "position", "in_zones": [], "source_type": "gps",
                                 "friendly_name": "Voidex Location"}),
    "no_coordinates": ("not_home", {"friendly_name": "Car"}),
    "null_coordinates": ("not_home", {"friendly_name": "Car", "latitude": None, "longitude": None}),
}


@pytest.mark.parametrize("asleep", ASLEEP)
async def test_last_known_position_while_asleep(hass: HomeAssistant, hass_ws_client, asleep) -> None:
    await parked_in_box(hass, hass_ws_client)
    hass.states.async_set(CAR, *ASLEEP[asleep])
    await hass.async_block_till_done()
    state = hass.states.get(OURS)
    assert state.state == "Parking"  # not Away
    assert state.attributes["latitude"] == 52.5163
    assert state.attributes["last_known_position"] is True
    # It wakes up somewhere else.
    car_at(hass, *HOME)
    await hass.async_block_till_done()
    assert hass.states.get(OURS).state == "home"
    assert hass.states.get(OURS).attributes["last_known_position"] is False


async def test_last_known_position_survives_a_restart(hass: HomeAssistant, hass_storage) -> None:
    """Home Assistant restarts while the car sleeps: the position comes back from our last state."""
    mock_restore_cache(hass, [State(OURS, "Parking", {"latitude": 52.5163, "longitude": 13.3777,
                                                      "gps_accuracy": 5, "last_known_position": False})])
    hass.states.async_set(CAR, "unavailable", {})
    hass_storage["box_zones.zones"] = {"version": 1, "key": "box_zones.zones",
                                       "data": {"zones": [{**BOX, "id": "parking"}]}}
    await setup(hass)
    state = hass.states.get(OURS)
    assert state.state == "Parking"
    assert state.attributes["last_known_position"] is True


async def test_no_last_known_position_before_the_first_one(hass: HomeAssistant) -> None:
    hass.states.async_set(CAR, "not_home", {"friendly_name": "Car"})
    await setup(hass)
    assert hass.states.get(OURS).state == "not_home"  # passed through, as before
    assert hass.states.get(OURS).attributes["last_known_position"] is False


async def test_tracker_without_gps_passes_through(hass: HomeAssistant) -> None:
    hass.states.async_set(CAR, "home", {"source_type": "router"})
    await setup(hass)
    assert hass.states.get(OURS).state == "home"


async def test_boxes_survive_a_restart(hass: HomeAssistant, hass_ws_client) -> None:
    car_at(hass, 52.5163, 13.3777)
    entry = await setup(hass)
    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": "box_zones/save_zone", "zone": BOX})
    assert (await client.receive_json())["success"]
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(OURS).state == "Parking"


async def test_page_changes_trackers(hass: HomeAssistant, hass_ws_client) -> None:
    car_at(hass, 1, 1)
    hass.states.async_set("device_tracker.phone", "home", {"latitude": 2, "longitude": 2})
    await setup(hass, trackers=())
    assert hass.states.get(OURS) is None

    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": "box_zones/set_trackers", "trackers": [CAR, "device_tracker.phone", "light.x"]})
    msg = await client.receive_json()
    assert msg["success"], msg
    assert [t["source"] for t in msg["result"]["trackers"]] == [CAR, "device_tracker.phone"]
    assert msg["result"]["trackers"][0]["entity_id"] == OURS
    await hass.async_block_till_done()
    assert hass.states.get(OURS).state == "not_home"
    assert hass.states.get("device_tracker.phone_box_zones") is not None

    # Our own entities can't be followed.
    await client.send_json_auto_id({"type": "box_zones/set_trackers", "trackers": [OURS]})
    msg = await client.receive_json()
    assert msg["result"]["trackers"] == []


async def test_bad_box_is_refused(hass: HomeAssistant, hass_ws_client) -> None:
    await setup(hass)
    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": "box_zones/save_zone", "zone": {**BOX, "width_m": 0}})
    msg = await client.receive_json()
    assert not msg["success"] and msg["error"]["code"] == "invalid_zone"


async def test_panel_registered_and_removed(hass: HomeAssistant) -> None:
    entry = await setup(hass)
    assert "box-zones" in hass.data["frontend_panels"]
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert "box-zones" not in hass.data["frontend_panels"]
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert "box-zones" in hass.data["frontend_panels"]


async def test_unfollowed_tracker_entity_is_removed(hass: HomeAssistant, hass_ws_client) -> None:
    car_at(hass, 1, 1)
    await setup(hass)
    assert hass.states.get(OURS) is not None
    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": "box_zones/set_trackers", "trackers": []})
    assert (await client.receive_json())["success"]
    await hass.async_block_till_done()
    assert hass.states.get(OURS) is None
    from homeassistant.helpers import entity_registry as er
    assert er.async_get(hass).async_get(OURS) is None


async def test_position_sent_as_text(hass: HomeAssistant, hass_ws_client) -> None:
    """Some trackers send numbers as text and call the accuracy something else."""
    hass.states.async_set(CAR, "not_home", {"latitude": "52.5163", "longitude": "13.3777", "accuracy": "8"})
    await setup(hass)
    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": "box_zones/save_zone", "zone": BOX})
    assert (await client.receive_json())["success"]
    await hass.async_block_till_done()
    state = hass.states.get(OURS)
    assert state.state == "Parking"
    assert state.attributes["latitude"] == 52.5163
    assert state.attributes["gps_accuracy"] == 8


async def test_no_position_is_logged(hass: HomeAssistant, caplog) -> None:
    hass.states.async_set(CAR, "not_home", {"latitude": "unknown"})
    await setup(hass)
    assert hass.states.get(OURS).state == "not_home"
    assert "has no usable latitude/longitude" in caplog.text


async def test_add_tracker_on_the_integration_page(hass: HomeAssistant) -> None:
    car_at(hass, 1, 1)
    hass.states.async_set("device_tracker.phone", "home", {"latitude": 2, "longitude": 2, "friendly_name": "Phone"})
    entry = await setup(hass)
    result = await hass.config_entries.subentries.async_init((entry.entry_id, "tracker"), context={"source": "user"})
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {"entity_id": "device_tracker.phone"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert hass.states.get("device_tracker.phone_box_zones") is not None
    assert hass.states.get(OURS) is not None
    # A followed tracker isn't offered again (the picker excludes it).
    result = await hass.config_entries.subentries.async_init((entry.entry_id, "tracker"), context={"source": "user"})
    with pytest.raises(InvalidData):
        await hass.config_entries.subentries.async_configure(result["flow_id"], {"entity_id": CAR})
    # Deleting the sub-entry removes the entity.
    sub_id = next(s.subentry_id for s in entry.subentries.values() if s.data["entity_id"] == "device_tracker.phone")
    assert hass.config_entries.async_remove_subentry(entry, sub_id)
    await hass.async_block_till_done()
    assert hass.states.get("device_tracker.phone_box_zones") is None
    assert hass.states.get(OURS) is not None


async def test_migrates_trackers_from_options(hass: HomeAssistant) -> None:
    """0.1.x kept the trackers in the options. The entity keeps its ID."""
    car_at(hass, 1, 1)
    hass.config.latitude, hass.config.longitude = HOME
    assert await async_setup_component(hass, "zone", {})
    entry = MockConfigEntry(domain=DOMAIN, title="Box Zones", data={}, version=1, minor_version=1,
                            options={CONF_TRACKERS: [CAR]})
    entry.add_to_hass(hass)
    from homeassistant.helpers import entity_registry as er
    old = er.async_get(hass).async_get_or_create("device_tracker", DOMAIN, CAR, config_entry=entry,
                                                  suggested_object_id="car_box_zones")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.minor_version == 2 and CONF_TRACKERS not in entry.options
    [sub] = entry.subentries.values()
    assert sub.data == {"entity_id": CAR}
    reg = er.async_get(hass).async_get(OURS)
    assert reg.id == old.id and reg.config_subentry_id == sub.subentry_id
    assert hass.states.get(OURS).state == "not_home"


async def test_tracker_title_filled_in_when_it_appears(hass: HomeAssistant) -> None:
    """Added before the car's integration loaded: titled by entity ID, then renamed."""
    entry = await setup(hass)
    [sub] = entry.subentries.values()
    assert sub.title == CAR
    car_at(hass, 1, 1)
    await hass.async_block_till_done()
    [sub] = entry.subentries.values()
    assert sub.title == "Car"
    assert hass.states.get(OURS).state == "not_home"


from custom_components.box_zones.device_tracker import SUPPORTS_IN_ZONES  # noqa: E402

BOX_SENSOR = "sensor.box_zones_parking"


async def add_box(hass: HomeAssistant, client, **zone) -> str:
    await client.send_json_auto_id({"type": "box_zones/save_zone", "zone": {**BOX, **zone}})
    msg = await client.receive_json()
    assert msg["success"], msg
    await hass.async_block_till_done()
    return msg["result"]["zone"]["id"]


async def test_box_entity(hass: HomeAssistant, hass_ws_client) -> None:
    car_at(hass, *HOME)
    await setup(hass)
    client = await hass_ws_client(hass)
    zone_id = await add_box(hass, client)
    box = hass.states.get(BOX_SENSOR)
    assert box.name == "Parking"
    assert box.state == "0"
    assert box.attributes["box_id"] == zone_id
    assert box.attributes["radius"] > 0
    assert box.attributes["shape"] == "rectangle"
    assert box.attributes["area_m2"] == 4000  # 100 m × 40 m
    assert {k: box.attributes[k] for k in ("width_m", "height_m", "rotation_deg")} == {
        "width_m": 100, "height_m": 40, "rotation_deg": 0}
    assert (box.attributes["center_latitude"], box.attributes["center_longitude"]) == (BOX["lat"], BOX["lon"])

    car_at(hass, 52.5163, 13.3777)
    await hass.async_block_till_done()
    box = hass.states.get(BOX_SENSOR)
    assert box.state == "1" and box.attributes["trackers"] == ["Car"]

    # Renaming keeps the entity; deleting removes it.
    await add_box(hass, client, id=zone_id, name="Spot")
    assert hass.states.get(BOX_SENSOR).name == "Spot"
    assert hass.states.get(OURS).state == "Spot"
    await client.send_json_auto_id({"type": "box_zones/delete_zone", "zone_id": zone_id})
    assert (await client.receive_json())["success"]
    await hass.async_block_till_done()
    assert hass.states.get(BOX_SENSOR) is None
    assert hass.states.get(OURS).state == "not_home"


async def test_in_zones_and_no_deprecation_warning(hass: HomeAssistant, hass_ws_client, caplog) -> None:
    car_at(hass, 52.5163, 13.3777)
    await setup(hass)
    client = await hass_ws_client(hass)
    await add_box(hass, client)
    state = hass.states.get(OURS)
    assert state.state == "Parking"
    if SUPPORTS_IN_ZONES:
        assert state.attributes["in_zones"] == [BOX_SENSOR]
    assert "deprecated" not in caplog.text


async def test_smaller_of_box_and_zone_wins(hass: HomeAssistant, hass_ws_client) -> None:
    """Home zone has a 100 m radius. A parking spot inside it wins; a big box around it doesn't."""
    car_at(hass, *HOME)
    await setup(hass)
    client = await hass_ws_client(hass)
    spot = await add_box(hass, client, name="Driveway", lat=HOME[0], lon=HOME[1], width_m=20, height_m=10)
    assert hass.states.get(OURS).state == "Driveway"
    await client.send_json_auto_id({"type": "box_zones/delete_zone", "zone_id": spot})
    assert (await client.receive_json())["success"]
    await add_box(hass, client, name="Neighbourhood", lat=HOME[0], lon=HOME[1], width_m=2000, height_m=2000)
    await hass.async_block_till_done()
    state = hass.states.get(OURS)
    assert state.state == "home"
    assert state.attributes["box_zone"] is None
    if SUPPORTS_IN_ZONES:
        assert set(state.attributes["in_zones"]) == {"sensor.box_zones_neighbourhood", "zone.home"}


async def test_zone_condition_still_sees_home_inside_a_box(hass: HomeAssistant, hass_ws_client) -> None:
    from homeassistant.helpers import condition

    car_at(hass, *HOME)
    await setup(hass)
    client = await hass_ws_client(hass)
    await add_box(hass, client, name="Driveway", lat=HOME[0], lon=HOME[1], width_m=20, height_m=10)
    assert hass.states.get(OURS).state == "Driveway"
    config = await condition.async_validate_condition_config(
        hass, {"condition": "zone", "entity_id": OURS, "zone": "zone.home"}
    )
    check = await condition.async_from_config(hass, config)
    assert check(hass)


async def test_saved_boxes_are_storage_version_2(hass: HomeAssistant, hass_ws_client, hass_storage) -> None:
    await setup(hass)
    client = await hass_ws_client(hass)
    await add_box(hass, client)
    stored = hass_storage["box_zones.zones"]
    assert stored["version"] == 2
    assert stored["data"]["zones"][0]["shape"] == "rectangle"


import math  # noqa: E402

M_LAT = 1 / 111_320


def at(origin: tuple[float, float], x: float, y: float) -> list[float]:
    """[lat, lon] x metres east and y metres north of origin."""
    return [origin[0] + y * M_LAT, origin[1] + x * M_LAT / math.cos(math.radians(origin[0]))]


def ell(origin: tuple[float, float], size: float, name: str = "Garden") -> dict:
    """An L: size × size with the north-east quarter (the notch) cut out; origin is its south-west corner."""
    s, h = size, size / 2
    return {"name": name, "shape": "polygon",
            "points": [at(origin, x, y) for x, y in ((0, 0), (s, 0), (s, h), (h, h), (h, s), (0, s))]}


async def save(client, zone: dict) -> dict:
    await client.send_json_auto_id({"type": "box_zones/save_zone", "zone": zone})
    return await client.receive_json()


GARDEN = "sensor.box_zones_garden"


async def test_concave_polygon_counts_trackers_inside_not_in_its_notch(hass: HomeAssistant, hass_ws_client) -> None:
    origin = (52.5163, 13.3777)
    car_at(hass, *at(origin, 10, 30))  # in the upright of the L
    await setup(hass)
    client = await hass_ws_client(hass)
    msg = await save(client, ell(origin, 40))
    assert msg["success"], msg
    assert msg["result"]["zone"]["shape"] == "polygon"
    await hass.async_block_till_done()
    assert hass.states.get(OURS).state == "Garden"
    assert hass.states.get(GARDEN).state == "1"
    if SUPPORTS_IN_ZONES:
        assert hass.states.get(OURS).attributes["in_zones"] == [GARDEN]

    car_at(hass, *at(origin, 30, 30))  # in the notch
    await hass.async_block_till_done()
    assert hass.states.get(OURS).state == "not_home"
    assert hass.states.get(GARDEN).state == "0"

    car_at(hass, *at(origin, 30, 10))  # in the foot
    await hass.async_block_till_done()
    assert hass.states.get(OURS).state == "Garden"


async def test_polygon_box_entity_attributes(hass: HomeAssistant, hass_ws_client) -> None:
    from custom_components.box_zones.geometry import contains

    origin = (52.5163, 13.3777)
    car_at(hass, *at(origin, 10, 10))
    await setup(hass)
    client = await hass_ws_client(hass)
    zone = ell(origin, 40)
    msg = await save(client, zone)
    assert msg["success"], msg
    saved = msg["result"]["zone"]
    await hass.async_block_till_done()
    box = hass.states.get(GARDEN)
    assert box.name == "Garden"
    assert box.state == "1" and box.attributes["trackers"] == ["Car"]
    attrs = box.attributes
    assert attrs["shape"] == "polygon"
    assert attrs["area_m2"] == pytest.approx(1200, rel=1e-3)
    assert attrs["radius"] == pytest.approx(math.sqrt(attrs["area_m2"] / math.pi), abs=0.01)
    assert attrs["box_id"] == saved["id"]
    assert attrs["points"] == saved["points"] == [[round(c, 7) for c in p] for p in zone["points"]]
    assert not {"width_m", "height_m", "rotation_deg"} & set(attrs)
    assert contains(saved, attrs["center_latitude"], attrs["center_longitude"])
    assert attrs["passive"] is False
    # The corners are kept out of the history database.
    assert "points" in box.state_info["unrecorded_attributes"]
    # Rectangles keep their own attributes and have no points.
    await add_box(hass, client)
    assert "points" not in hass.states.get(BOX_SENSOR).attributes

    # The page learns the polygon limits.
    await client.send_json_auto_id({"type": "box_zones/get"})
    limits = (await client.receive_json())["result"]["limits"]
    assert limits["max_corners"] == 100 and limits["min_area_m2"] == 4


async def test_smallest_area_wins_between_polygon_and_rectangle(hass: HomeAssistant, hass_ws_client) -> None:
    # BOX is a 100 m × 40 m rectangle (4000 m²) around its centre.
    centre = (BOX["lat"], BOX["lon"])
    car_at(hass, *at(centre, 5, 5))
    await setup(hass)
    client = await hass_ws_client(hass)
    await add_box(hass, client)
    small = await save(client, ell(at(centre, -10, -10), 40, name="Garden"))  # 1200 m²
    assert small["success"], small
    await hass.async_block_till_done()
    assert hass.states.get(OURS).state == "Garden"

    await client.send_json_auto_id({"type": "box_zones/delete_zone", "zone_id": small["result"]["zone"]["id"]})
    assert (await client.receive_json())["success"]
    big = await save(client, ell(at(centre, -100, -100), 300, name="Plot"))  # 67 500 m²
    assert big["success"], big
    await hass.async_block_till_done()
    state = hass.states.get(OURS)
    assert state.state == "Parking"
    if SUPPORTS_IN_ZONES:
        assert state.attributes["in_zones"] == [BOX_SENSOR, "sensor.box_zones_plot"]


async def test_smallest_area_wins_between_polygon_and_round_zone(hass: HomeAssistant, hass_ws_client) -> None:
    """Home has a 100 m radius (about 31 400 m²)."""
    car_at(hass, *HOME)
    await setup(hass)
    client = await hass_ws_client(hass)
    small = await save(client, ell(at(HOME, -10, -10), 40, name="Driveway"))
    assert small["success"], small
    await hass.async_block_till_done()
    assert hass.states.get(OURS).state == "Driveway"

    await client.send_json_auto_id({"type": "box_zones/delete_zone", "zone_id": small["result"]["zone"]["id"]})
    assert (await client.receive_json())["success"]
    big = await save(client, ell(at(HOME, -300, -300), 1000, name="Neighbourhood"))  # 750 000 m²
    assert big["success"], big
    await hass.async_block_till_done()
    state = hass.states.get(OURS)
    assert state.state == "home"
    assert state.attributes["box_zone"] is None


def _ring(n: int) -> list[list[float]]:
    return [at(HOME, math.cos(k / n * 2 * math.pi) * 100, math.sin(k / n * 2 * math.pi) * 100) for k in range(n)]


@pytest.mark.parametrize(("points", "message"), [
    ([at(HOME, 0, 0), at(HOME, 10, 10), at(HOME, 10, 0), at(HOME, 0, 10)], "The outline crosses itself"),
    ([at(HOME, 0, 0), at(HOME, 10, 0)], "3 to 100 corners"),
    (_ring(101), "3 to 100 corners"),
    ([at(HOME, 0, 0), at(HOME, 1.5, 0), at(HOME, 1.5, 1.5), at(HOME, 0, 1.5)], "at least 4 m²"),
    ([at(HOME, 0, 0), at(HOME, 60_000, 0), at(HOME, 60_000, 50)], "50 km across"),
])
async def test_bad_polygon_is_refused(hass: HomeAssistant, hass_ws_client, points, message) -> None:
    await setup(hass)
    client = await hass_ws_client(hass)
    msg = await save(client, {"name": "Bad", "shape": "polygon", "points": points})
    assert not msg["success"]
    assert msg["error"]["code"] == "invalid_zone"
    assert message in msg["error"]["message"]
    await client.send_json_auto_id({"type": "box_zones/get"})
    assert (await client.receive_json())["result"]["zones"] == []
    # A good polygon with 100 corners is fine.
    assert (await save(client, {"name": "Round", "shape": "polygon", "points": _ring(100)}))["success"]


async def test_version_1_boxes_load_as_rectangles(hass: HomeAssistant, hass_ws_client, hass_storage) -> None:
    """Boxes saved by 0.3.x (storage version 1, no shape) load unchanged; the next save writes version 2."""
    old = {"id": "abc", **BOX, "width_m": 20.5, "rotation_deg": 12.25}
    hass_storage["box_zones.zones"] = {"version": 1, "minor_version": 1, "key": "box_zones.zones",
                                       "data": {"zones": [old]}}
    car_at(hass, 52.5163, 13.3777)
    await setup(hass)
    assert hass.states.get(OURS).state == "Parking"
    box = hass.states.get(BOX_SENSOR)
    assert box.attributes["shape"] == "rectangle"
    assert box.attributes["area_m2"] == 820
    assert box.attributes["rotation_deg"] == 12.25

    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": "box_zones/get"})
    assert (await client.receive_json())["result"]["zones"] == [{**old, "shape": "rectangle"}]

    await add_box(hass, client, name="Other")
    stored = hass_storage["box_zones.zones"]
    assert stored["version"] == 2
    assert stored["data"]["zones"][0] == {**old, "shape": "rectangle"}


async def test_newer_storage_version_is_not_loaded(hass: HomeAssistant, hass_storage) -> None:
    """Boxes saved by a newer Box Zones (a higher major version) are refused, not loaded and overwritten."""
    newer = {"version": 3, "minor_version": 1, "key": "box_zones.zones",
             "data": {"zones": [{"id": "abc", **BOX, "shape": "blob"}]}}
    hass_storage["box_zones.zones"] = newer
    hass.config.latitude, hass.config.longitude = HOME
    entry = MockConfigEntry(domain=DOMAIN, title="Box Zones", data={}, version=1, minor_version=2,
                            subentries_data=[tracker_subentry(hass, CAR)])
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.SETUP_ERROR
    assert hass_storage["box_zones.zones"] == newer
    assert hass.states.get(OURS) is None


async def test_newer_minor_storage_version_loads(hass: HomeAssistant, hass_storage) -> None:
    """A newer minor version of storage version 2 still loads (minor bumps stay readable)."""
    hass_storage["box_zones.zones"] = {"version": 2, "minor_version": 5, "key": "box_zones.zones",
                                       "data": {"zones": [{"id": "abc", **BOX, "shape": "rectangle"}]}}
    car_at(hass, 52.5163, 13.3777)
    await setup(hass)
    assert hass.states.get(OURS).state == "Parking"
