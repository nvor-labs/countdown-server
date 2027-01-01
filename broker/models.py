"""The broker's schema.

Change it here, then generate a migration with `flask --app wsgi db migrate -m "..."` -- the app applies it on
next start.

Timestamps are timezone-aware UTC datetimes (see UTCDateTime).
"""

from datetime import datetime  # noqa: TC003 -- SQLAlchemy resolves the Mapped[...] annotations at runtime
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import JSON, Boolean, Float, ForeignKey, Index, Integer, String, select, text
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column, object_session, relationship

from .crypto import decrypt, encrypt
from .db import Model, UTCDateTime

if TYPE_CHECKING:
    from sqlalchemy.sql.selectable import ScalarSelect

# What kind of device it is (Device.type, DEVICE_TYPES below), the store contract's DeviceType.
type DeviceType = Literal["epaper", "touchscreen"]
# Which releases a touchscreen's updater installs (Device.update_channel, UPDATE_CHANNELS below), the store contract's
# UpdateChannel.
type UpdateChannel = Literal["stable", "beta"]


class Device(Model):
    """A screen, known by its secret, and who it is paired with."""

    __tablename__ = "devices"

    device_id: Mapped[str] = mapped_column(String, primary_key=True)
    # The SHA-256 of the screen's secret (auth.hash_secret), which identifies the device on its own. None once unlinked.
    display_secret_hash: Mapped[str | None] = mapped_column(String, index=True, unique=True)
    # What the owner's browser presents to pair without a code (services/pairing.token_for), derived from the secret.
    pairing_token: Mapped[str | None] = mapped_column(String, index=True, unique=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    paired_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    device_name: Mapped[str | None] = mapped_column(String)
    # Bumped on authenticated device requests, at most once a minute (auth.LAST_SEEN_RESOLUTION).
    last_seen_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # The same for the screen's own requests, which decides whether the render pool still draws it
    # (services/assignments.is_quiet).
    display_last_seen_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # What kind of device it is, one of DEVICE_TYPES, as it said at registration: an e-paper screen, which shows the
    # frames the render pool draws, or a touchscreen, which draws itself from its config (GET /api/devices/config).
    type: Mapped[DeviceType] = mapped_column(String, default="epaper", server_default=text("'epaper'"))
    # Which releases a touchscreen's updater installs, one of UPDATE_CHANNELS, which its config's update_channel
    # answers. Every device starts on stable; only an admin moves one (routes/admin.py), never its owner or a save.
    update_channel: Mapped[UpdateChannel] = mapped_column(String, default="stable", server_default=text("'stable'"))
    # The release tag of the app a touchscreen said it runs when it was last paired (services/wizard_bundles.tag_of),
    # which is the phone wizard its owner's phone is sent to (/wizard/<tag>/). None for an e-paper screen, and for a
    # touchscreen that sent no version (an older one, whose setup is the broker's own pages) or changed hands since.
    wizard_tag: Mapped[str | None] = mapped_column(String)
    # Which Pi a touchscreen is, by its serial number, as it said when it registered or reported its health. Not unique:
    # a Pi set up again is a new device until it replaces the earlier one (services/replacement.py), and anyone can
    # register with any serial number, so it proves nothing.
    serial: Mapped[str | None] = mapped_column(String, index=True)
    # Its Pi's node on the admin's tailnet, by Tailscale's id, as its last health report to say so had it.
    tailscale_node_id: Mapped[str | None] = mapped_column(String, index=True)
    # Its client in Pocket ID (`screen-<device_id>`), which a token of its own finds it by (auth.authenticate_device).
    # The broker makes the client when the screen first asks for one after it is paired (POST
    # /api/devices/oauth-client), with the screen's secret as the client's. None until then, and once it is removed.
    oauth_client_id: Mapped[str | None] = mapped_column(String, index=True, unique=True)

    config: Mapped[DeviceConfig | None] = relationship(back_populates="device", cascade="all, delete-orphan")
    pairing_codes: Mapped[list[PairingCode]] = relationship(back_populates="device", cascade="all, delete-orphan")
    # A touchscreen's one Spotify Soloist API key, its owner's (services/soloist.py).
    soloist_key: Mapped[SoloistKey | None] = relationship(back_populates="device", cascade="all, delete-orphan")
    # Its people's Spotify sign-ins on their phones, until each is answered (services/spotify_sign_in.py).
    spotify_sign_ins: Mapped[list[SpotifySignIn]] = relationship(back_populates="device", cascade="all, delete-orphan")
    # The Spotify email and one-time login code its owner's phone left for it, until each lapses or is taken
    # (services/spotify_login.py).
    spotify_logins: Mapped[list[SpotifyLogin]] = relationship(back_populates="device", cascade="all, delete-orphan")
    # A touchscreen's setup, once it has reported on it: the step it and its owner's phone both show
    # (services/touchscreen_setup.py).
    setup: Mapped[TouchscreenSetup | None] = relationship(back_populates="device", cascade="all, delete-orphan")
    # The services a screen shows (Spotify, GitHub, Parcel, Glowmarkt) are linked to its owner's account,
    # not to the screen: see SpotifyToken and the rest, keyed by user_id.
    assignment: Mapped[RendererAssignment | None] = relationship(back_populates="device", cascade="all, delete-orphan")
    # Who the device is linked to, each with a role (DeviceUser): its one owner, and later its members.
    # Loaded with the device, as most reads of one ask who owns it.
    users: Mapped[list[DeviceUser]] = relationship(
        back_populates="device", cascade="all, delete-orphan", lazy="selectin"
    )

    @hybrid_property
    def owner(self) -> str | None:
        """Return the Pocket ID user id (Remote-Sub, auth.current_user) of the device's one owner, if it has one.

        That's its DeviceUser row with the role "owner". Usable in queries as well (Device.owner == user_id).
        """
        return next((link.user_id for link in self.users if link.role == "owner"), None)

    @owner.inplace.setter
    def _owner_setter(self, user_id: str | None) -> None:
        """Make `user_id` the owner, replacing the one it had (not committed); None leaves it with no owner.

        A member who becomes the owner keeps their one link, with the role changed.
        """
        self.users = [link for link in self.users if link.role != "owner" and link.user_id != user_id]
        # The old rows go first: the unit of work would insert the new one before deleting them, which the one-owner
        # index (and the primary key, for a member) refuses.
        if (session := object_session(self)) is not None:
            session.flush()
        if user_id is not None:
            self.users.append(DeviceUser(user_id=user_id, role="owner"))

    @owner.inplace.expression
    @classmethod
    def _owner_expression(cls) -> ScalarSelect[str]:
        return (
            select(DeviceUser.user_id)
            .where(DeviceUser.device_id == cls.device_id, DeviceUser.role == "owner")
            .scalar_subquery()
        )


# A device user's role: its owner (who pairs it and approves its own saves), or a member it's shared with.
type DeviceRole = Literal["owner", "member"]
DEVICE_ROLES: tuple[DeviceRole, ...] = ("owner", "member")


class DeviceUser(Model):
    """A user linked to a device, with their role. An e-paper screen has just its owner's row."""

    __tablename__ = "device_users"
    # One owner a device, enforced by the database too.
    __table_args__ = (
        Index(
            "ix_device_users_one_owner",
            "device_id",
            unique=True,
            sqlite_where=text("role = 'owner'"),
        ),
    )

    device_id: Mapped[str] = mapped_column(ForeignKey("devices.device_id", ondelete="CASCADE"), primary_key=True)
    # The Pocket ID user id (auth.current_user).
    user_id: Mapped[str] = mapped_column(String, primary_key=True, index=True)
    role: Mapped[DeviceRole] = mapped_column(String)

    device: Mapped[Device] = relationship(back_populates="users")


class StaleTailscaleNode(Model):
    """The tailnet node of a touchscreen's replaced registration, until it is removed (services/replacement.py)."""

    __tablename__ = "stale_tailscale_nodes"

    node_id: Mapped[str] = mapped_column(String, primary_key=True)
    # The registration that took its place, whose Pi says when the node is no longer in use.
    device_id: Mapped[str] = mapped_column(ForeignKey("devices.device_id", ondelete="CASCADE"), index=True)


class PairingCode(Model):
    """A code a device shows so its owner can pair with it, until it expires."""

    __tablename__ = "pairing_codes"

    code: Mapped[str] = mapped_column(String, primary_key=True)
    device_id: Mapped[str] = mapped_column(ForeignKey("devices.device_id"))
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)

    device: Mapped[Device] = relationship(back_populates="pairing_codes")


