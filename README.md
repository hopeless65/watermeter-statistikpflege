# Watermeter Statistikpflege – Version 1.2.6

Version 1.2.6 ergänzt eine automatische, streng begrenzte Erkennung extremer positiver Messsprünge. Die ausgewertete Statistik-ID muss `sensor.watermeter_value` sein.

## Neue Erkennungsregel

- Die Ausreißergrenze beträgt standardmäßig **450 Liter je fünf Minuten**.
- Ein positiver Sprung wird nur dann automatisch korrigiert, wenn **sowohl** die Änderung des absoluten Zählerstands (`state`) **als auch** die Änderung der Recorder-Statistiksumme (`sum`) diese zeitbezogene Grenze überschreiten.
- Zusätzlich müssen beide Änderungen nahezu übereinstimmen (maximal 5 % Abweichung, mindestens 2 Liter Toleranz).
- Die Grenze wird anhand des tatsächlichen Zeitabstands der Statistikzeilen skaliert. Damit werden 5-Minuten-Intervalle und ältere Stundenstatistiken sachgerecht verglichen.
- Ist der Summensprung groß, aber der Zählerstand fehlt, ist er kleiner, oder stimmen beide Werte nicht ausreichend überein, bleibt der Fall zur manuellen Prüfung stehen.
- Die Rohwerte und der absolute Zählerstand werden nicht geändert. Korrigiert wird ausschließlich die Recorder-Statistiksumme über die Recorder-Funktion.

## Neuer Wasserzähler / Zählerwechsel-Erkennung

Version 1.2.6 erkennt zusätzlich einen typischen Recorder-Übergang nach einem Zählerwechsel:

- Der absolute Zählerstand (`state`) fällt gegenüber dem vorherigen Statistikintervall.
- Die Statistiksumme (`sum`) steigt gleichzeitig positiv.
- Der positive Statistikzuwachs entspricht innerhalb von maximal 2 Litern oder 2 % dem neuen absoluten Zählerstand.

Wenn alle Bedingungen erfüllt sind, wird das Intervall als **„Zählerwechsel erkannt – keine Summenkorrektur“** gesondert angezeigt. Es erscheint dann nicht mehr unter den manuellen Prüffällen und wird niemals als Korrekturkandidat verwendet. Die Anzeige enthält den neuen Zählerstand und den entsprechenden Statistikzuwachs.

Diese Regel passt zum Fall, bei dem nach einem Zählerwechsel ein neuer Zählerstand von etwa 2,16 m³ erstmals in der Recorder-Statistik berücksichtigt wird. Der neue Anfangsstand bleibt als tatsächlicher Verbrauch seit dem Einbau erhalten.

Ein negativer `state`-Sprung, dessen Statistikzuwachs nicht zum neuen absoluten Zählerstand passt, wird weiterhin nicht automatisch als Zählerwechsel eingestuft. Große positive Summensprünge bleiben dann manuelle Prüffälle, sofern sie nicht die unabhängige 450-Liter-Ausreißerregel erfüllen.

## Bestehende Sicherheitsregeln

- Negative Statistik-Summenänderungen werden weiterhin als Korrekturkandidaten aufgenommen.
- Ein positiver Summensprung wird weiterhin gemeinsam mit einem negativen Summensprung korrigiert, wenn beide Intervalle innerhalb des Zeitfensters liegen und sowohl Summenänderung als auch absoluter Zählerstand in beiden Intervallen entgegengesetzt und betragsmäßig passend sind.
- Reine Zählerstands-Gegensprünge ohne nachgewiesene fehlerhafte Summe lösen keine Verbrauchskorrektur aus.
- Vor jeder Korrektur prüft die Integration die Eindeutigkeit und Zulässigkeit aller Intervalle. Bei einem Verstoß wird die gesamte Korrektur abgebrochen.
- Vor jeder Korrektur wird eine SQLite-Online-Sicherung erstellt. Änderungen erfolgen über die Recorder-Funktion, nicht durch direkte SQL-Updates.

## Installation / Update

1. ZIP entpacken.
2. Den Ordner `custom_components/watermeter_cleanup` vollständig nach `/config/custom_components/` kopieren und vorhandene Dateien überschreiben.
3. Home Assistant vollständig neu starten.
4. Unter **Einstellungen → Geräte & Dienste → Integrationen → Watermeter Statistikpflege → Konfigurieren** kontrollieren bzw. einstellen:
   - Statistik-ID: `sensor.watermeter_value`
   - Ausreißer-Schwelle: `450`
5. Zunächst **Ausreißer suchen** ausführen. Prüfen, dass als Statistik-ID `sensor.watermeter_value` angezeigt wird und die automatischen positiven Ausreißer plausibel sind.
6. Erst danach **Ausreißer korrigieren** ausführen. Vor jeder Änderung erstellt die Integration ein Backup.
7. Wenn du die mitgelieferte Dashboard-YAML verwendest, `watermeter_dashboard.yaml` ebenfalls aktualisieren. Sie zeigt erkannte Zählerwechsel separat an.

**Wichtig für bestehende Installationen:** Bereits gespeicherte Integrationsoptionen werden bei einem Update nicht überschrieben. Deshalb Statistik-ID und Schwelle nach dem Neustart ausdrücklich in den Optionen prüfen.

## Bedienung

- **Ausreißer suchen**: ausschließlich lesende Prüfung.
- **Ausreißer korrigieren**: führt die Prüfung erneut aus, bricht bei verletzter Sicherheitsregel ab, erstellt eine SQLite-Online-Sicherung und korrigiert freigegebene Statistikintervalle.

Sicherungen liegen unter `/config/watermeter_backups/`.
