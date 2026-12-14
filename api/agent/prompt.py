"""System-Prompt aus `prompts/system_vN.md` bauen (docs/05 §1, §5).

Version 3 kennt die Menü-Tools, die Abholung und die Lieferung. The model finds
dishes through the menu tools; the full menu is never in the prompt (CLAUDE.md
§2 rule 6).

`tools=True` adds the tool reference from `prompts/tools_vN.md`: the own core
does not use the function calling of a platform, so a real model learns the
tools and their arguments from the prompt (T-2.4).
"""

from pathlib import Path

from api.config import settings

PROMPT_VERSION = "v3"
PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"
# Budget in estimated tokens (characters / 4) for everything the own core sends
# as system message on every request: system prompt, tool reference and answer
# format (CLAUDE.md §2 rule 6). `system_vN.md` alone keeps its own budget of
# 860 (docs/05 §5). Both rose by 60 for the rules on a named person and a
# sales caller (14.12.2026; were 800 and 2600, Maxi's to confirm).
CORE_TOKEN_BUDGET = 2660
# The line of `system_vN.md` that `allergy_notes_vN.md` replaces.
ALLERGY_LINE = "- Allergien:"
# Kitchen notes only: the allergen words of the other lines go too, from the
# system prompt and the tool reference (`settings.allergen_answers` off).
NOTES_SWAPS = {
    "Liefergebiet, Optionen und Allergene": "Liefergebiet und Optionen",
    "Optionen, Beschreibung oder Allergenen": "Optionen oder Beschreibung",
    "(Pflicht, `true` nur bei einer Allergenfrage)": "(Pflicht, immer `false`)",
    ", Allergene nicht: die sagt nur der Kern, in `say`.": ".",
}


def build_system_prompt(*, version: str = PROMPT_VERSION, tools: bool = False) -> str:
    prompt = (PROMPTS_DIR / f"system_{version}.md").read_text(encoding="utf-8").strip()
    if tools:
        prompt = f"{prompt}\n\n# Tools\n{tool_reference(version)}"
    notes = PROMPTS_DIR / f"allergy_notes_{version}.md"
    if not settings.allergen_answers and notes.exists():
        # Kitchen notes only: the allergy line of the prompt is swapped, the
        # one for allergen answers stays in `system_vN.md` for the switch.
        if f"\n{ALLERGY_LINE}" not in prompt:
            raise ValueError(f"system_{version}.md has no line {ALLERGY_LINE!r}")
        prompt = "\n".join(
            notes.read_text(encoding="utf-8").strip()
            if line.startswith(ALLERGY_LINE)
            else line
            for line in prompt.split("\n")
        )
        for old, new in NOTES_SWAPS.items():
            prompt = prompt.replace(old, new)
    return prompt


def tool_reference(version: str = PROMPT_VERSION) -> str:
    """The sections of `tools_vN.md`, one per tool. The file also serves the
    voice platform: its head (HTTP, bearer token) and its tail after the rule
    (tools that do not exist yet) are not for the model."""
    text = (PROMPTS_DIR / f"tools_{version}.md").read_text(encoding="utf-8")
    sections = text[text.index("\n## ") :]
    return sections.split("\n---\n")[0].strip()