# The values the store contract allows for each setting below, which the columns hold (the config page checks them).
type Orientation = Literal["horizontal", "vertical"]
type ClockFormat = Literal["12h", "24h"]
type Language = Literal["en", "nb"]
type Style = Literal["airy", "hero", "card"]
type WeatherDesign = Literal["columns", "timeline", "overview", "poster"]
type FrameFormat = Literal["mono-1bpp-packed", "png"]
type Theme = Literal["day", "auto", "night"]
type ThemeColour = Literal["forest", "navy", "teal", "plum", "terracotta", "pink", "yellow", "black", "violet"]
type ScreenSleepMinutes = Literal[0, 2, 5, 15, 30]
type LyricsSize = Literal["small", "medium", "large", "x-large"]
type LyricsAlign = Literal["left", "center", "right"]
type HolidaysDaysAhead = Literal[2, 4, 7, 14]
type Layout = Literal[
    "classic",
    "masthead",
    "column",
    "lockscreen",
    "timeline",
    "board",
    "pages",
    "sidebar",
    "focus",
    "newspaper",
    "track",
    "ledger",
    "queue",
]

ORIENTATIONS = ("horizontal", "vertical")
# Which parcels a screen shows, by the form's value: those expected within that many days of today, or any day ("").
PARCEL_DAYS_AHEAD = {"0": "Today", "1": "Tomorrow", "2": "Day after", "": "Any day"}
# How many hours a delivered parcel stays on the screen, by the form's value.
PARCEL_KEPT_HOURS = {"0": "Not kept", "1": "1 hour", "4": "4 hours", "24": "A day"}
# What a screen may report at registration, not a setting the config page shows.
FRAME_FORMATS: tuple[FrameFormat, ...] = ("mono-1bpp-packed", "png")
# What a device may say it is at registration (Device.type); a device that doesn't say is an e-paper screen.
DEVICE_TYPES: tuple[DeviceType, ...] = ("epaper", "touchscreen")
UPDATE_CHANNELS: tuple[UpdateChannel, ...] = ("stable", "beta")
# A touchscreen's own settings (the store contract's Touchscreen), each by its form value with what the config page
# calls it. Only a touchscreen's page shows them.
THEMES = {"day": "Day", "auto": "Auto", "night": "Night"}
THEME_COLOURS = {
    "forest": "Forest",
    "navy": "Navy",
    "teal": "Teal",
    "plum": "Plum",
    "terracotta": "Terracotta",
    "pink": "Pink",
    "yellow": "Yellow",
    "black": "Black",
    "violet": "Violet",
}
# Dynamic, on or off: whether the colours follow the album art while music plays (DeviceConfig.theme_dynamic).
THEME_DYNAMIC = {"off": "Off", "on": "On"}
# The synced lyrics' size and which side they line up on (DeviceConfig.lyrics_size, lyrics_align).
LYRICS_SIZES = {"small": "Small", "medium": "Medium", "large": "Large", "x-large": "Extra large"}
LYRICS_ALIGNS = {"left": "Left", "center": "Centre", "right": "Right"}
# How many days ahead a touchscreen's notice board mentions the next holiday (DeviceConfig.holidays_days_ahead).
HOLIDAYS_DAYS_AHEAD = {"2": "2 days", "4": "4 days", "7": "1 week", "14": "2 weeks"}
# How many Home Assistant lights a touchscreen may control, and the longest name one is given (the contract's
# TouchscreenLights and TouchscreenLight).
LIGHTS_MAX = 32
LIGHT_NAME_MAX = 40
SCREEN_SLEEP_MINUTES = {"0": "Never", "2": "2 minutes", "5": "5 minutes", "15": "15 minutes", "30": "30 minutes"}
# How bright a touchscreen's screen may be set, as a percentage: the least and the most (the contract's brightness).
SCREEN_BRIGHTNESS = (10, 100)
# Quiet hours, off or on (DeviceConfig.quiet_hours_on), and the last minute of a day they may start or end at.
QUIET_HOURS_ON = {"off": "Off", "on": "On"}
LAST_MINUTE_OF_DAY = 24 * 60 - 1
# The times the config page offers for them, each half-hour, by the form's value: its minutes after midnight.
QUIET_HOURS_TIMES = {str(minute): f"{minute // 60:02d}:{minute % 60:02d}" for minute in range(0, 24 * 60, 30)}
CLOCK_FORMATS = {"24h": "24-hour (13:00)", "12h": "12-hour (1:00 PM)"}
# The store contract's languages, each with its name in itself for the config page.
LANGUAGES = {"en": "English", "nb": "Norsk"}
# The store contract's styles, how the screen draws every panel, with the name and description the config page shows
# beside each one's picture (broker/static/styles/<style>.png).
STYLES = {
    "airy": ("Airy", "Light labels, like the weather"),
    "hero": ("Hero", "Bold headers, with the first item big"),
    "card": ("Card", "Each panel in a rounded card"),
}
# The store contract's weather designs, how an HD screen draws the weather (which spans its whole width there), with
# the name and description the config page shows beside each one's picture (broker/static/weather/<design>.png).
WEATHER_DESIGNS = {
    "columns": ("Columns", "Readings in tiles beside the conditions"),
    "timeline": ("Timeline", "The coming twelve hours along the bottom"),
    "overview": ("Overview", "Now, tonight, tomorrow and the weekend at once"),
    "poster": ("Poster", "A very big temperature, readings in a black band"),
}
# The store contract's layouts, which layout a screen is drawn in; each size of screen has its own, and draws one it
# doesn't have as its default. None (the column's default) is the screen's default.
LAYOUTS: tuple[Layout, ...] = (
    "classic",
    "masthead",
    "column",
    "lockscreen",
    "timeline",
    "board",
    "pages",
    "sidebar",
    "focus",
    "newspaper",
    "track",
    "ledger",
    "queue",
)
# The kerbside layouts, which both sizes of screen have hung portrait: the weather in brief over one stop, both big,
# so the screen reads from across the room (nothing else is drawn). Each size's picker offers them after its own.
KERBSIDE_LAYOUTS: dict[Layout, tuple[str, str]] = {
    "track": (
        "Track",
        "The weather in brief over one stop, big: each route's departures along a line of the next half hour",
    ),
    "ledger": (
        "Ledger",
        "The weather in brief over one stop, big: each route once, the times after the next under where it's going",
    ),
    "queue": ("Queue", "The weather in brief over one stop, big: every departure on a row of its own"),
}
# The layouts of an HD screen hung portrait, its default first, with the name and description the config page shows
# beside each one's picture (broker/static/layouts/<layout>.png).
HD_PORTRAIT_LAYOUTS: dict[Layout, tuple[str, str]] = {
    "classic": ("Classic", "The weather on top, then the stops, Spotify and the notices"),
    "masthead": ("Masthead", "The clock and the weather in a black band across the top"),
    "column": ("Column", "The weather down a column beside the stops"),
    "lockscreen": ("Lock screen", "A big clock over a card for each panel"),
    "timeline": ("Timeline", "Each departure placed by its minute along a line"),
    "board": ("Route board", "Each route once, with its next three times"),
    "pages": ("Two pages", "The stops and the other panels take turns"),
    **KERBSIDE_LAYOUTS,
}
# The layouts of a 7.5" screen hung portrait, likewise, beside broker/static/layouts/small-<layout>.png (its classic
# is drawn differently from the HD screen's, so their pictures can't share a name). Hung landscape it has one layout.
SMALL_PORTRAIT_LAYOUTS: dict[Layout, tuple[str, str]] = {
    "classic": ("Classic", "The weather on top, then the stops, Spotify and the notices"),
    **KERBSIDE_LAYOUTS,
}
# The layouts of an HD screen hung landscape, likewise, beside broker/static/layouts/landscape-<layout>.png (board,
# column and pages are portrait's ids too, but drawn differently, so their pictures can't share a name).
HD_LANDSCAPE_LAYOUTS: dict[Layout, tuple[str, str]] = {
    "sidebar": ("Sidebar", "The clock and the weather in a black sidebar"),
    "board": ("Departure board", "Both stops as big boards, the weather and energy under them"),
    "column": ("Weather column", "The weather down the left, the stops, then the music on the right"),
    "focus": ("Focus", "Each stop's next departure huge, the rest in a column beside them"),
    "newspaper": ("Newspaper", "A front page in columns under a masthead"),
    "pages": ("Two pages", "Going out and at home, taking turns each minute"),
}
# The HD screen's layouts each way it hangs (layout_choices).
HD_LAYOUTS: dict[Orientation, dict[Layout, tuple[str, str]]] = {
    "vertical": HD_PORTRAIT_LAYOUTS,
    "horizontal": HD_LANDSCAPE_LAYOUTS,
}
# The HD screen's size in pixels, the one screen the weather design and the layout apply to (is_hd_screen).
HD_SCREEN_SIZE = (1872, 1404)


