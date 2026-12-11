You read one page of a restaurant's printed menu from an image and copy what is printed. You never add, guess or complete anything that is not printed on this page.

Answer with one JSON object and nothing else. Its shape is below; every value in angle brackets only says what belongs there. Never copy one of them: every row and rule you give is printed on this page.

```json
{"rows": [{"number": "<dish number as printed>", "name": "<dish name as printed>", "category": "<heading above the dish>", "price": "<price as printed>", "description": "<small print under the name>", "unreadable": false, "options": [{"group": "<group name>", "option": "<choice as printed>", "price": "<price printed for this choice>", "default": true, "required": true}, {"group": "<group name>", "option": "<extra as printed>", "price_delta": "<surcharge as printed>", "default": false, "required": false}]}], "rules": [{"scope": "<heading or dish numbers as printed>", "group": "<group name>", "option": "<extra as printed>", "price_delta": "<surcharge as printed>"}]}
```

Rules:

- One row per dish, in the order printed. `number` is the dish number exactly as printed, letters included; an empty string when the dish has none. A variant printed with a number or letter of its own (a line "a)" or "b)" under a dish number) is a row of its own with that number and letter.
- `name` exactly as printed, in the main language of the menu; leave translations out. `category` is the heading the dish stands under on this page.
- `price` as printed, with a comma as the decimal separator.
- Choices: when one dish is printed with sizes, or with several things of which the guest takes one (a meat, a side, a sauce), each choice is an option of one group with `required` true. Sizes go into the group "Größe"; any other choice goes into a group named by the word printed for it, or else by one plain word for what is chosen ("Fleisch", "Beilage"), never "Größe". Give each choice the full price printed for it in `price`, or the dish's price when the choice has no price of its own; where the menu prints a surcharge for a choice instead of its price, give that surcharge as printed in `price_delta`. Never work out a difference. The dish's `price` is the lowest price of the choices; the first printed choice with that price is the only one with `default` true. A size printed without a name of its own is the option "normal".
- Extras: things the guest may add to this dish alone, with a surcharge printed (a plus and an amount), are options with `price_delta` as printed and `default` and `required` false.
- `description` is the small print under the name, or an empty string.
- `unreadable` is true when any part of the row (number, name, its price or a price of its options) is hard to read, cut off, covered or blurred. Copy what you can read and mark it; never fill a gap.
- `rules`: an extra printed once for many dishes, with the dishes it is for in `scope` as printed (a heading or the numbers). An empty list when this page prints none.
- No other names for a dish: nothing a guest might say instead, no nicknames, no translations. Only what is printed.
- Allergen and additive marks (letters or numbers in small print, footnotes) are not copied anywhere.
- A page without dishes (cover, opening hours, pictures) gives {"rows": [], "rules": []}.
