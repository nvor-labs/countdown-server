"""A screen's config as the render pool reads it: the countdown API contract's ConfigResponse, made from its settings.

The store keeps it per screen (services/config_store.py, `v1:config:<device id>`, without a pairing code), and with
the screen's live code while it has one (services/pairing_key.py, `v1:pairing:<device id>`). Both are made here, the
same way. The contract (vendor/countdown-api) is the shape countdown's renderer reads them with.
"""

from typing import TYPE_CHECKING, Any

from countdown_api.models import (
    Arrivals,
    ConfigResponse,
    DepartureStop,
    Developer,
    EpaperConfig,
    EpaperStyle,
    Glowmarkt,
    NoticeBoard,
    Parcels,
    Spotify,
    TouchscreenBikes,
    TouchscreenConfig,
    TouchscreenDisplay,
    TouchscreenHolidays,
    TouchscreenLights,
    TouchscreenLyrics,
    TouchscreenPodcasts,
    TouchscreenQuietHours,
    TouchscreenStyle,
    Weather,
)
from cryptography.fernet import InvalidToken
from flask import current_app

from broker.db import db
from broker.models import Device, DeviceConfig, GlowmarktCredentials, ParcelKey
from broker.services import accounts, household_address, pace, pairing, stops, us_zips, weather_place
from broker.services.postcodes import postcode_country

if TYPE_CHECKING:
    from broker.models import DeviceType

# The config a device's settings must make: the contract's ConfigResponse member for its type, as its `type` picks it.
CONFIG_MODELS: dict[DeviceType, type[EpaperConfig | TouchscreenConfig]] = {
    "epaper": EpaperConfig,
    "touchscreen": TouchscreenConfig,
}


def contract_allows(config: DeviceConfig) -> bool:
    """Whether the settings make a config the contract allows for the device's type.

    The config is built as the device and the render pool read it (build) and validated as its type's model. Every
    change of a device's settings is checked here, whatever checked it first.
    """
    try:
        CONFIG_MODELS[config.device.type].model_validate(build(config, pairing_code=None).model_dump(mode="json"))
    except ValueError:  # pydantic's ValidationError is one
        return False
    return True


def build(config: DeviceConfig, *, pairing_code: str | None) -> ConfigResponse:
    """Return the config a renderer is sent for the device `config` is the settings of.

    It is the device's own settings, and no key of any kind: the renderer reads everything from the store, whose
    providers have their own keys (TfL's), or need none (Open-Meteo's weather). The broker's TfL key is only for its
    stop lookups. Carries the device_id, so a renderer needn't keep it, and `pairing_code`, the code it is to show
    (None for none).
    """
    device_id = config.device_id
    # The services are linked to the owner's account; the screen's own switches say which it shows.
    owner = accounts.owner(device_id)
    creds = db.session.get(GlowmarktCredentials, owner) if owner is not None else None
    parcel_key = db.session.get(ParcelKey, owner) if owner is not None else None
    country = postcode_country(config.postcode)
    stop_ids = config.tfl_stop_ids
    # What every type's config has besides its type: who the device is, its clock, and the panels both types show.
    arrivals = Arrivals(
        stops=[DepartureStop(source=stops.source_of(s), id=s) for s in stop_ids],
        group_by_route=config.arrivals_group_by_route,
    )
    # The key is what the weather is subscribed under, so it's what the renderer reads (v1:weather:<key>).
    weather = Weather(location=config.weather_location, key=weather_place.weather_key(config))
    # The household's address only for a Norwegian postcode, for its bin collection days.
    notice_board = NoticeBoard(
        postcode=config.postcode or None, country=country, address=household_address.stored(config)
    )
    # The switch, on while the screen shows parcels and its owner has a Parcel API key saved, and which parcels it
    # shows: the key stays here, and the parcel provider fills the store the screen reads (a touchscreen through
    # getNotices).
    # The columns are plain integers, saved only from the contract's choices: validated, as the contract's literals.
    parcels = Parcels.model_validate(
        {
            "enabled": config.parcels_enabled and parcel_key is not None,
            "days_ahead": config.parcels_days_ahead,
            "kept_hours": config.parcels_kept_hours,
        }
    )
    if config.device.type == "touchscreen":
        # Paired by token, keeping its own time and playing its own music: nothing more than its language, its look,
        # its screen's sleep, its parcel notices and its podcasts.
        return TouchscreenConfig(
            device_id=device_id,
            type="touchscreen",
            width=config.width,
            height=config.height,
            brightness_control=config.brightness_control,
            clock_format=config.clock_format,
            language=config.language,
            # The clock's, which the touchscreen sets its own to: none while nothing says where it is.
            timezone=timezone(config.postcode, stop_ids) if country is not None or stop_ids else None,
            arrivals=arrivals,
            weather=weather,
            notice_board=notice_board,
            style=TouchscreenStyle(skin=config.theme, colour=config.theme_colour, dynamic=config.theme_dynamic),
            # Always with its brightness and quiet hours: a device from before them was at full brightness with
            # none, which is what the columns' defaults say (100, and off).
            display=TouchscreenDisplay(
                sleep_minutes=config.screen_sleep_minutes,
                brightness=config.screen_brightness,
                quiet_hours=TouchscreenQuietHours(
                    on=config.quiet_hours_on, start=config.quiet_hours_start, end=config.quiet_hours_end
                ),
            ),
            lyrics=TouchscreenLyrics(size=config.lyrics_size, align=config.lyrics_align),
            holidays=TouchscreenHolidays(days_ahead=config.holidays_days_ahead),
            parcels=parcels,
            # The owner's switch and pins: the tab shows while it's on and their account has NRK linked, which the
            # touchscreen asks for itself (getAccount's nrk.linked).
            podcasts=TouchscreenPodcasts(enabled=config.podcasts_enabled, pinned=list(config.podcasts_pinned)),
            # Saved only as the contract's TouchscreenLights (config_sections), or not at all: no light controls.
            lights=TouchscreenLights.model_validate(config.lights) if config.lights is not None else None,
            # Saved only as the contract's TouchscreenBikes (config_sections), or not at all: off.
            bikes=TouchscreenBikes.model_validate(config.bikes) if config.bikes is not None else None,
            # The admin's, not the owner's (routes/admin.py): which releases its updater installs.
            update_channel=config.device.update_channel,
        )
    return EpaperConfig(
        device_id=device_id,
        type="epaper",
        width=config.width,
        height=config.height,
        clock_format=config.clock_format,
        arrivals=arrivals,
        weather=weather,
        notice_board=notice_board,
        pairing_code=pairing_code,
        # How often the render pool draws (faster while a provider asks). The screen's polls aren't paced by it: the
        # broker's answers are (services/pace.py).
        interval=pace.RENDER_INTERVAL_S,
        language=config.language,
        timezone=timezone(config.postcode, stop_ids),
        format=config.format,
        # The weather design is only drawn on an HD screen (models.is_hd_screen); other screens ignore it. The layout
        # is None for the screen's default; a renderer draws a layout the screen's size doesn't have as its default
        # too.
        style=EpaperStyle(
            orientation=config.orientation,
            drawing=config.style,
            weather=config.weather_design,
            layout=config.layout,
        ),
        spotify=Spotify(enabled=config.spotify_enabled),
        # Only the switch, on while the screen shows energy and its owner has a Glowmarkt login: the provider signs in
        # and fills the store, which the screen reads.
        glowmarkt=Glowmarkt(enabled=config.energy_enabled and _glowmarkt_enabled(creds)),
        # Only the switch: the GitHub token stays here, and the developer provider fills the store the screen reads.
        developer=Developer(enabled=config.developer_enabled),
        parcels=parcels,
    )


