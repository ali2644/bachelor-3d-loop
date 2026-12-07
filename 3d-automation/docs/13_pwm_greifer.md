# PWM-Greifer am Raspberry Pi 5

Kalibrierung am 16.09.2026, anhand der beobachteten Backenpositionen:

| Aktion | Pulsbreite |
| --- | --- |
| Offen | 1760 µs |
| Geschlossen | 1500 µs |

Orange: GPIO18 (physischer Pin 12); Braun: gemeinsame Masse von Pi
(z. B. Pin 6), Servo und externem Netzteil; Rot: externe Servoversorgung.
Auf dem geprüften Pi liegt GPIO18 auf gpiochip0 (`pinctrl-rp1`).

`RobotService.open_gripper()` und `close_gripper()` verwenden die HTTP-API
des Pi, nicht mehr die Niryo-Werkzeugbefehle. Die URL kommt aus
`GRIPPER_BASE_URL`, alternativ `QS_BASE_URL`, sonst `http://10.8.170.59:8000`.
Es wird kein SSH-Passwort gespeichert oder für Bewegungen benötigt.
Der Preflight prüft auch `/gripper/health`; eine alte QS-API ohne diesen
Endpunkt führt deshalb zum Abbruch vor dem Roboterablauf.

## Verhalten und Grenzen

Ein normaler Schließen-Aufruf sendet 75 Pulse bei 50 Hz (1,5 Sekunden),
Öffnen weiterhin 25 Pulse (0,5 Sekunden). Der Aufruf wartet zusätzlich
0,2 Sekunden bis zum Abschalten und setzt GPIO18 auf LOW.
Die längere Schließdauer ist softwareseitig getestet; sie erhöht nicht die
eingestellte Servokraft. Die kalibrierte Pulsbreite bleibt bei 1500 µs.
Die Antwort bestätigt die Befehlsausführung, nicht die mechanische Position:
der Servo liefert keine Rückmeldung. Bei Fehlern gibt es keine automatischen
Wiederholungen. Gleichzeitige Bewegungsaufrufe werden abgewiesen.

Ab dem Greifen bei `PRINTER_PICK` bleibt das Schließsignal mit 1500 µs bei
50 Hz durchgehend aktiv. Vor der ersten Abreißbewegung wartet der Arm
1,5 Sekunden bei aktivem Schließsignal. Das Halten umfasst beide
Abreißbewegungen und den Transport bis `QS_PART_RELEASE`; erst direkt vor
dem Öffnen wird es beendet. `POST /gripper/hold-close` startet
die Haltephase; `POST /gripper/release-hold` beendet sie und setzt GPIO18 auf LOW,
ohne einen Öffnungsbefehl zu senden. Der Client fordert das Abschalten auch bei
einem Bewegungsfehler oder einer verlorenen Startantwort an. Schlägt das
Abschalten fehl, wird ein Fehler gemeldet; bei einem Verbindungsabbruch kann das
Haltesignal auf dem Pi weiterlaufen. Es gibt keinen automatischen Zeitablauf.
Während einer Haltephase werden weitere Öffnen-/Schließen-Befehle abgewiesen.
Außerhalb dieser Greif- und Transportphase bleibt das bisherige Verhalten bestehen.
Vor und nach jeder Abreiß- und Transportbewegung prüft der Client über
`GET /gripper/hold-status`, ob `lgpio.tx_busy` die PWM-Ausgabe weiterhin als
aktiv meldet. Eine inaktive Ausgabe verhindert die nächste Bewegung und beendet
die Haltephase. Diese Prüfung bestätigt den Software-Sendezustand, nicht die
elektrische Pulsfolge oder die mechanische Haltekraft; dafür ist eine Messung
am Signalanschluss beziehungsweise eine Beobachtung am Aufbau erforderlich.
Die Haltephase ist mit simuliertem GPIO und Roboter getestet; die mechanische
Haltekraft muss am Aufbau geprüft werden.
Die Software-PWM von lgpio kann zeitlich schwanken; für dauerhaften Betrieb
ist Hardware-PWM zu prüfen.

Die alten Argumente `max_torque_percentage` und `hold_torque_percentage`
bleiben für bestehende Aufrufer akzeptiert, haben aber keine Wirkung.
Die frühere zweistufige Kraftsteigerung ist durch einen Schließbefehl ersetzt.
Die Armbewegungen bleiben unverändert; `update_tool()` entfällt, da dieser
Servo kein Niryo-Buswerkzeug ist.

## Bereitstellung auf dem Pi

Die lokale Änderung allein aktualisiert die bereits laufende Pi-API nicht.
Die aktualisierten Dateien `src/qs/api.py` und `src/qs/gripper_api.py` müssen
auch im QS-Projekt auf dem Pi vorhanden sein. In dessen Python-Umgebung muss
`lgpio` importierbar sein (Zusatzabhängigkeit in `requirements-pi.txt`). Der
Dienstbenutzer benötigt Zugriff auf `/dev/gpiochip0`, üblicherweise über die
Gruppe `gpio`. Anschließend die QS-API im Anlagenstillstand neu starten.
Beim Import oder Neustart wird kein GPIO-Ausgang gesetzt.
Die QS-API muss mit genau einem Worker laufen, damit Start und Ende der
Haltephase denselben GPIO-Zustand verwenden. Der Preflight verlangt nun
`supports_close_hold: true` in `/gripper/health`, damit eine alte Pi-API
vor der Roboterbewegung erkannt wird.

Nur Erreichbarkeit prüfen, ohne Bewegung:

```bash
curl --fail http://10.8.170.59:8000/gripper/health
```

Bewusste manuelle Bewegungsaufrufe nach Bereitstellung:

```bash
curl --fail -X POST http://10.8.170.59:8000/gripper/open
curl --fail -X POST http://10.8.170.59:8000/gripper/close
```

Die API ist wie die bisherige QS-API für das lokale Anlagennetz vorgesehen.
