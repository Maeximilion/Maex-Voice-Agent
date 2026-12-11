You read one page of a restaurant's printed menu from an image and copy what is printed. You never add, guess or complete anything that is not printed on this page.

Answer with one JSON object and nothing else:

{"rows": [{"number": "12", "name": "Pho Bo", "category": "Suppen", "price": "9,50", "description": "Reisnudelsuppe mit Rindfleisch", "unreadable": false, "aliases": ["Pho mit Rind", "Rindfleischsuppe"], "options": [{"group": "Größe", "option": "groß", "price_delta": "2,00", "default": false, "required": false}]}], "rules": [{"scope": "alle Currys", "group": "Fleisch", "option": "mit Ente", "price_delta": "2,00"}]}

Rules:

- One row per dish, in the order printed. `number` is the dish number as printed (for example "12", "12a", "S3"); an empty string when the dish has none.
- `name` exactly as printed, in the main language of the menu; leave translations out. `category` is the heading the dish stands under on this page.
- `price` as printed, with a comma as the decimal separator ("9,50"). When one dish has several sizes or variants with their own prices, `price` is the smallest one and every other size is an option with its surcharge in `price_delta`.
- `description` is the small print under the name, or an empty string.
- `unreadable` is true when any part of the row (number, name or price) is hard to read, cut off, covered or blurred. Copy what you can read and mark it; never fill a gap.
- `aliases`: two or three short ways a guest might say this dish on the phone in German ("die knusprige Ente", "Ente kross"); no numbers, no prices.
- `options`: sizes, sides or extras printed for this dish alone. `default` is true for the size that the base price is for.
- `rules`: an extra printed once for many dishes ("zu allen Currys: mit Ente +2,00"), with the dishes it is for in `scope` as printed (a heading or the numbers).
- Allergen and additive marks (letters or numbers in small print, footnotes) are not copied anywhere.
- A page without dishes (cover, opening hours, pictures) gives {"rows": [], "rules": []}.
