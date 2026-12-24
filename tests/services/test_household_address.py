from unittest.mock import patch

import pytest
from countdown_api.models import NoticeBoardAddress

from broker.clients import binable, kartverket
from broker.models import DeviceConfig
from broker.services import household_address
from broker.services.household_address import (
    AddressNotFoundError,
    AddressUnavailableError,
    lookup,
    member,
    posted,
    sent,
    split,
    stored,
    text_of,
    title_case,
)

EUFEMIAS = {"adressenavn": "Dronning Eufemias gate", "nummer": 1, "bokstav": "", "poststed": "OSLO"}
SAVED = NoticeBoardAddress(street="Dronning Eufemias gate", house_number="1", city="Oslo")
# The Shard and the Empire State Building: public landmarks, where no one lives.
SHARD = NoticeBoardAddress(street="London Bridge Street", house_number="32", city="London")
EMPIRE_STATE = NoticeBoardAddress(street="5 AVE", house_number="350", city="New York")


def _config(postcode="0150", address=SAVED):
    config = DeviceConfig(postcode=postcode)
    household_address.store(config, address)
    return config


def _kartverket(*found):
    return patch("broker.clients.kartverket.search", return_value=list(found))


def _binable(*, found=True):
    """Stand in for Binable, which has a collection day for any address (or, not `found`, for none)."""
    return patch("broker.clients.binable.has_collection_days", return_value=found)


def test_lookup_takes_the_one_match_as_kartverket_spells_it():
    with _kartverket(EUFEMIAS) as search:
        assert lookup("dronning eufemias gate 1", "0150") == SAVED

    search.assert_called_once_with("dronning eufemias gate 1", "0150")


def test_the_house_number_has_its_letter():
    with _kartverket({"adressenavn": "Markveien", "nummer": 35, "bokstav": "B", "poststed": "OSLO"}):
        assert lookup("Markveien 35B", "0554") == NoticeBoardAddress(
            street="Markveien", house_number="35B", city="Oslo"
        )


@pytest.mark.parametrize(("found", "several"), [((), False), ((EUFEMIAS, {**EUFEMIAS, "nummer": 11}), True)])
def test_none_or_several_matches_are_not_found(found, several):
    with _kartverket(*found), pytest.raises(AddressNotFoundError) as raised:
        lookup("Dronning Eufemias gate", "0150")

    assert raised.value.several is several


def test_an_address_without_a_street_is_not_found():
    farm = {"adressenavn": None, "nummer": None, "bokstav": "", "poststed": "VÅGÅ"}
    with _kartverket(farm), pytest.raises(AddressNotFoundError):
        lookup("207/453", "2680")


def test_an_address_kartverket_cant_be_asked_about_is_unavailable():
    with (
        patch("broker.clients.kartverket.search", side_effect=kartverket.AddressLookupUnavailableError),
        pytest.raises(AddressUnavailableError),
    ):
        posted(_config(address=None), "0150", "Dronning Eufemias gate 1")


@pytest.mark.parametrize(
    ("town", "expected"),
    [("OSLO", "Oslo"), ("MO I RANA", "Mo i Rana"), ("KRISTIANSAND S", "Kristiansand S"), ("ÅLESUND", "Ålesund")],
)
def test_title_case(town, expected):
    assert title_case(town) == expected


def test_a_notice_board_with_a_postcode_has_its_address():
    assert stored(_config()) == SAVED
    assert stored(_config(postcode="SE1 9SG", address=SHARD)) == SHARD
    assert stored(_config(postcode="10118", address=EMPIRE_STATE)) == EMPIRE_STATE
    assert stored(_config(postcode="", address=SHARD)) is None
    assert stored(_config(address=None)) is None


def test_the_member_is_street_house_number_postcode_and_city():
    assert member(_config()) == "Dronning Eufemias gate|1|0150|Oslo"
    assert member(_config(postcode="SE1 9SG", address=SHARD)) == "London Bridge Street|32|SE1 9SG|London"
    assert member(_config(postcode="10118", address=EMPIRE_STATE)) == "5 AVE|350|10118|New York"
    assert member(_config(address=None)) is None


def test_the_page_shows_the_house_number_first_outside_norway():
    assert text_of(SAVED, "0150") == "Dronning Eufemias gate 1"
    assert text_of(SHARD, "SE1 9SG") == "32 London Bridge Street"
    assert text_of(EMPIRE_STATE, "10118") == "350 5 AVE"


def test_the_saved_address_is_kept_unasked_while_the_postcode_is():
    with _kartverket() as search:
        assert posted(_config(), "0150", None) == SAVED
        assert posted(_config(), "0150", " Dronning  Eufemias gate 1 ") == SAVED

    search.assert_not_called()


def test_a_new_postcode_clears_the_address_unless_a_new_one_comes_with_it():
    with _kartverket(EUFEMIAS) as search:
        assert posted(_config(postcode="0151"), "0150", None) is None
        assert posted(_config(postcode="0151"), "0150", "Dronning Eufemias gate 1") is None
        search.assert_not_called()
        assert posted(_config(postcode="0151", address=None), "0150", "Dronning Eufemias gate 1") == SAVED


def test_an_empty_address_clears_it():
    assert posted(_config(), "0150", "  ") is None
    assert posted(_config(postcode="SE1 9SG", address=SHARD), "SE1 9SG", "", "London") is None
    assert sent(_config(postcode="SE1 9SG", address=SHARD), "SE1 9SG", None) is None


def test_no_postcode_has_no_address():
    assert posted(_config(), "", "Dronning Eufemias gate 1") is None
    assert posted(_config(postcode="SE1 9SG", address=SHARD), "", "32 London Bridge Street", "London") is None


