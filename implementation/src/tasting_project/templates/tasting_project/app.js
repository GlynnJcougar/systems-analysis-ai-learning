(() => {
    "use strict";
    const config = JSON.parse(document.getElementById("browser-config").textContent);
    const byId = (id) => document.getElementById(id);
    const status = (message) => { byId("status").textContent = message; };
    const show = (id, visible) => { byId(id).hidden = !visible; };
    const text = (tag, value) => {
        const node = document.createElement(tag);
        node.textContent = value;
        return node;
    };
    const button = (label, action) => {
        const node = text("button", label);
        node.type = "button";
        node.addEventListener("click", run(action));
        return node;
    };
    function run(action) {
        return async (event) => {
            if (event) event.preventDefault();
            try { await action(event); }
            catch (error) { reportError(error); }
        };
    }

    let url;
    try { url = new URL(config.supabase_url); }
    catch (_) { status("Configure SUPABASE_URL and SUPABASE_PUBLISHABLE_KEY to sign in."); return; }
    if (!config.supabase_key || url.username || url.password ||
        (url.protocol !== "https:" &&
         !(url.protocol === "http:" && ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname)))) {
        status("Configure a secure Supabase URL and publishable key to sign in.");
        return;
    }
    if (!window.supabase) {
        status("The sign-in library could not be loaded. Check your internet connection.");
        return;
    }
    const mergeCallback = new URLSearchParams(location.search).get("merge") === "1";
    const auth = window.supabase.createClient(config.supabase_url, config.supabase_key, {
        auth: { flowType: "pkce", detectSessionInUrl: !mergeCallback }
    }).auth;
    const mergeStorageKey = `tasting-merge-${location.pathname}`;
    const pendingMergeKey = `tasting-pending-merge-${location.pathname}`;
    const mergeAuth = window.supabase.createClient(config.supabase_url, config.supabase_key, {
        auth: { flowType: "pkce", detectSessionInUrl: mergeCallback, storageKey: mergeStorageKey }
    }).auth;
    let person = null;
    let activeEvent = config.event_id;
    let poll = null;
    let qrObjectUrl = null;
    let retrying = false;
    let ratingWrites = Promise.resolve();
    let genericWrites = Promise.resolve();
    let eventSnapshot = null;
    const cookieName = location.protocol === "https:" ? "__Host-tasting_pending_ratings" : "tasting_pending_ratings";
    const warning = "Connection lost or timed out. Locally saved entries will attempt to update on reconnection, but might not be saved. Verify them once reconnected.";
    show("guest-start", config.event_id !== null);

    class NetworkFailure extends Error {
        constructor() { super("An internet connection is required. This request could not be saved locally or retried; verify your entries after reconnecting."); }
    }
    class PendingSaved extends Error {
        constructor() { super(`Saved locally. ${warning}`); }
    }
    function reportError(error) {
        let message = error.message || "The operation failed. Please try again.";
        if (error instanceof NetworkFailure && person) {
            try {
                if (readPending().some((entry) => entry.owner === person.id)) message += ` ${warning}`;
            } catch (storageError) {
                message += ` ${storageError.message}`;
            }
        }
        status(message);
    }

    function submissionPath(path) {
        return path === "/api/me/" || path === "/api/events/" ||
            /^\/api\/events\/[0-9]+\/(edit|beers|criteria)\/$/.test(path) ||
            /^\/api\/events\/[0-9]+\/beers\/[0-9]+\/actions\/edit\/$/.test(path) ||
            /^\/api\/events\/[0-9]+\/criteria\/[0-9]+\/(rename|weight)\/$/.test(path);
    }
    function submissionPrecondition(path) {
        const parts = path.match(/^\/api\/events\/([0-9]+)\/(?:beers\/([0-9]+)\/actions\/edit\/|criteria\/([0-9]+)\/(?:rename|weight)\/|(?:edit|beers|criteria)\/)$/);
        if (!parts) return null;
        if (!eventSnapshot || eventSnapshot.id !== Number(parts[1])) {
            throw new Error("Refresh the event before submitting this change.");
        }
        const expected = { event_id: eventSnapshot.id, event: eventSnapshot.scoring_generation };
        if (parts[2]) {
            const beer = eventSnapshot.beers.find((item) => item.id === Number(parts[2]));
            if (!beer) throw new Error("Refresh the event before editing this beer.");
            expected.beer_id = beer.id;
            expected.beer = beer.revision;
        }
        if (parts[3]) {
            const criterion = eventSnapshot.criteria.find((item) => item.id === Number(parts[3]));
            if (!criterion) throw new Error("Refresh the event before editing this criterion.");
            expected.criterion_id = criterion.id;
            expected.criterion = criterion.revision;
        }
        return expected;
    }
    function newSubmissionId() {
        const bytes = new Uint8Array(16);
        crypto.getRandomValues(bytes);
        return Array.from(bytes, (value) => value.toString(16).padStart(2, "0")).join("");
    }
    function replaceableSubmission(path) {
        return path === "/api/me/" || path.endsWith("/edit/") ||
            /\/criteria\/[0-9]+\/(rename|weight)\/$/.test(path);
    }
    function serializeGenericWrite(action) {
        const result = genericWrites.then(action);
        genericWrites = result.catch(() => {});
        return result;
    }
    async function request(path, method = "GET", data = null) {
        if (method !== "POST" || !person || !submissionPath(path)) {
            return sendRequest(path, method, data);
        }
        const owner = person.id;
        const entry = {
            kind: "submission", id: newSubmissionId(), owner, path, data,
            precondition: submissionPrecondition(path)
        };
        return serializeGenericWrite(async () => {
            try {
                const result = await sendRequest(path, method, data, entry.id, null, owner);
                if (replaceableSubmission(path)) {
                    writePending(readPending().filter((item) =>
                        !(item.kind === "submission" && item.owner === owner && item.path === path)));
                }
                return result;
            } catch (error) {
                if (!(error instanceof NetworkFailure)) throw error;
                let entries = readPending();
                if (replaceableSubmission(path)) {
                    entries = entries.filter((item) =>
                        !(item.kind === "submission" && item.owner === owner && item.path === path));
                }
                entries.push(entry);
                writePending(entries);
                throw new PendingSaved();
            }
        });
    }
    async function sendRequest(path, method = "GET", data = null, idempotencyKey = null, precondition = null, expectedOwner = null) {
        const { data: sessionData, error } = await auth.getSession();
        if (error || !sessionData.session) {
            if (!navigator.onLine || (error && error.name === "AuthRetryableFetchError")) {
                throw new NetworkFailure();
            }
            throw new Error("Please sign in again.");
        }
        const options = {
            method,
            headers: { "Authorization": `Bearer ${sessionData.session.access_token}` }
        };
        if (idempotencyKey) options.headers["Idempotency-Key"] = idempotencyKey;
        if (precondition) options.headers["X-Offline-Precondition"] = JSON.stringify(precondition);
        if (expectedOwner !== null) options.headers["X-Expected-Person"] = String(expectedOwner);
        if (data !== null) {
            options.headers["Content-Type"] = "application/json";
            options.body = JSON.stringify(data);
        }
        const controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 10000);
        options.signal = controller.signal;
        let response, result;
        try {
            response = await fetch(path, options);
            result = await response.json();
        }
        catch (error) {
            if (error.name === "AbortError" || error instanceof TypeError) throw new NetworkFailure();
            throw error;
        } finally { clearTimeout(timeout); }
        if (!response.ok) {
            const failure = new Error(result.error || (result.errors || []).join(" ") || "Request failed.");
            failure.status = response.status;
            failure.discard = result.discard === true;
            throw failure;
        }
        return result;
    }
    async function pictureRequest(path, file = null) {
        const { data, error } = await auth.getSession();
        if (error || !data.session) {
            if (!navigator.onLine || (error && error.name === "AuthRetryableFetchError")) {
                throw new NetworkFailure();
            }
            throw new Error("Please sign in again.");
        }
        const options = { headers: { Authorization: `Bearer ${data.session.access_token}` } };
        if (file) {
            options.method = "POST";
            options.body = new FormData();
            options.body.append("picture", file);
        }
        const controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 10000);
        options.signal = controller.signal;
        try {
            const response = await fetch(path, options);
            if (!response.ok) {
                const result = await response.json();
                throw new Error(result.error || (result.errors || []).join(" ") || "Picture request failed.");
            }
            return file ? null : await response.blob();
        }
        catch (error) {
            if (error.name === "AbortError" || error instanceof TypeError) throw new NetworkFailure();
            throw error;
        } finally { clearTimeout(timeout); }
    }
    async function showPicture(container, path, alt) {
        const image = document.createElement("img");
        image.alt = alt;
        image.style.maxWidth = "100%";
        image.style.maxHeight = "12rem";
        const objectUrl = URL.createObjectURL(await pictureRequest(path));
        image.onload = () => URL.revokeObjectURL(objectUrl);
        image.onerror = () => { URL.revokeObjectURL(objectUrl); status("Unable to display a picture."); };
        image.src = objectUrl;
        container.prepend(image);
    }
    function pictureForm(container, label, path, onSaved) {
        const form = document.createElement("form");
        const file = addField(form, label, "picture", "file");
        file.accept = "image/*";
        const submit = text("button", "Upload picture");
        submit.type = "submit";
        form.append(submit);
        form.addEventListener("submit", run(async () => {
            if (!file.files.length) throw new Error("Select an image to upload.");
            await pictureRequest(path, file.files[0]);
            await onSaved();
            status("Picture saved.");
        }));
        container.append(form);
    }

    function readPending() {
        const raw = document.cookie.split("; ").find((item) => item.startsWith(`${cookieName}=`));
        if (!raw) return [];
        let value;
        try { value = JSON.parse(decodeURIComponent(raw.slice(cookieName.length + 1))); }
        catch (error) { throw new Error("Unable to read locally saved ratings."); }
        if (!Array.isArray(value) || !value.every((item) => {
            if (!item || !/^[0-9a-f]{32}$/.test(item.id) || !Number.isSafeInteger(item.owner)) return false;
            if (item.kind === "submission") {
                return submissionPath(item.path) && item.data && typeof item.data === "object" &&
                    !Array.isArray(item.data) &&
                    (item.precondition === null || (item.precondition &&
                     typeof item.precondition === "object" && !Array.isArray(item.precondition) &&
                     Object.values(item.precondition).every((value) =>
                         Number.isSafeInteger(value) && value >= 0)));
            }
            if (
                !/^\/api\/events\/[0-9]+\/beers\/[0-9]+\/(rate|decline)\/$/.test(item.path) || !item.data) return false;
            const data = item.data;
            const expected = data.expected;
            if (!expected || !["event", "beer"].every((key) =>
                Number.isSafeInteger(expected[key]) && expected[key] >= 0)) return false;
            if (item.path.endsWith("/decline/")) {
                return typeof data.declined === "boolean" && expected.criteria &&
                    typeof expected.criteria === "object" && !Array.isArray(expected.criteria) &&
                    Object.entries(expected.criteria).every(([key, value]) =>
                        /^[0-9]+$/.test(key) && Number.isSafeInteger(value) && value >= 0);
            }
            return Number.isSafeInteger(data.criterion_id) &&
                (data.score === null || (Number.isInteger(data.score) && data.score >= 1 && data.score <= 10)) &&
                Number.isSafeInteger(expected.criterion) && expected.criterion >= 0;
        })) throw new Error("Unable to read locally saved entries.");
        return value;
    }
    function writePending(entries) {
        const encoded = encodeURIComponent(JSON.stringify(entries));
        if (encoded.length > 3500) throw new Error("Unable to save this entry locally: storage is full.");
        const secure = location.protocol === "https:" ? "; Secure" : "";
        document.cookie = `${cookieName}=${encoded}; Path=/; Max-Age=31536000; SameSite=Strict${secure}`;
        if (!document.cookie.split("; ").includes(`${cookieName}=${encoded}`)) {
            throw new Error("Unable to save this entry locally. Check your browser's cookie settings.");
        }
    }
    function samePendingEntry(entry, owner, path, data) {
        return entry.owner === owner && entry.path === path &&
            entry.data.criterion_id === data.criterion_id;
    }
    async function queueUpdate(owner, path, data) {
        if (!Number.isSafeInteger(owner)) throw new Error("Sign in again; this entry could not be saved locally.");
        const id = newSubmissionId();
        const entries = readPending().filter((entry) => !samePendingEntry(entry, owner, path, data));
        entries.push({ id, owner, path, data });
        writePending(entries);
        status(`Saved locally. ${warning}`);
    }
    function serializeRatingWrite(action) {
        const result = ratingWrites.then(action);
        ratingWrites = result.catch(() => {});
        return result;
    }
    async function retryPending() {
        if (retrying || !navigator.onLine) return;
        retrying = true;
        try {
            await serializeRatingWrite(async () => {
            if (!person) return;
            const owner = person.id;
            for (const entry of readPending().filter((item) => item.owner === owner)) {
                try {
                    if (entry.kind === "submission") {
                        await serializeGenericWrite(async () => {
                            if (readPending().some((item) => item.id === entry.id)) {
                                await sendRequest(entry.path, "POST", entry.data, entry.id, entry.precondition, owner);
                            }
                        });
                    } else await sendRequest(entry.path, "POST", entry.data, null, null, owner);
                    writePending(readPending().filter((item) => item.id !== entry.id));
                    status("Locally saved entry submitted successfully.");
                } catch (error) {
                    if (error.discard || error.status === 404) {
                        const remaining = readPending().filter((item) => item.id !== entry.id);
                        writePending(remaining);
                        if (!remaining.some((item) => item.owner === owner) &&
                            byId("status").textContent.startsWith("Saved locally.")) status("");
                        continue;
                    }
                    if (error instanceof NetworkFailure) status(`Saved locally. ${warning}`);
                    else status(`Unable to submit a locally saved entry: ${error.message}`);
                    break;
                }
            }
            });
        } finally { retrying = false; }
    }
    window.addEventListener("online", () => retryPending().catch((error) => status(error.message)));
    setInterval(() => retryPending().catch((error) => status(error.message)), 60000);

    async function authResult(result) {
        if (result.error) throw new Error(result.error.message);
    }
    byId("login-form").addEventListener("submit", run(async () => {
        await authResult(await auth.signInWithPassword({
            email: byId("email").value, password: byId("password").value
        }));
        byId("password").value = "";
    }));
    byId("signup").addEventListener("click", run(async () => {
        const result = await auth.signUp({ email: byId("email").value, password: byId("password").value });
        await authResult(result);
        byId("password").value = "";
        if (!result.data.session) status("Check your email to complete account creation if required.");
    }));
    byId("reset-password").addEventListener("click", run(async () => {
        if (!byId("email").value) throw new Error("Enter your email address first.");
        await authResult(await auth.resetPasswordForEmail(byId("email").value, {
            redirectTo: `${location.origin}${location.pathname}`
        }));
        status("If the account exists, password reset instructions will be sent.");
    }));
    byId("new-password-form").addEventListener("submit", run(async () => {
        await authResult(await auth.updateUser({ password: byId("password-new").value }));
        byId("password-new").value = "";
        show("new-password", false);
        status("Password updated.");
    }));
    for (const provider of ["google", "apple"]) {
        byId(provider).addEventListener("click", run(async () => {
            await authResult(await auth.signInWithOAuth({
                provider, options: { redirectTo: `${location.origin}${location.pathname}` }
            }));
        }));
    }
    byId("guest-start").addEventListener("click", run(async () => {
        await authResult(await auth.signInAnonymously());
    }));
    document.querySelectorAll(".sign-out").forEach((node) => {
        node.addEventListener("click", run(async () => {
            await authResult(await auth.signOut({ scope: "local" }));
            activeEvent = null;
            clearInterval(poll);
        }));
    });
    byId("profile-form").addEventListener("submit", run(async () => {
        await request("/api/profiles/", "POST", { name: byId("profile-name").value });
        await showSignedIn();
    }));
    byId("finish-conversion").addEventListener("click", run(async () => {
        await request("/api/profiles/finish-guest-conversion/", "POST", {});
        await showSignedIn();
        status("Guest converted to a profile.");
    }));
    for (const provider of ["google", "apple"]) {
        byId(`convert-${provider}`).addEventListener("click", run(async () => {
            await authResult(await auth.linkIdentity({
                provider, options: { redirectTo: `${location.origin}${location.pathname}` }
            }));
        }));
    }
    byId("guest-email-form").addEventListener("submit", run(async () => {
        await authResult(await auth.updateUser({ email: byId("guest-email").value }, {
            emailRedirectTo: `${location.origin}${location.pathname}`
        }));
        status("Check your email and verify it before setting a password.");
    }));
    byId("guest-password-form").addEventListener("submit", run(async () => {
        await authResult(await auth.updateUser({ password: byId("guest-password").value }));
        byId("guest-password").value = "";
        await authResult(await auth.refreshSession());
        await request("/api/profiles/finish-guest-conversion/", "POST", {});
        await showSignedIn();
        status("Guest converted to a profile.");
    }));
    byId("merge-login-form").addEventListener("submit", run(async () => {
        await authResult(await mergeAuth.signInWithPassword({
            email: byId("merge-email").value, password: byId("merge-password").value
        }));
        byId("merge-password").value = "";
        await renderMerge();
    }));
    for (const provider of ["google", "apple"]) {
        byId(`merge-${provider}`).addEventListener("click", run(async () => {
            await authResult(await mergeAuth.signInWithOAuth({
                provider, options: { redirectTo: `${location.origin}${location.pathname}?merge=1` }
            }));
        }));
    }
    byId("merge-resume").addEventListener("click", run(() => renderMerge()));
    byId("edit-profile-form").addEventListener("submit", run(async () => {
        person = await request("/api/me/", "POST", {
            name: byId("edit-name").value, location: byId("edit-location").value,
            phone: byId("edit-phone").value
        });
        byId("person-name").textContent = person.name;
        status("Profile saved.");
    }));
    byId("profile-picture-form").addEventListener("submit", run(async () => {
        if (!byId("profile-picture").files.length) throw new Error("Select an image to upload.");
        await pictureRequest("/api/me/picture/", byId("profile-picture").files[0]);
        await showSignedIn();
        status("Profile picture saved.");
    }));
    byId("profile-email-form").addEventListener("submit", run(async () => {
        await authResult(await auth.updateUser({ email: byId("profile-email").value }, {
            emailRedirectTo: `${location.origin}${location.pathname}`
        }));
        status("Email change requested; follow any verification instructions.");
    }));
    byId("profile-password-form").addEventListener("submit", run(async () => {
        await authResult(await auth.updateUser({ password: byId("profile-password").value }));
        byId("profile-password").value = "";
        status("Password updated.");
    }));
    byId("system-timezone-form").addEventListener("submit", run(async () => {
        await request("/api/admin/timezone/", "POST", { timezone: byId("system-timezone").value });
        status("Default time zone saved.");
    }));
    byId("initial-administrator-form").addEventListener("submit", run(async () => {
        await request("/api/initial-administrator/", "POST", {
            setup_token: byId("initial-admin-token").value,
            timezone: byId("initial-admin-timezone").value
        });
        byId("initial-admin-token").value = "";
        await showSignedIn();
        status("Initial administrator configured.");
    }));
    byId("load-administration").addEventListener("click", run(() => loadAdministration()));
    byId("show-deleted-events").addEventListener("click", run(async () => {
        const result = await request("/api/events/deleted/");
        const list = byId("deleted-events");
        list.replaceChildren();
        if (!result.events.length) list.append(text("p", "No deleted events."));
        for (const event of result.events) {
            const row = text("p", `${event.title} (deleted) `);
            row.append(button("Restore", async () => {
                await request(`/api/events/${event.id}/actions/restore/`, "POST", {});
                await loadEvents();
                row.remove();
                status("Event restored.");
            }));
            list.append(row);
        }
    }));
    byId("guest-form").addEventListener("submit", run(async () => {
        const name = byId("guest-name").value.trim();
        await request(`/api/events/${config.event_id}/guests/`, "POST", name ? { name } : {});
        await showSignedIn();
    }));
    byId("list-guests").addEventListener("click", run(async () => {
        const result = await request(`/api/events/${config.event_id}/guests/claimable/`);
        const list = byId("claimable-guests");
        list.replaceChildren();
        if (!result.guests.length) list.append(text("p", "No inactive guests are available."));
        for (const guest of result.guests) {
            list.append(button(guest.name, async () => {
                await request(`/api/events/${config.event_id}/guests/claim/`, "POST", { person_id: guest.id });
                await showSignedIn();
            }));
        }
    }));
    byId("event-form").addEventListener("submit", run(async () => {
        const event = await request("/api/events/", "POST", {
            title: byId("event-title").value, date: byId("event-date").value,
            suggested_start_time: byId("event-start-time").value || null,
            location: byId("event-location").value, description: byId("event-description").value,
            timezone: byId("event-timezone").value
        });
        byId("event-form").reset();
        await loadEvents();
        await showEvent(event.id);
        status("Event created.");
    }));

    async function showSignedIn() {
        show("authentication", false);
        try { person = await request("/api/me/"); }
        catch (error) {
            if (error.status !== 403) throw error;
            const { data } = await auth.getSession();
            const guest = data.session && data.session.user.is_anonymous;
            if (guest && sessionStorage.getItem(pendingMergeKey)) {
                const mergeSession = await mergeAuth.getSession();
                if (mergeSession.data.session) {
                    await completeMerge(Number(sessionStorage.getItem(pendingMergeKey)), mergeSession.data.session);
                    return;
                }
            }
            show("profile-setup", !guest);
            show("guest-setup", !!guest);
            show("guest-form", config.event_id !== null);
            show("list-guests", config.event_id !== null);
            if (guest && config.event_id === null) status("Use an event link to join as a guest.");
            show("application", false);
            return;
        }
        show("profile-setup", false);
        show("guest-setup", false);
        show("application", true);
        show("create-event-section", !person.is_guest);
        show("guest-conversion", person.is_guest);
        show("administration", person.is_administrator);
        show("initial-administrator", person.initial_setup_required);
        show("show-deleted-events", !person.is_guest);
        byId("person-name").textContent = person.name;
        byId("edit-name").value = person.name;
        byId("edit-location").value = person.location || "";
        byId("edit-phone").value = person.phone || "";
        byId("own-picture").replaceChildren();
        if (person.has_picture) {
            showPicture(byId("own-picture"), `/api/people/${person.id}/picture/`, "Your profile picture")
                .catch(reportError);
        }
        await loadEvents();
        if (activeEvent !== null) await showEvent(activeEvent);
        await retryPending();
        if (person.is_administrator) await loadAdministration();
        if (person.is_guest) {
            const { data } = await mergeAuth.getSession();
            if (data.session) await renderMerge();
        }
    }
    async function loadEvents() {
        const result = await request("/api/events/");
        const container = byId("events");
        container.replaceChildren();
        if (!result.events.length) container.append(text("p", "No events have been created."));
        for (const event of result.events) {
            const card = document.createElement("article");
            card.append(text("h3", event.title), text("p", `${event.date} · ${event.location}`),
                text("p", event.stage), button("View event", () => showEvent(event.id)));
            if (event.has_picture) {
                showPicture(card, `/api/events/${event.id}/picture/`, `${event.title} picture`)
                    .catch(reportError);
            }
            container.append(card);
        }
    }
    async function loadAdministration() {
                const result = await request("/api/admin/");
                byId("system-timezone").value = result.timezone;
                const container = byId("admin-profiles");
                container.replaceChildren();
                for (const profile of result.profiles) {
                    const form = document.createElement("form");
                    form.append(text("h3", profile.name));
                    const name = addField(form, "Name", "name");
                    const locationField = addField(form, "Location", "location", "text", false);
                    const phone = addField(form, "Phone", "phone", "tel", false);
                    name.value = profile.name;
                    locationField.value = profile.location;
                    phone.value = profile.phone;
                    const save = text("button", "Save profile");
                    save.type = "submit";
                    form.append(save, button(profile.is_administrator ? "Remove administrator" : "Appoint administrator", async () => {
                        await request(`/api/admin/profiles/${profile.id}/role/`, "POST", {
                            is_administrator: !profile.is_administrator
                        });
                        await loadAdministration();
                        status("Administrator role updated.");
                    }));
                    form.addEventListener("submit", run(async () => {
                        await request(`/api/admin/profiles/${profile.id}/edit/`, "POST", {
                            name: name.value, location: locationField.value, phone: phone.value
                        });
                        await loadAdministration();
                        status("Profile updated.");
                    }));
                    container.append(form);
                }
    }
    function addField(form, label, name, type = "text", required = true) {
        const wrapper = text("label", label + " ");
        const input = document.createElement("input");
        input.name = name;
        input.type = type;
        input.required = required;
        wrapper.append(input);
        form.append(wrapper);
        return input;
    }
    function beerForm(container, event, beer = null) {
        const form = document.createElement("form");
        form.className = "beer-edit-form";
        form.append(text("h4", beer ? "Edit beer" : "Add beer"));
        const name = addField(form, "Name", "name");
        const company = addField(form, "Company or brewer", "company", "text", false);
        const type = addField(form, "Type", "type", "text", false);
        const origin = addField(form, "Origin", "origin", "text", false);
        if (beer) {
            name.value = beer.name;
            company.value = beer.company;
            type.value = beer.type;
            origin.value = beer.origin;
        }
        const submit = text("button", beer ? "Save beer" : "Add beer");
        submit.type = "submit";
        form.append(submit);
        form.addEventListener("submit", run(async () => {
            const path = beer ? `/api/events/${event.id}/beers/${beer.id}/actions/edit/`
                : `/api/events/${event.id}/beers/`;
            await request(path, "POST", {
                name: name.value, company: company.value, type: type.value, origin: origin.value
            });
            status("Submitted successfully.");
            await showEvent(activeEvent);
        }));
        container.append(form);
    }
    function criterionForm(container, event, canHost) {
        const form = document.createElement("form");
        form.append(text("h4", "Add criterion"));
        const name = addField(form, "Name", "name");
        let weight = null;
        if (canHost) {
            weight = addField(form, "Weight (1–10)", "weight", "number");
            weight.min = "1";
            weight.max = "10";
            weight.value = "5";
        }
        const saveLabel = text("label", "Save as a default for future events ");
        const saveDefault = document.createElement("input");
        saveDefault.type = "checkbox";
        saveLabel.append(saveDefault);
        const submit = text("button", "Add criterion");
        submit.type = "submit";
        form.append(saveLabel, submit);
        form.addEventListener("submit", run(async () => {
            await request(`/api/events/${event.id}/criteria/`, "POST", {
                name: name.value, weight: weight ? Number(weight.value) : 5,
                save_default: saveDefault.checked
            });
            await showEvent(event.id);
            status("Criterion saved.");
        }));
        container.append(form);
    }
    function eventEditForm(container, event) {
        const form = document.createElement("form");
        form.append(text("h3", "Edit event"));
        const title = addField(form, "Title", "title");
        const date = addField(form, "Date", "date", "date");
        const locationField = addField(form, "Location", "location");
        const zone = addField(form, "Time zone", "timezone");
        const suggested = addField(form, "Suggested start time", "suggested", "time", false);
        const description = addField(form, "Description", "description", "text", false);
        title.value = event.title;
        date.value = event.date;
        locationField.value = event.location;
        zone.value = event.timezone;
        suggested.value = event.suggested_start_time || "";
        description.value = event.description;
        const submit = text("button", "Save event");
        submit.type = "submit";
        form.append(submit);
        form.addEventListener("submit", run(async () => {
            await request(`/api/events/${event.id}/edit/`, "POST", {
                title: title.value, date: date.value, location: locationField.value,
                timezone: zone.value, suggested_start_time: suggested.value || null,
                description: description.value
            });
            await loadEvents();
            await showEvent(event.id);
            status("Event saved.");
        }));
        container.append(form);
    }
    async function perform(action, eventId) {
        await request(`/api/events/${eventId}/actions/${action}/`, "POST", {});
        await loadEvents();
        if (action === "delete") {
            show("event-detail", false);
            activeEvent = null;
            clearInterval(poll);
        } else await showEvent(eventId);
        status("Submitted successfully.");
    }
    async function showEvent(eventId) {
        const event = await request(`/api/events/${eventId}/`);
        eventSnapshot = event;
        activeEvent = eventId;
        clearInterval(poll);
        if (qrObjectUrl) {
            URL.revokeObjectURL(qrObjectUrl);
            qrObjectUrl = null;
        }
        const panel = byId("event-detail");
        show("event-detail", true);
        panel.replaceChildren(text("h2", event.title),
            text("p", `${event.date} · ${event.location} · ${event.timezone}`),
            text("p", event.description), text("p", `Status: ${event.stage}`));
        if (event.has_picture) {
            showPicture(panel, `/api/events/${eventId}/picture/`, `${event.title} picture`)
                .catch(reportError);
        }
        const link = document.createElement("a");
        link.href = `${location.origin}/events/${eventId}/`;
        link.textContent = link.href;
        panel.append(text("p", "Share this event link:"), link);
        if (!event.is_participant && event.stage !== "closed") {
            panel.append(button("Join event", () => perform("join", eventId)));
        }
        const canHost = person.id === event.host_id || person.is_administrator;
        if (canHost) {
            panel.append(button("Show invitation QR code", async () => {
                if (qrObjectUrl) URL.revokeObjectURL(qrObjectUrl);
                qrObjectUrl = URL.createObjectURL(await pictureRequest(`/api/events/${eventId}/qr/`));
                const old = panel.querySelector(".event-qr");
                if (old) old.remove();
                const image = document.createElement("img");
                image.className = "event-qr";
                image.alt = "QR code linking to this event";
                image.style.maxWidth = "100%";
                image.src = qrObjectUrl;
                panel.append(image);
            }));
            if (event.stage === "pending") panel.append(button("Start event", () => perform("start", eventId)));
            if (event.stage === "started") panel.append(button("Close event", () => perform("close", eventId)));
            if (event.stage === "closed") panel.append(button("Reopen event", () => perform("reopen", eventId)));
            panel.append(button("Delete event", async () => {
                if (!confirm("Delete this event?") || !confirm("Confirm deletion of this event?")) return;
                await request(`/api/events/${eventId}/actions/delete/`, "POST", {
                    first_confirmation: true, second_confirmation: true
                });
                show("event-detail", false);
                activeEvent = null;
                clearInterval(poll);
                await loadEvents();
            }));
            if (event.stage !== "closed") eventEditForm(panel, event);
            if (event.stage !== "closed") {
                pictureForm(panel, "Event picture", `/api/events/${eventId}/picture/`, () => showEvent(eventId));
            }
        }
        if (!event.is_participant && !person.is_administrator) return;
        panel.append(text("h3", "Participants"));
        const people = document.createElement("ul");
        for (const member of event.participants) {
            const row = text("li", member.person__name);
            if (member.person__location) row.append(text("span", ` — ${member.person__location}`));
            if (member.has_picture) {
                showPicture(row, `/api/people/${member.person_id}/picture/`, `${member.person__name} profile picture`)
                    .catch(reportError);
            }
            people.append(row);
        }
        panel.append(people, text("h3", "Criteria"));
        const criteria = document.createElement("ul");
        for (const criterion of event.criteria) {
            const row = text("li", `${criterion.name} (weight ${criterion.weight}) `);
            if (event.stage === "pending" || (event.stage === "started" && canHost)) {
                row.append(button("Rename", async () => {
                    const name = prompt("New criterion name:", criterion.name);
                    if (name === null) return;
                    await request(`/api/events/${eventId}/criteria/${criterion.id}/rename/`, "POST", { name });
                    await showEvent(eventId);
                }), button("Remove", async () => {
                    await request(`/api/events/${eventId}/criteria/${criterion.id}/remove/`, "POST", {});
                    await showEvent(eventId);
                }));
            }
            if (canHost && event.stage !== "closed") {
                row.append(button("Change weight", async () => {
                    const value = prompt("Weight from 1 to 10:", String(criterion.weight));
                    if (value === null) return;
                    await request(`/api/events/${eventId}/criteria/${criterion.id}/weight/`, "POST", { weight: Number(value) });
                    await showEvent(eventId);
                }));
            }
            criteria.append(row);
        }
        panel.append(criteria, text("h3", "Beers"));
        const beers = document.createElement("div");
        beers.className = "cards";
        for (const beer of event.beers) {
            const card = document.createElement("article");
            card.append(text("h4", beer.name), text("p", [beer.company, beer.type, beer.origin].filter(Boolean).join(" · ")));
            if (beer.has_picture) {
                showPicture(card, `/api/events/${eventId}/beers/${beer.id}/picture/`, `${beer.name} picture`)
                    .catch(reportError);
            }
            if (event.is_participant && event.stage === "started") {
                card.append(button("Rate beer", () => showRatings(event, beer, card)));
            }
            if (event.stage === "pending" || (event.stage === "started" && canHost)) {
                card.append(button("Edit beer", () => {
                    if (!card.querySelector(".beer-edit-form")) beerForm(card, event, beer);
                }));
                pictureForm(card, "Beer picture", `/api/events/${eventId}/beers/${beer.id}/picture/`, () => showEvent(eventId));
            }
            if (event.stage === "started" &&
                (canHost || person.id === beer.creator_id)) {
                card.append(button("Delete beer", async () => {
                    if (!confirm("Delete this beer?") || !confirm("Confirm deletion of this beer?")) return;
                    await request(`/api/events/${eventId}/beers/${beer.id}/actions/delete/`, "POST", {
                        first_confirmation: true, second_confirmation: true
                    });
                    await showEvent(eventId);
                }));
            }
            beers.append(card);
        }
        panel.append(beers);
        const participantRatings = document.createElement("details");
        participantRatings.append(text("summary", "Participant ratings"));
        for (const visit of event.participant_ratings) {
            const detail = visit.declined ? "declined beer" : visit.ratings.map((rating) =>
                `${rating.criterion}: ${rating.score === null ? "declined" : rating.score}`
            ).join(", ");
            participantRatings.append(text("p", `${visit.person} — ${visit.beer}: ${detail}`));
        }
        panel.append(participantRatings);
        if (event.stage === "pending" || (event.stage === "started" && canHost)) {
            beerForm(panel, event);
            criterionForm(panel, event, canHost);
        }
        if (canHost) {
            for (const beer of event.deleted_beers) {
                const row = text("p", `${beer.name} (deleted) `);
                if (event.stage !== "closed") row.append(button("Restore beer", async () => {
                    await request(`/api/events/${eventId}/beers/${beer.id}/actions/restore/`, "POST", {});
                    await showEvent(eventId);
                }));
                panel.append(row);
            }
            for (const criterion of event.removed_criteria) {
                const row = text("p", `${criterion.name} (removed) `);
                if (event.stage !== "closed") row.append(button("Restore criterion", async () => {
                    await request(`/api/events/${eventId}/criteria/${criterion.id}/restore/`, "POST", {});
                    await showEvent(eventId);
                }));
                panel.append(row);
            }
        }
        const board = document.createElement("div");
        panel.append(text("h3", "Leaderboard"), button("Refresh leaderboard", () => refreshBoard(event, board)), board);
        await refreshBoard(event, board);
        poll = setInterval(() => {
            refreshBoard(event, board).catch(reportError);
        }, 60000);
    }
    async function showRatings(event, beer, card) {
        const base = `/api/events/${event.id}/beers/${beer.id}`;
        const visit = await request(`${base}/open/`, "POST", {});
        const old = card.querySelector(".ratings");
        if (old) old.remove();
        const section = document.createElement("div");
        section.className = "ratings";
        const declineButton = button(visit.declined ? "Rate this beer" : "Decline entire beer", async () => {
            const path = `${base}/decline/`;
            const owner = person.id;
            const data = {
                declined: !visit.declined,
                expected: {
                    event: event.scoring_generation, beer: beer.revision,
                    criteria: Object.fromEntries(event.criteria.map((criterion) =>
                        [String(criterion.id), criterion.revision]))
                }
            };
            await serializeRatingWrite(async () => {
                try {
                    await sendRequest(path, "POST", data, null, null, owner);
                    writePending(readPending().filter((entry) =>
                        !samePendingEntry(entry, owner, path, data)));
                    await showRatings(event, beer, card);
                    status("Submitted successfully.");
                } catch (error) {
                    if (error instanceof NetworkFailure) {
                        await queueUpdate(owner, path, data);
                        visit.declined = data.declined;
                        declineButton.textContent = visit.declined ? "Rate this beer" : "Decline entire beer";
                        section.querySelectorAll("label").forEach((label) => { label.hidden = visit.declined; });
                    } else if (error.discard || error.status === 404) await showEvent(event.id);
                    else throw error;
                }
            });
        });
        section.append(declineButton);
        if (!visit.declined) for (const rating of visit.ratings) {
            const criterion = event.criteria.find((item) => item.id === rating.criterion_id);
            if (!criterion) continue;
            const label = text("label", `${criterion.name} `);
            const select = document.createElement("select");
            const declined = text("option", "Decline");
            declined.value = "";
            select.append(declined);
            for (let score = 1; score <= 10; score++) {
                const option = text("option", String(score));
                option.value = String(score);
                select.append(option);
            }
            select.value = rating.score === null ? "" : String(rating.score);
            select.addEventListener("change", run(async () => {
                const path = `${base}/rate/`;
                const owner = person.id;
                const data = {
                    criterion_id: criterion.id, score: select.value === "" ? null : Number(select.value),
                    expected: {
                        event: event.scoring_generation, beer: beer.revision, criterion: criterion.revision
                    }
                };
                await serializeRatingWrite(async () => {
                    try {
                        await sendRequest(path, "POST", data, null, null, owner);
                        writePending(readPending().filter((entry) =>
                            !samePendingEntry(entry, owner, path, data)));
                        status("Submitted successfully.");
                    } catch (error) {
                        if (error instanceof NetworkFailure) await queueUpdate(owner, path, data);
                        else if (error.discard || error.status === 404) await showEvent(event.id);
                        else throw error;
                    }
                });
            }));
            label.append(select);
            section.append(label);
        }
        card.append(section);
    }
    async function refreshBoard(event, board) {
        const result = await request(`/api/events/${event.id}/leaderboard/`);
        const names = new Map(event.beers.map((beer) => [beer.id, beer.name]));
        const winnerNames = (ids) => ids.map((id) => names.get(id) || `Beer ${id}`).join(", ") || "None";
        board.replaceChildren(text("p", `Overall leader: ${winnerNames(result.overall_winners)}`));
        for (const criterion of event.criteria) {
            board.append(text("p", `${criterion.name}: ${winnerNames(result.criterion_winners[criterion.id] || [])}`));
        }
        for (const beer of result.beers) {
            board.append(text("p", `${names.get(beer.id) || "Beer"}: ${beer.qualified ? beer.total : "unscored"}`));
            for (const criterion of event.criteria) {
                const item = beer.criteria[String(criterion.id)];
                if (item) board.append(text("p",
                    `${criterion.name}: minimum ${item.minimum}, maximum ${item.maximum}, average ${item.average}`));
            }
        }
    }
    async function renderMerge(decisions = null) {
            const { data, error } = await mergeAuth.getSession();
            if (error || !data.session) throw new Error("Sign in to the destination profile first.");
            const token = data.session.access_token;
            const pending = sessionStorage.getItem(pendingMergeKey);
            if (pending) {
                await completeMerge(Number(pending), data.session);
                return;
            }
            const payload = { profile_access_token: token };
            if (decisions !== null) payload.choices = decisions;
            const result = await request("/api/guest-merge/prepare/", "POST", payload);
            const container = byId("merge-conflicts");
            container.replaceChildren(text("p", `Merging into profile: ${result.profile_name}`));
            if (!result.conflicts.length) container.append(text("p", "No conflicting ratings."));
            for (const conflict of result.conflicts) {
                const label = text("label", conflict.kind === "beer"
                    ? `Beer ${conflict.beer_id}: whole-beer decline conflicts with ratings. `
                    : `Beer ${conflict.beer_id}, criterion ${conflict.criterion_id}: guest ${conflict.guest_score === null ? "declined" : conflict.guest_score}, profile ${conflict.profile_score === null ? "declined" : conflict.profile_score}. `);
                const select = document.createElement("select");
                for (const [value, caption] of [["", "Choose"], ["guest", "Keep guest choice"], ["profile", "Keep profile choice"]]) {
                    const option = text("option", caption);
                    option.value = value;
                    select.append(option);
                }
                select.value = conflict.choice || "";
                select.addEventListener("change", run(async () => {
                    if (!select.value) return;
                    await renderMerge({ [conflict.key]: select.value });
                }));
                label.append(select);
                container.append(label);
            }
            container.append(button("Complete merge", () => completeMerge(result.id, data.session)));
        }
        async function completeMerge(draftId, profileSession) {
            sessionStorage.setItem(pendingMergeKey, String(draftId));
            try {
                await request("/api/guest-merge/commit/", "POST", {
                    draft_id: draftId, profile_access_token: profileSession.access_token
                });
            } catch (error) {
                if (!(error instanceof NetworkFailure)) sessionStorage.removeItem(pendingMergeKey);
                throw error;
            }
            mergeAuth.stopAutoRefresh();
            await authResult(await auth.setSession({
                access_token: profileSession.access_token, refresh_token: profileSession.refresh_token
            }));
            localStorage.removeItem(mergeStorageKey);
            sessionStorage.removeItem(pendingMergeKey);
            await showSignedIn();
            status("Guest participation merged into your profile.");
        }
    auth.onAuthStateChange((event, session) => {
        setTimeout(() => {
            if (event === "PASSWORD_RECOVERY") show("new-password", true);
            if (session) showSignedIn().catch(reportError);
            else {
                person = null;
                clearInterval(poll);
                show("authentication", true);
                show("profile-setup", false);
                show("guest-setup", false);
                show("application", false);
            }
        }, 0);
    });
    mergeAuth.onAuthStateChange((event, session) => {
        if (session && person && person.is_guest) {
            setTimeout(() => renderMerge().catch((error) => status(error.message)), 0);
        }
    });
})();
