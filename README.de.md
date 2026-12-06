# LoRaHAM Pi Control (`lhpc`) — Anleitung (Deutsch)

**[The original English README](README.md)**

`lhpc` macht aus einem Raspberry Pi oder einem Linux-PC mit LoRa-Funkmodul eine einsatzbereite
LoRa-Station. Es installiert die Stacks deiner Wahl, lizenzfreie Mesh-Netze ebenso wie
Amateurfunk-Anwendungen, in erprobten Versionen oder dem neuesten Upstream-Stand, und richtet sie alle
zentral ein. Es startet sie in der richtigen Reihenfolge, gibt jedes Funkgerät jeweils nur einem Stack
und meldet, wenn ein Update bereitsteht. Gesteuert wird alles über ein Web-Interface, auch vom
Smartphone, oder über die Kommandozeile.

**Wo anfangen:**

- **Ein Raspberry Pi mit [LoRa-HAT oder USB-Stick](#hardware)?** Nimm das fertige Image: Raspberry Pi
  OS mit installiertem und gebautem LHPC samt allen Stacks; der erste Start konfiguriert die Box und
  liest optional eine `lhpc-config.txt` von der Boot-Partition. Erprobt auf Pi Zero 2W und Pi 5.

  > ## → [Fertiges Image holen](https://github.com/makrohard/loraham-images) · [Manuelle Installation](docs/install-pi.de.md)

- **Ein Linux-PC (x86) mit [USB-Stick](#hardware)?** Nimm das [PC-Image](https://github.com/makrohard/loraham-images/blob/main/docs/install-pc-image_DE.md)
  oder installiere selbst: **[Installation auf einem PC](docs/install-pc.md)**
  (englisch).

- **Keine Hardware?** Im Browser oder im Test-Lab ausprobieren:

  > [![Live-Demo](https://img.shields.io/badge/%E2%96%B6%20Live--Demo-im%20Browser-2ea44f)](https://makrohard.github.io/loraham-pi-control/)
  > — das echte WebGUI im Browser, simuliert via Pyodide. **Keine Anmeldung.**
  >
  > [![In GitHub Codespaces öffnen](https://github.com/codespaces/badge.svg)](https://codespaces.new/makrohard/loraham-pi-control)
  > — das Test-Lab: echte Stack-Prozesse auf simulierter Hardware. **Braucht ein (kostenloses)
  > GitHub-Konto.** Siehe [`docs/testlab.md`](docs/testlab.md) (englisch).

<br>

**⚠️📜🛜 Amateurfunk:**

- Manche Hardware, Frequenzen und Stacks brauchen für den Betrieb eine Amateurfunklizenz (Spalte
  „Frei nutzbar" unter [Stacks](#stacks)).
- Für die Einhaltung der örtlichen Vorschriften bist du selbst verantwortlich.

> Maßgeblich ist die englische [`README.md`](README.md). Code, Oberflächentexte und die übrigen
> Dokumente sind auf Englisch.

## Contents

- [Hardware](#hardware)
- [Stacks](#stacks)
- [Installation](#installation)
- [Stacks konfigurieren & betreiben](#stacks-konfigurieren--betreiben)
- [Danach](#danach)
- [Fehlerbehebung](#fehlerbehebung)
- [Dokumentation](#dokumentation)

## Hardware

Jedes Raspberry-Pi-HAT, dessen Funkchip ein **SX1276**, **SX1278** oder **SX1262** ist und
**direkt am SPI-Bus** des Pi hängt — `lhpc` steuert den Chip selbst: kein LoRaWAN-Concentrator,
kein seriell (UART) angebundenes Funkgerät, keine RNode-Firmware dazwischen. Für drei HATs ist ein
fertiges Hardware-Preset enthalten:

<p>
<a href="https://www.loraham.de/produkt/loraham-pi/"><img src="docs/img/readme/hw-loraham.jpg" width="240" alt="LoRaHAM Pi HAT"></a>
<a href="https://store.uputronics.com/products/raspberry-pizero-loratm-expansion-board"><img src="docs/img/readme/hw-uputronics.jpg" width="240" alt="Uputronics Raspberry Pi Zero LoRa Expansion Board"></a>
<a href="https://www.waveshare.com/sx1262-lorawan-hat.htm"><img src="docs/img/readme/hw-waveshare.jpg" width="240" alt="Waveshare SX1262 LoRaWAN/GNSS HAT"></a>
</p>

- **LoRaHAM Pi HAT** — das Dual-Modul-Board des [LoRaHAM-Projekts](https://www.loraham.de/produkt/loraham-pi/)
  (SX1278 für 433 MHz + RFM95 für 868 MHz).
- **Uputronics Raspberry Pi Zero LoRa Expansion Board**
  ([Uputronics](https://store.uputronics.com/products/raspberry-pizero-loratm-expansion-board))
  — RFM95/RFM98; ein Board für ein Band, oder zwei gestapelte Boards für Dualband
  (CE0 = 433 MHz, CE1 = 868 MHz).
- **Waveshare SX1262 LoRaWAN/GNSS HAT**
  ([Waveshare](https://www.waveshare.com/wiki/SX1262_XXXM_LoRaWAN/GNSS_HAT)) — Varianten 433M und
  868M.

Unterstützt werden außerdem drei USB-Sticks mit CH341-Brücke ([USB-Funkgeräte](docs/usb-radios.md)):

<p>
<a href="https://www.elecrow.com/meshstick-usb-to-spi-sx1262-tcxo-lora-usb-stick-usb-plug-and-play-meshtastic-lora-mesh-node.html"><img src="docs/img/readme/hw-meshstick.jpg" width="240" alt="ELECROW Meshstick"></a>
<a href="https://pine64.org/documentation/Pinedio/USB_adapter/"><img src="docs/img/readme/hw-pinedio.jpg" width="240" alt="PINE64 USB LoRa adapter"></a>
<a href="docs/usb-lora-diy-build.md"><img src="docs/img/readme/hw-diy.jpg" width="240" alt="Der selbstgebaute CH341A-Stick"></a>
</p>

- **ELECROW Meshstick** ([ELECROW](https://www.elecrow.com/meshstick-usb-to-spi-sx1262-tcxo-lora-usb-stick-usb-plug-and-play-meshtastic-lora-mesh-node.html))
  — SX1262, 868 MHz.
- **PINE64 USB LoRa adapter** (PineDio, [PINE64](https://pine64.org/documentation/Pinedio/USB_adapter/))
  — SX1262, 868 MHz.
- ***Selbst bauen:*** ein CH341A-Stick mit RFM98PW, SX1276/78 oder SX1262 —
  **[Schritt-für-Schritt-Bauanleitung](docs/usb-lora-diy-build.md)** (englisch).

Andere Boards mit diesen Chips: das Preset wählen, dessen Verdrahtung passt
([Katalog](docs/cli.md#hardware)); validiert sind sie hier nicht.

## Stacks

| | Stack | Frei nutzbar | Was es ist | Doku |
|:---:|---|:---:|---|---|
| <img src="docs/img/readme/logo-loraham.png" height="32" alt="LoRaHAM"> | `daemon` | | LoRaHAM-Daemon — besitzt die Funkgeräte, ein Prozess und Socket-Satz pro Funkgerät | [daemon](docs/stacks/daemon.md) |
| <img src="docs/img/readme/logo-meshtastic.png" height="48" alt="Meshtastic"> | `meshtastic` | ✅ | Rootless `meshtasticd`: steuert ein SPI-Funkmodul direkt oder jedes Funkmodul über den LoRaHAM-Daemon (braucht den Build der Dev-Lane) | [meshtastic](docs/stacks/meshtastic.md) |
| <img src="docs/img/readme/logo-meshcore.png" height="64" alt="openHop und MeshCore"> | `meshcore` | ✅ | MeshCore auf openHop — Chat-Node und/oder Repeater | [meshcore](docs/stacks/meshcore.md) |
| <img src="docs/img/readme/logo-reticulum.png" height="48" alt="Reticulum"> | `reticulum` | ✅ | Reticulum-Node, steuert das Funkmodul direkt über SPI | [reticulum](docs/stacks/reticulum.md) |
| <img src="docs/img/readme/logo-meshcom.png" height="48" alt="ICSSW"> | `meshcom` | 📜🛜 | MeshCom-Firmware in QEMU, an den Daemon gebrückt | [meshcom](docs/stacks/meshcom.md) |
| <img src="docs/img/readme/logo-graywolf.png" height="48" alt="graywolf"> | `graywolf` | 📜🛜 | Graywolf-APRS-Station (Web-UI, Digipeater, iGate) | [graywolf](docs/stacks/graywolf.md) |
| | `kiss` | | KISS-TNC über TCP (graywolf, xastir, YAAC …) | [kiss](docs/stacks/kiss.md) |
| <img src="docs/img/readme/logo-loraham.png" height="32" alt="LoRaHAM"> | `chat` | 📜🛜 | APRS-/Chat-TUI (lokal oder über SSH) | [chat](docs/stacks/chat.md) |
| <img src="docs/img/readme/logo-loraham.png" height="32" alt="LoRaHAM"> | `voice` | 📜🛜 | LoRa-Sprache — GTK-App auf Desktop, ncurses-Terminal auf Lite | [voice](docs/stacks/voice.md) |

✅ ohne Lizenz nutzbar, innerhalb der ISM-Grenzen (Frequenz, Leistung, Duty-Cycle)\
📜🛜 Amateurfunklizenz nötig, keine Verschlüsselung

Daemon-gestützte Stacks starten den Daemon automatisch; Meshtastic und Reticulum steuern das
Funkgerät selbst und können sich kein Band mit dem Daemon teilen (`lhpc` verweigert den Konflikt).
Position (GPS) ist eine globale Quelle mit einem Schalter pro Stack: [GPS](docs/gps.md) (englisch).

## Installation

- Raspberry Pi, fertiges Image: [Fertiges Image holen](https://github.com/makrohard/loraham-images)
- Raspberry Pi, von Hand: [Manuelle Installation](docs/install-pi.de.md)
- Linux-PC (x86): [PC-Image](https://github.com/makrohard/loraham-images/blob/main/docs/install-pc-image_DE.md) ·
  [Installation auf einem PC](docs/install-pc.md)

## Stacks konfigurieren & betreiben

*Home* zeigt eine Karte pro aktiviertem Funkmodul ("<name> (<rid>, <band> MHz)": beim USB-Funkmodul dessen Stick
(grün, wenn er eingesteckt ist, mit seinem Port als Tooltip; rot, wenn ein Start wegen des Sticks abgelehnt würde, mit
dem Grund als Tooltip), den Zustand seines Daemons, Stop daemon, Radio config, Daemon log und seine RF-Logs, wobei die
Überschrift jedes laufenden Stacks auf dessen RF-Log verlinkt und jede Komponente mit funktionierendem Web-UI auf
dieses; ein Daemon, der ohne gelistetes Funkmodul läuft, bekommt eine eigene Karte mit Stop), die Banner (darunter
*Needs attention*), die Webserver-Box und die System-Box; die Liste der Funkmodule liegt unter
*Apps › Daemon › Hardware*. *Apps* hat eine Zeile pro Stack: Einstellungen, Start/Stopp, Logs, Passwort. Die Konsole:
[operations](docs/operations.md#operating-the-console) (englisch).

<details><summary><em>Dasselbe auf der CLI</em></summary>

```bash
lhpc status                        # was läuft (nur lesend)
lhpc config <stack>                # Optionen des Stacks samt aktueller Werte
lhpc config chat call YOURCALL-10 # eine Option setzen (YOURCALL-10 = dein Rufzeichen+SSID)
lhpc config <stack>@<rid> <param> <value>         # Wert einer Instanz (der ihres Funkgeräts)
lhpc stack start|stop|restart <stack>@<rid>       # zeigt den Plan, fragt nach; --yes überspringt
lhpc stack stop daemon@r1                         # stoppt nur den Daemon eines Funkgeräts
lhpc logs <target>                 # Komponenten-Log verfolgen
lhpc rflog <stack>@<rid>          # RF-Log einer Instanz verfolgen (was der Funk hörte und sendete)
lhpc rflog <stack>@<rid> --decrypt # dasselbe, mit den Schlüsseln dieser Box entschlüsselt (verschlüsselte Stacks)
lhpc doctor                        # Umgebungs-/Abhängigkeits-Checks
lhpc test <stack> [--tx] --yes     # --tx: Antenne nötig; HF-Grenzen einhalten
```

Vollständige Referenz: [`docs/cli.md`](docs/cli.md); die HF-Regeln: [TX safety](docs/operations.md#tx-safety).
</details>

## Danach

### WLAN-Access-Point

Eine Box mit einem `lhpc-ap`-NetworkManager-Profil bekommt das **Netzwerk**-Panel des WebGUI: ein
WLAN aus dem Browser beitreten, mit dem eigenen Access Point als Rückfallebene. Das Profil anlegen:
[`docs/wifi-access-point.md`](docs/wifi-access-point.md) (englisch).

### Autostart

Eine Standardinstallation startet das WebGUI beim Booten, und die Stacks, die vor einem Neustart
liefen, kommen zurück ([boot restore](docs/operations.md#not-a-supervisor)); Schalter:
`lhpc autostart on|off`.

### Aktualisieren

**Apps → LoRaHAM Pi Control → Install → LHPC-Update → Check for updates → Update now**, oder
`lhpc self-update --apply`. Sicherung und Mechanik: [self-update](docs/deployment.md#self-update) (englisch).

## Fehlerbehebung

| Symptom | Ursache | Abhilfe |
|---|---|---|
| `lhpc: command not found` nach der Installation | du bist auf deinem eigenen Rechner, nicht auf dem Pi — `lhpc` gibt es nur auf der Box | erst `ssh <benutzer>@<host>`, dann dort ausführen |
| `lhpc: command not found` auf dem Pi | PATH noch nicht wirksam | Neustart (Schritt 6), oder neue Login-Shell öffnen |
| Build wirkt hängend, wird per OOM abgeschossen, oder das Board fällt aus dem Netz | RAM- und WLAN-Druck auf kleinen Boards | [Running on a Pi](docs/maintenance.md#running-on-a-pi) (englisch) |
| „optional deps missing" im Headless-Betrieb | GUI-Komponenten absichtlich übersprungen | ignorieren, oder `--with-gui` |
| WebGUI von einem anderen Rechner nicht erreichbar | nicht freigegeben / Firewall | [Schritt 8](docs/install-pi.de.md#8-das-webgui--und-wie-du-es-von-woanders-erreichst); [Firewall](docs/firewall.md) |
| SSH **während der Installation** abgerissen, Lauf gestoppt | der Lauf bekam SIGHUP; abgekoppelte Build-Schritte laufen ggf. weiter | `lhpc auto-install` erneut ausführen (setzt wieder auf); tmux (Schritt 2) oder ein USB-LAN-Adapter. Laufende Stacks überstehen einen Abbruch |
| Quell-Installation meldet „GitHub clone failed" | der Clone oder der Checkout des gepinnten Commits hat aufgegeben | Grund am Ende von `logs/adopt-<Komponente>.log` (`[fail] <Schritt>: …`); Installation erneut starten |
| `auto-install` verweigert den Start nach einem abgebrochenen Lauf | übrig gebliebene Lauf-Marker | wiederherstellen: [auto-install](docs/cli.md#auto-install) |
| ein als Binary installierter Stack startet nicht; `lhpc logs <stack>` zeigt `error while loading shared libraries` | eine Laufzeit-Bibliothek, gegen die das Binary gelinkt ist, wurde nach der Installation entfernt | `lhpc install <stack> --source binary --yes` (nennt die fehlenden Pakete des Binarys, das es installieren würde) |

## Dokumentation

Alle Dokumente, nach Aufgabe gruppiert (englisch): [`docs/README.md`](docs/README.md).