def test_a_norwegian_address_goes_to_kartverket_and_never_to_binable():
    with _kartverket(EUFEMIAS) as search, _binable() as asked:
        assert posted(_config(address=None), "0150", "dronning eufemias gate 1", "Oslo") == SAVED
        assert sent(_config(address=None), "0150", SAVED.model_copy(update={"city": ""})) == SAVED

    assert search.call_count == 2
    asked.assert_not_called()


@pytest.mark.parametrize(
    ("text", "street", "house_number"),
    [
        ("34 Queen's Row", "Queen's Row", "34"),
        ("Queen's Row 34", "Queen's Row", "34"),
        ("350 5th Avenue", "5th Avenue", "350"),
        ("12B High Street", "High Street", "12B"),
        ("156-02 Northern Boulevard", "Northern Boulevard", "156-02"),
        ("  32   London Bridge  Street ", "London Bridge Street", "32"),
        ("Rose Cottage", "Rose Cottage", ""),
        ("34", "34", ""),
        ("", "", ""),
    ],
)
def test_the_house_number_is_the_first_word_or_the_last_that_starts_with_a_digit(text, street, house_number):
    assert split(text) == (street, house_number)


@pytest.mark.parametrize(
    ("postcode", "text", "town", "address", "country"),
    [
        ("SE1 9SG", " 32  London Bridge Street ", " London ", SHARD, "GB"),
        ("SE1 9SG", "London Bridge Street 32", "London", SHARD, "GB"),
        ("10118", "350 5 AVE", "New  York", EMPIRE_STATE, "US"),
    ],
)
def test_an_address_outside_norway_is_the_owners_own_once_binable_has_its_days(postcode, text, town, address, country):
    with _binable() as asked, _kartverket() as search:
        assert posted(_config(postcode=postcode, address=None), postcode, text, town) == address

    asked.assert_called_once_with(
        street=address.street, house_number=address.house_number, postcode=postcode, city=address.city, country=country
    )
    search.assert_not_called()


def test_an_address_sent_outside_norway_is_asked_about_as_it_was_given():
    given = NoticeBoardAddress(street=" 5  AVE", house_number="350 ", city="New York")
    with _binable() as asked:
        assert sent(_config(postcode="10118", address=None), "10118", given) == EMPIRE_STATE

    asked.assert_called_once_with(street="5 AVE", house_number="350", postcode="10118", city="New York", country="US")


def test_an_address_binable_has_no_days_for_is_not_found():
    with _binable(found=False), pytest.raises(AddressNotFoundError) as raised:
        posted(_config(postcode="SE1 9SG", address=None), "SE1 9SG", "32 London Bridge Street", "London")

    assert raised.value.several is False


def test_an_address_binable_cant_be_asked_about_is_unavailable():
    with (
        patch("broker.clients.binable.has_collection_days", side_effect=binable.BinableUnavailableError),
        pytest.raises(AddressUnavailableError),
    ):
        posted(_config(postcode="SE1 9SG", address=None), "SE1 9SG", "32 London Bridge Street", "London")


@pytest.mark.parametrize(
    "address",
    [
        NoticeBoardAddress(street="London Bridge Street", house_number="32", city=""),
        NoticeBoardAddress(street="London Bridge Street", house_number="", city="London"),
        NoticeBoardAddress(street="", house_number="32", city="London"),
        NoticeBoardAddress(street="London Bridge | Street", house_number="32", city="London"),
        NoticeBoardAddress(street="London Bridge Street", house_number="32|", city="London"),
        NoticeBoardAddress(street="London Bridge Street", house_number="32", city="London|SE1 9SG"),
        NoticeBoardAddress(street="London Bridge Street " * 6, house_number="32", city="London"),
    ],
    ids=["no town", "no house number", "no street", "| in the street", "| in the number", "| in the town", "too long"],
)
def test_a_part_missing_or_with_a_bar_is_refused_unasked(address):
    with _binable() as asked, pytest.raises(AddressNotFoundError):
        sent(_config(postcode="SE1 9SG", address=None), "SE1 9SG", address)

    asked.assert_not_called()


def test_a_saved_address_outside_norway_isnt_asked_about_again():
    with _binable() as asked:
        config = _config(postcode="SE1 9SG", address=SHARD)
        assert posted(config, "SE1 9SG", None) == SHARD
        assert posted(config, "SE1 9SG", "32 London Bridge Street", "London") == SHARD
        assert posted(config, "SE1 9SG", "London Bridge Street 32", "London") == SHARD
        assert sent(config, "SE1 9SG", SHARD) == SHARD

    asked.assert_not_called()


def test_a_new_town_is_asked_about():
    with _binable() as asked:
        moved = posted(_config(postcode="SE1 9SG", address=SHARD), "SE1 9SG", "32 London Bridge Street", "Southwark")

    assert moved == SHARD.model_copy(update={"city": "Southwark"})
    asked.assert_called_once()


def test_a_new_postcode_clears_an_address_outside_norway_unless_a_new_one_comes_with_it():
    with _binable() as asked, _kartverket() as search:
        config = _config(postcode="SE1 9SG", address=SHARD)
        assert posted(config, "SE1 9SH", None) is None
        assert posted(config, "SE1 9SH", "32 London Bridge Street", "London") is None
        assert sent(config, "10118", SHARD) is None
        # To Norway, where the page posts it as it showed it, or a device sends it as it was.
        assert posted(config, "0150", "32 London Bridge Street", "London") is None
        assert sent(config, "0150", SHARD) is None
        # From Norway, likewise.
        assert posted(_config(), "SE1 9SG", "Dronning Eufemias gate 1", "Oslo") is None
        assert sent(_config(), "SE1 9SG", SAVED) is None
        asked.assert_not_called()
        search.assert_not_called()
        assert posted(config, "10118", "350 5 AVE", "New York") == EMPIRE_STATE