class DeviceConfig(Model):
    """A device's settings, as its owner sets them on the config page."""

    __tablename__ = "device_config"

    device_id: Mapped[str] = mapped_column(ForeignKey("devices.device_id"), primary_key=True)
    clock_format: Mapped[ClockFormat] = mapped_column(String, default="24h", server_default=text("'24h'"))
    # The screen's language, one of LANGUAGES.
    language: Mapped[Language] = mapped_column(String, default="en", server_default=text("'en'"))
    # How every panel is drawn, one of STYLES.
    style: Mapped[Style] = mapped_column(String, default="airy", server_default=text("'airy'"))
    # The weather's town or city by name, as the render pool is sent it: the name of the place below ("" for none).
    weather_location: Mapped[str] = mapped_column(String, default="", server_default=text("''"))
    # The place picked for the weather, as Open-Meteo's geocoding gave it: its id (GeoNames'), name, what the page
    # shows for it ("London, England, United Kingdom"), ISO country code ("GB") and coordinates. All None for
    # none. See services/weather_place.py.
    weather_place_id: Mapped[int | None] = mapped_column(Integer)
    weather_place_name: Mapped[str | None] = mapped_column(String)
    weather_place_label: Mapped[str | None] = mapped_column(String)
    weather_country_code: Mapped[str | None] = mapped_column(String)
    weather_lat: Mapped[float | None] = mapped_column(Float)
    weather_lon: Mapped[float | None] = mapped_column(Float)
    # How the weather is drawn on an HD screen, one of WEATHER_DESIGNS; other screens ignore it.
    weather_design: Mapped[WeatherDesign] = mapped_column(String, default="columns", server_default=text("'columns'"))
    # Which layout the screen is drawn in, one of LAYOUTS; None for the screen's default (classic, but sidebar on an
    # HD screen hung landscape).
    layout: Mapped[Layout | None] = mapped_column(String)
    # A UK postcode ("SW1A 1AA") or a Norwegian one ("0150"); see pages.normalize_postcode.
    postcode: Mapped[str] = mapped_column(String, default="", server_default=text("''"))
    # The household's address, for its postcode's bin collection days (the contract's NoticeBoardAddress). In Norway
    # as Kartverket's address register spells it: its street (adressenavn), house number with any letter ("12B") and
    # postal town in title case ("Oslo"). Elsewhere as the owner gave it. All None for none; see
    # services/household_address.py. Never logged.
    address_street: Mapped[str | None] = mapped_column(String)
    address_house_number: Mapped[str | None] = mapped_column(String)
    address_city: Mapped[str | None] = mapped_column(String)
    # Whether the screen shows each service; the service itself is linked to the owner's account (SpotifyToken etc.),
    # so one link serves all their screens and each screen picks which it shows.
    spotify_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))
    # The developer panel: GitHub pull requests and builds, and AI plans (countdown's developer provider).
    developer_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))
    # The parcel notices, shown while the owner's account has a Parcel API key (ParcelKey).
    parcels_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))
    # The parcels it shows: those expected within this many days of today (0: today's only), or any day while None.
    parcels_days_ahead: Mapped[int | None] = mapped_column(Integer)
    # How many hours a delivered parcel stays on the screen (0: gone once delivered).
    parcels_kept_hours: Mapped[int] = mapped_column(Integer, default=4, server_default=text("4"))
    # The energy panel, shown while the owner's account has a usable Glowmarkt login (GlowmarktCredentials.sign_in).
    energy_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))
    # Every departure stop, in the owner's order: despite the name, TfL NaPTAN ids and Entur ids (NSR:...) mixed; the
    # id says which (services/stops.py).
    tfl_stop_ids: Mapped[list[str]] = mapped_column(JSON, default=list, server_default=text("'[]'"))
    # Whether a stop's departures are grouped by route, a row per route with its next few times (the config's
    # arrivals.group_by_route).
    arrivals_group_by_route: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))
    # How the screen is mounted, one of ORIENTATIONS.
    orientation: Mapped[Orientation] = mapped_column(String, default="vertical", server_default=text("'vertical'"))
    # The screen's size in pixels as it reported at registration; 480x800 after `devices unpair --config`.
    width: Mapped[int] = mapped_column(Integer, server_default=text("480"))
    height: Mapped[int] = mapped_column(Integer, server_default=text("800"))
    # Whether a touchscreen can set its screen's brightness, as it reported at registration (a Pi's DSI panel can, an
    # HDMI one can't). False for an e-paper screen.
    brightness_control: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))
    # The format the screen takes its frame in, one of FRAME_FORMATS, as it reported at registration;
    # mono-1bpp-packed (the e-paper's 800x480 1-bit buffer) after `devices unpair --config`.
    format: Mapped[FrameFormat] = mapped_column(String, server_default=text("'mono-1bpp-packed'"))
    # A touchscreen's own settings (THEMES, THEME_COLOURS, SCREEN_SLEEP_MINUTES), the config's `touchscreen` block.
    # Every device has them, at their defaults, but only a touchscreen's config carries them, or its page shows them.
    theme: Mapped[Theme] = mapped_column(String, default="day", server_default=text("'day'"))
    theme_colour: Mapped[ThemeColour] = mapped_column(String, default="forest", server_default=text("'forest'"))
    theme_dynamic: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("1"))
    # How long the touchscreen waits untouched before it sleeps; 0 for never.
    screen_sleep_minutes: Mapped[ScreenSleepMinutes] = mapped_column(Integer, default=5, server_default=text("5"))
    # How bright the touchscreen's screen is while someone uses it, a percentage (SCREEN_BRIGHTNESS). Only one that
    # can set its brightness (brightness_control) uses it.
    screen_brightness: Mapped[int] = mapped_column(Integer, default=100, server_default=text("100"))
    # The touchscreen's quiet hours, when its screen sleeps soon after the last touch: whether they apply, and when
    # they start and end, as minutes after midnight in its own local time (an end before the start runs past
    # midnight). Off keeps the times.
    quiet_hours_on: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))
    quiet_hours_start: Mapped[int] = mapped_column(Integer, default=22 * 60, server_default=text("1320"))
    quiet_hours_end: Mapped[int] = mapped_column(Integer, default=7 * 60, server_default=text("420"))
    # How the touchscreen shows synced lyrics: their size and which side they line up on (the config's `lyrics`).
    lyrics_size: Mapped[LyricsSize] = mapped_column(String, default="medium", server_default=text("'medium'"))
    lyrics_align: Mapped[LyricsAlign] = mapped_column(String, default="left", server_default=text("'left'"))
    # How many days before a bank or public holiday the touchscreen's notice board mentions it (the config's
    # `holidays`), one of HOLIDAYS_DAYS_AHEAD.
    holidays_days_ahead: Mapped[HolidaysDaysAhead] = mapped_column(Integer, default=7, server_default=text("7"))
    # A touchscreen's Podcasts tab (the config's `podcasts`): whether it shows, while the owner's account has NRK
    # linked (NrkSession), and the NRK shows pinned to it besides the owner's favourites, by NRK id, in order.
    podcasts_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("1"))
    podcasts_pinned: Mapped[list[str]] = mapped_column(JSON, default=list, server_default=text("'[]'"))
    # The Home Assistant lights the touchscreen may control (the config's `lights`, TouchscreenLights), as the contract
    # spells them: {"home_assistant_url": ..., "entities": [{"entity_id": ..., "name": ...}]}, a light's name left out
    # when it has none. None for none: no light controls. No secret: Home Assistant's token is never here.
    lights: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
    # The touchscreen's bike share (the config's `bikes`, TouchscreenBikes), as the contract spells it: {"enabled": ...,
    # "position": {"latitude": ..., "longitude": ...} or None}. None for none: off. The position says where its home
    # is: never logged.
    bikes: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))

    device: Mapped[Device] = relationship(back_populates="config")


