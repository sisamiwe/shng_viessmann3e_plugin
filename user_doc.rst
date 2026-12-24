viessmann3e
===========

Dieses Plugin liest und schreibt Werte einer Viessmann-Vitotronic-Heizung
(ONE BASE / E3-Generation) über den CAN-Bus mit der Bibliothek **Open3E**.
Dazu verbindet es SmartHomeNG-Items mit den Datenpunkten (DIDs) der
einzelnen Steuergeräte (ECUs).

Voraussetzungen
---------------

- SmartHomeNG ``sh_minversion`` gemäß ``plugin.yaml``.
- Ein am Heizungssystem angebundener CAN-Bus (z. B. ``can0``), erreichbar
  über Python-``can`` (``python-can``).
- Die Bibliothek **open3e**. SmartHomeNG installiert sie beim Start selbst aus
  GitHub (``requirements.txt``) und startet danach neu. Gelingt das nicht, wird
  das Plugin nicht geladen; die Ursache steht im Log.
- ``git`` muss installiert sein.

Funktionsweise
--------------

1. Beim Start lädt das Plugin die Geräte-Konfiguration
   (``devices.json`` im Plugin-Datenverzeichnis).
2. Sind keine Geräte bekannt oder wurde mit einer anderen open3e-Version
   gescannt, wird automatisch ein Scan (``depict_system``) des CAN-Busses
   eingeplant (begrenzt oft).
3. Gefundene ECUs und deren unterstützte DIDs werden erkannt; passive Items,
   deren ECU/DID jetzt verfügbar ist, werden automatisch aktiviert.
4. Für jedes konfigurierte Item werden die DIDs gemäß Lesezyklus bzw. beim
   Start gelesen und optional geschrieben.

Die Geräteerkennung schreibt die Konfigurationsdateien in das Plugin-Daten-
verzeichnis (Standard ``var/plugin_data/<pluginname>``).

Gerätescan anstoßen
-------------------

Im Webinterface startet der Button **Geräte scannen** einen neuen Scan.
Dafür wird das Plugin kurz gestoppt und anschließend neu gestartet.

Item-Attribute
--------------

Die Item-Attribute sind ausführlich in ``plugin.yaml`` unter
``item_attributes`` beschrieben. Wesentliche Attribute:

- ``viess3e_ecu``: ECU (Geräte-/CAN-Adresse) des Datenpunkts.
- ``viess3e_did``: DID-Nummer, optional mit Sub-Pfad zu einem verschachtelten
  Wert (z. B. ``318.Actual``).
- ``viess3e_read_cycle``: Leseintervall in Sekunden.
- ``viess3e_read_at_init``: Wert beim Start initial lesen.
- ``viess3e_write``: Änderungen am Item an die Heizung senden.
- ``viess3e_read_after_write``: Verzögerung (s) für einen Lesevorgang nach
  einem Schreibvorgang.
- ``viess3e_update_all``: Trigger-Item, das beim Setzen alle Items neu einliest.

Über ``item_structs`` stellt das Plugin fertige Item-Pakete (z. B. für Heiz-
kreise, Mischer, Pumpen, Energiezähler) bereit, die per Struktur-Instanziierung
mit wenigen Variablen (``_circuit``, ``_ecu``, ``_did`` u. a.) erzeugt werden.

Energie-Gesamtzähler
--------------------

Die Wärmepumpe führt **keinen Lebenszeit-Gesamtzähler** für Energie. Pro
Energieart liefert sie nur zeitraumbezogene Zähler, die am Periodenwechsel auf
0 zurücksetzen – insbesondere springt ``CurrentYear`` am 1. Januar auf 0. Ein
einzelner DID eignet sich daher nicht als stets steigender Gesamtzähler.

Verfügbare Zeitzähler je Energieart (alle in kWh, Faktor 0.1). Angegeben ist
jeweils das Aggregat-DID, danach die Jahresmatrix (Monatsmatrix in Klammern):

