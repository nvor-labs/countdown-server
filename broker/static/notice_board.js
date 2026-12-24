// The Notice board section's household address (device/sections/notice_board.html), for its bin collection days. A
// board with a postcode can have one. In Norway, whose postcodes are four digits, the server looks the street and
// house number up with Kartverket, which has the town. Anywhere else the owner gives the house number and street in
// their own order and the town beside them, and the server asks Binable. noticeBoardAddress() makes the address from
// what the page has, for config_sections.js to save on a touchscreen's page; an e-paper screen's posts the fields as
// they are. An address says where someone lives: nothing here logs one.
(() => {
    "use strict";

    const NORWEGIAN = /^[0-9]{4}$/;
    const tidy = text => text.trim().replace(/\s+/g, " ");
    const numbered = word => /^[0-9]/.test(word);

    // The config's notice_board.address (NoticeBoardAddress) in the postcode, from the two fields and the address
    // saved: null with nothing typed, and undefined while an address outside Norway waits for its town, which is
    // nothing to save yet. In Norway the address saved is sent as it is, and any other split into its street and house
    // number as best it can ("Thorvald Meyers gate 12B"), as it's looked up by both together. Anywhere else the house
    // number is the first word or the last, whichever starts with a digit ("34 Queen's Row", "Queen's Row 34").
    window.noticeBoardAddress = (postcode, addressText, townText, saved) => {
        const typed = tidy(addressText);
        if (!typed) return null;
        if (NORWEGIAN.test(postcode.trim())) {
            if (saved && typed === `${saved.street} ${saved.house_number}`) return saved;
            const [, street, number] = typed.match(/^(.*\S)\s+([0-9]+\s*[A-Za-z]?)$/) || [null, typed, ""];
            return { street, house_number: number.replace(/\s+/g, ""), city: "" };
        }
        const city = tidy(townText);
        if (!city) return undefined;
        const words = typed.split(" ");
        const last = words.length - 1;
        if (last > 0 && numbered(words[0])) return { street: words.slice(1).join(" "), house_number: words[0], city };
        if (last > 0 && numbered(words[last])) {
            return { street: words.slice(0, last).join(" "), house_number: words[last], city };
        }
        return { street: typed, house_number: "", city };
    };

    const postcode = document.getElementById("postcode");
    if (!postcode) return;
    const group = document.getElementById("address_group");
    const townGroup = document.getElementById("address_city_group");
    const address = document.getElementById("address");
    const town = document.getElementById("address_city");
    const saved = postcode.value.trim();
    // The address is for a postcode, its town only for one outside Norway, and a new postcode's is typed afresh.
    postcode.addEventListener("input", () => {
        const typed = postcode.value.trim();
        group.hidden = !typed;
        townGroup.hidden = !typed || NORWEGIAN.test(typed);
        if (typed !== saved) {
            address.value = "";
            town.value = "";
        }
    });
})();
