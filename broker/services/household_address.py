"""A notice board's household address, for its bin collection days: the contract's NoticeBoardAddress.

Any notice board with a postcode can have one. In Norway only an address Kartverket's address register has in that
postcode is saved, spelled as Kartverket has it: the street (adressenavn), the house number with any letter ("12B")
and the postal town (poststed) in title case. Elsewhere it is the owner's own text, tidied, and saved only if Binable,
which countdown's bins provider asks for the collection days, has a calendar with a collection day for it. It goes in
the device's config (`notice_board.address`) and, as "<street>|<house_number>|<postcode>|<city>", in v1:sub:address,
which the bins provider fetches the collection days for. A new postcode clears it.

An address says where someone lives: it is never logged.
"""

import string
from typing import TYPE_CHECKING

from countdown_api.models import NoticeBoardAddress

from broker.clients import binable, kartverket
from broker.services.postcodes import postcode_country

if TYPE_CHECKING:
    from broker.models import DeviceConfig

# The words of a postal town that stay lower case after its first ("Mo i Rana", "Bø i Telemark").
LOWER_WORDS = frozenset({"i", "og", "på"})
# The longest part of an address outside Norway that Binable is asked about: far longer than any real one.
PART_MAX = 120


class AddressUnavailableError(Exception):
    """Kartverket, or outside Norway Binable, couldn't be asked about an address."""


class AddressNotFoundError(Exception):
    """No address in the postcode matches the one given, or several do (`several`).

    Outside Norway, Binable has no bin collection days for it.
    """

    def __init__(self, *, several: bool) -> None:
        """Say whether several addresses matched (or none)."""
        super().__init__("several addresses match" if several else "no address matches")
        self.several = several


def stored(config: DeviceConfig) -> NoticeBoardAddress | None:
    """Return the notice board's address, or None without one (or without a postcode)."""
    if not config.postcode:
        return None
    if not (config.address_street and config.address_house_number and config.address_city):
        return None
    return NoticeBoardAddress(
        street=config.address_street, house_number=config.address_house_number, city=config.address_city
    )


def store(config: DeviceConfig, address: NoticeBoardAddress | None) -> None:
    """Save the address to the device's settings, or clear it (None)."""
    config.address_street = address.street if address else None
    config.address_house_number = address.house_number if address else None
    config.address_city = address.city if address else None


def text_of(address: NoticeBoardAddress, postcode: str) -> str:
    """Return the street and house number as the settings page shows them for a notice board in `postcode`.

    "Thorvald Meyers gate 10" in Norway, the house number first anywhere else ("34 Queen's Row").
    """
    if postcode_country(postcode) == "NO":
        return f"{address.street} {address.house_number}"
    return f"{address.house_number} {address.street}"


def member(config: DeviceConfig) -> str | None:
    """Return the notice board's v1:sub:address member, "<street>|<house_number>|<postcode>|<city>", or None."""
    address = stored(config)
    if address is None:
        return None
    return member_of(address, config.postcode)


def member_of(address: NoticeBoardAddress, postcode: str) -> str:
    """Return an address's v1:sub:address member in its notice board's postcode, what its bins key is the SHA1 of."""
    return f"{address.street}|{address.house_number}|{postcode}|{address.city}"


def kept(config: DeviceConfig, postcode: str) -> NoticeBoardAddress | None:
    """Return the address saved, while the notice board's new `postcode` (normalized) is the one it's saved in."""
    return stored(config) if postcode == config.postcode else None


def posted(config: DeviceConfig, postcode: str, text: str | None, town: str = "") -> NoticeBoardAddress | None:
    """Return the address to save with the notice board's new `postcode` (normalized), from the settings page's fields.

    `text` is the street and house number typed ("" to clear the address), or None when none was posted, which keeps
    the one saved. `town` is the town typed with them, which only an address outside Norway has: there the house number
    is split off the text (split). What's then saved is `sent`'s.
    """
    if text is None:
        return kept(config, postcode)
    if postcode_country(postcode) == "NO":
        return sent(config, postcode, NoticeBoardAddress(street=text, house_number="", city=""))
    street, house_number = split(text)
    return sent(config, postcode, NoticeBoardAddress(street=street, house_number=house_number, city=town))


