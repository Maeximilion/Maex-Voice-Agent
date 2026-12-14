"""The banners a page shows after a step, by the word in its address, and the
sentences of the pages' refusals (never text from the request)."""

from __future__ import annotations

DE = {
    "notes.passkey_added": "Passkey hinzugefügt.",
    "notes.passkey_removed": "Passkey entfernt.",
    "notes.passkey_refused": "Der Passkey wurde nicht hinzugefügt. Fangen Sie von vorn an; ein Gerät kann einen Passkey halten.",
    "notes.totp_set": "Das neue TOTP-Geheimnis ist in Kraft. Die alten Codes sind ungültig.",
    "notes.totp_removed": "TOTP entfernt. Melden Sie sich ab jetzt mit einem Passkey an.",
    "notes.code_wrong": "Dieser Code gehört nicht zum neuen Geheimnis.",
    "notes.factor_needed": "Nicht entfernt: das Konto behält TOTP oder mindestens zwei Passkeys.",
    "notes.reason_needed": "Keine Anrufe angezeigt: wählen Sie einen Grund, eine Ticket- oder Issue-Nummer und einen Tag.",
    "notes.step_reason_needed": "Nichts geöffnet oder geändert: wählen Sie einen Grund und eine Ticket- oder Issue-Nummer.",
    "notes.call_needed": "Kein Anruf angezeigt: wählen Sie einen Kunden und einen Grund und geben Sie eine Ticket- oder Issue-Nummer und die ID des Anrufs so an, wie eine Logzeile sie schreibt.",
    "notes.passkey_only": "Dieses Konto bestätigt mit seinem Passkey.",
}

EN = {
    "notes.passkey_added": "Passkey added.",
    "notes.passkey_removed": "Passkey removed.",
    "notes.passkey_refused": "The passkey was not added. Start again; a device can hold one passkey.",
    "notes.totp_set": "The new TOTP secret is in force. The old codes are void.",
    "notes.totp_removed": "TOTP removed. Sign in with a passkey from now on.",
    "notes.code_wrong": "That code does not belong to the new secret.",
    "notes.factor_needed": "Not removed: the account keeps TOTP or at least two passkeys.",
    "notes.reason_needed": "No calls shown: choose a reason, a ticket or issue number and a day.",
    "notes.step_reason_needed": "Nothing opened or changed: choose a reason and a ticket or issue number.",
    "notes.call_needed": "No call shown: choose a customer and a reason, and give a ticket or issue number and the call's id as a log line writes it.",
    "notes.passkey_only": "This account confirms with its passkey.",
}
