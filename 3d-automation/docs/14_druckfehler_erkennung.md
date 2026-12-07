# Spaghetti-Erkennung während eines Drucks

## Stand vom 16.09.2026

Überwachung, Abbruchlogik und die tatsächlichen Modelladapter sind implementiert.
Beide Backends wurden auf dem Raspberry Pi 5 installiert und mit einem echten
Seitenkamerabild getestet, danach zusätzlich über HTTP mit neuen Kameraaufnahmen.
Verwendete, vom Benutzer lokal bereitgestellte Repositories:

- https://gitlab.hs-coburg.de/jak4635m/camera-ctrl
- https://gitlab.hs-coburg.de/jak4635m/fdm-failure-detector

Quellstände und Messergebnisse stehen unter `docs/benchmarks/2026-09-16/`.
Der separate Modelldienst läuft auf Port 8001 mit MobileViT. Die bestehende
QS-API auf Port 8000 wurde nicht neu gestartet. Es wurde kein Druck gestartet
oder tatsächlich abgebrochen; die Abbruchlogik ist mit simuliertem Drucker getestet.
`FAILURE_MONITOR_ENABLED=0` bleibt bis zur Erprobung des finalen Bildausschnitts
gesetzt. Die Erkennungsqualität ist anhand eines Bildes nicht validiert.

## Messungen auf dem Pi

Gleiches gespeichertes 640×480-Bild ohne ROI, fünf Aufrufe pro Backend,
getrennte Prozesse ohne parallele Modelllast. Warme Zeit: Median der Aufrufe 2–5.

| Backend | Score auf Testbild | Laden inkl. Imports | Erste Auswertung | Warm pro Bild | Max. Prozess-RAM |
| --- | --- | --- | --- | --- | --- |
| MobileViT | 0,3204 | 4,63 s | 0,047 s | 0,039 s | 424 MiB |
| YOLO | 0,0000 | 1,54 s | 1,619 s | 0,291 s | 440 MiB |

Mit frischer Kameraaufnahme über HTTP: MobileViT ca. 1,49–1,60 s insgesamt,
YOLO warm ca. 1,73 s (erste Auswertung 3,19 s, Modell-Ladezeit zusätzlich).
Der Vorlauf der Kamera dominiert die Zeit. Ein Zielintervall von fünf Sekunden
ist bei dieser Testlast technisch möglich. Scores verschiedener Modelle sind
nicht direkt gleich kalibriert. Diese Messung beweist weder eine ausreichende
Erkennungsrate noch eine bestimmte Fehlalarmrate.

## Kamera auf dem Pi

Auf `ali@10.8.170.59` läuft ein Raspberry Pi 5 Model B mit 4 GiB RAM.
Nach Einstecken der zweiten Kamera sind zwei Innomaker-U20CAM-1080PD&N-S1
sichtbar:

| Funktion | Aktueller Knoten | Beständiger USB-Pfad |
| --- | --- | --- |
| Bisherige Top-Kamera | `/dev/video0` | `/dev/v4l/by-path/platform-xhci-hcd.1-usb-0:1:1.0-video-index0` |
| Neue Seitenkamera | `/dev/video2` | `/dev/v4l/by-path/platform-xhci-hcd.1-usb-0:2:1.0-video-index0` |

`video1` und `video3` sind Metadatenknoten, keine weiteren Kameras.
Der Pfad bleibt bei Verwendung desselben USB-Ports beständig. MJPEG mit
640×480 wurde tatsächlich aufgenommen. Der erste Frame war sehr dunkel;
nach 30 Frames Vorlauf war das Bild deutlich heller, mit überbelichtetem
Hintergrund. Blickrichtung, Beleuchtung und ROI müssen am finalen Aufbau
geprüft werden. Eine ROI wurde deshalb nicht geraten.

Die neue Aufnahmefunktion verwendet ausschließlich `FAILURE_CAMERA_DEVICE`.
Sie lehnt einen Pfad ab, der auf denselben Geräteknoten wie die Top-Kamera
zeigt. Sie setzt keine Belichtungsparameter der Top-Kamera. Die bisherige
Aufnahme nach Druckende bleibt unabhängig. Zurzeit nutzt die neue Aufnahme
direkt ffmpeg. `camera-ctrl.capture_still()` wurde auf dem Pi erfolgreich getestet;
es fehlen dort aber ein Prozess-Timeout und echter Frame-Vorlauf. Deshalb bleibt
für die Überwachung die begrenzte Aufnahme mit 30 Frames Vorlauf bestehen.

## Ablauf und Abbruch

Die Einstellungen stehen in `config/failure_monitor.env.example`. Dies sind
Versuchsparameter, keine empirisch bestimmten Produktionswerte:

