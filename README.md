# Mi Fitness Weight Sync

🇩🇪 Deutsch · [🇬🇧 English](#english)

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

- **Auslöser-Sensor (optional):** Wiegt man zweimal hintereinander exakt dasselbe,
  ändert sich der Gewichtssensor nicht und Home Assistant meldet kein Ereignis.
  In den Optionen kann ein zusätzlicher Sensor gewählt werden, der sich bei
  **jeder neuen Messung** ändert (z. B. „Letzte Messzeit“ der Integration
  BodyMiScale). Ändert er sich, ohne dass sich das Gewicht geändert hat, wird
  das aktuelle Gewicht als neue Messung hochgeladen. Meldet der Gewichtssensor
  die Messung selbst (innerhalb von 30 s), passiert nichts zusätzlich, es gibt
  also keine Duplikate. Kommt der Auslöser-Sensor in den ersten 10 Minuten nach
  einem Neustart aus `unavailable`/`unknown` zurück, wird er ignoriert.
- **Wiederholungsversuche:** Schlägt der Upload wegen eines Cloud-/Netzwerkfehlers
  fehl, wird er bis zu **3-mal wiederholt** (nach 30 s, 2 min und 5 min); jeder
  Versuch steht im Log. Scheitert auch der letzte Versuch, steht im Log ein
  Fehler mit Gewicht und Zeit, und in Home Assistant erscheint eine
  Benachrichtigung, damit du die Messung selbst in der Mi-Fitness-App
  nachtragen kannst.
- **Hinweis bei fehlenden Sensoren:** Existiert einer der gewählten Sensoren nicht
  mehr (umbenannt, gelöscht, deaktiviert), erscheint unter *Einstellungen →
  Reparaturen* ein Hinweis mit den betroffenen Entitäten.
- **„Jetzt synchronisieren“-Button:** Synchronisiert den letzten Wert sofort,
  ohne Debounce.
- **Kein Fehl-Sync beim Neustart:** Werte, die vor dem HA-Start zuletzt geändert
  wurden, werden nicht erneut hochgeladen. Kommt der Sensor in den ersten
  10 Minuten nach dem Start aus `unavailable`/`unknown` zurück, wird sein Wert
  ebenfalls nicht hochgeladen, wenn er dem zuletzt bekannten Gewicht entspricht
  (oder noch kein früheres Gewicht bekannt ist). Ein deutlich anderes Gewicht
  wird normal synchronisiert.
- **Konfigurierbar per UI:** Login (E-Mail/Passwort/Region, Captcha + E-Mail-OTP)
  und Sensorauswahl erfolgen komplett über den Config-Flow; Änderungen an den
  Optionen laden die Integration automatisch neu.

## Anforderungen

- Home Assistant **2024.11.0 oder neuer**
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
  Prozent des Gewichts umgerechnet. Sensoren ohne Einheit werden unverändert
  übernommen; **fremde Einheiten** (z. B. `kcal`) werden **übersprungen** und
  als Warnung im Log gemeldet.
- **Knochenmasse:** Wird in **kg** erwartet; andere Masseneinheiten werden
  automatisch umgerechnet. Fremde Einheiten (z. B. `%`, `kcal`) werden
  übersprungen und im Log gemeldet.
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
4. Den Gewichtssensor auswählen, optional eine feste Gewichtseinheit und einen
   Auslöser-Sensor (siehe oben) und danach optional die zusätzlichen
   Metrik-Sensoren. Alles lässt sich später in den Optionen ändern.

Die Werte erscheinen anschließend in der Mi-Fitness-App wie manuell eingetragene
Messungen.

**Konto erneut anmelden / Region ändern:** In *Einstellungen → Geräte & Dienste →
Mi Fitness Weight Sync* über das Menü ⋮ den Eintrag **Neu konfigurieren** wählen.
Es muss dasselbe Konto bleiben, Region und Sitzung werden aktualisiert, ohne den
Eintrag zu löschen. Läuft die Sitzung ab, fragt Home Assistant von selbst nach
einer erneuten Anmeldung.

## Fehlerbehebung

- **Diagnose herunterladen:** *Einstellungen → Geräte & Dienste → Mi Fitness
  Weight Sync → ⋮ → Diagnose herunterladen*. Die Datei enthält Konfiguration,
  Sensorzustände und den letzten Upload-Stand; E-Mail, Konto-IDs, Geräte-ID und
  alle Tokens sind geschwärzt. Sie eignet sich für Fehlermeldungen auf GitHub.
- Debug-Logging aktivieren:
  ```yaml
  logger:
    logs:
      custom_components.mi_fitness_sync: debug
  ```
- Bei Login-Problemen (Captcha/OTP) den Vorgang einfach erneut starten; der
  Account sollte idealerweise schon in der Mi-Fitness-App eingerichtet sein.

## Entwicklung & Tests

Die Logik (Einheiten, Cookies, Verschlüsselung, Retries, Neustart-Schutz,
Config-Flow-Pfade) wird mit automatischen Tests geprüft, die **ohne
Home-Assistant-Installation** laufen:

```bash
pip install -r requirements_test.txt
python -m ruff check custom_components tests
python -m pytest
```

Die Tests ersetzen die wenigen benötigten Home-Assistant-Module durch einfache
Nachbildungen (`tests/conftest.py`). Auf GitHub laufen sie bei jedem Push,
zusammen mit `hassfest` und der HACS-Validierung (Actions-Tab). Das echte
Verhalten in Home Assistant ersetzt das nicht: neue Funktionen bitte zusätzlich
in einer laufenden Instanz ausprobieren.

## KI Nutzung

Diese Integration ist vollständig mit KI Hilfe erstellt worden (mistral.ai später zusätzlich claude.ai).
Die Nutzung passiert auf eigene Gefahr (mögliche Kontosperrungen etc.)

## Credits & Quellen

Das Protokoll basiert auf den Reverse-Engineering-Ergebnissen dieser Projekte:

- [better-mi-fitness-sync](https://github.com/ilyasaftr/better-mi-fitness-sync) (Miclient: MiAuth, PassportSts, MiCloudSigner, MiDataClient)
- [mihealth-api](https://github.com/Aaron-gx/mihealth-api) (cloud_api.py, API.md — RC4-drop-1024, Signatur, Fitness-Endpunkt)

## Lizenz

[MIT](LICENSE) — redskull1986

---

<a id="english"></a>

# Mi Fitness Weight Sync (English)

[🇩🇪 Deutsch](#mi-fitness-weight-sync) · 🇬🇧 English

Home Assistant custom integration that automatically uploads new weight values
from an existing HA sensor to the Xiaomi cloud (Mi Fitness / Mi Health).
Optionally, additional body values (body fat, muscle, water, protein, visceral
fat, bone mass) are uploaded as well.

## Features

- **Automatic sync:** New values of the weight sensor are uploaded to the Mi
  Fitness cloud after a short debounce (10 s) — the same behaviour as entering
  a value manually in the Mi Fitness app, including timestamp and time zone.
- **Optional metrics:** Up to 6 additional sensors (entities) can be configured
  in the config flow or in the options:

  | HA sensor              | Expected unit            | Cloud field     |
  | ---------------------- | ------------------------ | --------------- |
  | Body fat (`fat`)       | % (auto conversion)      | `body_fat_rate` |
  | Muscle (`muscle`)      | % (auto conversion)      | `muscle_rate`   |
  | Water (`water`)        | % (auto conversion)      | `water_rate`    |
  | Protein (`protein`)    | % (auto conversion)      | `protein_rate`  |
  | Visceral fat           | Level (as is)            | `visceral_fat`  |
  | Bone mass (`bone`)     | kg (auto conversion)     | `bone_mass`     |

- **Trigger sensor (optional):** If you weigh exactly the same twice in a row,
  the weight sensor does not change and Home Assistant sends no event. In the
  options you can select an additional sensor that changes with **every new
  measurement** (e.g. "last measurement time" of the BodyMiScale integration).
  If it changes while the weight did not, the current weight is uploaded as a
  new measurement. If the weight sensor reports the measurement itself (within
  30 s), nothing extra happens, so there are no duplicates. If the trigger
  sensor comes back from `unavailable`/`unknown` within the first 10 minutes
  after a restart, it is ignored.
- **Retries:** If an upload fails because of a cloud/network error, it is
  retried up to **3 times** (after 30 s, 2 min and 5 min); every attempt is
  logged. If the last attempt fails as well, an error with weight and time is
  written to the log and a notification appears in Home Assistant, so you can
  enter the measurement manually in the Mi Fitness app.
- **Notice for missing sensors:** If one of the selected sensors no longer exists
  (renamed, deleted, disabled), a notice listing the affected entities appears
  under *Settings → Repairs*.
- **"Sync now" button:** Syncs the latest value immediately, without debounce.
- **No false sync on restart:** Values that were last changed before Home
  Assistant started are not uploaded again. If the sensor comes back from
  `unavailable`/`unknown` within the first 10 minutes after startup, its value
  is not uploaded either when it equals the last known weight (or when no
  earlier weight is known yet). A clearly different weight is synced normally.
- **Configurable via UI:** Login (email/password/region, captcha + email OTP)
  and sensor selection are done entirely in the config flow; changes to the
  options reload the integration automatically.

## Requirements

- Home Assistant **2024.11.0 or newer**
- A HACS-capable setup for installation (see below)

## Units

- **Weight sensor:** The unit is read automatically from the sensor's
  `unit_of_measurement` attribute and converted to kg. Supported units are
  **kg, g, lb/lbs, st (stone) and oz**. In the integration options the unit can
  also be set manually (default: *auto*), in case the sensor reports no unit or
  a wrong one.
  - **No unit:** If the sensor has no `unit_of_measurement` and no unit is set
    manually, the measurement is **not** uploaded and an error is written to the
    Home Assistant log.
  - **Unknown unit:** If the sensor reports a unit that is not in the list
    above, the value is **interpreted as kg** and uploaded unchanged. If that is
    wrong, please set the unit manually in the options.
- **Body fat, muscle, water, protein:** Expected in **%**. If the sensor reports
  a mass unit (kg/g/lb/lbs/st/oz), the value is converted automatically to a
  percentage of the body weight. Sensors without a unit are taken as they are;
  **foreign units** (e.g. `kcal`) are **skipped** and reported as a warning in
  the log.
- **Bone mass:** Expected in **kg**; other mass units are converted
  automatically. Foreign units (e.g. `%`, `kcal`) are skipped and reported in
  the log.
- **Visceral fat:** A level value, no conversion.

## Installation

### HACS (recommended)

1. HACS → Integrations → ⋮ → **Add custom repository**
2. Repository: `redskull1986/MiFitness-Weight-Sync`, category: **Integration**
3. Download "Mi Fitness Weight Sync" and restart Home Assistant

### Manual

Copy the folder `custom_components/mi_fitness_sync` into the
`config/custom_components/` folder of your HA installation and restart Home
Assistant.

## Setup

1. **Settings → Devices & services → Add integration → Mi Fitness Weight Sync**
2. Sign in with your Xiaomi / Mi Fitness account (email, password, region — for
   Germany use the region `de`).
3. Enter the captcha and the confirmation code sent by email.
   (If the code field is submitted empty, a new code is requested.)
4. Select the weight sensor, optionally a fixed weight unit and a trigger sensor
   (see above) and then, optionally, the additional metric sensors. All of this
   can be changed later in the options.

The values then appear in the Mi Fitness app like manually entered
measurements.

**Sign in again / change the region:** In *Settings → Devices & services → Mi
Fitness Weight Sync* choose **Reconfigure** from the ⋮ menu. It has to stay the
same account; region and session are updated without deleting the entry. If the
session expires, Home Assistant asks for a new sign-in by itself.

## Troubleshooting

- **Download diagnostics:** *Settings → Devices & services → Mi Fitness Weight
  Sync → ⋮ → Download diagnostics*. The file contains the configuration, sensor
  states and the last upload state; e-mail, account ids, device id and all
  tokens are redacted. It is suitable for bug reports on GitHub.
- Enable debug logging:
  ```yaml
  logger:
    logs:
      custom_components.mi_fitness_sync: debug
  ```
- For login problems (captcha/OTP) simply start the process again; the account
  should ideally already be set up in the Mi Fitness app.

## Development & tests

The logic (units, cookies, encryption, retries, restart protection, config-flow
paths) is covered by automated tests that run **without a Home Assistant
installation**:

```bash
pip install -r requirements_test.txt
python -m ruff check custom_components tests
python -m pytest
```

The tests replace the few Home Assistant modules they need with simple stand-ins
(`tests/conftest.py`). On GitHub they run on every push, together with `hassfest`
and the HACS validation (Actions tab). This does not replace real Home Assistant:
please also try new features in a running instance.

## AI usage

This integration was created entirely with the help of AI (mistral.ai, later
additionally claude.ai). Use it at your own risk (possible account blocks etc.).

## Credits & sources

The protocol is based on the reverse-engineering results of these projects:

- [better-mi-fitness-sync](https://github.com/ilyasaftr/better-mi-fitness-sync) (Miclient: MiAuth, PassportSts, MiCloudSigner, MiDataClient)
- [mihealth-api](https://github.com/Aaron-gx/mihealth-api) (cloud_api.py, API.md — RC4-drop-1024, signature, fitness endpoint)

## License

[MIT](LICENSE) — redskull1986
