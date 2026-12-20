# Mi Fitness Weight Sync

Home-Assistant-Custom-Integration, die neue Gewichtswerte aus einem vorhandenen
HA-Sensor automatisch in die Xiaomi-Cloud (Mi Fitness / Mi Health) hochlädt.
Optional werden zusätzliche Körperwerte (Körperfett, Muskelanteil, Wasser,
Protein, viszerales Fett, Knochenmasse) mit übertragen.

## Funktionen

- **Automatischer Sync:** Neue Werte des Gewichtssensors werden nach einem
  kurzen Debounce (10 s) in die Mi-Fitness-Cloud hochgeladen — dasselbe
  Verhalten wie eine manuelle Eingabe in der Mi-Fitness-App, inklusive
  Zeitstempel und Zeitzone.
- **Optionale Metriken:** Bis zu 6 zusätzliche Sensoren (Entities) können im
  Config-Flow bzw. in den Optionen hinterlegt werden:

  | HA-Sensor            | Erwartete Einheit | Cloud-Feld       |
  | -------------------- | ----------------- | ---------------- |
  | Körperfett (`fat`)   | % (autom. Umrechnung) | `body_fat_rate` |
  | Muskel (`muscle`)    | % (autom. Umrechnung) | `muscle_rate` |
  | Wasser (`water`)     | % (autom. Umrechnung) | `water_rate` |
  | Protein (`protein`)  | % (autom. Umrechnung) | `protein_rate` |
  | Viszerales Fett      | Level (direkt)    | `visceral_fat`   |
  | Knochenmasse (`bone`)| kg (autom. Umrechnung) | `bone_mass` |

- **„Jetzt synchronisieren“-Button:** Synchronisiert den letzten Wert sofort,
  ohne Debounce.
- **Kein Fehl-Sync beim Neustart:** Werte, die vor dem HA-Start zuletzt geändert
  wurden, werden nicht erneut hochgeladen.
- **Konfigurierbar per UI:** Login (E-Mail/Passwort/Region, Captcha + E-Mail-OTP)
  und Sensorauswahl erfolgen komplett über den Config-Flow; Änderungen an den
  Optionen laden die Integration automatisch neu.

## Anforderungen

- Home Assistant **2024.11 oder neuer**
- Ein HACS-fähiges Setup für die Installation (siehe unten)

## Einheiten

- **Gewichtssensor:** Die Einheit wird automatisch aus dem Attribut
  `unit_of_measurement` des Sensors gelesen und nach kg umgerechnet.
  Unterstützt werden **kg, g, lb/lbs, st (Stone) und oz**. Über die Optionen der
  Integration lässt sich die Einheit auch manuell festlegen (Standard: *auto*),
  falls der Sensor keine oder eine falsche Einheit meldet.
  - **Keine Einheit:** Hat der Sensor kein `unit_of_measurement` und ist keine
    Einheit fest eingestellt, wird die Messung **nicht** hochgeladen und es
    erscheint ein Fehler im Home-Assistant-Log.
  - **Unbekannte Einheit:** Meldet der Sensor eine Einheit, die nicht in der
    obigen Liste steht, wird der Wert **als kg interpretiert** und unverändert
    hochgeladen. Stimmt das nicht, bitte die Einheit in den Optionen fest
    einstellen.
- **Körperfett, Muskel, Wasser, Protein:** Werden in **%** erwartet. Meldet der
  Sensor eine Masseneinheit (kg/g/lb/lbs/st/oz), wird der Wert automatisch in
  Prozent des Gewichts umgerechnet.
- **Knochenmasse:** Wird in **kg** erwartet; andere Masseneinheiten werden
  automatisch umgerechnet.
- **Viszerales Fett:** Ein Level-Wert, keine Umrechnung.

## Installation

### HACS (empfohlen)

1. HACS → Integrations → ⋮ → **Benutzerdefiniertes Repository hinzufügen**
2. Repository: `redskull1986/MiFitness-Weight-Sync`, Kategorie: **Integration**
3. „Mi Fitness Weight Sync“ herunterladen und Home Assistant neu starten

### Manuell

Den Ordner `custom_components/mi_fitness_sync` in den `config/custom_components/`-Ordner
der HA-Installation kopieren und Home Assistant neu starten.

## Einrichtung

1. **Einstellungen → Geräte & Dienste → Integration hinzufügen → Mi Fitness Weight Sync**
2. Mit dem Xiaomi-/Mi-Fitness-Konto anmelden (E-Mail, Passwort, Region — für
   Deutschland die Region `de`).
3. Captcha und den per E-Mail zugesandten Bestätigungscode eingeben.
   (Wird das Code-Feld leer abgeschickt, wird ein neuer Code angefordert.)
4. Den Gewichtssensor auswählen und optional die zusätzlichen Metrik-Sensoren.

Die Werte erscheinen anschließend in der Mi-Fitness-App wie manuell eingetragene
Messungen.

## Fehlerbehebung

- Debug-Logging aktivieren:
  ```yaml
  logger:
    logs:
      custom_components.mi_fitness_sync: debug
  ```
- Bei Login-Problemen (Captcha/OTP) den Vorgang einfach erneut starten; der
  Account sollte idealerweise schon in der Mi-Fitness-App eingerichtet sein.

## KI Nutzung

Diese Integration ist vollständig mit KI Hilfe erstellt worden (mistral.ai später zusätzlich claude.ai).
Die Nutzung passiert auf eigene Gefahr (mögliche Kontosperrungen etc.)

## Credits & Quellen

Das Protokoll basiert auf den Reverse-Engineering-Ergebnissen dieser Projekte:

- [better-mi-fitness-sync](https://github.com/ilyasaftr/better-mi-fitness-sync) (Miclient: MiAuth, PassportSts, MiCloudSigner, MiDataClient)
- [mihealth-api](https://github.com/Aaron-gx/mihealth-api) (cloud_api.py, API.md — RC4-drop-1024, Signatur, Fitness-Endpunkt)

## Lizenz

[MIT](LICENSE) — redskull1986