- Beginn: 30 Sekunden nach dem ersten beobachteten `PRINTING`.
- Zielintervall: 5 Sekunden; keine parallelen Modellaufrufe und kein Nachholen
  alter Bilder bei langsamer Inferenz. Die Auswertung ist synchron; Druckstatus
  wird während eines Aufrufs nicht abgefragt. HTTP-Timeout standardmäßig 60 s.
- Alarm: drei aufeinanderfolgende gültige Scores **größer als 0,8**.
- Ein niedriger Score, eine fehlerhafte Auswertung, Pause oder fehlender
  Druckstatus unterbricht die Folge hoher Scores. Nur neue `PRINTING`-Bilder zählen.
- Nach drei aufeinanderfolgenden Aufnahme-/Inferenzfehlern erfolgt ebenfalls
  ein Abbruchversuch, mit eigenem Fehlergrund statt vermeintlicher Spaghetti.
- Jedes Sample erhält eine eigene Request-ID. Falsche IDs, NaN, Infinity und
  Scores außerhalb von 0 bis 1 werden verworfen.

Bei aktivierter Überwachung wird im Preflight ein echtes Testbild aufgenommen
und ausgewertet. Fehlende Kamera, Modelladapter oder Gewichte verhindern so
den Druckstart. Die bestehenden QS-Roboterbewegungen, die sonst unmittelbar
nach dem Upload stattfinden, laufen bei aktivierter Überwachung vor dem
Upload, damit die Drucküberwachung anschließend sofort beginnen kann.

