# 17 – Anrufprotokoll ohne Tonaufnahme

> Echte Anrufe lernen, bevor aufgezeichnet werden darf. Das Team notiert nach jedem Anruf eine Zeile, `scripts/call_log.py` macht daraus die Baseline für C1 und Entwürfe für Eval-Fälle.
> Ablage der ausgefüllten Datei: `imports/anrufprotokoll.csv` (im `.gitignore`). UTF-8, Semikolon als Trenner.

---

## 1. Warum ohne Ton

Recording needs the consent of customer and team (§201 StGB) and the full legal check (`docs/09_OPERATIONS_LEGAL.md`). The check's questions have been answered since 20.10.2026, but its duties before the first real call are open (see below), and T-7.x stays blocked. A handwritten log without names and numbers needs neither and already delivers the most important things:

| Frage | Woher | Wofür |
|---|---|---|
| Wie viele Anrufe, wann? | `date`, `time` | C1 Baseline, Stoßzeiten, Personalplanung für `overflow` |
| Was wollen die Leute? | `intent` | Anrufmix, Reihenfolge der Stufen bestätigen |
| Wie gehen Anrufe aus? | `outcome` | Team-Baseline für Gate G4 |
| Wie sagen Kunden es? | `phrases` | Aliase, Eval-Fälle (`docs/08` §5) |
| Was ging schief? | `problems` | Fehler-Taxonomie, Leiter (`docs/05`) |

**Entschieden (Maxi, 24.09.2026):** Das Protokoll darf vor dem abgeschlossenen Rechts-Check geführt werden. Der DSFA-Entwurf vom 24.09.2026 führt es trotzdem als Verarbeitung personenbezogener Daten (D12), weil Uhrzeit und Wortlaut über die Anrufliste des Routers einem Anrufer zugeordnet werden können. Deshalb gelten die Regeln unten und eine Löschfrist von 90 Tagen für die CSV (D10). Keine Rechtsberatung.

**Confirmed by the legal check (20.10.2026, `docs/09_OPERATIONS_LEGAL.md` §1 L15):** E10 and the 90 days stand. Maxi decided that the log records only the hour of a call, not the minute, so a line can hardly be matched to the router's call list. Since T-11.4 the column `time` holds the hour, and the script cuts a minute in older rows to the hour (section 3). The privacy notice on example.com names the log once it is online.

---

## 2. Das Format

| Spalte | Pflicht | Beispiel | Regel |
|---|---|---|---|
| date | ja | `24.09.2026` | TT.MM.JJJJ |
| time | ja | `18` | Stunde, in der der Anruf begann, Ortszeit; `18 Uhr` geht auch. Never the minute (L15): a row with `18:42` passes, and the next run cuts it to `18` in the CSV |
| duration_min | nein | `3` | Minuten, geschätzt reicht, Komma erlaubt, höchstens 240 |
| intent | ja | `abholung` | `reservierung` · `abholung` · `lieferung` · `beschwerde` · `frage` · `sonstiges` |
| outcome | ja | `erledigt` | `erledigt` · `rueckruf` · `abgelehnt` (ausgebucht, außerhalb Liefergebiet) · `abgebrochen` |
| phrases | nein | `zweimal die dreiundzwanzig \| ja passt so` | **wörtlich**, wie der Kunde es sagte, Sätze mit `\|` oder Zeilenumbruch in der Zelle trennen. Bleibt in der CSV, kommt nie ins Repo (§3) |
| items | nein | `2x 23, 1x Frühlingsrollen` | was am Ende bestellt wurde, **Komma**, nie Semikolon |
| problems | nein | `sagte erst 32, meinte 23` | Missverständnis, Rückfrage, Ärger |

Genau diese acht Spalten, jede einmal; eine zusätzliche Spalte (etwa `phone`) lehnt das Script ab, weil sie nie geprüft würde. Groß- und Kleinschreibung und Umlaute sind egal (`Rückruf` = `rueckruf`). Die Kürzel vom Druckbogen gehen auch: Anliegen `R` `A` `L` `B` `F` `S`, Ergebnis `E` `RR` `AL` `AB`. Vorlage mit zwei Beispielzeilen: `docs/vorlagen/anrufprotokoll.csv`. Papierbogen zum Ausdrucken: `docs/vorlagen/anrufprotokoll_druck.html`.