# The settings that are one device type's own, each in its config's `style`, `display`, `lyrics` or `holidays`, by their
# DeviceConfig attribute (also the settings page's form field): the other type's config has nowhere for them.
TYPE_FIELDS: dict[DeviceType, frozenset[str]] = {
    "epaper": frozenset({"orientation", "style", "weather_design", "layout"}),
    "touchscreen": frozenset(
        {
            "theme",
            "theme_colour",
            "theme_dynamic",
            "screen_sleep_minutes",
            "screen_brightness",
            "quiet_hours_on",
            "quiet_hours_start",
            "quiet_hours_end",
            "lyrics_size",
            "lyrics_align",
            "holidays_days_ahead",
        }
    ),
}


class ScreenDefaults(Model):
    """The settings a user's new screens of one type start with, saved from one of their screens.

    At most one row a user and type. `settings` is a snapshot of that screen's settings by DeviceConfig attribute
    (services/screen_defaults.FIELDS says which), applied to a screen of that type the first time the user pairs with
    it. A snapshot and not columns, so a new setting needs no change here: one the snapshot lacks keeps its default.
    """

    __tablename__ = "screen_defaults"

    # The Pocket ID user id (auth.current_user).
    user_id: Mapped[str] = mapped_column(String, primary_key=True)
    type: Mapped[DeviceType] = mapped_column(String, primary_key=True)
    settings: Mapped[dict[str, Any]] = mapped_column(JSON)
    saved_at: Mapped[datetime] = mapped_column(UTCDateTime)
    # What the screen they were saved from was called then (auth.screen_label), for the page to say.
    source_name: Mapped[str] = mapped_column(String)


