# Hardwaretest – Installationsanleitung

## Hinweise zu Version 0.3.29

Im Tab „Informationen“ erstellt „Systemreport (JSON)“ eine Datei unter
`~/Downloads`. „Report öffnen“ öffnet die JSON-Datei. „Report als Webseite“
erstellt die HTML-Ansicht und öffnet sie im Browser.

Keine externen Speicherlasten starten, während Hardwaretest Swap deaktiviert.
Die Sperre für Swap- und Teststarts gilt für Hardwaretest-Instanzen. Andere
Programme können weiterhin Speicher belegen.

Nach dem Update alle laufenden Hardwaretest-Fenster schließen und die Anwendung
neu starten. Der Passwortdialog verwendet dann wieder die mitgelieferten
Bibliotheken. Eine Änderung am OpenSSL des Betriebssystems ist nicht erforderlich.

- Der fio-Dateitest nutzt einen privaten Unterordner im gewählten Zielordner.
  Bei Schreiblast ist die Dauer eine Mindestdauer. Der letzte CRC32C-Prüfzyklus läuft zu Ende.
- **Der destruktive Test löscht alle Daten auf den bestätigten Laufwerken.**
  Er benötigt Seriennummer oder WWN, die Gerätegeneration des Kernels und exklusiven
  Zugriff. Er schreibt und vergleicht direkt über dieselben geöffneten Geräte.
  Die I/O-Tiefe ist auf 16 begrenzt. Die Leseprüfungen verwenden weiterhin fio.
- OpenDCDiag läuft im Einzeltab mit Benutzerrechten. Der Gesamttest kann die
  mitgelieferte Variante nach Anmeldung über die Root-Sitzung ausführen.
  Beim Upgrade ersetzt das Paket die frühere pauschale sudo-Regel. Lokal
  geänderte sudoers-Dateien bei einem Konfigurationskonflikt separat prüfen.
- Der Installer lädt Prime95 30.8 Build 17 und jless 0.9.0 nur mit vorgegebenen
  SHA-256-Werten aus einer vertrauenswürdigen Quelle herunter. Über die
  Umgebungsvariablen PRIME95_SHA256 und JLESS_SHA256 an den Installer übergeben.
  Ohne Prüfsumme entfällt der jeweilige Download.
- Die [Autoinstall-Anleitung](docs/DEPLOYMENT.md) beschreibt den erforderlichen
  installationsspezifischen Passwort-Hash. Das ISO installiert automatisch und
  überschreibt den Zieldatenträger.


Diese Anleitung beschreibt die Installation der **Hardwaretest GUI** auf
Ubuntu/Debian-Derivaten. Die empfohlene Auslieferung ist eine einzelne DEB-Datei
mit eingebettetem Python und PySide6. Die weiter unten beschriebene ZIP-Installation
ist eine ältere Alternative für den Quellcode.

---

## 1. Voraussetzungen

| Anforderung           | Wert                                                |
|-----------------------|-----------------------------------------------------|
| Betriebssystem        | Ubuntu 22.04 / 24.04 / 26.04, Debian 13 (Trixie), FunOS 24.04.4 |
| Architektur           | x86_64 (64-Bit)                                     |
| Rechte                | `sudo` (für APT-Pakete und Systemintegration)       |
| Python                | Im DEB eingebettet; keine separate Installation nötig |
| Internetverbindung    | Nur für APT-Pakete erforderlich                     |
| Plattenplatz          | ca. 250 MB für die App, zusätzlich Systemabhängigkeiten |

> Das Installations-ZIP kann Prime95 enthalten. Ohne mitgeliefertes mprime
> und ohne vorgegebene Prüfsumme bleibt der Prime95-Test deaktiviert.
> Für die Python-Pakete der ZIP-Installation ist Internetzugriff erforderlich.

---

## 2. Installation per .deb-Paket (empfohlen)

1. `hardwaretest_0.3.32_amd64.deb` herunterladen.
2. Die Datei im Dateimanager doppelt anklicken.
3. Im Paketinstallationsprogramm **Installieren** wählen und das
   Administratorkennwort eingeben.
4. **Hardwaretest** im Anwendungsmenü starten.

Linux Mint bringt einen grafischen Paketinstaller mit. Unter Ubuntu benötigt
dieser Ablauf einen installierten grafischen Installer für lokale DEB-Dateien.
Ein zusätzliches Hardwaretest-Skript wird nicht benötigt.

Die Paketverwaltung installiert benötigte Systempakete wie stress-ng und fio
aus den eingerichteten Paketquellen. Python und PySide6 sind im DEB enthalten.
Der Befehl `hardwaretest` und ein Desktop-Eintrag werden eingerichtet.

Deinstallation:

```bash
sudo apt remove hardwaretest
```

> Das `.deb` wird aus dem Repo mit `bash scripts/build_deb.sh` erzeugt
> (benötigt `dpkg-dev`).

---

## 3. Installation per Zip + Script

### Schritt 1 – Zip-Datei nach `/opt/hardwaretest` entpacken

```bash
sudo mkdir -p /opt/hardwaretest
sudo unzip Hardwaretest-v0.3.29.zip -d /opt/hardwaretest
```

