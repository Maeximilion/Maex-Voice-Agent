"use strict";
// Upload of a menu intake (#572, docs/23 §9), on the dashboard's intake page.
// Each chosen file goes as the raw body of its own POST, one after the other:
// the dashboard streams it to the volume with its cap, so no multipart parser
// and no copy in memory. The CSRF token travels as the header X-CSRF-Token,
// taken from the form's hidden field (the cookie is HttpOnly). The server
// checks type, size and count again; the checks here only spare a long wait.
//
// Source: api/gui/ts/intake.ts. The file of the same name in api/gui/static/ is
// its compiled output (`npm run build`, docs/22); edit the source, never the output.
const form = document.querySelector("form[data-intake-upload]");
function say(region, text) {
    if (region)
        region.textContent = text;
}
async function send(file, action, token) {
    let answer;
    try {
        answer = await fetch(action, {
            method: "POST",
            body: file,
            credentials: "same-origin",
            headers: { "Content-Type": "application/octet-stream", "X-CSRF-Token": token },
        });
    }
    catch {
        return { status: 0, text: "no connection to the dashboard; try again" };
    }
    if (answer.ok)
        return null;
    try {
        const body = await answer.json();
        if (typeof body === "object" && body !== null && "refused" in body) {
            return { status: answer.status, text: String(body.refused) };
        }
    }
    catch {
        // Not the dashboard's JSON: a proxy's or a sign-in page's answer.
    }
    const text = answer.status === 401 ? "signed out; sign in again" : `refused (${answer.status})`;
    return { status: answer.status, text };
}
// Signed out, or the intake is full or gone: the next file would fare the same.
const STOPS = new Set([401, 409]);
if (form) {
    const input = form.querySelector("input[type=file]");
    const button = form.querySelector("button[type=submit]");
    const status = document.getElementById("intake-status");
    const refusals = document.getElementById("intake-refusals");
    const maxBytes = Number(form.dataset["maxBytes"]);
    // The page sends the button disabled: without this script it cannot upload.
    if (button)
        button.disabled = false;
    form.addEventListener("submit", async (event) => {
        event.preventDefault();
        const files = input?.files ? Array.from(input.files) : [];
        if (files.length === 0) {
            say(status, "Choose at least one file.");
            return;
        }
        const token = new FormData(form).get("csrf_token");
        if (button)
            button.disabled = true;
        if (refusals)
            refusals.replaceChildren();
        const left = new DataTransfer();
        let kept = 0;
        let stopped = false;
        for (const [index, file] of files.entries()) {
            if (stopped) {
                left.items.add(file);
                continue;
            }
            say(status, `Uploading ${index + 1} of ${files.length}: ${file.name}`);
            const refused = maxBytes > 0 && file.size > maxBytes
                ? { status: 413, text: `larger than ${Math.floor(maxBytes / 1048576)} MB` }
                : await send(file, form.action, typeof token === "string" ? token : "");
            if (refused === null) {
                kept += 1;
                continue;
            }
            left.items.add(file);
            stopped = STOPS.has(refused.status);
            if (refusals) {
                const item = document.createElement("li");
                item.textContent = `${file.name}: ${refused.text}`;
                refusals.append(item);
            }
        }
        if (kept === files.length) {
            window.location.reload();
            return;
        }
        // Only the files not kept stay chosen, so a second try sends no copy.
        if (input)
            input.files = left.files;
        say(status, `${kept} of ${files.length} files kept; the others stay chosen, with the reason ` +
            "listed below. Reload the page to see the kept ones.");
        if (button)
            button.disabled = false;
    });
}
