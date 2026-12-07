"""agent/escalation.py: Sofort-Auslöser aus docs/05 §4, geprüft vor dem Modell."""

import unicodedata

import pytest

from api.agent.escalation import (
    addresses_a_person,
    asks_more,
    check,
    names_an_additive,
    only_declines,
    without_human_question,
)


def test_beschwerde_wird_erkannt():
    assert check("Ich möchte mich beschweren, das war eine Katastrophe") == "complaint"


def test_mensch_wunsch_wird_erkannt():
    assert check("Kann ich bitte mit einem Menschen sprechen?") == "human_requested"


def test_storno_wird_erkannt():
    assert check("Ich möchte meine Reservierung stornieren") == "cancellation"


def test_storno_als_substantiv_wird_erkannt():
    """Die kanonische Kundenformulierung aus docs/05 §4 ("Storno meiner
    Reservierung") traf bisher kein Stichwort, nur die Verbformen (Codex-Review
    PR #102, P2)."""
    assert check("Storno meiner Reservierung, bitte") == "cancellation"


def test_unauffaelliger_text_loest_nichts_aus():
    assert check("Ich hätte gerne einen Tisch für vier Personen") is None


def test_erkennung_ist_gross_klein_unabhaengig():
    assert check("BESCHWERDE!") == "complaint"


def test_leerer_text_loest_nichts_aus():
    assert check("") is None


@pytest.mark.parametrize(
    "said",
    [
        "Ich beschwere mich über die Lieferung.",
        "Ich habe mich gestern schon beschwert.",
        "Warum beschwerst du dich?",
        "Ich reklamiere die Pizza.",
        "Die Pizza war kalt, das habe ich reklamiert.",
        "Meine Beschwerden von gestern sind noch offen.",
        # Spoken without the ending (review of #861).
        "Ich beschwer mich, die Pizza war kalt.",
        "Da beschwer' ich mich.",
    ],
)
def test_every_form_of_a_complaint_word_is_read_by_the_core(said):
    """The stems of `_COMPLAINT_WORD`, not only the infinitive and the noun
    (#861): "Ich beschwere mich" and "Ich reklamiere" reached the model."""
    assert check(said) == "complaint"


@pytest.mark.parametrize(
    "said",
    [
        "Der Weg zu Ihnen ist beschwerlich.",
        "Wir wollen einen unbeschwerten Abend bei Ihnen.",
        "Ich habe Ihre Reklame in der Zeitung gesehen.",
    ],
)
def test_words_that_only_share_the_stem_are_no_complaint(said):
    """The stems alone would read these as complaints (#861)."""
    assert check(said) is None


@pytest.mark.parametrize(
    "illness",
    [
        "Magenbeschwerden",
        "Magen-Darm-Beschwerden",
        chr(0x2011).join(["Herz", "Kreislauf", "Beschwerden"]),
    ],
)
def test_a_health_complaint_goes_to_the_team_and_gets_no_remedy(illness):
    """ "Magenbeschwerden" holds "beschwerde" and stays a complaint, but a
    guest who fell ill is the team's (D19), never a rule of the catalogue.
    Written with hyphens too, as a speech engine does (review of #861)."""
    from api.agent.escalation import names_an_incident, only_a_complaint

    said = f"Ich habe {illness} nach Ihrem Essen, das Essen war kalt."
    assert check(said) == "complaint"
    assert names_an_incident(said)
    assert not only_a_complaint(said)


# -- without_human_question: whether a person is on the line (docs/09 L1) ------


def _rest(text: str) -> str:
    rest = without_human_question(text)
    assert rest is not None
    return rest