.. code-block:: text

   Verbrauchte Energie
     Heizen      DID 548  (Aggregat) / 1316 (Jahresmatrix) / 1294 (Monatsmatrix)
     Warmwasser  DID 565  / 1333 / 1311
     Kühlen      DID 566  / 1334 / 1312

   Erzeugte Wärme
     Heizen      DID 1211 (Aggregat) / 1337 (Jahresmatrix) / 1315 (Monatsmatrix)
     Warmwasser  DID 1391 / 1393 / 1392
     Kühlen      DID 2529 / 2528 / 2527

Das Plugin leitet daraus auf Wunsch **monotone Gesamtzähler** ab. Dazu liest es
regelmäßig die Aggregat-DIDs und berechnet je Energieart:

.. code-block:: text

   gesamt = basis + CurrentYear

``basis`` ist die Summe aller bereits abgeschlossenen Zeiträume und wird in
``var/plugin_data/<plugin>/energy_totals.json`` gespeichert. ``CurrentYear`` und
``PastYear`` kommen in derselben Antwort der Heizung, eine Uhr ist deshalb nicht
nötig:

* **Jahreswechsel:** ``PastYear`` hat sich geändert, ``CurrentYear`` ist
  gesunken und ``PastYear`` enthält mindestens den zuletzt gesehenen Stand.
  ``PastYear`` wird in ``basis`` übernommen.
* **Zurückgesetzte Statistik:** ``CurrentYear`` ist ohne Jahreswechsel gesunken.
  Der zuletzt gesehene Stand wird in ``basis`` übernommen, sobald ein zweites
  Lesen den niedrigeren Wert bestätigt.
* Der Gesamtzähler sinkt nie.
* Ist ``energy_totals.json`` nicht lesbar, wird die Datei nicht überschrieben
  und die Gesamtzähler bleiben bis zur Korrektur stehen.

Die Items der Struktur ``energy_totals`` haben ``cache: yes``. Fehlt
``energy_totals.json``, beginnt ein Zähler nicht unter dem Stand seines Items.
Eigene Items brauchen dafür ebenfalls ``cache: yes``.

Verbrauch und Erzeugung laufen getrennt: eigene Zähler, eigene Baselines, eigene
Summen. ``total_in`` summiert ausschließlich den Verbrauch, ``total_out``
ausschließlich die erzeugte Wärme.

Da ``CurrentYear``/``PastYear`` bei jedem Lesevorgang neu aus der Heizung
abgeleitet werden und nur ``basis`` aus dem Zustand stammt, ist die Berechnung
**restart-sicher und innerhalb eines Jahres idempotent**. Der Gesamtzähler
zählt ab Inbetriebnahme des Plugins zuzüglich des beim Erstlauf von der Heizung
gemeldeten Vorjahres (wird stets automatisch übernommen); ein echter Lebenszeit-
wert vor der Plugin-Nutzung ist aus der Heizung nicht ermittelbar.

Aktivierung über Plugin-Parameter:

.. code-block:: yaml

   enable_energy_totals: True
   energy_total_read_cycle: 3600      # Zyklus der Quell-DIDs (s)
   energy_total_crosscheck: True      # Jahresmatrizen gegen Aggregate pruefen (Warnung)

Item-Attribut ``viess3e_total``
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Abgeleitete Gesamtzähler-Items tragen **kein** ``viess3e_did``, sondern das
Attribut ``viess3e_total`` (zusammen mit ``viess3e_ecu``). Das Plugin setzt den
Wert automatisch in kWh.

.. code-block:: yaml

   heizen_verbrauch:
     title: 'Verbrauch Heizenergie gesamt'
     type: num
     unit: kWh
     viess3e_ecu: 0x10
     viess3e_total: heating_in   # heating_in | dhw_in | cooling_in | total_in
                                   # heating_out | dhw_out | cooling_out
                                   # total_out

Verbrauchte Energie (Eingang):

* ``heating_in``/``dhw_in``/``cooling_in``: Gesamtzähler je Energieart.
* ``total_in``: Kombination aus Heizen + Warmwasser + Kühlen.

Erzeugte Wärme (Ausgang):

* ``heating_out``/``dhw_out``/``cooling_out``: erzeugte Wärme je Bereich.
* ``total_out``: erzeugte Wärme gesamt (Heizen + Warmwasser + Kühlen).

