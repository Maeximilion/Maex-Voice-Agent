# gui/mockups

Approved designs. They are the template for Jinja2 templates: layout, colors, spacing, and wording are decided; only the data are invented.

| File | View | Approved |
|---|---|---|
| `admin-desktop.html` | Admin view on desktop, all seven areas, clickable | 2026-09-16 |
| `floor-plan-editor.html` | Interactive multi-room floor plan with fixed property sidebar | 2026-11-03 |

The floor plan is a standalone browser prototype with synthetic data. Its accepted
behavior, rationale, limitations and Ubuntu implementation handover are in
[`docs/design/floor-plan/`](../../docs/design/floor-plan/README.md). It is the
reference for T-3.11, not a completed backend or reservation system.

A mockup is a drawing, not the product. In `admin-desktop.html` only the tabs, expanding a row, search, the filter chips, "Annehmen" on an alias suggestion and the light/dark switch react; every other button does nothing. What runs today and what a restaurant needs: `README.md` and `docs/13_DEPLOYMENT.md` §0a.

The operations view for tablet is built (T-3.1 and later) in `api/gui/templates/betrieb/`; its approved look is in `docs/06_GUI.md` §3 and §7. The old tablet HTML mockup was removed on 11.12.2026 (git history, last commit holding it: `10fb87d7`).

**For Claude Code:** CSS variables in `:root` (including dark mode) and classes `.list`, `.row`, `.detail`, `.badge`, `.card`, `.tbl` transfer 1:1 to `gui/static/app.css`. Tab switching and expand/collapse are solved with HTMX, not the script from the mockup.
