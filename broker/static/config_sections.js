// A touchscreen's page saves each setting as it changes, a section at a time, as the tablet does: PUT
// /api/devices/config/<section>?device_id=<id> with the section whole and If-Match of the config's version. A save
// shows "Saved"; a refused one says why in its section; a stale version (409, saved elsewhere since) reloads the page.
// Saves go one at a time, each with the version the last one answered, and a section's quick changes (tapping through
// the choices) wait half a second and send only the last. A typed field saves once it's left.
(() => {
    "use strict";

    const form = document.getElementById("settingsForm");
    const configUrl = form.dataset.configUrl;
    const deviceId = form.dataset.deviceId;
    let version = form.dataset.version;
    // The config as last saved (ConfigResponse), which a section's value starts from.
    let config = JSON.parse(document.getElementById("deviceConfig").textContent);

    // The section each field saves, and the section's whole value from the page.
    const SECTIONS = {
        clock_format: () => ["clock_format", checked("clock_format")],
        language: () => ["language", checked("language")],
        theme: () => ["style", style()],
        theme_colour: () => ["style", style()],
        theme_dynamic: () => ["style", style()],
        screen_sleep_minutes: display,
        screen_brightness: display,
        quiet_hours_on: display,
        quiet_hours_start: display,
        quiet_hours_end: display,
        lyrics_size: lyrics,
        lyrics_align: lyrics,
        holidays_days_ahead: () => ["holidays", { days_ahead: Number(checked("holidays_days_ahead")) }],
        lights_home_assistant_url: lights,
        lights_entity_id: lights,
        lights_name: lights,
        bikes_enabled: bikes,
        bikes_latitude: bikes,
        bikes_longitude: bikes,
        postcode: noticeBoard,
        address: noticeBoard,
        address_city: noticeBoard,
        parcels_enabled: parcels,
        parcels_days_ahead: parcels,
        parcels_kept_hours: parcels,
        stops_order: () => ["arrivals", { ...config.arrivals, stops: stops() }],
        podcasts_enabled: podcasts,
        podcasts_pinned: podcasts,
        weather_location: weather,
        weather_place_id: weather,
    };

    function checked(name) {
        return form.querySelector(`input[name="${name}"]:checked`)?.value;
    }

    function style() {
        // The contract names the skin `skin` or, from countdown-api's theme change, `theme`: keep whichever it has.
        const key = "theme" in config.style ? "theme" : "skin";
        return {
            ...config.style,
            [key]: checked("theme"),
            colour: checked("theme_colour"),
            dynamic: checked("theme_dynamic") === "on",
        };
    }

    function display() {
        const value = { ...config.display, sleep_minutes: Number(checked("screen_sleep_minutes")) };
        // Only the page of a touchscreen that can set its brightness has the slider: another keeps what's saved.
        const brightness = form.elements.screen_brightness;
        if (brightness) value.brightness = Number(brightness.value);
        value.quiet_hours = {
            on: checked("quiet_hours_on") === "on",
            start: Number(form.elements.quiet_hours_start.value),
            end: Number(form.elements.quiet_hours_end.value),
        };
        return ["display", value];
    }

    // The postcode and the household address typed (notice_board.js, which makes the address from its two fields), or
    // nothing to save while an address outside Norway waits for its town.
    function noticeBoard() {
        const postcode = form.elements.postcode.value.trim();
        const address = window.noticeBoardAddress(
            postcode,
            form.elements.address.value,
            form.elements.address_city.value,
            config.notice_board.address,
        );
        if (address === undefined) return null;
        return ["notice_board", { ...config.notice_board, postcode, address }];
    }

    function lyrics() {
        return ["lyrics", { size: checked("lyrics_size"), align: checked("lyrics_align") }];
    }

    // The Home Assistant address and the lights listed (touchscreen_lights.js, which says what's wrong with them), or
    // null with neither: no light controls.
    function lights() {
        const rows = [...document.querySelectorAll("#lightsList .light-card")].map(card => ({
            entityId: card.querySelector('[name="lights_entity_id"]').value,
            name: card.querySelector('[name="lights_name"]').value,
        }));
        return ["lights", window.lightsSection(form.elements.lights_home_assistant_url.value, rows)];
    }

    // The switch and the home position (touchscreen_bikes.js, which says what's wrong with the position).
    function bikes() {
        return [
            "bikes",
            window.bikesSection(
                form.elements.bikes_enabled.checked,
                form.elements.bikes_latitude.value,
                form.elements.bikes_longitude.value,
            ),
        ];
    }

    function parcels() {
        const daysAhead = checked("parcels_days_ahead");
        return [
            "parcels",
            {
                ...config.parcels,
                enabled: form.elements.parcels_enabled.checked,
                days_ahead: daysAhead ? Number(daysAhead) : null,
                kept_hours: Number(checked("parcels_kept_hours")),
            },
        ];
    }

    function podcasts() {
        const pinned = form.elements.podcasts_pinned.value;
        return [
            "podcasts",
            { enabled: form.elements.podcasts_enabled.checked, pinned: pinned ? pinned.split(",") : [] },
        ];
    }

    function stops() {
        return [...document.querySelectorAll("#stopsList .stop-card")].map(card => ({
            source: card.dataset.source || (card.dataset.id.startsWith("NSR:") ? "entur" : "tfl"),
            id: card.dataset.id,
        }));
    }

    // A place is saved only once picked (its search result's value), or cleared by emptying the box.
    let pickedPlace = null;
    document.addEventListener("place-picked", e => {
        pickedPlace = e.detail.value;
    });
    function weather() {
        const typed = form.elements.weather_location.value.trim();
        if (!typed) return ["weather", { location: "", key: null }];
        if (form.elements.weather_place_id.value && pickedPlace) return ["weather", pickedPlace];
        return null;
    }

    const errorOf = section => {
        let error = section.querySelector(":scope > .section-error");
        if (!error) {
            error = document.createElement("p");
            error.className = "section-error";
            error.setAttribute("role", "alert");
            section.querySelector(".card-header").after(error);
        }
        return error;
    };

    function saved() {
        document.querySelector(".toast")?.remove();
        const toast = document.createElement("div");
        toast.className = "toast";
        toast.setAttribute("role", "status");
        toast.textContent = "Saved";
        document.body.append(toast);
        setTimeout(() => toast.remove(), 2700);
    }

    // One save at a time, so each sends the version the one before it answered.
    let queue = Promise.resolve();
    const pending = new Map();

    function schedule(target, delay) {
        const section = target.closest("section");
        clearTimeout(pending.get(section));
        pending.set(
            section,
            setTimeout(() => {
                pending.delete(section);
                queue = queue.then(() => save(target, section));
            }, delay),
        );
    }

    async function save(target, section) {
        const error = errorOf(section);
        try {
            const picked = SECTIONS[target.name]();
            // Nothing to save: a place typed but not picked, or the section as it's saved (a section the config
            // doesn't have yet is none, null).
            if (!picked || JSON.stringify(picked[1]) === JSON.stringify(config[picked[0]] ?? null)) {
                if (picked) error.textContent = "";
                return;
            }
            await saveSection(...picked);
            error.textContent = "";
            saved();
        } catch (failure) {
            if (failure.stale) {
                sessionStorage.setItem("countdown-stale", "1");
                window.location.reload();
                return;
            }
            error.textContent = failure.message;
        }
    }

    async function saveSection(name, value) {
        const response = await fetch(
            `${configUrl}/${encodeURIComponent(name)}?device_id=${encodeURIComponent(deviceId)}`,
            {
                method: "PUT",
                headers: { "Content-Type": "application/json", "If-Match": version },
                body: JSON.stringify(value),
            },
        );
        if (response.status === 409) throw Object.assign(new Error(), { stale: true });
        const body = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(sentence(body.error) || "Couldn't save. Try again.");
        version = response.headers.get("ETag");
        config = body;
    }

    // The API's errors are lower-case clauses: make one a sentence.
    function sentence(text) {
        return text ? `${text[0].toUpperCase()}${text.slice(1)}.` : "";
    }

    form.addEventListener("submit", e => e.preventDefault());
    // A slider says what it's at while it's dragged; it saves once let go (its change).
    form.addEventListener("input", e => {
        if (e.target.type !== "range") return;
        form.querySelector(`output[for="${e.target.id}"]`).textContent = `${e.target.value}%`;
    });
    form.addEventListener("change", e => {
        if (e.target.name in SECTIONS) schedule(e.target, 500);
    });

    try {
        if (sessionStorage.getItem("countdown-stale")) {
            sessionStorage.removeItem("countdown-stale");
            const notice = document.createElement("div");
            notice.className = "error-banner";
            notice.setAttribute("role", "status");
            notice.textContent =
                "This screen's settings were changed elsewhere, so the page shows them now. Make your change again.";
            form.before(notice);
        }
    } catch {}
})();