Alternativ stellt die Struktur ``energy_totals`` alle Items (Verbrauch und
erzeugte Wärme) auf einmal bereit. Die Item-Namen folgen dem Muster
``<bereich>_verbrauch`` bzw. ``<bereich>_erzeugung``:

.. code-block:: yaml

   energie_gesamt:
     _ecu: '...:_ecu1'
     struct: my.vitocal_250a.energy_totals

Gesamtzähler nur mit Items
--------------------------

Die Struktur ``energy_totals_items`` bildet die Zähler ohne Plugin-Logik und
ohne ``enable_energy_totals``: Das Unteritem ``jahr`` liest ``CurrentYear``, bei
jeder Änderung wird der Zuwachs zum Zähler addiert. Beide haben ``cache: yes``.

* Rückgänge, Zuwächse ab 500 kWh und Zuwächse von 0 aus zählen nicht
  (Jahreswechsel, Fehlwerte, fehlender Cache). Die Zähler beginnen daher bei 0.
* Beim Jahreswechsel fehlt, was zwischen dem letzten Lesen im alten und dem
  ersten Lesen im neuen Jahr verbraucht wurde.
* Einen Startwert bei Bedarf einmal von Hand in das Zähler-Item schreiben.

Sie kann neben ``energy_totals`` an anderer Stelle im Item-Baum verwendet
werden.

Lokale Datentyp-Erweiterungen (custom_dids.py)
-----------------------------------------------------

Einige DIDs liefert die Bibliothek **open3e** nur als ``RawCodec`` (rohe
Bytes) oder mit abweichendem Datentyp. Damit diese trotzdem strukturiert
auslesbar sind, überschreibt das Plugin betroffene Datentyp-Definitionen zur
Laufzeit mit eigenen Codecs.

Wichtig: Die open3e-Paketquelle wird dabei **nicht** gepatcht. Die eigenen
Definitionen werden erst beim Verbindungsaufbau in die ``dataIdentifiers``-
Instanz der ``O3Eclass`` geschrieben (Runtime-Overlay, aufgerufen über
``apply_custom_dids`` in ``client.py``). Ein Update von open3e bleibt
dadurch sauber, und die Erweiterungen greifen trotzdem erneut.

Aktuell überlagerte DIDs:

.. code-block:: text

   923      RealTimeClockStatus        (8 Byte VM-Datum/Zeit)
   2409-2412 Minimum/Maximum Flow Set Temperature Cooling (6 x Int16, °C)
   2417-2420 Target Value Relative Humidity Cooling       (3 x Int16, %)

Die untergeordneten Einzelfelder lassen sich wie bei jedem komplexen Daten-
punkt über den Sub-Pfad von ``viess3e_did`` ansprechen, z. B.
``2409.Value1`` bis ``2409.Value6`` (Reihenfolge gemäß Definition). Zum
Erweitern wird die Tabelle ``SCHEMAS`` in ``custom_dids.py`` ergänzt;
sie erzeugt automatisch ``O3EComplexType`` aus n ``O3EInt16`` (Faktor 0.1).

Ereignis- und Störungslogs (did_log_writer.py)
----------------------------------------------

Das Plugin führt automatisch ein Log über die Meldungen der Heizung – Status-,
Info-, Service-, Warn- und Fehlermeldungen. Es ist **nicht** item-gesteuert,
sondern läuft beim Lesen der betreffenden DIDs von allein mit.

Verarbeitete DID-Paare (aktuelle Liste + Historie):

.. code-block:: text

   Status   257 / 258
   Info     259 / 260
   Service  261 / 262
   Warnung  263 / 264
   Fehler   265 / 266

Funktionsweise:

* Meldungen, die in der aktiven Liste stehen, gelten als „an“; fallen sie
  heraus, wird ein „aus“-Ereignis mit dem Ereignis-Zeitstempel protokolliert.
* Ereignisse werden dedupliziert (Kategorie, ID, ECU, Zeitstempel, an/aus)
  und chronologisch sortiert abgelegt.
* Der aktuelle Bestand wird zusätzlich als Snapshot gesichert, damit nach
  einem Neustart kein Fehl-„aus“ erzeugt wird, bevor die aktive Liste das erste
  Mal gelesen wurde.