@pytest.mark.parametrize(
    "text",
    [
        "Sind Sie ein Mensch?",
        "sind sie ein echter mensch",
        "Bist du eine KI?",
        "Ist das ein Roboter?",
        "Spreche ich mit einem Menschen?",
        "Spreche ich da gerade mit einer Maschine?",
        "Rede ich hier mit einem Computer?",
        "Bin ich mit einem echten Menschen verbunden?",
        "Moment, sind Sie ein Bot?",
        "Sind Sie eine künstliche Intelligenz?",
        "Sind Sie ein Mensch oder eine Maschine?",
        "Ist das ein Chatbot? Ich wollte bestellen.",
        # Ultrareview of PR #372: phrasings the first list missed.
        "Sind Sie überhaupt ein Mensch?",
        "Sind Sie tatsächlich ein Mensch?",
        "Ist da ein Mensch?",
        "Ist hier ein Mensch dran?",
        "Bin ich bei einem Roboter?",
        "Sind Sie eine K.I.?",
        "Sie sind ein Roboter, oder?",
        "Du bist doch eine Maschine?",
    ],
)
def test_the_question_for_a_human_is_recognised(text):
    assert without_human_question(text) is not None


@pytest.mark.parametrize(
    "text",
    [
        # The wish, not the question: escalation, not an answer.
        "Kann ich bitte mit einem Menschen sprechen?",
        "Ich will mit einem Menschen sprechen.",
        # The words, but no question about the agent.
        "Ist das Gericht auch für Menschen mit Nussallergie?",
        "Ist das automatisch mit Reis?",
        "Sind Sie echt schon ausgebucht?",
        "Ich bin ein Mensch, der gern scharf isst.",
        "Ist das Problem mit dem Computer gelöst?",
        "Ich hätte gerne einen Tisch für vier Personen",
        "",
    ],
)
def test_other_sentences_are_no_question_for_a_human(text):
    assert without_human_question(text) is None


def test_what_else_the_sentence_says_is_left_for_check():
    """Codex PR #372: the words of the question ("mit einem Menschen") are
    those of the wish to talk to one; read past them, a cancellation or the
    wish itself in the same sentence still counts."""
    rest = without_human_question(
        "Spreche ich mit einem Menschen? Ich möchte meine Reservierung stornieren."
    )
    assert rest is not None and "mensch" not in rest
    assert check(rest) == "cancellation"

    rest = without_human_question(
        "Sind Sie ein Mensch? Ich will mit einem Menschen sprechen."
    )
    assert rest is not None
    assert check(rest) == "human_requested"

    assert check(_rest("Spreche ich mit einem Menschen?")) is None


@pytest.mark.parametrize(
    "text",
    [
        "Spreche ich mit einer Maschine oder mit einem Menschen?",
        "Spreche ich hier mit einem Roboter oder mit einem Menschen?",
        "Bin ich mit einem Computer oder mit einem Menschen verbunden?",
    ],
)
def test_both_halves_of_an_either_or_question_are_the_question(text):
    """Ultrareview of PR #372: the half after "oder" holds the words of the
    wish ("mit einem Menschen") and is still the question."""
    assert check(_rest(text)) is None


@pytest.mark.parametrize(
    ("text", "more"),
    [
        ("Sind Sie ein Mensch?", False),
        ("Hallo, sagen Sie mal, sind Sie ein Mensch?", False),
        ("Guten Tag, ist das ein Roboter? Ehrlich jetzt?", False),
        ("Sind Sie ein Roboter? Ich möchte einen Tisch für vier.", True),
        ("Ist das ein Computer? Morgen um 19 Uhr bitte.", True),
        ("Sind Sie ein Mensch? 2 mal die 13", True),
    ],
)
def test_asks_more_tells_a_request_from_greeting_words(text, more):
    assert asks_more(_rest(text)) is more


# -- taken for a person without asking (Art. 50 guidelines point 40, #638) -----


