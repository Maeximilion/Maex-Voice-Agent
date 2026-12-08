"use strict";
// Menu import page of the operator dashboard (#572 PR 2): a chosen CSV file is
// read in the browser into the text field of the same name, so the form posts
// plain text and the dashboard needs no multipart parser. Pasting into the
// field works without this script; the server checks everything again.
//
// Source: api/gui/ts/menu-import.ts. The file of the same name in api/gui/static/
// is its compiled output (`npm run build`, docs/22); edit the source, never the output.
// The proxy takes 256 KB per dashboard request (deploy/caddy/ops.caddy), the
// form's encoded text included; a little stays free for the other fields.
const MAX_BODY_BYTES = 250000;
const size = document.getElementById("menu-size");
for (const picker of document.querySelectorAll("input[data-fills]")) {
    picker.addEventListener("change", async () => {
        const field = document.getElementById(picker.dataset.fills ?? "");
        const status = document.getElementById(`${picker.dataset.fills}-status`);
        const file = picker.files?.[0];
        if (!(field instanceof HTMLTextAreaElement) || !file)
            return;
        let raw;
        try {
            // Strict: an Excel "CSV" in Windows-1252 would lose its umlauts unseen.
            raw = new TextDecoder("utf-8", { fatal: true }).decode(await file.arrayBuffer());
        }
        catch {
            if (status)
                status.textContent = `${file.name} is not UTF-8: save it as "CSV UTF-8" and choose it again.`;
            return;
        }
        // A byte order mark from a spreadsheet export is not part of the header row.
        const text = raw.charCodeAt(0) === 0xfeff ? raw.slice(1) : raw;
        field.value = text;
        if (status)
            status.textContent = `${file.name} loaded, ${text.split("\n").length} lines.`;
    });
}
for (const form of document.querySelectorAll("form[data-menu-import]")) {
    form.addEventListener("submit", (event) => {
        const sent = new URLSearchParams(new FormData(form)).toString();
        // The browser sends each line break as CRLF: one more encoded byte triple.
        const bytes = sent.length + 3 * (sent.match(/%0A/g)?.length ?? 0);
        if (bytes > MAX_BODY_BYTES) {
            event.preventDefault();
            if (size)
                size.textContent = `The set is too large for the dashboard (about ${Math.ceil(bytes / 1000)} KB sent, ${MAX_BODY_BYTES / 1000} KB at most): import it with scripts/import_menu.py.`;
        }
    });
}