Dateien im Plugin-Datenverzeichnis
(``var/plugin_data/<pluginname>``):

.. code-block:: text

   log_dids.json             Ereignisliste (an/aus) aller Kategorien
   log_dids.v1.json          Kopie des Logs im frueheren Format (einmalig, beim
                             Start nach der Umstellung)
   log_dids_active_snapshot.json  zuletzt aktiver Meldebestand je ECU/Kategorie

``log_dids.json`` behält alle Ereignisse, eine Zeile je Ereignis. ``Fields``
nennt die Spalten der Zeilen in ``ListEntries``, ``IDs`` ordnet jedem Text
seine Meldungs-ID zu. ``Timestamp`` und ``Level`` ergeben sich aus
``DateTime`` und ``Category``; abweichende Werte stehen als Objekt am Ende
einer Zeile. ``DidLogWriter.decode_log()`` liefert die Ereignisse wieder als
vollständige Objekte.
``log_dids_active_snapshot.json`` ist genauso aufgebaut.

Die Dateien sind JSON und können von Logiken oder externen Systemen eingelesen
werden (z. B. für Benachrichtigungen bei neuen Fehlern). Das Schreiben erfolgt
getaktet; ausstehende Änderungen werden beim Pollen und beim Plugin-Stop
(``flush``) gesichert.

Webinterface
------------

Das Webinterface bietet zwei Reiter:

- **Items**: alle registrierten Items in jeweils einer Zeile (Pfad, Typ, ECU,
  DID, Datenpunkt, Zyklus, R/W, Wert, letztes Update/Änderung). Werte werden
  automatisch aktualisiert.
- **DIDs**: alle von den verbundenen Geräten gemeldeten DIDs mit dem zuletzt
  gelesenen Wert, jeweils mit einem Button zum einmaligen Abfragen
  (``read_did``). Die Werte werden wie bei den Items automatisch aktualisiert,
  ohne zusätzliche Abfragen auf dem Bus.

Im Kopfbereich werden Item-/Geräte-/DID-Anzahl sowie die Versionen von
open3e-Client (``client.py``), open3e-Bibliothek und Scanner angezeigt.

open3e aktualisieren
--------------------

``requirements.txt`` nennt ein festes open3e-Release. Gibt es ein neueres,
erscheint im Webinterface der Button **open3e aktualisieren** (Parameter
``open3e_update_check``). Ablauf:

1. Button drücken, das Plugin trägt das Release in ``requirements.txt`` ein.
2. SmartHomeNG neu starten, dabei wird das Release installiert.
3. Das Plugin erkennt den Versionswechsel und scannt die Geräte neu.

Für das Eintragen braucht der SmartHomeNG-Benutzer Schreibrecht im
Plugin-Verzeichnis. Schlägt die Installation fehl, wird das Plugin nicht
geladen; dann in ``requirements.txt`` den vorherigen Tag eintragen und neu
starten. Auf demselben Weg geht es auf eine ältere Version zurück.

Die Version des letzten Scans steht in ``scan_open3e_version.txt`` im
Plugin-Datenverzeichnis. Scheitern die automatischen Scans, arbeitet das Plugin
mit den bisherigen Datenpunkten weiter und meldet dies als Fehler.

Neue open3e-Versionen ändern Datenpunkte. Nach einem Update sollten die Items
daher geprüft werden.

Bus-Wächter
-----------

Ab open3e 0.8.0 sendet die Bibliothek nichts, solange ein anderes Gerät am
CAN-Bus programmiert (Sitzungswechsel, Reset, Firmware-Download), und noch bis
zu 10 Minuten danach. Das Plugin pausiert dann die Abfrage, meldet dies einmal
als Warnung und holt die unterbrochenen Lesezugriffe anschließend nach.
Schreibzugriffe während der Sperre werden verworfen und protokolliert.

Auch der Gerätescan beachtet den Wächter: Er bricht ab und lässt die bestehende
Konfiguration unverändert.

Plugin-Funktionen
-----------------

Über ``plugin_functions`` (siehe ``plugin.yaml``) stehen u. a. bereit:
``scan_ecus``, ``scan_did_on_ecu``, ``read_did_at_ecu`` und ``update_open3e``.
