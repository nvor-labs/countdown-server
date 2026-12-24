const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../../broker/static/notice_board.js"), "utf8");

// The script on a page without the section: only noticeBoardAddress, the section's address from the page.
function address(postcode, text, town, saved = null) {
    const window = {};
    vm.runInNewContext(source, { window, document: { getElementById: () => null } });
    const made = window.noticeBoardAddress(postcode, text, town, saved);
    // Through JSON, so the value is compared as it's sent, whichever realm made it.
    return made === undefined ? undefined : JSON.parse(JSON.stringify(made));
}

// The page with its fields, to change the postcode on.
function page(postcode, text, town) {
    const fields = {
        postcode: { value: postcode, addEventListener: (_, typed) => (fields.postcode.typed = typed) },
        address_group: { hidden: !postcode },
        address_city_group: { hidden: !postcode || /^[0-9]{4}$/.test(postcode) },
        address: { value: text },
        address_city: { value: town },
    };
    vm.runInNewContext(source, { window: {}, document: { getElementById: id => fields[id] } });
    return {
        type(typed) {
            fields.postcode.value = typed;
            fields.postcode.typed();
            return {
                address: fields.address_group.hidden ? null : fields.address.value,
                town: fields.address_city_group.hidden ? null : fields.address_city.value,
            };
        },
    };
}

// The Shard and the Empire State Building: public landmarks, where no one lives.
const SHARD = { street: "London Bridge Street", house_number: "32", city: "London" };

test("outside Norway the house number is the first word or the last, and the town is the one typed", () => {
    assert.deepEqual(address("SE1 9SG", " 32  London Bridge Street ", " London "), SHARD);
    assert.deepEqual(address("SE1 9SG", "London Bridge Street 32", "London"), SHARD);
    assert.deepEqual(address("10118", "350 5th Avenue", "New York"), {
        street: "5th Avenue",
        house_number: "350",
        city: "New York",
    });
    assert.deepEqual(address("SW1A 1AA", "12B Queen's Row", "London").house_number, "12B");
    assert.deepEqual(address("11354", "156-02 Northern Boulevard", "Flushing").house_number, "156-02");
});

test("an address with no house number is sent as typed, for the server to refuse", () => {
    assert.deepEqual(address("SE1 9SG", "Rose Cottage", "London"), {
        street: "Rose Cottage",
        house_number: "",
        city: "London",
    });
    assert.deepEqual(address("SE1 9SG", "32", "London"), { street: "32", house_number: "", city: "London" });
});

test("outside Norway an address waits for its town, and none typed is none", () => {
    assert.equal(address("SE1 9SG", "32 London Bridge Street", " "), undefined);
    assert.equal(address("SE1 9SG", " ", "London"), null);
    assert.equal(address("0150", "", ""), null);
});

test("in Norway the street comes first, the town is Kartverket's, and the address saved is sent as it is", () => {
    assert.deepEqual(address("0150", " Thorvald Meyers  gate 12 B ", "Oslo"), {
        street: "Thorvald Meyers gate",
        house_number: "12B",
        city: "",
    });
    assert.deepEqual(address("0150", "Dronning Eufemias gate", ""), {
        street: "Dronning Eufemias gate",
        house_number: "",
        city: "",
    });
    const saved = { street: "Dronning Eufemias gate", house_number: "1", city: "Oslo" };
    assert.deepEqual(address("0150", "Dronning Eufemias gate 1", "", saved), saved);
});

test("the address shows for any postcode, its town only outside Norway, and a new postcode empties both", () => {
    const saved = page("SE1 9SG", "32 London Bridge Street", "London");
    assert.deepEqual(saved.type("SE1 9SG"), { address: "32 London Bridge Street", town: "London" });
    assert.deepEqual(saved.type("0150"), { address: "", town: null });
    assert.deepEqual(saved.type("10118"), { address: "", town: "" });
    assert.deepEqual(saved.type(" "), { address: null, town: null });

    assert.deepEqual(page("", "", "").type("SW1A 1AA"), { address: "", town: "" });
    assert.deepEqual(page("0150", "Dronning Eufemias gate 1", "Oslo").type("0150"), {
        address: "Dronning Eufemias gate 1",
        town: null,
    });
});