@pytest.mark.parametrize(
    ("text", "more"),
    [
        ("Wie heißen Sie denn?", False),
        ("wie heissen sie", False),
        ("Wie war noch mal Ihr Name?", False),
        ("Hallo, mit wem spreche ich?", False),
        ("Wie heißt du eigentlich?", False),
        ("Wie heißen Sie? Einen Tisch für vier bitte.", True),
    ],
)
def test_the_question_for_the_agents_name_is_read_like_the_one_for_a_human(text, more):
    rest = without_human_question(text)
    assert rest is not None
    assert asks_more(rest) is more


@pytest.mark.parametrize(
    "text",
    [
        "Wie ist Ihr Name bitte?",
        "Wie ist Ihr Name, bitte?",
        "Wie war Ihr Name noch mal?",
        "Wie heißen Sie bitte?",
        "Mit wem spreche ich bitte?",
    ],
)
def test_a_filler_behind_the_name_question_asks_nothing_more(text):
    """#649: "Wie war noch mal Ihr Name?" got the offer of the team, the same
    filler behind the name counted as a request of its own."""
    rest = without_human_question(text)
    assert rest is not None
    assert not asks_more(rest)


@pytest.mark.parametrize(
    "text",
    [
        # Decomposed umlaut: "a" and the combining mark.
        unicodedata.normalize("NFD", "Ist da Geschmacksverstärker drin?"),
        "Sind da E\u2011Nummern drin?",  # non-breaking hyphen
        "Sind da E\u2013Nummern drin?",  # en dash
    ],
)
def test_an_additive_in_another_unicode_form_is_still_read(text):
    """#649: the patterns read one form of each letter and of the hyphen."""
    assert names_an_additive(text)


@pytest.mark.parametrize(
    "text",
    [
        "Danke, junge\u00a0Frau.",  # no-break space
        unicodedata.normalize("NFD", "Danke, Fräulein."),
    ],
)
def test_an_address_in_another_unicode_form_is_still_read(text):
    assert addresses_a_person(text)


@pytest.mark.parametrize(
    "text",
    [
        "Danke, junge Frau, das wars dann.",
        "Junger Mann, zweimal die 13 bitte.",
        "Guten Tag, gute Frau, ich hätte gern einen Tisch.",
        "Fraeulein?",
        "Ja, junge Frau.",
    ],
)
def test_an_address_as_a_person_is_a_cue_and_no_question(text):
    """A "Ja" next to it answers what the agent asked: read as a question, it
    got the offer of the team and the yes was lost."""
    assert addresses_a_person(text)
    assert without_human_question(text) is None


@pytest.mark.parametrize(
    "text",
    [
        "Wie heißt das Gericht mit den Nudeln?",
        "Wie ist der Name der Suppe?",
        "Auf welchen Namen? Mein Name ist Müller.",
        "Ich komme mit meiner Frau und einem jungen Mann.",
        "Mit wem muss ich wegen der Rechnung sprechen?",
    ],
)
def test_other_sentences_take_the_agent_for_no_person(text):
    assert without_human_question(text) is None
    assert not addresses_a_person(text)


def test_a_cue_inside_the_question_is_cut_once():
    """The name question and the question for a human share words: cut one
    after the other, the second cut would take what follows the sentence."""
    rest = without_human_question(
        "Mit wem spreche ich, mit einem Menschen? Einen Tisch für vier bitte."
    )
    assert rest is not None
    assert "tisch für vier bitte" in rest
    assert "mensch" not in rest and "wem" not in rest


def test_a_wish_inside_the_complaint_phrase_keeps_the_sentence_for_the_team():
    """ "möchte gern bestellen, aber zuerst beschweren": the order wish must not
    vanish with the complaint, or the call ends on a remedy (#657, P1)."""
    from api.agent.escalation import only_a_complaint

    assert not only_a_complaint(
        "Ich möchte gern bestellen, aber zuerst beschweren: die Pizza gestern war kalt."
    )
    assert only_a_complaint("Ich möchte mich gerne beschweren, die Pizza war kalt.")
    assert only_a_complaint("Ich will mich über die Lieferung beschweren.")
    # A noun names what happened, no wish (Codex PR #715).
    assert only_a_complaint(
        "Ich möchte mich über die Bestellung beschweren, das Essen war kalt"
    )
    assert only_a_complaint("Ich möchte mich über die Abholung beschweren.")