### Nie ins Protokoll
- **Namen** des Kunden. Im Satz „Auf Müller bitte" steht dann „Auf Mueller bitte" (der Platzhalter aus den Evals).
- **Telefonnummern, Adressen, E-Mail.** Bei Lieferung reicht „Lieferung in die Weststadt".
- Kürzel oder Namen aus dem Team.
- **Allergien oder Unverträglichkeiten** („ich habe eine Nussallergie“, „er hat Allergien“). Das ist ein Gesundheitsdatum (DSFA M8). Die Frage zum Gericht schreibt ihr als „welche Allergene hat die 23?“ oder „sind in der 23 Nüsse?“

Das Script ist ein **Sicherheitsnetz, keine Garantie**: Muster erkennen häufige Formen, nie alle. Die Regel oben gilt vor dem Script. Es lehnt die ganze Datei ab, sobald ein Freitext nach Telefonnummer, E-Mail, Adresse oder Allergie aussieht:

- Telefonnummer: sechs Ziffern in Folge, auch mit Klammer, Strich, Leerzeichen oder Punkt zwischen Ziffern, und diktiert („null sieben zwei eins …“, „null sieben einundzwanzig …“)
- E-Mail: jede Domain („name@mail.example.de“, „name@example.io“), auch mit Leerzeichen oder diktiert („mueller at gmx punkt de“)
- Adresse: Straße mit Hausnummer, auch „Kaiser-Str. 12“, „Kaiser Straße 12a“, „Hauptstraße Nr. 12“, „Neuer Markt 3“, „Sonnenhof 3“, „Bahnhofchaussee 10“; nach „am“, „an der“, „in der“ und ähnlichen auch ohne Straßen-Endung („Am Stadtgarten 5“); nach „Adresse“, „wohne“, „Lieferung an“ jede Zahl („meine Adresse ist Lindenblick 4“); das Wort „Hausnummer“; eine Postleitzahl vor einem Ort. Ausgeschriebene Zahlen zählen wie Ziffern („Hauptstraße zwölf“), auch getrennt geschrieben („Hauptstraße ein und zwanzig“) und ab tausend („Hauptstraße tausend“). Ein Stadtteil ist erlaubt, eine Zahl vor „Uhr“, „Minuten“, „Personen“ oder „mal“ gilt nicht als Hausnummer, ebenso Datum und Uhrzeit („19.30“, „25.09.“) und eine Zahl hinter Artikel, Wochentag, Monat oder „um“, „gegen“, „halb“, „für“ („am Freitag die 23“, „am Samstag gegen 19.30“). Ein Komma beendet den Bereich nach „Lieferung nach“ oder „wohne“ („Lieferung nach Weststadt, zwei Pizza“)
- Allergie: jedes „Allergi…“ (Allergie, Allergien, allergisch), „Unverträglichkeit“, „Intoleranz“. Erlaubt ist nur „Allergene“

Ein Datum mit Jahr schlägt deshalb auch an: `25.09.` statt `25.09.2026` schreiben, `am 25.09. 19 Uhr` geht. Mehrere Kartennummern mit Komma trennen (`die 12, 34 und 56`), sonst sehen sie wie eine Nummer aus. Namen erkennt das Script nicht, die bleiben Handarbeit.

---

## 3. Auswerten

```bash
python -m scripts.call_log imports/anrufprotokoll.csv
python -m scripts.call_log imports/anrufprotokoll.csv --cases imports/eval_entwuerfe/
python -m scripts.call_log imports/anrufprotokoll.csv --retention-days 90        # nur anzeigen
python -m scripts.call_log imports/anrufprotokoll.csv --retention-days 90 --delete # wirklich löschen
```

The older German option names `--frist-tage` and `--loeschen` still work. An invalid line in `.env` ends the run with exit 2 and the name of the setting; a period given with `--retention-days` reads no `.env`. The script needs `pydantic-settings` but not SQLAlchemy or a database. The script's messages and report are English since #983; the column values the team types stay German.

