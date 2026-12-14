"""What a stack's refusal or silence is called on a page. The English wording of
each key is the constant of `customers.py` it stands for; the German is a
predicate too, so "The stack {problem}." and "down {problem}" read right."""

from __future__ import annotations

DE = {
    "problems.unreachable": "ist nicht erreichbar",
    "problems.too_slow": "antwortet zu langsam",
    "problems.not_asked": "konnte nicht gefragt werden",
    "problems.refused": "lehnt das Token ab",
    "problems.not_a_status": "gibt keinen Status zurück",
    "problems.not_an_answer": "gibt eine unlesbare Antwort",
    "problems.not_taken": "nimmt diese Anfrage nicht an",
    "problems.not_known": "kennt diese Frage nicht (eine ältere Version?)",
    "problems.no_restaurant": "hat noch kein Restaurant im Stack",
    "problems.no_settings": "sein Restaurant hat noch keine Einstellungen",
    "problems.other_customer": "an dieser Adresse antwortet ein anderer Kunde",
    "problems.no_key": "sein Restaurant hat noch keinen Kundenschlüssel",
    "problems.wrong_stack": "ist nicht der Stack dieses Kunden (anderer Schlüssel oder keiner): es wurde nichts getan",
    "problems.by_rule": "lehnt das nach einer eigenen Regel ab",
    "problems.stale": "meldet, dass sich das Restaurant seit dem Lesen dieser Seite geändert hat",
    "problems.no_link": "hat ohne Link geantwortet",
    "problems.no_such_call": "kennt keinen Anruf mit dieser ID (oder der Anruf ist älter, als die Anrufliste reicht)",
    "problems.note_print": "Druckbrücke stumm",
    "problems.note_backup": "noch keine Sicherung",
    "problems.reason_restaurant_report": "Das Restaurant hat ein Problem gemeldet",
    "problems.reason_guest_complaint": "Ein Gast hat sich über einen Anruf beschwert",
    "problems.reason_alarm": "Ein Alarm oder ein fehlgeschlagener Anruf",
    "problems.reason_data_request": "Eine Auskunftsanfrage einer betroffenen Person",
    "problems.reason_menu_change": "Die Speisekarte des Restaurants wird eingerichtet oder geändert",
}

EN = {
    "problems.unreachable": "not reachable",
    "problems.too_slow": "answers too slowly",
    "problems.not_asked": "could not be asked",
    "problems.refused": "refuses the token",
    "problems.not_a_status": "answer is not a status",
    "problems.not_an_answer": "answer cannot be read",
    "problems.not_taken": "does not take this request",
    "problems.not_known": "does not know this question (an older version?)",
    "problems.no_restaurant": "no restaurant in the stack yet",
    "problems.no_settings": "its restaurant has no settings yet",
    "problems.other_customer": "another customer answers at this address",
    "problems.no_key": "its restaurant has no customer key yet",
    "problems.wrong_stack": "is not this customer's stack (another key, or none): nothing was done",
    "problems.by_rule": "refuses this by a rule of its own",
    "problems.stale": "says the restaurant changed since this page was read",
    "problems.no_link": "answered without a link",
    "problems.no_such_call": "knows no call of this id (or the call is older than the call list reaches)",
    "problems.note_print": "print bridge silent",
    "problems.note_backup": "no backup yet",
    "problems.reason_restaurant_report": "The restaurant reported a problem",
    "problems.reason_guest_complaint": "A guest complained about a call",
    "problems.reason_alarm": "An alarm or a failed call",
    "problems.reason_data_request": "A data subject request",
    "problems.reason_menu_change": "The restaurant's menu is set up or changed",
}