@pytest.mark.parametrize(
    "said",
    [
        "Die 23 bitte, ich möchte mich auch beschweren, die Pizza gestern war kalt.",
        "Zwei Pizzen bitte, möchte mich beschweren: die Pizza war kalt.",
        "Ich will eine Pizza, will mich beschweren, die Pizza war kalt.",
        "Die 23 bitte. Ich möchte mich auch beschweren, die Pizza war kalt.",
        "Ich hätte gern die 23, wollen mich aber auch beschweren, das Essen war kalt.",
    ],
)
def test_a_modal_wish_in_the_complaint_gap_keeps_the_order_for_the_team(said):
    """A wish word in front of the complaint must not be swallowed by it when
    the gap holds a wish of its own: the order would be lost (#738, P1)."""
    from api.agent.escalation import only_a_complaint

    assert not only_a_complaint(said)


@pytest.mark.parametrize(
    "said",
    [
        "Ich möchte die 23, beschweren muss ich mich aber auch, die Pizza war kalt.",
        "Ich nehme die 23, aber beschweren muss ich mich auch, die Pizza war kalt.",
        "Ich möchte die 23, außerdem beschwere ich mich, die Pizza war kalt.",
        "Ich bestelle die 23, außerdem reklamiere ich die Pizza, die war kalt.",
        "Ich möchte den Salat, reklamieren muss ich auch, die Pizza war kalt.",
        "Ich nehme zwei Suppen, ich beschwere mich aber auch, die Pizza war kalt.",
    ],
)
def test_the_orders_own_wish_word_is_no_part_of_the_complaint(said):
    """The order's verb with its dish within four words of "beschwer" or
    "reklam" was cut away as the complaint's wish: the remedy ended the call
    and the order was lost (#744 follow-up, P1)."""
    from api.agent.escalation import only_a_complaint

    assert not only_a_complaint(said)


def test_a_reason_after_ueber_or_wegen_stays_part_of_the_complaint():
    """What the guest complains about may stand in the gap: after "über" or
    "wegen" it is the complaint's object, not a dish ordered."""
    from api.agent.escalation import only_a_complaint

    assert only_a_complaint("Ich möchte mich über die 23 beschweren, die war kalt.")
    assert only_a_complaint("Ich möchte mich wegen der Lieferung beschweren.")
    assert only_a_complaint("Ich möchte mich darüber beschweren, es war kalt.")


@pytest.mark.parametrize(
    "said",
    [
        "Ich möchte mich beim Chef beschweren.",
        "Ich möchte mich bei Ihrem Chef beschweren.",
        "Ich möchte mich bei der Chefin beschweren.",
        "Ich will mich beim Fahrer beschweren.",
    ],
)
def test_the_person_complained_to_stays_part_of_the_complaint(said):
    """After "bei" or "beim", up to two words name the person the guest
    complains to, as on main before the #744 follow-up (Graphify on PR #793)."""
    from api.agent.escalation import only_a_complaint

    assert only_a_complaint(said)


@pytest.mark.parametrize(
    "said",
    [
        "Ich möchte bei Ihnen Pizza, beschweren muss ich mich aber auch.",
        "Ich möchte beim Fahrer zahlen, beschweren muss ich mich auch.",
        "Ich möchte bei Ihnen eine Pizza beschweren muss ich mich auch.",
    ],
)
def test_an_order_behind_bei_stays_for_the_team(said):
    """ "bei" does not open the gap to an order: behind a comma or before a new
    clause the words are a dish ordered, and the order stays for the team."""
    from api.agent.escalation import only_a_complaint

    assert not only_a_complaint(said)


