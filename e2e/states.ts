// Every state of the broker's own pages in a touchscreen's setup on its owner's phone (the pairing page, the wait for
// its phone wizard, Spotify's answer, a Soloist key it already has and the end), and how a test gets a page there. The
// wizard's own pages are the-max-mix's, and tested there.
// The layout and accessibility tests each run over all of them, so a new state is one entry here.
import { randomUUID } from "node:crypto";
import type { BrowserContext, Page } from "@playwright/test";
import { expect, type Touchscreen } from "./wizard";

/** Open a state in a test's page, and wait until the page is whole: its stylesheets in, its pictures drawn. */
export async function openState(state: State, opening: Opening): Promise<void> {
    await state.open(opening);
    await opening.page.waitForLoadState("load");
}

/** What a state's `open` has to work with: the test's page, and a touchscreen that has registered and no more. */
export type Opening = {
    page: Page;
    context: BrowserContext;
    touchscreen: Touchscreen;
    baseURL: string;
};

export type State = {
    name: string;
    /** Take the page to the state. */
    open: (opening: Opening) => Promise<unknown>;
    /** The page's main button should be in view without scrolling, whatever the phone. */
    fits?: boolean;
};

/** Have Spotify (the server's stand-in for it) refuse the sign-in. */
// The releases the server has a phone wizard for, and how each one's fetch goes (scripts/e2e_server.py: WIZARDS).
export const WIZARD = { there: "v1.0.0", never: "v1.0.1", secondTry: "v1.0.2", noSuchRelease: "v9.9.9" };

export async function spotifyDeclines({ context, baseURL }: Pick<Opening, "context" | "baseURL">): Promise<void> {
    await context.addCookies([{ name: "e2e_spotify", value: "declines", url: baseURL }]);
}

export const STATES: State[] = [
    // --- the pairing page its QR code opens (touchscreen_pair.html) ---
    {
        name: "pair-connecting",
        fits: true,
        open: async ({ page, touchscreen }) => {
            // The answer never comes.
            await page.route("**/pair/token", () => {});
            await page.goto(touchscreen.pairingUrl);
            await expect(page.getByText("Connecting to your device…")).toBeVisible();
        },
    },
    {
        name: "pair-someone-elses",
        open: async ({ page, touchscreen }) => {
            await touchscreen.pair(`someone-else-${randomUUID()}`);
            await page.goto(touchscreen.pairingUrl);
            await expect(page.getByText("already belongs to another account")).toBeVisible();
        },
    },
    {
        name: "pair-registered-already",
        fits: true,
        open: async ({ page, touchscreen }) => {
            // The same Pi, set up again: it has a new secret.
            const again = await touchscreen.registerAgain();
            await touchscreen.pair();
            await page.goto(again.pairingUrl);
            await expect(page.getByRole("button", { name: "Replace" })).toBeVisible();
        },
    },

    // --- the wait for its phone wizard (touchscreen_wizard.html) ---
    {
        name: "wizard-wait",
        fits: true,
        open: async ({ page, touchscreen }) => {
            await touchscreen.pair(undefined, WIZARD.never);
            await page.goto(touchscreen.setupUrl);
            await expect(page.getByRole("status")).toHaveText("One moment…");
        },
    },
    {
        name: "wizard-failed",
        fits: true,
        open: async ({ page, touchscreen }) => {
            await touchscreen.pair(undefined, WIZARD.noSuchRelease);
            await page.goto(touchscreen.setupUrl);
            await expect(page.getByRole("button", { name: "Try again" })).toBeVisible();
        },
    },
    {
        name: "wizard-update",
        fits: true,
        open: async ({ page, touchscreen }) => {
            await touchscreen.pair();
            await page.goto(touchscreen.setupUrl);
            await expect(page.getByText("Your touchscreen needs an update.")).toBeVisible();
        },
    },

    // --- Spotify's answer (spotify_sign_in.html) ---
    { name: "spotify-code-expired", fits: true, open: ({ page }) => page.goto("/spotify/sign-in?id=not-a-sign-in") },
    {
        name: "spotify-declined-during-setup",
        fits: true,
        open: async opening => {
            await spotifyDeclines(opening);
            await opening.touchscreen.pair();
            const { url } = await (await opening.touchscreen.wizardApi("spotify")).json();
            await opening.page.goto(url);
            await expect(opening.page.getByRole("link", { name: "Try again" })).toBeVisible();
        },
    },
    {
        name: "spotify-signed-in",
        fits: true,
        open: async ({ page, touchscreen }) => {
            await touchscreen.reach("done");
            await page.goto(await touchscreen.spotifySignIn());
            await expect(page.getByText("You're signed in on the touchscreen.")).toBeVisible();
        },
    },

    // --- a Soloist key it already has (soloist_key_saved.html) ---
    {
        name: "soloist-key-saved",
        fits: true,
        open: async ({ page, touchscreen }) => {
            // After its setup, which saved its key: the code it shows for a key finds it has one.
            await touchscreen.reach("done");
            await page.goto(touchscreen.soloistKeyUrl);
            await expect(page.getByText("Your touchscreen already has its key.")).toBeVisible();
        },
    },

    // --- the end ---
    { name: "ready", fits: true, open: ({ page }) => page.goto("/pair/done") },
];
