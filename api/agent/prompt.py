"""Build the system prompt from `prompts/system_vN.md` plus menu index (docs/05 §1, §5).

Version 2 knows the menu tools and the pickup. The menu index (number and
name, never the whole menu, CLAUDE.md §2 rule 6) is appended as soon as a
caller passes it in.
"""

from pathlib import Path

PROMPT_VERSION = "v2"
PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"


def build_system_prompt(
    menu_index: str | None = None, *, version: str = PROMPT_VERSION
) -> str:
    base = (PROMPTS_DIR / f"system_{version}.md").read_text(encoding="utf-8").strip()
    if not menu_index:
        return base
    return f"{base}\n\n# Menü\n{menu_index}"