@pytest.mark.parametrize(
    "said",
    [
        "Ich möchte die Pizza reklamieren",
        "Ich möchte die Pizza reklamieren, die war kalt.",
        "ich möchte die 23 reklamieren die war kalt",
        "Ich möchte gerne meine kalte Pizza reklamieren.",
    ],
)
def test_the_dish_complained_about_stays_part_of_the_complaint(said):
    """A dish right before "reklamieren" is what the guest complains about,
    no order: the remedy offer comes first (Maxi, 15.11.2026)."""
    from api.agent.escalation import only_a_complaint

    assert only_a_complaint(said)


@pytest.mark.parametrize(
    "said",
    [
        "ich möchte eine margherita reklamieren muss ich auch die pizza war kalt",
        "Ich möchte die 23 und die Pizza reklamieren, die war kalt.",
        "ich möchte die 23 die pizza reklamieren die war kalt",
        "Ich möchte die 23 bestellen und die Pizza reklamieren.",
    ],
)
def test_a_dish_with_an_order_in_front_of_reklamieren_goes_to_the_team(said):
    """A dish before a new clause ("reklamieren muss ich auch") or behind an
    "und" belongs to an order (#744 follow-up)."""
    from api.agent.escalation import only_a_complaint

    assert not only_a_complaint(said)


def test_gern_and_bitte_stay_allowed_inside_the_complaint_phrase():
    from api.agent.escalation import only_a_complaint

    assert only_a_complaint("Ich möchte gern mich beschweren, die Pizza war kalt.")
    assert only_a_complaint("Ich möchte bitte mich beschweren, die Pizza war kalt.")


@pytest.mark.parametrize(
    "said",
    [
        "Die 23 bitte, beschweren muss ich mich auch, die Pizza gestern war kalt.",
        "Zwei Pizza gerne, dann noch eine Beschwerde: die Pizza war kalt.",
        "Zweimal die 23 gerne, außerdem eine Beschwerde, die Pizza war kalt.",
        "Eine Margherita bitte. Beschwerde habe ich auch noch, die Pizza war kalt.",
        # No commas from the speech engine: "gerne" still closes the order.
        "die 23 gerne möchte ich mich auch beschweren die pizza war kalt",
    ],
)
def test_a_bitte_or_gern_that_closes_an_order_is_no_wish_of_the_complaint(said):
    """A bare "bitte" or "gern" in front of the complaint word ends the order
    before it: taken as the complaint's wish, the order went with it and the
    remedy ended the call (ledger #764)."""
    from api.agent.escalation import only_a_complaint

    assert not only_a_complaint(said)


@pytest.mark.parametrize("closing", ["bitte", "gern", "gerne"])
@pytest.mark.parametrize("gap", [", ", " ", ". ", "; "])
@pytest.mark.parametrize(
    "complaint",
    [
        "beschweren muss ich mich auch",
        "möchte ich mich auch beschweren",
        "ich möchte mich beschweren",
        "würde mich gerne beschweren",
        "eine Beschwerde habe ich auch",
        "die Pizza möchte ich reklamieren",
    ],
)
def test_no_order_closing_word_is_ever_taken_into_the_complaint(
    closing, gap, complaint
):
    """The #738, #744 and ledger #764 class, by construction: whatever the
    speech engine sets between an order and its complaint, the word that closes
    the order keeps the sentence for the team."""
    from api.agent.escalation import only_a_complaint

    said = f"Die 23 {closing}{gap}{complaint}, die Pizza war kalt."
    assert not only_a_complaint(said), said
    assert not only_a_complaint(said.lower().replace(",", "").replace(".", ""))


@pytest.mark.parametrize(
    "said",
    [
        "Ich würde mich gerne beschweren, die Pizza war kalt.",
        "Ich wollte mich gerne beschweren, die Pizza war kalt.",
        "Ich hätte gern eine Beschwerde, die Pizza war kalt.",
        "Ich möchte mich bitte beschweren, die Pizza war kalt.",
        "Ich will mich mal beschweren, die Pizza war kalt.",
        "gerne würde ich mich beschweren das essen war kalt",
    ],
)
def test_the_wish_that_is_the_complaint_still_counts_as_the_complaint(said):
    from api.agent.escalation import only_a_complaint

    assert only_a_complaint(said)