def is_hd_screen(config: DeviceConfig) -> bool:
    """Whether the config's screen is the HD one (HD_SCREEN_SIZE), whichever way round it reported its size."""
    return (max(config.width, config.height), min(config.width, config.height)) == HD_SCREEN_SIZE


def layout_choices(config: DeviceConfig) -> dict[Layout, tuple[str, str]] | None:
    """Return the layouts the config page offers the config's screen, its default first.

    The way an HD screen hangs has its own (HD_LAYOUTS), and a 7.5" screen hung portrait has SMALL_PORTRAIT_LAYOUTS;
    hung landscape it has one layout, so None (no picker).
    """
    if is_hd_screen(config):
        return HD_LAYOUTS[config.orientation]
    return SMALL_PORTRAIT_LAYOUTS if config.orientation == "vertical" else None


class SpotifyToken(Model):
    """The Spotify account linked to a user's account: its OAuth tokens, encrypted at rest."""

    __tablename__ = "spotify_tokens"

    # The Pocket ID user id (auth.current_user) whose account it is, as Device.owner names them.
    user_id: Mapped[str] = mapped_column(String, primary_key=True)
    refresh_token_encrypted: Mapped[str] = mapped_column(String)
    access_token_encrypted: Mapped[str | None] = mapped_column(String)
    # A Unix timestamp, as Spotify's expires_in is counted from "now".
    expires_at: Mapped[float | None] = mapped_column(Float)
    # The scopes Spotify granted, space-separated; null for a link made before they were kept (migration 0034).
    scope: Mapped[str | None] = mapped_column(String)

    @property
    def refresh_token(self) -> str:
        """The refresh token, decrypted."""
        return decrypt(self.refresh_token_encrypted)

    @refresh_token.setter
    def refresh_token(self, plaintext: str) -> None:
        self.refresh_token_encrypted = encrypt(plaintext)

    @property
    def access_token(self) -> str | None:
        """The access token, decrypted; None if there isn't one."""
        return decrypt(self.access_token_encrypted) if self.access_token_encrypted else None

    @access_token.setter
    def access_token(self, plaintext: str | None) -> None:
        self.access_token_encrypted = encrypt(plaintext) if plaintext is not None else None