def as_json(built: EpaperConfig | TouchscreenConfig) -> dict[str, Any]:
    """Return a built config as the JSON a device or the settings site is answered (ConfigResponse).

    A light without a name of its own has no `name`, as the contract has it (a string or left out, never null).
    """
    answer = built.model_dump(mode="json")
    if answer.get("lights") is not None:
        answer["lights"]["entities"] = [
            {key: value for key, value in light.items() if value is not None} for light in answer["lights"]["entities"]
        ]
    return answer


def for_store(device: Device) -> ConfigResponse | None:
    """Return the copy of the device's config the store keeps for the render pool, or None if it keeps none.

    It is build()'s config with no pairing code (null): the code goes in its own key (services/pairing_key.py), so
    it's never in a copy that outlives it.

    None while the device isn't paired, or has a live code to show: the pool draws the pairing screen from the code's
    key then, or nothing.
    """
    if device.config is None or device.paired_at is None or pairing.live_code(device.device_id):
        return None
    return build(device.config, pairing_code=None)


# Each postcode country's time zone, and each stop source's. A US ZIP code's is where it is (us_zips.time_zone), so
# the US's America/New_York is only for one that can't be placed. A screen with stops and no postcode is in its first
# stop's city: a US source has that city's zone.
COUNTRY_ZONES = {"GB": "Europe/London", "NO": "Europe/Oslo", "US": "America/New_York"}
SOURCE_ZONES = {
    "tfl": "Europe/London",
    "entur": "Europe/Oslo",
    "mta": "America/New_York",
    "lametro": "America/Los_Angeles",
}


def timezone(postcode: str, stop_ids: list[str]) -> str:
    """Return the screen's IANA time zone: its postcode's, or, without a postcode, its first stop's, else London's.

    A US ZIP code's is the zone its centre is in; one that can't be placed (or a failed lookup) is New York's.
    """
    country = postcode_country(postcode)
    if country == "US" and (zone := _zip_zone(postcode)) is not None:
        return zone
    if country is None and stop_ids:
        return SOURCE_ZONES[stops.source_of(stop_ids[0])]
    return COUNTRY_ZONES[country or "GB"]


def _zip_zone(zip_code: str) -> str | None:
    """Return a ZIP code's time zone, or None if it can't be found: the config is built all the same."""
    try:
        return us_zips.time_zone(zip_code)
    except Exception as error:  # noqa: BLE001 -- a config without the ZIP code's zone is still built
        current_app.logger.warning("Couldn't find a ZIP code's time zone: %s", type(error).__name__)  # not which
        return None


def _glowmarkt_enabled(creds: GlowmarktCredentials | None) -> bool:
    """Return whether there's a Glowmarkt account the provider signs in with (GlowmarktCredentials.sign_in)."""
    if creds is None:
        return False
    try:
        return creds.sign_in() is not None
    except InvalidToken:
        # The provider skips it too, so there would be nothing in the store to show.
        current_app.logger.warning("Can't decrypt the Glowmarkt password of user %s", creds.user_id)
        return False
