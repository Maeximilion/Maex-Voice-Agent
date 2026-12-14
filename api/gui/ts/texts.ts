// The texts a script writes into the page, in the page's language.
//
// The server puts the table of the current language into `<body data-texts>`
// (base.html, api/gui/text/js.py); a script asks for a key here and passes its
// German text as the fallback for a page without the table. Placeholders are
// `{name}`, filled with plain text.
//
// Source: api/gui/ts/texts.ts. The file of the same name in api/gui/static/ is
// its compiled output (`npm run build`, docs/22); edit the source, never the
// output.

let table: Record<string, string> | null = null;

function load(): Record<string, string> {
  const found: Record<string, string> = {};
  try {
    const parsed: unknown = JSON.parse(document.body.dataset["texts"] ?? "{}");
    if (typeof parsed === "object" && parsed !== null) {
      for (const [key, value] of Object.entries(parsed)) {
        if (typeof value === "string") found[key] = value;
      }
    }
  } catch {
    // A page without a readable table keeps the German fallbacks.
  }
  return found;
}

export function tx(key: string, fallback: string, args?: Record<string, string | number>): string {
  table ??= load();
  const raw = table[key] ?? fallback;
  return args ? raw.replace(/\{(\w+)\}/g, (hole, name: string) => (name in args ? String(args[name]) : hole)) : raw;
}

// "Seats" and "tables" in German and English: one text for a single thing, one
// for any other number.
export function txCount(base: string, n: number, one: string, many: string): string {
  return tx(base + (n === 1 ? "_one" : "_many"), n === 1 ? one : many, { n });
}