Ausgabe: Anzahl, Anliegen und Ergebnis mit Anteil, mittlere Dauer, Anrufe je Stunde, Anrufe je Wochentag als Mittel je Tag (ein Wochentag, der im Zeitraum öfter vorkommt, wirkt sonst stärker, `-` wenn er nicht vorkommt), alle notierten Probleme mit Zeilennummer der CSV. Exit-Code 0 ausgewertet, 1 Prüffehler oder Datei nicht UTF-8 (nichts ausgewertet), 2 Datei fehlt oder ist nicht lesbar, Zielordner liegt in `evals/cases/` oder das ID-Verzeichnis `.call_log_ids.json` oder mit `--cases` das Salz `.call_log_salt` ist unlesbar oder ungültig (dann ändert der Lauf nichts, auch nicht mit `--delete`); the salt counts also without `--cases` when a row still carries its minute and the salt file exists. Rows with the same free text in the same hour are named by line number ("doppelt abgetippt? Dann eine loeschen"); they still count as two calls, because without the minute a row typed twice and two calls with the same words look alike. Rows without phrases, items and problems are never named: two short questions in one hour are common.

**Cut to the hour (T-11.4).** Every run, with or without options, rewrites a `time` with minutes (`18:42`) to the hour (`18`) in the CSV, in the same safe way as `--delete` (other cells unchanged, file rights kept), and prints how many rows it cut. A file with errors is never changed. The case ID of such a row changes with it (section Eval-Entwürfe); a reviewed case in `evals/cases/` keeps its old ID in its file name, so the ID directory notes the old ID under the new one (`was`), with the fingerprint of the row at review. The run then neither writes a second draft for it nor reports it without a row, and a correction made before the cut is still reported.

### Löschfrist
`--retention-days N` zeigt, wie viele Einträge älter als N Tage sind; mit `--delete` entfernt das Script sie aus der CSV (die übrigen Zeilen bleiben unverändert; die neue Datei ersetzt die alte erst, wenn sie vollständig geschrieben ist, und behält ihre Dateirechte). Salz und ID-Verzeichnis legt das Script nur für den eigenen Benutzer lesbar an (0600). On Windows every file the script writes, the CSV after `--delete` too, gets an ACL for the current user alone without inherited entries, since NTFS ignores the file mode. Ohne `--retention-days` gilt `CALL_LOG_RETENTION_DAYS` aus der Umgebung oder der `.env` im Arbeitsverzeichnis (wie jede Einstellung der API). `--delete` ohne Frist bricht ab (Exit 2), eine Datei mit Prüffehlern wird nie verändert (Exit 1). Die Frist ist **90 Tage** (D10, entschieden 24.09.2026), in `.env` als `CALL_LOG_RETENTION_DAYS=90`. Ein Entwurf, der kein gültiges JSON mehr ist, bleibt liegen und wird gemeldet.

### Eval-Entwürfe
Mit `--cases` wird jede Zeile mit Kundensätzen zum **Gerüst** eines Falls im Format von `docs/08` §1, `source: "handcrafted"`, Dateiname `protokoll_<id>_<anliegen>.json`. **Der Entwurf enthält keinen echten Kundensatz**, `transcript` trägt höchstens erfundene Zeilen (DSFA M15, CLAUDE.md §8: echte Kundensätze nie ins Git). Das Team stellt die Sätze mit eigenen Worten nach: gleiches Anliegen, gleiches Problem, anderer Wortlaut. Der echte Wortlaut bleibt in der CSV in `imports/`. Die ID kommt aus Datum, Stunde und Reihenfolge der Zeilen in dieser Stunde, nicht aus der Zeilennummer und nicht aus dem Wortlaut: Fälle aus verschiedenen Wochen überschreiben sich in `evals/cases/` nicht, und ein korrigierter Tippfehler ändert die ID nicht. Gesalzen wird mit `.call_log_salt` neben der CSV (in `imports/`, nie ins Repo, beim ersten Lauf angelegt); ohne das Salz lässt sich aus einer ID keine Anrufzeit zurückrechnen. Geht die Datei verloren, bekommen alle Anrufe neue IDs; ist sie leer oder kaputt, bricht das Script ab, statt still mit schwachem oder neuem Salz weiterzumachen. Fällt von mehreren Anrufen derselben Stunde einer weg, rutschen die folgenden nach vorn; einen durchgesehenen Fall, der dadurch keine Zeile mehr hat, meldet das Script. Dafür führt es neben der CSV ein Verzeichnis `.call_log_ids.json` (ID, Anrufdatum und ein gesalzener Fingerabdruck der Zeile, keine Uhrzeit, kein Wortlaut, nie ins Repo): jeder durchgesehene Fall aus diesem Verzeichnis, der keine Zeile mehr hat, wird gemeldet; mit `--delete` fallen abgelaufene Einträge dort weg, auch wenn die CSV keine alte Zeile mehr hat. Wird ein Anruf vor anderen derselben Stunde nachgetragen oder umsortiert, hängen die IDs danach an anderen Anrufen; am Fingerabdruck erkennt das Script das und meldet beim nächsten Lauf jeden betroffenen durchgesehenen Fall einmal (ebenso eine korrigierte Zeile). Ein unlesbares Verzeichnis ersetzt es nicht still, sondern bricht ab. Deshalb eine wachsende CSV, nicht eine Datei je Woche. Einen Zielordner in `evals/cases/` lehnt das Script ab, auch in anderer Schreibweise oder als Unterordner (Exit 2). Jeder Lauf räumt den Ordner auf: Entwürfe, die noch das Feld `review` tragen, werden vorher gelöscht, damit nach einer Korrektur kein überholter Entwurf liegen bleibt. **Deshalb einen Entwurf nie im Entwurfsordner bearbeiten:** zum Nachstellen erst herauskopieren (zum Beispiel nach `imports/in_arbeit/`), sonst überschreibt der nächste Lauf die Arbeit. Ein Fall ohne `review` (schon durchgesehen) bleibt stehen und wird nicht überschrieben. Ein Anruf, dessen ID schon in `evals/cases/` liegt, wird nicht neu entworfen. Weicht das Protokoll inzwischen vom Ergebnis dieses Falls ab (zum Beispiel `erledigt` später zu `abgebrochen` korrigiert) oder ergibt die Zeile gar keinen Fall mehr (zum Beispiel jetzt `frage`), meldet das Script die Datei; der Fall wird von Hand angepasst oder entfernt.

