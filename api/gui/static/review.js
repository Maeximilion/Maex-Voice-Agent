"use strict";
// Menu review of the operator dashboard (#572 PR 3): the "tick every price"
// button of a page ticks the price boxes of that page's rows only, while the
// page image is on screen beside them. Ticking each box by hand works without
// this script; the server refuses the import while any price is unticked.
//
// Source: api/gui/ts/review.ts. The file of the same name in api/gui/static/
// is its compiled output (`npm run build`, docs/22); edit the source, never the output.
for (const button of document.querySelectorAll("button[data-confirm-page]")) {
    button.addEventListener("click", () => {
        const group = button.closest("[data-page-group]");
        if (!group)
            return;
        for (const box of group.querySelectorAll("input[data-price-box]")) {
            box.checked = true;
        }
    });
}
