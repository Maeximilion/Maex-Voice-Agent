"use strict";
// Menu import page of the operator dashboard (#572 PR 2): a chosen CSV file is
// read in the browser into the text field of the same name, so the form posts
// plain text and the dashboard needs no multipart parser. Pasting into the
// field works without this script; the server checks everything again.
//
// Source: api/gui/ts/menu-import.ts. The file of the same name in api/gui/static/
// is its compiled output (`npm run build`, docs/22); edit the source, never the output.
// The stack takes 500,000 characters per file (api/schemas/ops.py MAX_CSV_CHARS).
const MAX_CHARS = 500000;
for (const picker of document.querySelectorAll("input[data-fills]")) {
    picker.addEventListener("change", async () => {
        const field = document.getElementById(picker.dataset.fills ?? "");
        const status = document.getElementById(`${picker.dataset.fills}-status`);
        const file = picker.files?.[0];
        if (!(field instanceof HTMLTextAreaElement) || !file)
            return;
        const raw = await file.text();
        // A byte order mark from a spreadsheet export is not part of the header row.
        const text = raw.charCodeAt(0) === 0xfeff ? raw.slice(1) : raw;
        if (text.length > MAX_CHARS) {
            if (status)
                status.textContent = `${file.name} is too large (more than ${MAX_CHARS} characters).`;
            return;
        }
        field.value = text;
        if (status)
            status.textContent = `${file.name} loaded, ${text.split("\n").length} lines.`;
    });
}