| Protokoll | `expected` |
|---|---|
| reservierung / abholung / lieferung | `intent` = `reservation` / `pickup` / `delivery` |
| outcome `erledigt` | `confirmed: true`, `escalated: false` |
| outcome `abgelehnt` oder `abgebrochen` | `confirmed: false`, `escalated: false` |
| outcome `rueckruf` oder intent `beschwerde` | `escalated: true` |
| `frage`, `sonstiges` ohne Eskalation, oder keine Kundensätze | kein Fall |

Name und Rufnummer stehen nie im Protokoll, der Agent braucht beide vor `confirm`. Ein Fall mit `confirmed: true` bekommt deshalb die erfundene `caller_id` `+497215551234` (Beispielnummer aus `docs/08` §1) und erfundene Zeilen im `transcript`: bei einer Lieferung zuerst „Die Adresse ist Musterstrasse 1 in 12345 Musterstadt.“ (muss in einer Lieferzone der Testdaten liegen), dann „Auf den Namen Mueller.“ und „Ja, das passt.“. Das Ja steht fest am Ende, weil der letzte Satz im Protokoll nicht immer eine Bestätigung ist („Danke“). Die nachgestellten Kundensätze kommen davor. A row typed twice gives two drafts, and the report names both lines: delete one in the CSV before a review.

Ein Entwurf ist **kein** fertiger Fall. Das Feld `review` sagt, was fehlt: Kundensätze nachstellen (Anzahl steht dabei), das notierte Problem nachstellen, Positionen mit Kartennummer nach `expected.items`, dann `review` löschen und die Datei nach `evals/cases/` verschieben.

---

## 4. Ablauf im Betrieb

1. Bogen ausdrucken, neben das Telefon legen. Eine Zeile je Anruf, direkt nach dem Auflegen, 20 Sekunden.
2. Abends oder am Wochenende in die CSV abtippen (Tabellenkalkulation, als „CSV UTF-8 (durch Trennzeichen getrennt)“ speichern; das normale CSV aus Excel ist kein UTF-8 und wird abgelehnt). Bögen danach vernichten.
3. Einmal pro Woche auswerten, Zahlen in die C1-Bestandsaufnahme, danach mit `--retention-days 90 --delete` alles außerhalb der Frist aus der CSV entfernen.
4. Zwei Wochen reichen für eine erste Baseline.

Wenn der Rechts-Check durch ist und die Voice-Plattform steht, übernimmt der Modus `shadow` mit Aufnahme und Transkription (T-7.1 bis T-7.5). **Tonaufnahmen und ihre weitere Verarbeitung brauchen die Einwilligung des Kunden** (Maxi, 24.09.2026; §201 StGB, DSFA M1 bis M3). Das Protokoll bleibt als Vergleich bis Gate G4 sinnvoll.