def sent(config: DeviceConfig, postcode: str, address: NoticeBoardAddress | None) -> NoticeBoardAddress | None:
    """Return the address to save with the notice board's new `postcode` (normalized), from the one sent.

    None, or one with neither street nor house number, clears it. The one saved is kept, unasked, while the postcode is
    too; a new postcode clears it, unless a new address is sent with it. Anything else is checked: in Norway looked up
    by its street and house number in the postcode (lookup: its city is Kartverket's, whatever was sent), elsewhere
    asked of Binable as it was given (check). The config isn't changed: `store` the address once everything else saved
    with it is right.
    """
    country = postcode_country(postcode)
    if address is None or country is None:
        return None
    given = NoticeBoardAddress(
        street=_tidy(address.street), house_number=_tidy(address.house_number), city=_tidy(address.city)
    )
    text = _tidy(f"{given.street} {given.house_number}")
    if not text:
        return None
    saved = stored(config)
    if country == "NO":
        # The one saved, as a device sends it back or as the page shows it, which is in its own postcode's order.
        if saved is not None and text in {text_of(saved, code) for code in (postcode, config.postcode)}:
            return kept(config, postcode)
        return lookup(text, postcode)
    if given == saved:
        return kept(config, postcode)
    return check(given, postcode)


def split(text: str) -> tuple[str, str]:
    """Return the street and the house number of an address typed in the owner's own order, outside Norway.

    The house number is the first word or the last, whichever starts with a digit ("34 Queen's Row", "Queen's Row 34",
    "12B High Street", "156-02 Northern Boulevard"): the first, with both. None is "".
    """
    words = text.split()
    if len(words) > 1 and words[0][0] in string.digits:
        return " ".join(words[1:]), words[0]
    if len(words) > 1 and words[-1][0] in string.digits:
        return " ".join(words[:-1]), words[-1]
    return " ".join(words), ""


def check(address: NoticeBoardAddress, postcode: str) -> NoticeBoardAddress:
    """Return `address`, in a `postcode` outside Norway, if Binable has a bin collection day for it.

    Raises AddressNotFoundError when it has none, or when a part is missing, too long, or has a "|" (which parts its
    v1:sub:address member), and AddressUnavailableError when Binable couldn't be asked.
    """
    country = postcode_country(postcode)
    parts = (address.street, address.house_number, address.city)
    if country is None or not all(parts) or any("|" in part or len(part) > PART_MAX for part in parts):
        raise AddressNotFoundError(several=False)
    try:
        found = binable.has_collection_days(
            street=address.street,
            house_number=address.house_number,
            postcode=postcode,
            city=address.city,
            country=country,
        )
    except binable.BinableUnavailableError as error:
        raise AddressUnavailableError from error
    if not found:
        raise AddressNotFoundError(several=False)
    return address


def lookup(text: str, postcode: str) -> NoticeBoardAddress:
    """Return the address Kartverket has for `text` in the Norwegian `postcode`, when exactly one matches.

    Raises AddressNotFoundError when none does, or several, and AddressUnavailableError when Kartverket couldn't be
    asked.
    """
    try:
        found = kartverket.search(text, postcode)
    except kartverket.AddressLookupUnavailableError as error:
        raise AddressUnavailableError from error
    if len(found) != 1:
        raise AddressNotFoundError(several=len(found) > 1)
    (address,) = found
    street, number, letter, town = (address.get(name) for name in ("adressenavn", "nummer", "bokstav", "poststed"))
    # A cadastral address (a farm's, by its numbers) has no street to collect the bins on.
    if not street or number is None or not town:
        raise AddressNotFoundError(several=False)
    return NoticeBoardAddress(street=street, house_number=f"{number}{letter or ''}", city=title_case(town))


def title_case(town: str) -> str:
    """Return a postal town, which Kartverket has in capitals ("OSLO", "MO I RANA"), in title case ("Mo i Rana")."""
    words = town.lower().split()
    return " ".join(
        word if index and word in LOWER_WORDS else "-".join(part.capitalize() for part in word.split("-"))
        for index, word in enumerate(words)
    )


def _tidy(text: str) -> str:
    return " ".join(text.split())