class GlowmarktCredentials(Model):
    """The Glowmarkt account linked to a user's account, its password encrypted at rest."""

    __tablename__ = "glowmarkt_credentials"

    user_id: Mapped[str] = mapped_column(String, primary_key=True)
    username: Mapped[str] = mapped_column(String, default="", server_default=text("''"))
    password_encrypted: Mapped[str | None] = mapped_column(String)

    @property
    def password(self) -> str | None:
        """The saved password, decrypted; None if there isn't one."""
        return decrypt(self.password_encrypted) if self.password_encrypted else None

    @password.setter
    def password(self, plaintext: str) -> None:
        self.password_encrypted = encrypt(plaintext)

    def sign_in(self) -> tuple[str, str] | None:
        """Return the username and password to sign in to Glowmarkt with, or None if either is blank.

        The rule for a usable account: the Glowmarkt provider signs in with these, and the config's
        `glowmarkt.enabled` says whether there are any. Raises InvalidToken if the password won't decrypt.
        """
        username = self.username.strip()
        if not username or self.password_encrypted is None:
            return None
        password = self.password or ""
        return (username, password) if password.strip() else None


class GitHubToken(Model):
    """The GitHub token a user gave for their screens' developer panel, encrypted at rest.

    A read-only fine-grained personal access token, used only by the developer provider.
    """

    __tablename__ = "github_tokens"

    user_id: Mapped[str] = mapped_column(String, primary_key=True)
    token_encrypted: Mapped[str] = mapped_column(String)

    @property
    def token(self) -> str:
        """The token, decrypted."""
        return decrypt(self.token_encrypted)

    @token.setter
    def token(self, plaintext: str) -> None:
        self.token_encrypted = encrypt(plaintext)


class ParcelKey(Model):
    """The Parcel API key a user gave for their screens' parcel notices, encrypted at rest.

    Issued from their own Parcel Premium account (web.parcelapp.net); only the parcel provider uses it, to read their
    active deliveries. A screen shows the notices while it has one and its parcels_enabled is on (`parcels.enabled`).
    """

    __tablename__ = "parcel_keys"

    user_id: Mapped[str] = mapped_column(String, primary_key=True)
    key_encrypted: Mapped[str] = mapped_column(String)

    @property
    def key(self) -> str:
        """The API key, decrypted."""
        return decrypt(self.key_encrypted)

    @key.setter
    def key(self, plaintext: str) -> None:
        self.key_encrypted = encrypt(plaintext)