Beim ersten aktiven Druck wird die Job-ID erfasst. Vor einem Abbruch prüft der
Client erneut, ob dieselbe Job-ID aktiv ist; eine andere Job-ID wird nicht
abgebrochen. Der Abbruch verwendet `DELETE /api/v1/job/{id}` nach der
[offiziellen PrusaLink-Spezifikation](https://github.com/prusa3d/Prusa-Link-Web/blob/master/spec/openapi.yaml).
Eine HTTP-204-Antwort wird als Annahme behandelt, anschließend wird der
Stillstand über den Druckstatus geprüft (bis zu zehn Statusabfragen mit
je einer Sekunde Pause; jede Anfrage hat zusätzlich ihr HTTP-Timeout).
Bei unbekanntem Ausgang wird dies ausdrücklich gemeldet.

Nach jedem Alarm endet der Zyklus mit `failed` und Fehlergrund in der
Ergebnisaufzeichnung. Keine anschließende Bauteilentnahme oder Messung;
eine laufende Experimentserie endet über ihren bestehenden Fehlerpfad.
Schichtnummern werden bislang nicht ausgewertet; der Start ist zeitgesteuert.

## Modellanbindung und Konfiguration

`FAILURE_SCORER_FACTORY=qs.failure_scorer:create_scorer` lädt den Adapter einmal
pro Dienstprozess. `FAILURE_BACKEND=mobilevit` oder `yolo` wählt das Modell.
`FAILURE_MODEL_PATH` ist bei MobileViT der Ordner mit `model.onnx`, bei YOLO
die `.pt`-Datei. Fehlende lokale Modelle führen zum Fehler statt zu einem
automatischen Download während des Drucks.

Der Adapter verwendet `fdm_failure_detector.FailureScorer`. MobileViT liefert
die Wahrscheinlichkeit der Klasse `failure`. YOLO wird ausdrücklich mit
`abort_class="spaghetti"` initialisiert, Stringing/Zits zählen nicht mit.
Der aktuelle YOLO-Backendcode kombiniert Konfidenz und Bounding-Box-Flächen;
er wertet keine Segmentierungsmasken aus.
ROI-Konvention im Hauptprojekt: `(x, y, width, height)`; der Adapter übersetzt
dies nach `(x, y, x+width, y+height)` für `roi_xyxy` des Repositories.

`GET /failure/health` prüft Aufnahme und Inferenz; `POST /failure/score` nimmt
`{"request_id": "32 lowercase hex characters"}` an und antwortet mit
`request_id`, `score`, `capture_seconds`, `inference_seconds`, `total_seconds`.
Mit `"include_image": true` enthält die Antwort zusätzlich `image_base64`: das
JPEG, das für genau diesen Score ausgewertet wurde. Der Haupt-PC fordert es
automatisch an und speichert es unter `3d-automation/data/tmp_failure_images/`.
Dateinamen enthalten Zeitstempel, Score und Request-ID, etwa
`failure_20261014_120000_123456_score_0.75_<request_id>.jpg`.
Beim Initialisieren der Failure-Überwachung am Programmstart werden die alten
`failure_*.jpg` in diesem Ordner gelöscht, nicht zwischen Druckzyklen.
Auf dem Pi wird die temporäre Aufnahme nach der Auswertung gelöscht.
Speicherfehler werden protokolliert; der gültige Score wird weiterhin ausgewertet.
Für die Bildübertragung muss auch der aktualisierte Failure-Dienst auf dem Pi
installiert und neu gestartet werden. `/failure/health` überträgt keine Bilder.

Für mehrere vollständige Druckzyklen mit gleichen Parametern unterstützt
`main` die Optionen `--mode full --repeat 5 --failure-images-archive-dir PFAD`.
Der Archivordner und die Ergebnis-CSV müssen neu sein. Die Unterordner `1`,
`2`, usw. entsprechen den Drucken; `previous_session` bewahrt gegebenenfalls
bereits vorhandene temporäre Bilder vor dem Start auf. Jeder neue Score wird
sowohl temporär als auch im aktuellen Druckordner gespeichert. Zusätzlich wird
am Zyklusende (auch bei Fehler oder Strg+C) der temporäre Bestand gesichert,
bevor der nächste Druck ihn leert. Ein Archivierungsfehler stoppt die Serie.
G-Code-Dateien erhalten die Endungen `_001`, `_002`, usw. Die Serienoptionen
gelten nicht für `robot-qs`, da dieser Modus keinen Druck startet.
Eine unterbrochene Serie kann mit `--start-print-number 2 --repeat 4`
im bisherigen Bildarchiv fortgesetzt werden, sofern die Ordner `2` bis `5`
noch nicht existieren. Dafür eine neue Ergebnis-CSV verwenden.
Nach einer Messung räumt der Roboter die Probe direkt aus der Prüfstation;
ein Fehler dieser Entfernung beendet den Zyklus, bevor ein neuer Druck startet.
Ein Testaufruf verändert weder Drucker noch Roboter. Gleichzeitige Aufrufe
erhalten HTTP 409; Aufnahme-/Modellfehler HTTP 503. Bilder liegen nur temporär
auf dem Pi und werden nach Auswertung gelöscht; Scores und Zeiten stehen im Log.

## Installierter separater Dienst

Pi-Arbeitsverzeichnis: `/home/ali/failure-monitor-test`, Python 3.13.5,
separate `.venv`. Modellquellen und Gewichte liegen dort unter
`fdm-failure-detector/`. Die ursprüngliche QS-venv bleibt unverändert.

Die Installation benötigt auf dem Pi CPU-PyTorch. Der erste Versuch ohne
CPU-Auswahl wollte CUDA-Pakete herunterladen und überschritt das 2-GiB-`/tmp`.
Die erfolgreiche Reihenfolge war:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu torch torchvision
.venv/bin/python -m pip install --no-cache-dir -e './fdm-failure-detector[all]' fastapi uvicorn
cd fdm-failure-detector
../.venv/bin/python download_model.py --backend all
```

Installierte Versionen: `docs/benchmarks/2026-09-16/environment.txt`;
Gewichtsprüfsummen: `model-sha256.txt`. Benchmark wiederholen (im Pi-Arbeitsverzeichnis):

```bash
PYTHONPATH=src .venv/bin/python scripts/benchmark_failure_detector.py \
  --backend mobilevit \
  --model fdm-failure-detector/models/mobilevit/masamsa_mobilevit_xxs \
  --image /tmp/side-camera-warmup.jpg --output results/mobilevit.json
```

Für YOLO `--backend yolo` und den `.pt`-Pfad verwenden. Das Testbild unter
`/tmp` ist nach einem Neustart gegebenenfalls neu aufzunehmen.

Der Benutzer-Dienst heißt `failure-detector.service`; Vorlage:
`config/failure-detector.service.example`. Konfiguration auf dem Pi:
`/home/ali/failure-monitor-test/failure.env`. Der Dienst ist aktiviert; für `ali` wurde `Linger=yes` gesetzt, sodass der
Benutzerdienst auch ohne interaktive Anmeldung und nach einem Pi-Neustart läuft.
Der tatsächliche Neustart wurde nicht getestet.

```bash
systemctl --user status failure-detector
systemctl --user restart failure-detector
journalctl --user -u failure-detector
```

Modellwechsel: `FAILURE_BACKEND` und `FAILURE_MODEL_PATH` in `failure.env`
ändern, dann nur diesen Dienst neu starten. Er verwendet genau einen Worker.
Er steuert selbst keinen Drucker; der Hauptrechner entscheidet über Abbrüche.
Der vollständige HTTP-Client des Hauptprojekts wurde gegen den Pi getestet.

Auf dem Hauptrechner ist `FAILURE_BASE_URL=http://10.8.170.59:8001` in der
lokalen `config/end_to_end.env` hinterlegt. Nach Prüfung des finalen Kamerabilds,
ROI und Schwellenwerte dort `FAILURE_MONITOR_ENABLED=1` setzen und die Datei
wie üblich mit `set -a; source config/end_to_end.env; set +a` laden.
Vor einem automatischen gesamten Anlagenlauf ist zusätzlich die noch offene
Greifer-Halteprüfung aus `13_pwm_greifer.md` erforderlich.