@pytest.mark.parametrize(
    "illness",
    [
        "ich habe seitdem Bauchschmerzen",
        "seitdem habe ich Magenschmerzen",
        "mir ist schlecht geworden",
        "mir geht es seitdem schlecht",
        "mir ist, glaube ich, schlecht",
        "uns war die ganze Nacht schlecht",
        "ich musste mich übergeben",
        "mein Sohn hat sich übergeben",
        "sie erbrach die ganze Nacht",
    ],
)
def test_a_complaint_of_a_guest_who_fell_ill_is_the_teams(illness):
    """Illness in everyday words inside a complaint gets no remedy of the
    catalogue (G0 code review #1130, finding 3)."""
    from api.agent.escalation import only_a_complaint

    assert not only_a_complaint(
        f"Ich möchte mich beschweren, das Essen war kalt und {illness}."
    )


@pytest.mark.parametrize(
    "said",
    [
        "Ich möchte mich beschweren, die Pizza war schlecht.",
        "Ich möchte mich beschweren, das Essen war kalt.",
        "Ich möchte mich beschweren, der Fahrer hat das Wechselgeld falsch übergeben.",
    ],
)
def test_a_plain_complaint_keeps_its_remedy(said):
    from api.agent.escalation import only_a_complaint

    assert only_a_complaint(said)


@pytest.mark.parametrize(
    "said",
    [
        "Ist da Glutamat drin? Davon bekomme ich immer Kopfschmerzen.",
        "Wird das in derselben Fritteuse gemacht? Sonst kriege ich Bauchschmerzen.",
    ],
)
def test_a_symptom_next_to_a_trace_question_is_no_incident(said):
    """The kitchen note carries it with `allergen_answers` off (Maxi,
    01.12.2026), the team is not called (#1130 review)."""
    from api.agent.escalation import names_an_incident

    assert not names_an_incident(said)


@pytest.mark.parametrize(
    ("said", "incident"),
    [
        ("Hat der Schwarztee Koffein?", False),
        ("Die Quarztorte war trocken.", False),
        ("Die Flasche war zerbrochen.", False),
        ("Der Kübel war kaputt.", False),
        ("Mein Hausarzt sagt, das war verdorben.", True),
        ("Ich war beim Zahnarzt.", True),
        ("Ich habe erbrochen.", True),
        ("Mir ist übel.", True),
        # Compounds count (Codex PR #715).
        ("Das Essen war kalt, mir wurde danach speiübel.", True),
        ("Mir war kotzübel.", True),
        # Symptoms or several complaints, the doubt goes to the team (#861).
        ("Ich habe seit dem Essen Beschwerden.", True),
        ("Ich habe eine Beschwerde, die Pizza war kalt.", False),
    ],
)
def test_an_incident_word_is_read_as_a_word_not_inside_another(said, incident):
    """ "arzt" in "Schwarztee", "erbroch" in "zerbrochen" (#657, P2)."""
    from api.agent.escalation import names_an_incident

    assert names_an_incident(said) is incident


# --- #977: a plain decline of the order read back --------------------------------


