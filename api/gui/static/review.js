"use strict";
// Menu review of the operator dashboard (#572 PR 3): the "tick every price"
// button of a page ticks the price boxes of that page's rows only, while the
// page image is on screen beside them, and skips a row the review marked
// (unreadable, odd characters, a finding of the check): such a price is ticked
// by hand. Ticking each box by hand works without this script; the server
// refuses the import while any price is unticked.
//
// Source: api/gui/ts/review.ts. The file of the same name in api/gui/static/
// is its compiled output (`npm run build`, docs/22); edit the source, never the output.
for (const button of document.querySelectorAll("button[data-confirm-page]")) {
    button.addEventListener("click", () => {
        const group = button.closest("[data-page-group]");
        if (!group)
            return;
        for (const box of group.querySelectorAll("input[data-price-box]")) {
            if (!box.closest("tr.review-auffaellig"))
                box.checked = true;
        }
    });
}
// The proxy takes 256 KB per dashboard request (deploy/caddy/ops.caddy): a
// larger review would be refused and the edits since the last save lost, so
// it is stopped here with the reason (as menu-import.ts does).
const REVIEW_MAX_BYTES = 250000;
const reviewSize = document.getElementById("review-size");
for (const form of document.querySelectorAll("form[data-review]")) {
    // Enter in a cell would click the form's first submit button, "Add a dish to
    // this page"; it saves instead, as the Save button does.
    const save = form.querySelector('button[name="action"][value="save"]');
    form.addEventListener("keydown", (event) => {
        if (event.key === "Enter" && event.target instanceof HTMLInputElement && save) {
            event.preventDefault();
            form.requestSubmit(save);
        }
    });
    form.addEventListener("submit", (event) => {
        const sent = new URLSearchParams(new FormData(form)).toString();
        if (sent.length > REVIEW_MAX_BYTES) {
            event.preventDefault();
            if (reviewSize) {
                reviewSize.className = "banner warn";
                reviewSize.textContent = `This review is too large for the dashboard (about ${Math.ceil(sent.length / 1000)} KB, ${REVIEW_MAX_BYTES / 1000} KB at most): nothing was sent and nothing is lost. Import a set this large with scripts/import_menu.py.`;
            }
        }
    });
}