### Schritt 2 – In das Projektverzeichnis wechseln

```bash
cd /opt/hardwaretest
```

### Schritt 3 – Installationsscript ausführen

```bash
sudo bash scripts/install_hardwaretest.sh
```

Das Script führt **6 Schritte** aus und fragt vor jedem nach:

| Schritt | Beschreibung                                                    |
|---------|-----------------------------------------------------------------|
| 1 / 6   | APT-Pflicht- und optionale Pakete prüfen / installieren         |
| 2 / 6   | Prime95 (mprime) prüfen, optional mit Prüfsumme nachladen    |
| 3 / 6   | Python venv `.venv/` anlegen, PySide6 + Abhängigkeiten installieren |
| 4 / 6   | CLI-Starter `/usr/local/bin/hardwaretest` einrichten            |
| 5 / 6   | Desktop-Starter (`.desktop` + SVG-Icon + Desktop-Verknüpfung)   |
| 6 / 6   | Zusammenfassung mit HPE `ssacli`-Hinweis                        |

#### Unbeaufsichtigte Installation

```bash
sudo bash scripts/install_hardwaretest.sh --yes
```

---

## 3. Programm starten

Nach erfolgreicher Installation:

- **Terminal:**
  ```bash
  hardwaretest
  ```
- **Desktop:** Klick auf **„Hardwaretest"** im Anwendungsmenü oder auf das
  Icon auf dem Desktop.

> Tipp: Falls der Befehl nicht gefunden wird, ein neues Terminal öffnen –
> das Script ergänzt `~/.profile` / `~/.bashrc` automatisch um
> `export PATH="$HOME/.local/bin:$PATH"`.

---

## 4. Inhalt des Installations-Zips

```
Hardwaretest-v0.3.29.zip
├── INSTALL.md                       ← diese Anleitung
├── README.md                        ← Feature-Übersicht
├── pyproject.toml                   ← Python-Projektdefinition
├── LICENSE
├── requirements-build.txt
├── .gitignore
├── assets/
│   └── hardwaretest.svg             ← Anwendungs-Icon
├── autoinstall/                     ← Ubuntu-Autoinstall-Templates
├── docs/
│   ├── ARCHITECTURE.md
│   ├── DEPLOYMENT.md
│   └── NETZWERK_DHCP.md
├── hardwaretest/                    ← Anwendungs-Quellcode (Python)
│   ├── core/                        ← system_info, test_runner
│   ├── tests/                       ← stress_ng, mprime, fio, memory_fill …
│   └── ui/                          ← Hauptfenster + Widgets
├── profiles/
│   └── default.yaml
├── scripts/
│   ├── install_hardwaretest.sh      ← Hauptinstaller
│   ├── collect_system_report.sh
│   └── build_autoinstall_iso.sh
├── tests/                           ← Pytest-Tests
└── vendor/
    └── prime95/                     ← mprime-Binary + libgmp + Doku
```

---

## 5. Manuelle Installation (für Entwickler)

Wenn das Installationsscript nicht genutzt werden soll:

```bash
sudo apt install python3 python3-venv python3-pip python3-dev build-essential \
    libxcb-cursor0 libxcb-icccm4 libxcb-keysyms1 libxcb-render-util0 \
    libxcb-shape0 libxcb-xfixes0 libxkbcommon-x11-0 \
    stress-ng fio lshw pciutils smartmontools jq

cd /opt/hardwaretest
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip wheel
pip install -e .
python -m hardwaretest
```

Empfohlene Zusatzpakete: `btop`, `lm-sensors`, `edac-utils`, `nvme-cli`.
Auf HPE ProLiant zusätzlich `ssacli` aus dem
[HPE SDR Repository](https://downloads.linux.hpe.com/SDR/project/mcp/).

---

## 6. Deinstallation

```bash
sudo rm -f /usr/local/bin/hardwaretest
sudo rm -f /usr/share/applications/hardwaretest.desktop
sudo rm -f /usr/share/icons/hicolor/scalable/apps/hardwaretest.svg
rm -f "$HOME/Schreibtisch/Hardwaretest.desktop" \
      "$HOME/Desktop/Hardwaretest.desktop" 2>/dev/null
sudo rm -rf /opt/hardwaretest
```

---

## 7. Fehlerbehebung

| Problem                                       | Lösung                                                  |
|-----------------------------------------------|----------------------------------------------------------|
| `hardwaretest: command not found`             | Neues Terminal öffnen oder `source ~/.profile`           |
| Qt/XCB-Fehler beim Start                      | `sudo apt install libxcb-cursor0 libxkbcommon-x11-0`     |
| `mprime` startet nicht                        | `chmod +x /opt/hardwaretest/vendor/prime95/mprime`       |
| Keine SMART-Werte sichtbar                    | `sudo apt install smartmontools` und mit `sudo` starten  |
| Keine HPE-RAID-Infos                          | `ssacli` aus HPE SDR Repo installieren                   |
| ECC/EDAC zeigt nichts                         | `sudo apt install edac-utils` (nur bei ECC-RAM relevant) |

Weitere Details in [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) und
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).