@pytest.mark.parametrize(
    "sentence",
    [
        "Nein danke, dann lasse ich es.",
        "Vergessen Sie es, tschüss.",
        "Vergessen Sie die Bestellung, tschüss.",
        "Nee, dann doch nicht.",
        "Vergessen Sie es bitte.",
        "Ach, dann doch nicht, danke. Auf Wiederhören.",
        "Dann lieber nicht.",
        "Dann eben nicht.",
        "Oh, so lange? Dann lassen wir das lieber.",
        "Das dauert mir zu lange, dann lasse ich es.",
        "Lassen Sie es bitte, danke.",
        "Ach, vergessen Sie das einfach.",
        "Lass mal, danke.",
        "Nein danke, dann lass ich es bleiben.",
        # A short "es", a curly apostrophe and "ß" as speech engines write them.
        "Nein danke, dann lass ich's.",
        "Vergessen Sie\u2019s, tschüß.",
        "Dann lassen wir's.",
        "Nein, vielen Dank, dann lasse ich es.",
        "Vergessen Sie es, tschau.",
        # Disbelief at the time first, then the decline.
        "Oh, so lange? Dann doch nicht.",
        "Was, so lange? Dann lassen Sie es.",
        "Zu lange? Dann lasse ich es.",
    ],
)
def test_a_plain_decline_is_one(sentence):
    assert only_declines(sentence)


@pytest.mark.parametrize(
    "sentence",
    [
        # Relief at the time, not a decline (deep review of #977).
        "Oh, doch nicht so lange, alles klar, tschüss.",
        "Ach, so lange dauert das doch nicht. Alles klar, tschüss.",
        "Das dauert doch nicht lange.",
        "Nein, das dauert mir doch nicht zu lange.",
        "Das dauert doch nicht lange, lassen Sie es.",
        # A correction of the read-back: the model drafts it anew.
        "Nein",
        "Nein danke",
        "Nein, doch nicht Lieferung, Abholung!",
        "Nein, das doch nicht.",
        "Nein, doch nicht die ganze Bestellung.",
        "So lange? Dann lassen Sie die Lieferung. Lieber Abholung.",
        "Vergessen Sie die Lieferung, lieber Abholung.",
        "Nein, die Abholung lass ich.",
        # One dish or line, a pronoun for one, or the order kept as it is.
        "Nein, die lassen wir.",
        "Lassen Sie die Zwiebeln weg",
        "Vergessen Sie die Cola",
        "Ja, lassen Sie alles.",
        "Lassen Sie es so, danke",
        "Ach so, lassen Sie es so",
        "Vergessen Sie es nicht",
        "Vergessen Sie die Bestellung doch nicht.",
        "Das vergesse ich doch nicht.",
        # An assent next to it: the guest goes ahead, or says both.
        "Ja, lass machen, tschüss.",
        "Gut, dann lass mal machen.",
        "Ja, alles gut, lassen Sie es.",
        "Ach, vergessen Sie es, alles gut.",
        "Nee, lass mal. Ach doch, okay, gerne.",
        "Nein danke, dann lasse ich es. Ach doch, ja, die Bestellung bitte.",
        "Lassen Sie es, bis gleich.",
        # The gap sweep of the deep review: a pickup ahead, a question asked
        # first, "mir" and "zu" that turn "lassen" round, a plea.
        "Nee, lass mal, danke, bis dann.",
        "Ach, doch nicht! Danke, bis dann.",
        "Dauert das lange? Dann lasse ich es.",
        "Dauert es lange? Dann lassen Sie es.",
        "Lassen Sie mir das bitte.",
        "Das lassen Sie mir mal, danke.",
        "Das lass ich zu",
        "Bitte doch nicht!",
        "Nein, bitte doch nicht!",
        # A correction cut off by a pause: its rest comes as the next turn.
        "Lassen Sie, äh.",
        "Vergessen Sie, äh.",
        "Lassen Sie bitte.",
        "Nein, doch nicht, äh.",
        "Nee, doch nicht.",
        "Nein, eben nicht.",
        # A question, with its mark, without a space after it, or lost.
        "Lasse ich es?",
        "Lasse ich es?!",
        "Lasse ich es?Ja",
        "Lasse ich es dann",
        "Vergesse ich es dann",
        "Ich habe etwas vergessen",
        "Lassen Sie es mich kurz überlegen",
    ],
)
def test_anything_more_than_a_decline_is_none(sentence):
    assert not only_declines(sentence)
