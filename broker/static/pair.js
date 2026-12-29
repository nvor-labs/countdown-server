// What the pairing page does with a token or a code from its link: pair.html, and touchscreen_pair.html for a
// touchscreen's token. Its tag (templates/_pair_script.html) says what the link's query had and where to ask and to go
// on to. It needs #waiting, #waiting-note, #code-card, #code-form, #code-version, #replace, #replace-note and
// #replace-button.
//
// A device that has just finished WiFi setup sends its owner here with a pairing token, normally in the fragment,
// which browsers never send to a server. The device may not have registered yet, so keep asking until it has; if it
// doesn't, the code's form still works. A link may carry the code the device shows instead (?code=, filled into the
// form by the page), which is sent as if typed.
//
// The same device may be registered to this person already, from before it was reset: then the page says so (#replace)
// and goes on only when they press its button. Closing the page leaves the earlier registration as it was.
//
// A touchscreen may be this person's already and still not done: it is picking up its own sign-in to the server (its
// OAuth client), and its setup and this phone's start only once it has (a 202 that says "finishing"). The page goes on
// asking for as long as the server says so, as the touchscreen does. If the server can't make that sign-in ("failing"),
// the page says so and keeps asking: the touchscreen keeps trying too.
(() => {
    "use strict";

    const { token: queryToken, code, pairUrl, settingsUrl } = document.currentScript.dataset;
    const token = location.hash.slice(1) || queryToken;
    const GIVE_UP_AFTER_MS = 90000;
    const RETRY_MS = 2000;
    const NOT_ONLINE = "Your device hasn't come online yet. You can enter the code on its screen instead.";
    // The version a touchscreen's link says it runs (?v=<tag>+<commit>), which says which phone wizard is its own.
    // Sent with the token, and with a typed code; the server takes only a release's tag from it.
    const version = new URLSearchParams(location.search).get("v") || "";
    document.getElementById("code-version").value = version;
    const isToken = /^[0-9a-f]{64}$/.test(token);
    if (code && !isToken) {
        document.getElementById("code-form").submit();
        return;
    }
    if (!isToken) return;

    const waiting = document.getElementById("waiting");
    const codeCard = document.getElementById("code-card");
    const note = document.getElementById("waiting-note");
    // What the wait says while nothing is wrong, as the page has it.
    const waitingNote = note.textContent;
    const CANT_FINISH = "We can't finish connecting your device right now. We'll keep trying: leave this page open.";
    const replaceCard = document.getElementById("replace");
    let started = Date.now();
    let replace = false;
    waiting.hidden = false;
    codeCard.hidden = true;

    const fail = message => {
        waiting.classList.add("stopped");
        note.textContent = message;
        codeCard.hidden = false;
    };
    const warn = name => {
        document.getElementById("replace-note").textContent =
            `It's registered as “${name}”. Replacing it removes that registration and its settings. ` +
            "To keep it, close this page.";
        waiting.hidden = true;
        replaceCard.hidden = false;
    };
    const attempt = () => {
        fetch(pairUrl, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ token, ...(version && { version }), ...(replace && { replace }) }),
        })
            .then(response => {
                if (response.status === 200) {
                    // A touchscreen goes on to its phone wizard, for the rest of its own setup on this phone
                    // (Spotify, the Soloist key and what follows); an e-paper screen goes on to its settings.
                    return response.json().then(body => {
                        location.replace(
                            body.type === "touchscreen"
                                ? `${settingsUrl}/${encodeURIComponent(body.device_id)}/setup`
                                : settingsUrl,
                        );
                    });
                } else if (response.status === 409) {
                    return response.json().then(body => {
                        if (body.status === "registered") warn(body.name);
                        else fail("This device already belongs to another account.");
                    });
                } else if (response.status === 202) {
                    return response
                        .json()
                        .catch(() => ({}))
                        .then(body => {
                            // This person's already, and finishing its side: not a device that hasn't come online,
                            // so it isn't given up on while the server says it is still at it.
                            const finishing = body.status === "finishing" || body.status === "failing";
                            note.textContent = body.status === "failing" ? CANT_FINISH : waitingNote;
                            if (finishing || Date.now() - started < GIVE_UP_AFTER_MS) {
                                setTimeout(attempt, RETRY_MS);
                            } else {
                                fail(NOT_ONLINE);
                            }
                        });
                } else {
                    fail(NOT_ONLINE);
                }
            })
            .catch(() => {
                if (Date.now() - started < GIVE_UP_AFTER_MS) {
                    setTimeout(attempt, RETRY_MS);
                } else {
                    fail("Couldn't reach the server. You can enter the code on your device's screen instead.");
                }
            });
    };
    document.getElementById("replace-button").addEventListener("click", () => {
        replace = true;
        started = Date.now();
        replaceCard.hidden = true;
        waiting.hidden = false;
        attempt();
    });
    attempt();
})();
