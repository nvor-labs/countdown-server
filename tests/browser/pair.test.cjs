const { afterEach, beforeEach, mock, test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../../broker/static/pair.js"), "utf8");
const TOKEN = "ab".repeat(32);
const OTHER_TOKEN = "cd".repeat(32);
const NOT_ONLINE = "Your device hasn't come online yet. You can enter the code on its screen instead.";
const UNREACHABLE = "Couldn't reach the server. You can enter the code on your device's screen instead.";

// The script's clock: its retries and its giving up are by setTimeout and Date.now.
beforeEach(() => mock.timers.enable({ apis: ["setTimeout", "Date"], now: 0 }));
afterEach(() => mock.timers.reset());

// What the server says to a token, and a server that can't be reached or never answers.
const answer = (status, body) => Promise.resolve({ status, json: async () => body });
const unreachable = () => Promise.reject(new TypeError("Failed to fetch"));
const silent = () => new Promise(() => {});

// Everything the script has asked so far is answered, and the answers taken.
const settled = () => new Promise(resolve => setImmediate(resolve));

// Time passes, each retry made when it is due and its answer taken before the next.
async function pass(ms) {
    for (let passed = 0; passed < ms; passed += 500) {
        mock.timers.tick(500);
        await settled();
    }
}

// The pairing page as its link opened it: the link's fragment and query, the token and code the server put in the
// script's tag from that query, and what the server answers each time it is asked.
async function page({ hash = "", search = "", token = "", code = "", server = silent } = {}) {
    const classes = new Set();
    const waiting = { hidden: true, classes, classList: { add: name => classes.add(name) } };
    const codeCard = { hidden: false };
    const note = { textContent: "This takes a few seconds while it comes online." };
    const form = { submitted: 0, submit: () => (form.submitted += 1) };
    const version = { value: "" };
    const replace = { hidden: true };
    const replaceNote = { textContent: "" };
    const replaceButton = { addEventListener: (_event, pressed) => (replaceButton.press = pressed) };
    const elements = {
        waiting,
        "waiting-note": note,
        "code-card": codeCard,
        "code-form": form,
        "code-version": version,
        replace,
        "replace-note": replaceNote,
        "replace-button": replaceButton,
    };
    const location = { hash, search, replaced: null, replace: url => (location.replaced = url) };
    const asked = [];
    vm.runInNewContext(source, {
        document: {
            currentScript: { dataset: { token, code, pairUrl: "/pair/token", settingsUrl: "/device" } },
            getElementById: id => elements[id],
        },
        location,
        fetch: (url, options) => {
            asked.push({ url, ...options });
            return server(asked.length);
        },
        URLSearchParams,
        setTimeout,
        Date,
    });
    await settled();
    return { waiting, codeCard, note, form, version, location, asked, replace, replaceNote, replaceButton };
}

test("the token in the link's fragment is used before the one in its query", async () => {
    const { asked } = await page({ hash: `#${TOKEN}`, token: OTHER_TOKEN });

    assert.equal(asked.length, 1);
    assert.equal(asked[0].url, "/pair/token");
    assert.equal(asked[0].method, "POST");
    assert.equal(asked[0].headers["Content-Type"], "application/json");
    assert.equal(asked[0].body, JSON.stringify({ token: TOKEN }));
});

test("the token in the query is used when the fragment has none", async () => {
    const { asked } = await page({ token: TOKEN });

    assert.equal(asked[0].body, JSON.stringify({ token: TOKEN }));
});

test("while it asks, the page shows the wait and not the code's form", async () => {
    const { waiting, codeCard, form } = await page({ hash: `#${TOKEN}` });

    assert.equal(waiting.hidden, false);
    assert.equal(waiting.classes.has("stopped"), false);
    assert.equal(codeCard.hidden, true);
    assert.equal(form.submitted, 0);
});

test("the version the link says is sent with the token and filled into the code's form", async () => {
    const { asked, version } = await page({ hash: `#${TOKEN}`, search: "?v=v2.54.0-beta%2B5e8c0aa" });

    assert.equal(asked[0].body, JSON.stringify({ token: TOKEN, version: "v2.54.0-beta+5e8c0aa" }));
    assert.equal(version.value, "v2.54.0-beta+5e8c0aa");
});

test("a link that says no version sends the token alone", async () => {
    const { asked, version } = await page({ search: `?t=${TOKEN}`, token: TOKEN });

    assert.equal(asked[0].body, `{"token":"${TOKEN}"}`);
    assert.equal(version.value, "");
});

test("a paired touchscreen goes on to its own setup, by the id the server paired", async () => {
    const paired = { status: "paired", type: "touchscreen", device_id: "touch screen/1" };
    const { location, waiting } = await page({ hash: `#${TOKEN}`, server: () => answer(200, paired) });

    assert.equal(location.replaced, "/device/touch%20screen%2F1/setup");
    assert.equal(waiting.classes.has("stopped"), false);
});

test("a paired screen of another type goes on to its settings", async () => {
    const paired = { status: "paired", type: "epaper", device_id: "screen-1" };
    const { location } = await page({ hash: `#${TOKEN}`, server: () => answer(200, paired) });

    assert.equal(location.replaced, "/device");
});

test("a device that is someone else's stops the wait, says so and offers the code", async () => {
    const { asked, waiting, note, codeCard, location } = await page({
        hash: `#${TOKEN}`,
        server: () => answer(409, { status: "taken" }),
    });

    assert.equal(waiting.classes.has("stopped"), true);
    assert.equal(note.textContent, "This device already belongs to another account.");
    assert.equal(codeCard.hidden, false);
    // And that was its answer: it isn't asked again.
    await pass(10_000);
    assert.equal(asked.length, 1);
    assert.equal(location.replaced, null);
});

test("a device that hasn't registered yet is asked about again every two seconds", async () => {
    const { asked, codeCard } = await page({ hash: `#${TOKEN}`, server: () => answer(202, { status: "waiting" }) });
    assert.equal(asked.length, 1);

    await pass(1_500);
    assert.equal(asked.length, 1);
    await pass(500);
    assert.equal(asked.length, 2);
    await pass(2_000);
    assert.equal(asked.length, 3);

    assert.deepEqual(new Set(asked.map(question => question.body)), new Set([JSON.stringify({ token: TOKEN })]));
    assert.equal(codeCard.hidden, true);
});

test("a device that registers while the page waits is paired by the next question", async () => {
    const paired = { status: "paired", type: "epaper", device_id: "screen-1" };
    const { location } = await page({
        hash: `#${TOKEN}`,
        server: question => (question < 4 ? answer(202, { status: "waiting" }) : answer(200, paired)),
    });
    assert.equal(location.replaced, null);

    await pass(6_000);

    assert.equal(location.replaced, "/device");
});

test("a device that never comes online is given up on after a minute and a half, and the code offered", async () => {
    const { asked, waiting, note, codeCard } = await page({
        hash: `#${TOKEN}`,
        server: () => answer(202, { status: "waiting" }),
    });

    await pass(88_000);
    assert.equal(waiting.classes.has("stopped"), false);
    assert.equal(codeCard.hidden, true);

    await pass(2_000);
    assert.equal(waiting.classes.has("stopped"), true);
    assert.equal(note.textContent, NOT_ONLINE);
    assert.equal(codeCard.hidden, false);

    // Given up: no more questions.
    const questions = asked.length;
    await pass(10_000);
    assert.equal(asked.length, questions);
});

test("a server that can't be reached is tried again every two seconds", async () => {
    const { asked, waiting, codeCard } = await page({ hash: `#${TOKEN}`, server: unreachable });
    assert.equal(asked.length, 1);

    await pass(2_000);
    assert.equal(asked.length, 2);
    await pass(2_000);
    assert.equal(asked.length, 3);

    assert.equal(waiting.classes.has("stopped"), false);
    assert.equal(codeCard.hidden, true);
});

test("a server that stays out of reach for a minute and a half is given up on, and the code offered", async () => {
    const { asked, waiting, note, codeCard } = await page({ hash: `#${TOKEN}`, server: unreachable });

    await pass(88_000);
    assert.equal(waiting.classes.has("stopped"), false);
    assert.equal(codeCard.hidden, true);

    await pass(2_000);
    assert.equal(waiting.classes.has("stopped"), true);
    assert.equal(note.textContent, UNREACHABLE);
    assert.equal(codeCard.hidden, false);

    const questions = asked.length;
    await pass(10_000);
    assert.equal(asked.length, questions);
});

test("once the server is reached again the phone goes on", async () => {
    const paired = { status: "paired", type: "touchscreen", device_id: "touchscreen-1" };
    const { location, waiting } = await page({
        hash: `#${TOKEN}`,
        server: question => (question < 6 ? unreachable() : answer(200, paired)),
    });

    await pass(8_000);
    assert.equal(location.replaced, null);
    await pass(2_000);

    assert.equal(location.replaced, "/device/touchscreen-1/setup");
    assert.equal(waiting.classes.has("stopped"), false);
});

test("an answer that is none of these gives up at once, and offers the code", async () => {
    const { asked, note, codeCard } = await page({
        hash: `#${TOKEN}`,
        server: () => answer(400, { status: "invalid" }),
    });

    assert.equal(note.textContent, NOT_ONLINE);
    assert.equal(codeCard.hidden, false);
    await pass(10_000);
    assert.equal(asked.length, 1);
});

test("a link with a code and no token sends the code's form without a tap", async () => {
    for (const token of ["", "not-a-token", "AB".repeat(32)]) {
        const { asked, form, waiting, codeCard } = await page({ code: "ABC234", token });

        assert.equal(form.submitted, 1);
        assert.equal(asked.length, 0);
        assert.equal(waiting.hidden, true);
        assert.equal(codeCard.hidden, false);
    }
});

test("a link with a token and a code pairs by the token", async () => {
    const { asked, form } = await page({ code: "ABC234", token: TOKEN });

    assert.equal(asked.length, 1);
    assert.equal(form.submitted, 0);
});

test("a link with neither leaves the page as it is, for a code to be typed", async () => {
    for (const token of ["", "not-a-token"]) {
        const { asked, form, waiting, codeCard, note } = await page({ token });
        await pass(10_000);

        assert.equal(asked.length, 0);
        assert.equal(form.submitted, 0);
        assert.equal(waiting.hidden, true);
        assert.equal(codeCard.hidden, false);
        assert.equal(note.textContent, "This takes a few seconds while it comes online.");
    }
});

const REGISTERED = { status: "registered", name: "Kitchen" };

test("a device that is registered already stops the page at a warning that names it", async () => {
    const { asked, waiting, codeCard, replace, replaceNote, location } = await page({
        hash: `#${TOKEN}`,
        server: () => answer(409, REGISTERED),
    });

    assert.equal(replace.hidden, false);
    assert.match(replaceNote.textContent, /Kitchen/);
    assert.equal(waiting.hidden, true);
    assert.equal(codeCard.hidden, true);
    // Nothing goes on by itself: closing the page leaves the registration as it was.
    await pass(100_000);
    assert.equal(asked.length, 1);
    assert.equal(location.replaced, null);
});

test("Replace pairs the device in its earlier registration's place, however long the warning was up", async () => {
    const paired = { status: "paired", type: "touchscreen", device_id: "touchscreen-1" };
    const { asked, waiting, replace, replaceButton, location } = await page({
        hash: `#${TOKEN}`,
        search: "?v=v2.54.0",
        server: question => {
            if (question === 1) return answer(409, REGISTERED);
            return question === 2 ? unreachable() : answer(200, paired);
        },
    });
    await pass(100_000);

    replaceButton.press();
    await settled();
    assert.equal(replace.hidden, true);
    assert.equal(waiting.hidden, false);
    assert.equal(asked[1].body, JSON.stringify({ token: TOKEN, version: "v2.54.0", replace: true }));

    // A server that is out of reach for a moment is asked again, to replace it still.
    await pass(2_000);
    assert.equal(asked[2].body, asked[1].body);
    assert.equal(location.replaced, "/device/touchscreen-1/setup");
});

// A touchscreen that is this person's already, and still picking up its OAuth client: the server says so with a 202.
const WAITING_NOTE = "This takes a few seconds while it comes online.";
const CANT_FINISH = "We can't finish connecting your device right now. We'll keep trying: leave this page open.";
const FINISHING = { status: "finishing" };
const FAILING = { status: "failing" };

test("a touchscreen that is finishing its side is asked about again, with nothing said to be wrong", async () => {
    const { asked, waiting, note, codeCard, location } = await page({
        hash: `#${TOKEN}`,
        server: () => answer(202, FINISHING),
    });

    await pass(4_000);

    assert.equal(asked.length, 3);
    assert.equal(note.textContent, WAITING_NOTE);
    assert.equal(waiting.hidden, false);
    assert.equal(waiting.classes.has("stopped"), false);
    assert.equal(codeCard.hidden, true);
    assert.equal(location.replaced, null);
});

test("it isn't given up on while the server says it is finishing: it is theirs, and has come online", async () => {
    const { asked, waiting, note, codeCard } = await page({ hash: `#${TOKEN}`, server: () => answer(202, FINISHING) });

    await pass(200_000);

    assert.equal(asked.length, 101);
    assert.equal(waiting.classes.has("stopped"), false);
    assert.equal(note.textContent, WAITING_NOTE);
    assert.equal(codeCard.hidden, true);
});

test("once its side is finished the phone goes on to its setup", async () => {
    const paired = { status: "paired", type: "touchscreen", device_id: "touchscreen-1" };
    const { location } = await page({
        hash: `#${TOKEN}`,
        server: question => (question < 3 ? answer(202, FINISHING) : answer(200, paired)),
    });
    assert.equal(location.replaced, null);

    await pass(4_000);

    assert.equal(location.replaced, "/device/touchscreen-1/setup");
});

test("a server that can't finish its side says so on the page, and is asked again all the same", async () => {
    const { asked, waiting, note, codeCard, location } = await page({
        hash: `#${TOKEN}`,
        server: () => answer(202, FAILING),
    });

    assert.equal(note.textContent, CANT_FINISH);
    // Still the wait, not the code's form: there is no code to type that would help.
    assert.equal(waiting.hidden, false);
    assert.equal(waiting.classes.has("stopped"), false);
    assert.equal(codeCard.hidden, true);

    await pass(200_000);
    assert.equal(asked.length, 101);
    assert.equal(note.textContent, CANT_FINISH);
    assert.equal(waiting.classes.has("stopped"), false);
    assert.equal(location.replaced, null);
});

test("once the server can finish its side again the page stops saying it can't, and goes on when it has", async () => {
    const paired = { status: "paired", type: "touchscreen", device_id: "touchscreen-1" };
    const { note, location } = await page({
        hash: `#${TOKEN}`,
        server: question => {
            if (question < 3) return answer(202, FAILING);
            return question < 5 ? answer(202, FINISHING) : answer(200, paired);
        },
    });
    await pass(2_000);
    assert.equal(note.textContent, CANT_FINISH);

    await pass(2_000);
    assert.equal(note.textContent, WAITING_NOTE);
    assert.equal(location.replaced, null);

    await pass(4_000);
    assert.equal(location.replaced, "/device/touchscreen-1/setup");
});

test("a device that then turns out not to have come online is given up on from when the page opened", async () => {
    const { waiting, note, codeCard } = await page({
        hash: `#${TOKEN}`,
        server: () => answer(202, { status: "waiting" }),
    });

    await pass(90_000);

    assert.equal(waiting.classes.has("stopped"), true);
    assert.equal(note.textContent, NOT_ONLINE);
    assert.equal(codeCard.hidden, false);
});

test("a 202 that says nothing is a device that hasn't come online", async () => {
    const { asked, note, codeCard } = await page({
        hash: `#${TOKEN}`,
        server: () => Promise.resolve({ status: 202, json: () => Promise.reject(new SyntaxError("not JSON")) }),
    });

    await pass(2_000);
    assert.equal(asked.length, 2);
    assert.equal(note.textContent, WAITING_NOTE);

    await pass(88_000);
    assert.equal(note.textContent, NOT_ONLINE);
    assert.equal(codeCard.hidden, false);
});