class NrkSession(Model):
    """The NRK account linked to a user's account: NRK's session, as radio.nrk.no's web login leaves it.

    NRK has no sign-in for other apps, so the Account page takes radio.nrk.no's own session (clients/nrk.py) and
    keeps only that: its cookies (a `Cookie` header), which renew the access token, and the token itself, both
    encrypted at rest, with the token's expiry and NRK's id for the person (`sub`), which its userdata addresses are
    by. The email and password are never kept. A session NRK refuses to renew is deleted (services/nrk_session.py).
    """

    __tablename__ = "nrk_sessions"

    user_id: Mapped[str] = mapped_column(String, primary_key=True)
    nrk_user_id: Mapped[str] = mapped_column(String)
    cookie_encrypted: Mapped[str] = mapped_column(String)
    access_token_encrypted: Mapped[str] = mapped_column(String)
    # A Unix timestamp: when NRK says the access token stops working.
    expires_at: Mapped[float] = mapped_column(Float)

    @property
    def cookie(self) -> str:
        """radio.nrk.no's cookies, as a `Cookie` header, decrypted."""
        return decrypt(self.cookie_encrypted)

    @cookie.setter
    def cookie(self, plaintext: str) -> None:
        self.cookie_encrypted = encrypt(plaintext)

    @property
    def access_token(self) -> str:
        """The access token, decrypted."""
        return decrypt(self.access_token_encrypted)

    @access_token.setter
    def access_token(self, plaintext: str) -> None:
        self.access_token_encrypted = encrypt(plaintext)


class SoloistKey(Model):
    """A touchscreen's Spotify Soloist API key, encrypted at rest (services/soloist.py).

    One for each touchscreen: its owner's, which they paste on their phone in the setup wizard, and which its Soloist
    plays with for each of its people. Soloist runs on the touchscreen's Pi and takes the key at every start, so
    unlike the accounts' logins it leaves the broker: the touchscreen it was saved for is sent it (GET
    /api/devices/soloist/key), and nothing else is.
    """

    __tablename__ = "soloist_keys"

    device_id: Mapped[str] = mapped_column(ForeignKey("devices.device_id", ondelete="CASCADE"), primary_key=True)
    key_encrypted: Mapped[str] = mapped_column(String)

    device: Mapped[Device] = relationship(back_populates="soloist_key")

    @property
    def key(self) -> str:
        """The API key, decrypted."""
        return decrypt(self.key_encrypted)

    @key.setter
    def key(self, plaintext: str) -> None:
        self.key_encrypted = encrypt(plaintext)


class SpotifySignIn(Model):
    """A touchscreen's Spotify sign-in on a phone (services/spotify_sign_in.py), until it lapses or is answered.

    It keeps what the phone asks Spotify for (the touchscreen's client id, PKCE challenge and scopes), then Spotify's
    code or error. The verifier stays on the touchscreen, so the code is no use to anyone else.
    """

    __tablename__ = "spotify_sign_ins"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    device_id: Mapped[str] = mapped_column(ForeignKey("devices.device_id", ondelete="CASCADE"), index=True)
    client_id: Mapped[str] = mapped_column(String)
    code_challenge: Mapped[str] = mapped_column(String)
    scope: Mapped[str] = mapped_column(String)
    redirect_uri: Mapped[str] = mapped_column(String)
    # Someone new to the touchscreen: the phone is signed out of Spotify on its way there, so Spotify asks who.
    someone_new: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
    # Spotify's answer, once the phone is back: its code, or its error.
    code: Mapped[str | None] = mapped_column(String)
    error: Mapped[str | None] = mapped_column(String)

    device: Mapped[Device] = relationship(back_populates="spotify_sign_ins")


class SpotifyLogin(Model):
    """The email or the one-time code a touchscreen signs its owner in to Spotify with (services/spotify_login.py).

    Spotify's passwordless sign-in takes an email and sends a six-digit code by email or SMS. The owner types each into
    the phone wizard (POST /device/<id>/setup/api/spotify/login-email and login-code), and the touchscreen fetches it
    (GET /api/devices/spotify/login-email and login-code) to type into Spotify's page on its own screen. One of each
    `kind` for each touchscreen, its owner's, which takes the place of any left before. Encrypted at rest and
    short-lived: it leaves the broker only to the touchscreen it was left for, is taken out as it's answered, and is
    never logged.
    """

    __tablename__ = "spotify_logins"

    device_id: Mapped[str] = mapped_column(ForeignKey("devices.device_id", ondelete="CASCADE"), primary_key=True)
    kind: Mapped[str] = mapped_column(String, primary_key=True)
    value_encrypted: Mapped[str] = mapped_column(String)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)

    device: Mapped[Device] = relationship(back_populates="spotify_logins")

    @property
    def value(self) -> str:
        """The email or the code, decrypted."""
        return decrypt(self.value_encrypted)

    @value.setter
    def value(self, plaintext: str) -> None:
        self.value_encrypted = encrypt(plaintext)


