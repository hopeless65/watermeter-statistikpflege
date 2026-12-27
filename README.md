# Watermeter Statistikpflege

Home-Assistant-Custom-Integration zur Prüfung und gezielten Korrektur fehlerhafter Recorder-Statistiken eines Wasserzählers.

**Version:** 1.2.7  
**Integration:** `watermeter_cleanup`  
**Vorgesehene Statistik-ID:** `sensor.watermeter_value`

## Funktionen

- Prüft die Recorder-Statistiken in Stunden- und 5-Minuten-Auflösung.
- Erkennt unplausible negative Änderungen der Statistiksumme.
- Erkennt positive Messausreißer automatisch, wenn Zählerstand und Statistiksumme den Sprung unabhängig bestätigen.
- Erkennt einen möglichen Zählerwechsel/Reset, wenn der neue absolute Zählerstand dem positiven Statistikzuwachs entspricht. Dieser Fall wird nur diagnostiziert, nicht korrigiert.
- Trennt reine Zählerstands-Gegensprünge von tatsächlichen Änderungen der Statistiksumme.
- Zeigt Korrekturereignisse, manuelle Prüffälle und erkannte Zählerwechsel getrennt an.
- Erstellt vor einer Korrektur eine SQLite-Online-Sicherung und prüft das Ergebnis nach der Recorder-Korrektur.
- Behält die fünf neuesten Datenbanksicherungen; ältere Sicherungen werden nur nach vollständig erfolgreicher Korrektur und erneuter fehlerfreier Suche entfernt.

## Erkennungsregeln in Version 1.2.6

### Positive Messausreißer

Die Ausreißergrenze beträgt standardmäßig **450 Liter je fünf Minuten**.

Ein positiver Sprung wird nur dann automatisch korrigiert, wenn sowohl die Änderung des absoluten Zählerstands (`state`) als auch die Änderung der Recorder-Statistiksumme (`sum`) diese zeitbezogene Grenze überschreiten. Beide Änderungen müssen zudem nahezu übereinstimmen (maximal 5 % Abweichung, mit mindestens 2 Litern Toleranz).

Die Grenze wird anhand des tatsächlichen Zeitabstands der Statistikzeilen skaliert. Ist der Summensprung groß, aber der Zählerstand fehlt, ist er kleiner oder stimmen beide Werte nicht ausreichend überein, bleibt der Fall zur manuellen Prüfung stehen.

Die Rohwerte und der absolute Zählerstand werden nicht geändert. Korrigiert wird ausschließlich die Recorder-Statistiksumme über die Recorder-Funktion.

### Neuer Wasserzähler / Zählerwechsel-Erkennung

Ein Zählerwechsel wird diagnostiziert, wenn:
- der absolute Zählerstand (`state`) gegenüber dem vorherigen Statistikintervall fällt,
- die Statistiksumme (`sum`) gleichzeitig positiv steigt und
- der positive Statistikzuwachs innerhalb von maximal 2 Litern oder 2 % dem neuen absoluten Zählerstand entspricht.

Das Intervall wird als **„Zählerwechsel erkannt – keine Summenkorrektur“** angezeigt. Es wird weder als manueller Prüffall noch als Korrekturkandidat behandelt.

### Weitere Sicherheitsregeln

- Ein positiver Summensprung kann auch über ein bestätigtes Gegensprung-Paar freigegeben werden. Dafür müssen sowohl die Statistiksumme als auch der absolute Zählerstand an beiden Endpunkten zusammenpassen.
- Reine Zählerstands-Gegensprünge ohne nachgewiesene fehlerhafte Statistiksumme lösen keine Verbrauchskorrektur aus.
- Vor der Korrektur wird die gesamte Korrekturliste auf Eindeutigkeit und Zulässigkeit geprüft. Bei einem Verstoß wird die Korrektur abgebrochen.
- Vor jeder Korrektur wird eine SQLite-Online-Sicherung erstellt.
- Ältere Sicherungen werden nur entfernt, wenn alle Korrekturen bestätigt sind und die anschließende Suche keine weiteren Kandidaten findet. Bei Fehlern oder unvollständiger Prüfung bleiben die Sicherungen erhalten.
- Es bleiben maximal fünf aktuelle Sicherungen erhalten.
- Änderungen erfolgen über die Recorder-Funktion, nicht durch direkte SQL-Updates.

## Installation über HACS

1. Home Assistant öffnen und **HACS → Integrationen** aufrufen.
2. Das Menü oben rechts öffnen und **Benutzerdefinierte Repositories** auswählen.
3. Diese Repository-Adresse eintragen: `https://github.com/hopeless65/watermeter-statistikpflege`
4. Als Kategorie **Integration** auswählen und hinzufügen.
5. In HACS nach **Watermeter Statistikpflege** suchen und die Integration herunterladen.
6. Home Assistant neu starten.
7. Unter **Einstellungen → Geräte & Dienste → Integration hinzufügen** nach **Watermeter Statistikpflege** suchen und die Einrichtung abschließen.

## Manuelle Installation

1. Den Ordner `custom_components/watermeter_cleanup` aus diesem Repository herunterladen.
2. Den Ordner nach `/config/custom_components/` kopieren. Die Verzeichnisstruktur muss anschließend `/config/custom_components/watermeter_cleanup/` lauten.
3. Home Assistant neu starten.
4. Unter **Einstellungen → Geräte & Dienste → Integration hinzufügen** die Integration **Watermeter Statistikpflege** hinzufügen.

## Konfiguration

In den Integrationsoptionen bitte kontrollieren:

| Option | Vorgabe |
|---|---|
| Statistik-ID | `sensor.watermeter_value` |
| Ausreißer-Schwelle | `450` Liter je 5 Minuten |

**Wichtig für bestehende Installationen:** Bereits gespeicherte Integrationsoptionen werden bei einem Datei-Update nicht automatisch überschrieben. Deshalb Statistik-ID und Schwelle nach dem Update ausdrücklich in den Optionen prüfen.

## Bedienung

- **Ausreißer suchen:** ausschließlich lesende Prüfung; es werden keine Statistikdaten verändert.
- **Ausreißer korrigieren:** führt die Prüfung erneut aus, bricht bei verletzten Sicherheitsregeln ab, erstellt eine SQLite-Online-Sicherung und korrigiert nur freigegebene Statistikintervalle. Die Korrektur ist Administratoren vorbehalten.

Sicherungen werden unter `/config/watermeter_backups/` abgelegt. Die Integration behält automatisch die fünf neuesten Sicherungen; eine Bereinigung erfolgt nur nach einer vollständig erfolgreichen Statistikpflege.

## Dashboard

Eine Lovelace-Beispielkarte befindet sich in [`watermeter_dashboard.yaml`](watermeter_dashboard.yaml). Sie enthält getrennte Anzeigen für:
- Korrekturereignisse,
- manuelle Prüffälle und
- erkannte Zählerwechsel ohne Summenkorrektur.

Die YAML-Karte kann in ein vorhandenes Dashboard übernommen und bei Bedarf an den eigenen Aufbau angepasst werden.

## Lizenz

Dieses Projekt steht unter der **MIT-Lizenz**. Die Lizenz wurde aus dem eigenen Repository [hopeless65/klimadisplay](https://github.com/hopeless65/klimadisplay) übernommen. Den vollständigen Lizenztext findest du in der Datei [LICENSE](LICENSE).

Copyright (c) 2026 hopeless65.

## Versionshistorie

Siehe [CHANGELOG.md](CHANGELOG.md).