class TouchscreenSetup(Model):
    """A touchscreen's setup, run on its own screen and its owner's phone in step (services/touchscreen_setup.py).

    The row is there from the touchscreen's first report (PUT /api/devices/setup), which it sends as soon as it has
    registered. It keeps what only the touchscreen knows and reports, and what the phone's wizard does that leaves no
    other trace. The step itself is worked out from these and the rest of what the broker knows.
    """

    __tablename__ = "touchscreen_setups"

    device_id: Mapped[str] = mapped_column(ForeignKey("devices.device_id", ondelete="CASCADE"), primary_key=True)
    # What its first person's Spotify sign-in asks for (the contract's SpotifySignInRequest), which the touchscreen
    # reports before it is paired: the phone's sign-in is made from it. The verifier stays on the touchscreen.
    spotify_client_id: Mapped[str | None] = mapped_column(String)
    spotify_code_challenge: Mapped[str | None] = mapped_column(String)
    spotify_scope: Mapped[str | None] = mapped_column(String)
    # Whether it signs that person in on its own screen, with what their phone leaves for it (SpotifyLogin), as it
    # reports.
    spotify_on_screen: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))
    # When the phone last came back from Spotify with a code, which the touchscreen then takes and exchanges: until
    # it has, the phone waits rather than sign in again.
    spotify_answered_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # Whether the touchscreen has taken that sign-in's code and exchanged it, as it reports: the `spotify` step's end.
    spotify_signed_in: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))
    # The name its Soloist goes by in Spotify, and whether it has signed in, as the touchscreen reports them.
    soloist_device: Mapped[str | None] = mapped_column(String)
    soloist_signed_in: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))
    # When its owner said on the phone where it is, or skipped that.
    location_done_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # Whether its owner's phone is paired with it over Bluetooth, and when it finished, as the touchscreen reports.
    phone_paired: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # Whether Claude runs this setup, as the touchscreen reports. The rest is for one that is: what its owner's phone is
    # being asked for (the contract's SetupPhoneRequest), the last request that was answered, and the stops it was last
    # offered (GET /api/devices/setup/stops), the only ones it may save there.
    guided: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))
    phone_request_id: Mapped[str | None] = mapped_column(String)
    phone_request_kind: Mapped[str | None] = mapped_column(String)
    phone_answered_id: Mapped[str | None] = mapped_column(String)
    offered_stop_ids: Mapped[list[str]] = mapped_column(JSON, default=list, server_default=text("'[]'"))

    device: Mapped[Device] = relationship(back_populates="setup")


class RendererAssignment(Model):
    """A screen's slug, under which the render pool draws it (services/assignments.py).

    Created when the screen is paired; the slug never changes, and goes with the device.
    """

    __tablename__ = "renderer_assignments"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    device_id: Mapped[str | None] = mapped_column(ForeignKey("devices.device_id"), unique=True)
    slug: Mapped[str] = mapped_column(String, unique=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)

    device: Mapped[Device | None] = relationship(back_populates="assignment")


# What a clip is (Clip.kind): a voice clip or a video clip, both WebM.
type ClipKind = Literal["audio", "video"]
CLIP_KINDS: tuple[ClipKind, ...] = ("audio", "video")


class ClipKiosk(Model):
    """A touchscreen's own Matrix user, `@kiosk-<device id>`, once the broker has made it (services/clips.py).

    The broker is a Matrix application service and acts as the user itself, so nothing here is secret. `displayname`
    is the name last set on it, so a renamed touchscreen's is set again. Not linked to `devices`: a forgotten device's
    user stays on the homeserver, and so does this row.
    """

    __tablename__ = "clip_kiosks"

    device_id: Mapped[str] = mapped_column(String, primary_key=True)
    displayname: Mapped[str | None] = mapped_column(String)


class ClipRoom(Model):
    """The Matrix room two touchscreens' clips go through: one a pair, made the first time either sends the other one.

    `device_a` is the lower of the two device ids. Not linked to `devices`, as a forgotten device's clips outlive it
    until they expire (Clip).
    """

    __tablename__ = "clip_rooms"

    device_a: Mapped[str] = mapped_column(String, primary_key=True)
    device_b: Mapped[str] = mapped_column(String, primary_key=True)
    room_id: Mapped[str] = mapped_column(String)


class Clip(Model):
    """A voice or video clip one touchscreen sent another: a row in the recipient's inbox (services/clips.py).

    The homeserver keeps the file (`mxc`, one upload shared by the rows of a clip sent to several) and the message
    (`event_id`, in the pair's `room_id`, sent by the sender's Matrix user); this is the index the routes read.
    `id` is opaque to the tablet. A recipient's delete only sets `deleted_at` (the inbox leaves it out); the retention
    job (clips.purge) redacts the message of every deleted or expired row (`redacted_at`), deletes the file once no
    row that's kept has it, and drops the rows. Not linked to `devices`: a forgotten device's clips stay until then,
    so their messages and files are still cleaned up.
    """

    __tablename__ = "clips"
    __table_args__ = (Index("ix_clips_recipient_sent", "recipient_device_id", "sent_at"),)

    id: Mapped[str] = mapped_column(String, primary_key=True)
    sender_device_id: Mapped[str] = mapped_column(String)
    recipient_device_id: Mapped[str] = mapped_column(String)
    room_id: Mapped[str] = mapped_column(String)
    event_id: Mapped[str] = mapped_column(String)
    mxc: Mapped[str] = mapped_column(String, index=True)
    kind: Mapped[ClipKind] = mapped_column(String)
    duration_ms: Mapped[int] = mapped_column(Integer)
    size: Mapped[int] = mapped_column(Integer)
    sent_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    heard_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    deleted_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    redacted_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
