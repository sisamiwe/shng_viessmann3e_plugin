#!/usr/bin/env python3
# vim: set encoding=utf-8 tabstop=4 softtabstop=4 shiftwidth=4 expandtab
#########################################################################
#  Copyright 2026-            Michael Wenzel
#########################################################################
#  This file is part of SmartHomeNG.
#  https://www.smarthomeNG.de
#  https://knx-user-forum.de/forum/supportforen/smarthome-py
#
#  SmartHomeNG is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  SmartHomeNG is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with SmartHomeNG. If not, see <http://www.gnu.org/licenses/>.
#
#########################################################################

"""Viessmann3E Plugin für SmartHomeNG.

Ermöglicht die Anbindung von Heizsystemen und Steuerungen via Open3E über den
CAN-Bus (SocketCAN/can0). Das Plugin unterstützt sowohl das zyklische Auslesen
von Datenbezeichnern (DIDs) als auch das Schreiben von Werten auf Befehl.
"""

from __future__ import annotations

import datetime
import json
import importlib.util
import threading
from itertools import islice
from typing import Any, Dict, List, Tuple, Callable
from pathlib import Path
from collections import defaultdict

from . import client as client_module
from .client import (
    Open3EClient,
    open3e_available,
    install_open3e_blocking,
    update_open3e_blocking,
    reload_open3e,
    open3e_installed_version,
    open3e_available_version,
    open3e_update_available,
    open3e_restart_required,
    stop_bus_guard,
)
from .scanner import Open3EScanner
from .did_log_writer import DidLogWriter
from .total_counters import EnergyTotalizer

from lib.model.smartplugin import SmartPlugin
from .webif import WebInterface


"""Standarddateiname der Geräte-Konfigurationsdatei."""
DEFAULT_CONFIG_FILE: str = 'devices.json'
DEFAULT_CONFIG_VAR_SUB_PATH: str = 'plugin_data'


class Viessmann3E(SmartPlugin):
    """Hauptklasse des Viessmann3E SmartHomeNG Plugins.

    Handhabt die Verbindung zum CAN-Bus, verwaltet die Endgeräte und verbindet
    SmartHomeNG-Items mit den Datenbezeichnern (DIDs) der Open3E-Schnittstelle.

    Attributes:
        PLUGIN_VERSION (str): Version des Plugins.
        ALLOW_MULTIINSTANCE (bool): Flag, ob Mehrfachinstanzen erlaubt sind.
    """

    PLUGIN_VERSION = '0.1.8'
    ALLOW_MULTIINSTANCE = False

    DEFAULT_COB: int = 0x680
    BUS_IDENTIFICATION_DID: int = 256
    SCAN_SCHEDULER_DELAY: int = 20
    STOP_WAIT_FOR_READ: float = 30.0  # so lange wartet stop() auf den laufenden Lesezugriff
    SCAN_MAX_ATTEMPTS: int = 3  # automatische Scans, wenn keine Geräte gefunden werden
    OPEN3E_UPDATE_CHECK_INTERVAL: int = 24 * 3600  # 1x täglich auf neue open3e-Version prüfen

    def __init__(self, sh=None, *args, standalone: str = '', logger=None, **kwargs) -> None:
        """Initialisiert die Viessmann3E-Plugin-Instanz.

        Args:
            sh: Instanz des SmartHomeNG-Kernobjekts (nur im SHNG-Betrieb).
            *args: Variable Positionsargumente.
            standalone (str): CAN-Port für den Standalone-Modus (z. B. 'can0').
            logger: Logger-Instanz für Standalone-Modus.
            **kwargs: Variable Schlüsselwortargumente.
        """
        super().__init__(*args, **kwargs)

        self.canport = self.get_parameter_value('can_port')
        self._pause_item_path = self.get_parameter_value('pause_item')
        self.read_all_at_init = bool(self.get_parameter_value('read_all_at_init'))
        self.open3e_update_check = bool(self.get_parameter_value('open3e_update_check'))

        # Abgeleitete, monotone Gesamtzaehler fuer Energieverbraeuche.
        self.enable_energy_totals = bool(self.get_parameter_value('enable_energy_totals'))
        self.energy_total_read_cycle = int(self.get_parameter_value('energy_total_read_cycle') or 3600)
        self._total_items: Dict[Tuple[int, str], List[Any]] = {}
        self._total_source_ecus: set = set()
        self._total_nexttime: Dict[int, float] = {}

        # State initialization
        self._pause_item = None
        self.clients: Dict[int, Dict[str, Any]] = {}
        self.scanner: Open3EScanner | None = None
        self._scan_attempts: int = 0
        self._initial_item_read_done: bool = False
        self._poll_lock = threading.Lock()
        self._scan_lock = threading.Lock()
        self._stop_count: int = 0
        # Bus-Wächter: Sperre nur einmal melden; unterbrochene Leseaufträge nachholen
        self._bus_hold_logged: bool = False
        self._deferred_reads: Dict[int, set] = {}
        self._lifecycle_lock = threading.Lock()
        self._install_lock = threading.Lock()

        # Cache für den periodischen open3e-Update-Check
        self._open3e_available_version: str = 'unknown'
        self._open3e_update_available: bool = False

        # open3e ist nicht pip(Sammelinstallation)-fähig und wird bei Bedarf
        # nach dem Start nachinstalliert. Plugin startet trotzdem (Degraded),
        # damit das WebIF zur Installation erreichbar bleibt.
        self.open3e_missing: bool = not open3e_available()
        if self.open3e_missing:
            self.logger.warning(
                'open3e ist nicht installiert. Das Plugin startet ohne Verbindung; '
                'Installation über das Webinterface auslösen, danach verbindet es sich automatisch.'
            )

        # Config Data Path
        self.config_data_path = Path(self.get_sh().get_vardir()) / DEFAULT_CONFIG_VAR_SUB_PATH / self.get_fullname()
        self.config_data_path.mkdir(parents=True, exist_ok=True)

        # Init DidLogWriter
        self.did_log_writer = DidLogWriter(config_data_path=self.config_data_path, logger=self.logger)

        # Init Energie-Gesamtzaehler (nur wenn Feature aktiv)
        self.energy_totalizer: EnergyTotalizer | None = None
        if self.enable_energy_totals:
            self.energy_totalizer = EnergyTotalizer(
                config_data_path=self.config_data_path,
                logger=self.logger,
                crosscheck=bool(self.get_parameter_value('energy_total_crosscheck')),
            )

        # Load Devices
        self.devices: Dict[int, Dict[str, Any]] = self.load_config()

        # init WebIF
        self.init_webinterface(WebInterface)

    # =========================================================================
    # PLUGIN CORE
    # =========================================================================

    def run(self) -> None:
        """Startet das Plugin, lädt die Konfiguration und baut Verbindungen auf.

        Liest die Konfigurationsdatei ein, verbindet mit den CAN-Geräten,
        initialisiert den zyklischen Abfrage-Scheduler und setzt das Alive-Flag.
        Sind keine Geräte konfiguriert, wird (begrenzt oft) ein Scan eingeplant.
        """
        self.logger.dbghigh(self.translate("Methode '{method}' aufgerufen", {'method': 'run()'}))

        # Serialisiert run()/stop() gegeneinander (z. B. externer Pause-Toggle
        # über update_item, während ein Lifecycle-Übergang läuft).
        with self._lifecycle_lock:
            # Plugin alive setzen
            self.alive = True

            self.did_log_writer.convert_log()

            # Ohne open3e kann keine Verbindung aufgebaut werden; das Plugin
            # bleibt im Degraded-Zustand, bis die Installation ausgelöst wurde.
            if not open3e_available():
                self.open3e_missing = True
                self.logger.warning(
                    'run(): open3e weiterhin nicht installiert - es wird keine '
                    'Verbindung aufgebaut. Installation über das Webinterface auslösen.'
                )
                return
            self.open3e_missing = False

            self._setup_open3e_update_check()

            if self.devices:
                # Verbindung aufbauen
                self.connect_to_devices()

                # interview
                self.interview_all_ecus()

                # Scheduler für zyklische Abfragen erstellen
                self.setup_scheduler()

                # Initiale Abfrage der konfigurierten DIDs
                self.poll_data()

            elif self._scan_attempts < self.SCAN_MAX_ATTEMPTS:
                # Scan einplanen, Wartezeit wächst mit jedem erfolglosen Versuch
                delay = self.SCAN_SCHEDULER_DELAY * (1 + self._scan_attempts)
                next_time = self.shtime.now() + datetime.timedelta(seconds=delay)
                job_name = f'{self.get_fullname()}: depict_system'

                self.scheduler_add(name=job_name, obj=self.depict_system, next=next_time)
            else:
                self.logger.error(
                    f'Nach {self._scan_attempts} Scans wurden keine E3 Geräte gefunden. '
                    f'Automatische Scans werden eingestellt.'
                )

            if self._pause_item:
                self._pause_item(False, self.get_fullname())

    def stop(self) -> None:
        """Stoppt das Plugin geordnet.

        Trennt alle CAN-Verbindungen, stoppt den Scheduler und beendet den Laufzeit-Status.
        """
        self.logger.dbghigh(self.translate("Methode '{method}' aufgerufen", {'method': 'stop()'}))

        # Serialisiert run()/stop() gegeneinander; siehe run().
        with self._lifecycle_lock:
            self.alive = False
            self._stop_count += 1

            if self._pause_item:
                self._pause_item(True, self.get_fullname())

            # laufenden Lesezugriff abwarten, sonst wird ihm die Verbindung entzogen
            idle = self._poll_lock.acquire(timeout=self.STOP_WAIT_FOR_READ)
            try:
                self.disconnect_from_devices()
            finally:
                if idle:
                    self._poll_lock.release()
            stop_bus_guard(self.canport)
            self.did_log_writer.flush()
            if self.energy_totalizer is not None:
                self.energy_totalizer.flush()
            self.scheduler_remove_all()

    def parse_item(self, item) -> Callable | None:
        """Analysiert Item-Attribute beim Start von SmartHomeNG.

        Liest die Item-Attribute `viess3e_read_cycle`, `viess3e_read_at_init`,
        `viess3e_write`, `viess3e_read_after_write`, `viess3e_ecu` etc. aus
        und registriert das Item (unterstützt kombiniertes Lesen und Schreiben).

        Args:
            item: Das zu analysierende SmartHomeNG Item-Objekt.

        Returns:
            Callable | None: Die Update-Methode des Plugins (`self.update_item`), falls
            Schreibfunktionen oder das Pause-Item aktiv sind, andernfalls `None`.
        """
        # Sonderfall: Pause-Item
        if item.property.path == self._pause_item_path:
            self.logger.debug(f"Pause item '{item.property.path}' registriert")
            self._pause_item = item
            self.add_item(item, updating=True)
            return self.update_item

        # Sonderfall: Update All Trigger Item
        viess3e_update_all = self.get_iattr_value(item.conf, 'viess3e_update_all')
        if viess3e_update_all:
            self.logger.debug(f'parse_item: viess3e_update_all auf {item.property.path}')
            self.add_item(item, updating=True)
            return self.update_item

        # Sonderfall: Abgeleiteter Energie-Gesamtzaehler (kein eigenes DID).
        viess3e_total = self.get_iattr_value(item.conf, 'viess3e_total')
        if viess3e_total:
            return self._register_total_item(item, str(viess3e_total).strip().lower())

        # Attribute auslesen
        raw_did = self.get_iattr_value(item.conf, 'viess3e_did')
        viess3e_read_at_init = bool(self.get_iattr_value(item.conf, 'viess3e_read_at_init'))
        # read_all_at_init gilt auch fuer Items, die nur eine DID haben
        viess3e_read_at_init = viess3e_read_at_init or (self.read_all_at_init and raw_did is not None)
        viess3e_read_cycle = int(self.get_iattr_value(item.conf, 'viess3e_read_cycle') or 0)
        viess3e_write = bool(self.get_iattr_value(item.conf, 'viess3e_write'))
        viess3e_read_after_write = int(self.get_iattr_value(item.conf, 'viess3e_read_after_write') or 0)
        item_active: bool = True

        # Abbruch, wenn weder Lese- noch Schreibregel aktiv sind
        if not (viess3e_read_at_init or viess3e_read_cycle > 0 or viess3e_write):
            return None

        # ECU & DID verarbeiten
        raw_ecu = self.get_iattr_value(item.conf, 'viess3e_ecu')
        item_path = item.property.path

        # ECU als Integer parsen (oder Fallback verwenden)
        try:
            ecu = int(str(raw_ecu), 0) if raw_ecu is not None else self.DEFAULT_COB
        except (ValueError, TypeError):
            self.logger.warning(
                f"ECU '{raw_ecu}' definiert in {item_path} hat ein ungültiges Format. Item wird übersprungen."
            )
            return None

        # DID auflösen
        did, sub_path = self._resolve_did(raw_did)

        if did is None:
            self.logger.warning(f"DID '{raw_did}' definiert in {item_path} ist ungültig. Item wird übersprungen.")
            return None

        item_active = self._is_supported(ecu, did, item_path)

        # Kombinierte Konfiguration erstellen
        is_read_active = viess3e_read_at_init or viess3e_read_cycle > 0
        nexttime = self._first_read_time(viess3e_read_at_init, viess3e_read_cycle)

        item_config = {
            'ecu': ecu,
            'did': did,
            'sub_path': sub_path,
            'read': is_read_active,
            'read_cycle': viess3e_read_cycle,
            'read_init': viess3e_read_at_init,
            'nexttime': nexttime,
            'write': viess3e_write,
            'read_after_write': viess3e_read_after_write,
            'active': item_active,
        }

        self.logger.debug(f'parse_item [READ={is_read_active}, WRITE={viess3e_write}]: {item_path} -> {item_config}')

        # Item EINMALIG registrieren
        self.add_item(item, mapping=(ecu, did), config_data_dict=item_config, updating=viess3e_write)

        # Wenn viess3e_write aktiv ist, muss update_item als Listener zurückgegeben werden
        return self.update_item if viess3e_write else None

    def _is_supported(self, ecu: int, did: int, item_path: str) -> bool:
        """Return False (and warn) if the ECU or the DID of an item is not available."""
        if ecu not in self.devices:
            self.logger.warning(
                f'ECU {ecu} definiert in {item_path} ist nicht verfügbar. Item wird passiv gesetzt und nicht bedient.'
            )
            return False
        if did not in self.devices[ecu].get('dids', {}):
            self.logger.warning(
                f'DID {did} definiert in {item_path} wird von ECU {ecu} nicht unterstützt. Item wird passiv gesetzt und nicht bedient.'
            )
            return False
        return True

    def _first_read_time(self, read_at_init: bool, read_cycle: int) -> float:
        """Return the time of the first cyclic read of an item, 0.0 for none."""
        if read_at_init or read_cycle <= 0:
            return 0.0
        return self.shtime.now().timestamp() + read_cycle

    def parse_logic(self, logic) -> None:
        """Verarbeitet Logiken (vom Plugin-Framework vorgegeben).

        Args:
            logic: Das SmartHomeNG Logic-Objekt.
        """
        pass

    def _register_total_item(self, item, art: str) -> None:
        """Registriert ein Item als Ziel eines abgeleiteten Energie-Gesamtzaehlers.

        Solche Items besitzen kein eigenes DID; sie werden vom Energie-Gesamt-
        zaehler mit dem berechneten, monoton steigenden Stand (kWh) befuellt.

        Args:
            item: Das SmartHomeNG-Item.
            art: Energieart ('heating', 'dhw', 'cooling' oder 'total').

        Returns:
            Immer None (Item wird nicht als Lese-/Schreib-Item registriert).
        """
        if self.energy_totalizer is None:
            self.logger.warning(
                f"Item '{item.property.path}' nutzt 'viess3e_total', aber das "
                f"Feature 'enable_energy_totals' ist deaktiviert. Item wird ignoriert."
            )
            return None

        if art not in (
            'heating_in',
            'dhw_in',
            'cooling_in',
            'total_in',
            'heating_out',
            'dhw_out',
            'cooling_out',
            'total_out',
        ):
            self.logger.warning(
                f"Ungueltiger 'viess3e_total'-Wert '{art}' in {item.property.path} "
                f'(erlaubt: heating_in/dhw_in/cooling_in/total_in, '
                f'heating_out/dhw_out/cooling_out/total_out). '
                f'Item wird uebersprungen.'
            )
            return None

        raw_ecu = self.get_iattr_value(item.conf, 'viess3e_ecu')
        try:
            ecu = int(str(raw_ecu), 0) if raw_ecu is not None else self.DEFAULT_COB
        except (ValueError, TypeError):
            self.logger.warning(f"ECU '{raw_ecu}' in {item.property.path} ungueltig. Item wird uebersprungen.")
            return None

        # Mehrere Items koennen dieselbe Energieart abbilden (z. B. an
        # verschiedenen Stellen im Item-Baum) -> Liste je (ECU, Energieart).
        self._total_items.setdefault((ecu, art), []).append(item)
        # Fuer 'total' und Einzelarten werden die Aggregat-DIDs der ECU benoetigt.
        self._total_source_ecus.add(ecu)
        self.logger.debug(f'Energie-Gesamtzaehler-Item registriert: {item.property.path} -> ecu={ecu} art={art}')
        return None

    def _publish_totals(self, ecu: int, totals: Dict[str, float]) -> None:
        """Setzt die registrierten Gesamtzaehler-Items einer ECU auf neue Werte."""
        for art, value in totals.items():
            items = self._total_items.get((ecu, art))
            if not items:
                continue
            for item in items:
                try:
                    item(round(float(value), 1), caller=self.get_fullname())
                except Exception as exc:
                    self.logger.warning(f"Gesamtzaehler-Item '{item.property.path}' setzen fehlgeschlagen: {exc}")

    def update_item(self, item, caller=None, source=None, dest=None) -> None:
        """Callback wenn ein Item extern verändert wurde (z. B. durch KNX oder Logik).

        Args:
            item: Das geänderte SmartHomeNG Item.
            caller (str, optional): Aufrufer der Änderung.
            source (str, optional): Quelle der Änderung.
            dest (str, optional): Ziel der Änderung.
        """
        if item is self._pause_item:
            if caller != self.get_fullname():
                self.logger.debug(f'pause item changed to {item()}')
                if item() and self.alive:
                    self.stop()
                elif not item() and not self.alive:
                    self.run()
            return

        if not self.alive or caller == self.get_fullname():
            return

        self.logger.info(
            f"update_item: '{item.property.path}' has been changed outside this plugin by caller '{self.callerinfo(caller, source)}'"
        )

        # read all dids
        if self.get_iattr_value(item.conf, 'viess3e_update_all'):
            self.logger.info('Update all Items called')
            self._schedule_poll_all()
            try:
                item(False, caller=self.get_fullname())
            except Exception as exc:
                self.logger.warning(f"Konnte Trigger-Item '{item.property.path}' nicht zurücksetzen: {exc}")

        # write to did
        if self.get_iattr_value(item.conf, 'viess3e_write'):
            self.on_item_written(item, caller=caller, source=source, dest=dest)

    # =========================================================================
    # ITEM VERARBEITUNG & CALLBACKS
    # =========================================================================

    def on_item_written(self, item, caller=None, source=None, dest=None) -> None:
        """Verarbeitet Änderungen an Schreib-Items und überträgt Werte via CAN-Bus.

        Schreibt den Wert auf die entsprechende ECU und plant bei Erfolg
        optional ein asynchrones Nachlesen (read_after_write) im Scheduler ein.

        Args:
            item: Das geänderte Item-Objekt.
            caller (str, optional): Aufrufer der Änderung.
            source (str, optional): Quelle der Änderung.
            dest (str, optional): Ziel der Änderung.
        """
        if caller == self.get_fullname():
            return

        item_config = self.get_item_config(item)
        if not item_config.get('write', False):
            return

        if not item_config.get('active', True):
            self.logger.warning(
                f'on_item_written: Item {item.property.path} ist passiv (ECU/DID nicht verfügbar). Schreiben übersprungen.'
            )
            return

        ecu = item_config.get('ecu')
        write_did = item_config.get('did')
        sub_path = item_config.get('sub_path')
        read_after_write = item_config.get('read_after_write', 0)
        new_val = item()

        self.logger.info(
            f'on_item_written: Item {item.property.path} -> Schreibe DID {write_did} an Geraet {ecu}: Wert = {new_val}'
        )

        target_client = self._get_client(ecu)
        if target_client is None:
            self.logger.error(f"on_item_written: Kein aktiver Client fuer Geraet '{ecu}' gefunden.")
            return

        try:
            # write_did() meldet Fehler per Rückgabewert (False), nicht per Exception
            if not target_client.write_did(did=write_did, value=new_val, sub=sub_path):
                self.logger.error(f'on_item_written: Schreiben von DID {write_did} fehlgeschlagen.')
                return
            self.logger.info(f'on_item_written: DID {write_did} erfolgreich geschrieben.')

            if read_after_write > 0:
                self.logger.info(f'on_item_written: Lese DID {write_did} in {read_after_write}s nach (Scheduler).')
                job_name = f'{self.get_fullname()}: read_after_write_{ecu}_{write_did}'
                if self.scheduler_get(job_name):
                    self.scheduler_remove(job_name)

                self.scheduler_add(
                    name=job_name,
                    obj=self._schedule_readback,
                    value={'client': target_client, 'did': write_did},
                    next=self.shtime.now() + datetime.timedelta(seconds=read_after_write),
                )

        except Exception as exc:
            self.logger.error(f'on_item_written: Fehler beim Schreiben von DID {write_did}: {exc}')

    def _schedule_readback(self, client, did: int) -> None:
        """Callback fuer den Scheduler zum verzögerten Nachlesen einer DID."""
        try:
            self.logger.info(f'Führe verzögertes Nachlesen für DID {did} aus...')
            client.read_did(did)
        except Exception as exc:
            self.logger.error(f'Fehler beim verzögerten Nachlesen von DID {did}: {exc}')

    def _schedule_poll_all(self) -> None:
        """Plant ein einmaliges Lesen aller DIDs im Scheduler ein (blockiert nicht den Item-Thread)."""
        job_name = f'{self.get_fullname()}: poll_all_data'
        if self.scheduler_get(job_name):
            self.logger.debug("Ein 'Update all' ist bereits eingeplant.")
            return
        self.scheduler_add(
            name=job_name, obj=self.poll_all_data, next=self.shtime.now() + datetime.timedelta(seconds=1)
        )

    def _setup_open3e_update_check(self) -> None:
        """Plant die periodische open3e-Update-Prüfung ein (zeitnah + danach 1x täglich).

        Wird nur aktiv, wenn der Parameter ``open3e_update_check`` gesetzt ist.
        Vorhandene Jobs werden zuerst entfernt, damit mehrfaches ``run()``
        (z. B. nach Pause/Scan) keine Duplikate erzeugt.
        """
        if not self.open3e_update_check:
            return

        base = self.get_fullname()
        jobs = (
            (
                f'{base}: open3e_update_check_once',
                dict(obj=self._check_open3e_update, next=self.shtime.now() + datetime.timedelta(seconds=10)),
            ),
            (
                f'{base}: open3e_update_check',
                dict(obj=self._check_open3e_update, cycle=self.OPEN3E_UPDATE_CHECK_INTERVAL, offset=0),
            ),
        )
        for name, kwargs in jobs:
            if self.scheduler_get(name):
                self.scheduler_remove(name)
            self.scheduler_add(name, **kwargs)

    def _check_open3e_update(self) -> None:
        """Fragt die verfügbare open3e-Version ab, aktualisiert den Cache und warnt bei Update."""
        if not self.alive or not open3e_available():
            return

        installed = open3e_installed_version()
        available = open3e_available_version()
        update_available = open3e_update_available(installed, available)

        if update_available and not self._open3e_update_available:
            self.logger.info(
                f'Update-Check: neuere open3e-Version verfügbar ({installed} -> {available}). '
                f'Aktualisierung über das Webinterface auslösbar.'
            )
        else:
            self.logger.debug(
                f'Update-Check: open3e installiert={installed}, verfügbar={available}, Update nötig={update_available}.'
            )

        self._open3e_available_version = available
        self._open3e_update_available = update_available

    def check_non_active_items(self) -> None:
        """Prüft passive Items gegen die gefundenen ECUs und deren unterstützte DIDs.

        Items, deren ECU/DID nun verfügbar ist, werden aktiviert. Beim nächsten
        Lauf werden die 'read_at_init'-Items dann erneut initial gelesen.
        """
        non_active_items = self.get_non_active_items()
        self.logger.info(f'Prüfe {len(non_active_items)} passive Items gegen die gefundenen ECUs/DIDs')

        changed = False
        for item in non_active_items:
            config = self.get_item_config(item)
            ecu, did = config['ecu'], config['did']

            if ecu not in self.devices:
                self.logger.info(
                    f'ECU {ecu} definiert in {item.property.path} ist nicht verfügbar. Item bleibt auf passiv gesetzt und wird nicht bedient.'
                )
            elif did not in self.devices[ecu].get('dids', {}):
                self.logger.info(
                    f'DID {did} definiert in {item.property.path} wird von ECU {ecu} nicht unterstützt. Item bleibt auf passiv gesetzt und wird nicht bedient.'
                )
            else:
                self.logger.info(
                    f'DID {did} definiert in {item.property.path} wird von ECU {ecu} unterstützt. Item wird auf aktiv gesetzt und bedient.'
                )
                config['active'] = True
                changed = True

        if changed:
            # neu aktivierte 'read_at_init'-Items beim nächsten poll_data() initial lesen
            self._initial_item_read_done = False

    # =========================================================================
    # DATENABFRAGE & SCHEDULER
    # =========================================================================

    def poll_data(self) -> None:
        """Zyklische Task zur Abfrage fälliger DIDs von den CAN-Geräten."""
        if not self.alive:
            return

        # Lock ZUERST holen: build_read_plan() verbraucht Zustand (nexttime,
        # Initial-Flag). Ein verworfener Plan würde sonst DIDs überspringen.
        if not self._poll_lock.acquire(blocking=False):
            self.logger.info('Triggered cyclic command read, but previous cyclic run is still active.')
            return

        try:
            # vor build_read_plan(): sonst gälten nicht gelesene DIDs als gelesen
            hold = next(filter(None, (entry['client'].bus_hold() for entry in self.clients.values())), None)
            if hold:
                self._log_bus_hold(hold)
                return
            if self._bus_hold_logged:
                self._bus_hold_logged = False
                self.logger.info('Bus wieder frei, Abfrage wird fortgesetzt.')

            todo = self.build_read_plan()
            for dev_addr, dids in self._deferred_reads.items():
                todo[dev_addr] = list(dids.union(todo.get(dev_addr, ())))
            self._deferred_reads = {}
            if not todo:
                self.logger.debug('Keine Items zum Lesen fällig.')
                return

            self.logger.debug(f'Poll data for {sum(len(d) for d in todo.values())} DIDs from {len(todo)} devices')

            self._read_planned(todo)
        finally:
            self._poll_lock.release()
            # ausstehende DID-Log-Snapshots getaktet sichern
            self.did_log_writer.flush()

    def _read_planned(self, todo) -> None:
        """Read the planned DIDs device by device; keep the rest if the bus gets blocked."""
        pending = list(todo.items())
        for index, (dev_addr, dids) in enumerate(pending):
            client_entry = self.clients.get(dev_addr)
            if client_entry is None:
                addr_str = hex(dev_addr) if isinstance(dev_addr, int) else dev_addr
                self.logger.warning(f'Kein aktiver Client fuer Adresse {addr_str} gefunden!')
                continue

            self.logger.debug(f'Lese fuer {client_entry["name"]} ({len(dids)} DIDs)...')
            try:
                if not client_entry['client'].read_dids(dids, lambda: self.alive):
                    # Sperre (alle Geräte hängen am selben Bus) oder Stopp: Rest nachholen
                    self._deferred_reads = {addr: set(rest) for addr, rest in pending[index:]}
                    hold = client_entry['client'].bus_hold()
                    if hold:
                        self._log_bus_hold(hold)
                    break
            except Exception as exc:
                # ein defektes Gerät darf die übrigen nicht blockieren
                self.logger.error(f"Fehler beim Lesen von '{client_entry['name']}': {exc}")

    def _log_bus_hold(self, hold: str | None) -> None:
        """Meldet eine Sperre des Bus-Wächters einmal je Sperrphase."""
        if not self._bus_hold_logged:
            self._bus_hold_logged = True
            self.logger.warning(f'Abfrage pausiert, ein anderes Gerät programmiert am CAN-Bus: {hold}')

    def setup_scheduler(self) -> None:
        """Erstellt oder aktualisiert den SHNG-Scheduler für die Abfrageintervalle.

        Berechnet das kürzeste Lese-Intervall über alle konfigurierten Items und
        richtet einen passenden Scheduler-Task ein (Intervall = kürzester Zyklus / 2).

        Energie-Gesamtzaehler-Items sind keine Lese-Items (sie beziehen ihr
        Ergebnis aus den Quell-DIDs). Damit deren Werte dennoch periodisch
        aktualisiert werden, fliesst ihr Lesezyklus in die Berechnung des
        kürzesten Zyklus ein - auch dann, wenn sonst kein einziges Item mit
        Lesezyklus existiert.
        """
        cycles = [self.get_item_config(item).get('read_cycle', 0) for item in self.get_active_cyclic_items()]
        shortestcycle = min((c for c in cycles if c > 0), default=None)

        if self.energy_totalizer is not None and self._total_source_ecus:
            total_cycle = max(1, self.energy_total_read_cycle)
            shortestcycle = total_cycle if shortestcycle is None else min(shortestcycle, total_cycle)
            self.logger.info(f'Energie-Gesamtzaehler aktiv: Quell-DIDs werden alle {total_cycle} sec gelesen.')

        if shortestcycle is not None:
            workercycle = max(1, int(shortestcycle / 2))
            if self.scheduler_get('cyclic'):
                self.scheduler_remove('cyclic')
            self.scheduler_add('cyclic', self.poll_data, cycle=workercycle, prio=5, offset=0)
            self.logger.info(
                f'Added cyclic worker thread ({workercycle} sec cycle). Shortest item cycle: {shortestcycle} sec'
            )

    def build_read_plan(self) -> Dict[int, List[int]]:
        """Erstellt eine Liste von DIDs, die fuer jedes Gerat gelesen werden sollen.

        Aktualisiert als Seiteneffekt 'nexttime' der Items und das Initial-Flag,
        daher nur aus poll_data() (unter _poll_lock) aufrufen.

        Returns:
            Dict[int, List[int]]: Dictionary mit Geräteadressen als Schlüssel und
            Listen von eindeutigen DIDs als Werte.
        """
        to_reads = defaultdict(set)

        currenttime = self.shtime.now().timestamp()

        is_init = not self._initial_item_read_done
        items = self.get_active_init_items() if is_init else self.get_active_cyclic_items()

        if self.logger.isEnabledFor(10):
            self.logger.debug('build_read_plan: is_init=%s, items=%s', is_init, [item.property.path for item in items])

        self._plan_items(to_reads, items, currenttime, is_init)

        if is_init:
            self._initial_item_read_done = True

        # Energie-Gesamtzaehler: Quell-DIDs nachziehen, auch
        # wenn kein Item sie direkt mappt, damit die abgeleiteten Werte versorgt werden.
        if self.energy_totalizer is not None and self._total_source_ecus:
            self._extend_plan_with_totals(to_reads, currenttime, is_init)

        if self.logger.isEnabledFor(10):
            self.logger.debug(
                'Following DIDs scheduled for reading: %s', {ecu: list(dids) for ecu, dids in to_reads.items()}
            )

        return {ecu: list(dids) for ecu, dids in to_reads.items()}

    def _plan_items(self, to_reads, items, currenttime: float, is_init: bool) -> None:
        """Add the DIDs of the due items to *to_reads* and set their next read time."""
        for item in items:
            config = self.get_item_config(item)
            if not config:
                continue

            ecu = config.get('ecu')
            did = config.get('did')
            read_cycle = config.get('read_cycle', 0)

            # Überprüfung für nicht-initialen Lauf
            if not is_init and (config.get('nexttime', 0) > currenttime or read_cycle == 0):
                continue

            if ecu is not None and did is not None:
                config['nexttime'] = currenttime + read_cycle
                to_reads[ecu].add(did)

    def _extend_plan_with_totals(self, to_reads: Dict[int, set], currenttime: float, is_init: bool) -> None:
        """Ergaenszt den Leseplan um die Quell-DIDs der Energie-Gesamtzaehler.

        Fuer jede ECU, fuer die ein Gesamtzaehler-Item existiert, werden die
        von ihr unterstuetzten Quell-DIDs (Aggregate und ggf. Jahresmatrizen) bei Faelligkeit
        ergaenzt. Der Zyklus ist ueber 'energy_total_read_cycle' konfigurierbar.

        Args:
            to_reads: Von build_read_plan aufgebrautes Dict {ecu: set(dids)}.
            currenttime: Aktueller Zeitstempel (shtime.now().timestamp()).
            is_init: True beim initialen Leselauf.
        """
        source_dids = self.energy_totalizer.source_dids
        for ecu in self._total_source_ecus:
            supported = self.devices.get(ecu, {}).get('dids', {})
            needed = {did for did in source_dids if did in supported}
            if not needed:
                continue

            if is_init or self._total_nexttime.get(ecu, 0.0) <= currenttime:
                to_reads.setdefault(ecu, set()).update(needed)
                self._total_nexttime[ecu] = currenttime + max(1, self.energy_total_read_cycle)

    def poll_all_data(self, ecu: int | None = None) -> None:
        """Liest alle DIDs von allen oder einer spezifischen ECU."""
        if ecu is not None:
            entry = self.clients.get(ecu)
            target_ecus = [entry] if entry else []
        else:
            target_ecus = list(self.clients.values())

        for ecu_data in target_ecus:
            client = ecu_data.get('client')
            if client:
                try:
                    client.read_all_dids()
                except Exception as e:
                    self.logger.error(f"Fehler beim Pollen von ECU '{ecu_data.get('name')}': {e}")

    # =========================================================================
    # ITEM ABFRAGE-HELPERS
    # =========================================================================

    def get_non_active_items(self) -> list:
        return self.get_item_list('active', False)

    def get_active_items(self) -> list:
        return self.get_item_list('active', True)

    def get_active_cyclic_items(self) -> list:
        """Gibt alle aktiven Items zurueck, die fuer die zyklische Abfrage konfiguriert sind."""
        return [item for item in self.get_active_items() if self.get_item_config(item)['read_cycle'] > 0]

    def get_active_init_items(self) -> list:
        """Gibt alle aktiven Items zurueck, die bei Start initiert werden sollen."""
        return [item for item in self.get_active_items() if self.get_item_config(item)['read_init']]

    # =========================================================================
    # KONFIGURATION & DATEIEN
    # =========================================================================

    def load_datapoints(self, file_name: str, base_dir: Path) -> Dict[str, Any] | None:
        """Laedt eine Python-Datenpunktliste (DP-Liste) dynamisch als Modul ein.

        Args:
            file_name: Name der Py-Datei (z.B. 'E3_2050.py').
            base_dir: Basispfad, in dem sich die Datei befindet.

        Returns:
            Dict[str, Any] | None: Das dataIdentifiers-Dict oder None bei Fehlern.
        """
        file_path = base_dir / file_name
        if not file_path.exists():
            self.logger.warning(f"Datei '{file_path}' nicht gefunden")
            return None

        try:
            spec = importlib.util.spec_from_file_location(file_path.stem, file_path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        except Exception as exc:
            self.logger.error(f"Laden von '{file_name}' fehlgeschlagen: {exc}")
            return None

        if not hasattr(module, 'dataIdentifiers'):
            self.logger.warning(f"'dataIdentifiers' in '{file_name}' nicht gefunden")
            return None
        return module.dataIdentifiers

    def load_devices(self, json_file: str = DEFAULT_CONFIG_FILE) -> Dict[int, Dict[str, Any]]:
        """Liest die zentrale Geraetekonfiguration (JSON) und verknüpfte DP-Dateien.

        Args:
            json_file: Dateiname der Geraete-JSON (Standard: 'devices.json').

        Returns:
            Dict[int, Dict[str, Any]]: Aufbereitetes Woerterbuch (Schlüssel: Geräte-ID als int)
            mit Geraete-Informationen und DIDs.
        """
        json_path = self.config_data_path / json_file

        if not json_path.exists():
            self.logger.debug(f"Konfigurationsdatei '{json_file}' nicht gefunden.")
            return {}

        try:
            with open(json_path, 'r', encoding='utf-8') as fh:
                devices_data = json.load(fh)
        except (json.JSONDecodeError, OSError) as exc:
            self.logger.error(f"Konfigurationsdatei '{json_file}' konnte nicht geladen werden: {exc}")
            return {}

        if not isinstance(devices_data, dict):
            self.logger.error(f"Konfigurationsdatei '{json_file}' hat ein ungültiges Format.")
            return {}

        devices: Dict[int, Dict[str, Any]] = {}
        dp_cache: Dict[str, Dict[str, Any] | None] = {}  # jede DP-Datei nur einmal laden

        self.logger.info('--- Lade Gerätekonfiguration ---')
        for dev_id, dev_info in devices_data.items():
            if not isinstance(dev_info, dict):
                self.logger.warning(f"Ungültiger Eintrag für Gerät '{dev_id}'. Überspringe.")
                continue

            dp_file = dev_info.get('dpList')
            prop = dev_info.get('prop')
            tx = dev_info.get('tx')

            if not dp_file:
                self.logger.warning(f"Keine 'dpList' für Gerät '{dev_id}' definiert. Überspringe.")
                continue

            if dp_file not in dp_cache:
                dp_cache[dp_file] = self.load_datapoints(dp_file, self.config_data_path)
            dp_data = dp_cache[dp_file]
            if not dp_data:
                continue

            try:
                dev_key = int(dev_id, 16)
            except ValueError:
                self.logger.warning(f"Ungültige Geräte-ID '{dev_id}' in Konfiguration. Überspringe.")
                continue

            dids = dp_data.get('dids', {})
            devices[dev_key] = {
                'tx': tx,
                'prop': prop,
                'name': dp_data.get('name', prop),
                'dp_file': dp_file,
                'dp_path': str(self.config_data_path / dp_file),
                'dids': dids,
            }
            self.logger.info(f'  + {dev_id} ({prop}): {len(dids)} DIDs aus {dp_file}')
        self.logger.info('--------------------------------')
        return devices

    def load_config(self) -> Dict[int, Dict[str, Any]]:
        """Lädt die Geräteliste und protokolliert, ob Geräte konfiguriert sind."""
        devices = self.load_devices(DEFAULT_CONFIG_FILE)

        if not devices:
            self.logger.warning(
                'Es sind keine E3 Geräte konfiguriert. Nach dem Start von shNG wird automatisch ein Scan durchgeführt.'
            )
        else:
            self.logger.info(f'Es sind {len(devices)} E3 Geräte konfiguriert.')

        return devices

    # =========================================================================
    # GERÄTEVERBINDUNG & DATENHANDLER
    # =========================================================================

    def make_update_handler(self, dev_name: str, dev_addr: int) -> Callable[[int, str, Any], None]:
        """Erstellt eine Callback-Funktion fuer Open3E-Updates.

        Uses tuple mapping (dev_addr, did_id) for item lookup.
        """

        def handler(did_id: int, did_name: str, value: Any) -> None:
            # DID-Log schreiben
            self.did_log_writer.handle_did_update(did_id=did_id, value=value, ecu=dev_addr)

            # Item Update
            for item in self.get_items_for_mapping(mapping=(dev_addr, did_id)):
                sub_path = self.get_item_config(item).get('sub_path')

                if sub_path is not None and value is not None:
                    item_val = self._resolve_path(value, sub_path)
                else:
                    item_val = value

                if item_val is not None:
                    item(item_val, caller=self.get_fullname())

            # Abgeleitete Energie-Gesamtzaehler aktualisieren (DID-unabhaengig
            # von gemappten Items; der Totalizer braucht nur den dekodierten Wert).
            if self.energy_totalizer is not None:
                try:
                    totals = self.energy_totalizer.observe(did_id, dev_addr, value)
                    if totals:
                        self._publish_totals(dev_addr, totals)
                except Exception as exc:
                    self.logger.error(f'Energie-Gesamtzaehler DID {did_id} fehlgeschlagen: {exc}')

        return handler

    def connect_to_devices(self) -> None:
        """Instanziiert für jedes konfigurierte Gerät einen `Open3EClient` und verbindet ihn.

        Fügt die erfolgreich verbundenen Clients zum Dictionary `self.clients` hinzu.
        """
        for dev_key, dev_info in self.devices.items():
            dev_name = dev_info.get('name', dev_key)
            try:
                try:
                    tx_addr = int(dev_info['tx'], 16)
                except (ValueError, KeyError, TypeError):
                    self.logger.error(
                        f"Ungültige TX-Adresse '{dev_info.get('tx')}' für Gerät '{dev_name}'. Überspringe."
                    )
                    continue
                dp_file = dev_info['dp_file']
                dp_full_path = dev_info['dp_path']

                self.logger.info(f"Erstelle Client für Gerät '{dev_name}' (tx={hex(tx_addr)}, dp_file={dp_file})...")
                client = Open3EClient(bus=self.canport, devtype=dp_full_path, e3_address=tx_addr, logger=self.logger)
                client.add_callback(self.make_update_handler(dev_name, tx_addr))

                self.logger.debug('Verbinde...')
                client.connect()

                self.clients[tx_addr] = {'name': dev_name, 'client': client, 'info': dev_info}
                self.logger.info(f"Erfolgreich mit '{dev_name}' (Adresse {hex(tx_addr)}) verbunden.")

            except Exception as e:
                self.logger.error(f"Fehler beim Verbinden mit Gerät '{dev_name}': {e}")

    def disconnect_from_devices(self) -> None:
        """Trennt geordnet alle aktiven Open3E-Client-Verbindungen."""
        if not self.clients:
            self.logger.debug('Keine aktiven Verbindungen zum Trennen gefunden.')
            return

        for client_entry in self.clients.values():
            dev_name = client_entry['name']
            try:
                client_entry['client'].disconnect()
                self.logger.info(f"Verbindung zu Gerät '{dev_name}' getrennt.")
            except Exception as e:
                self.logger.error(f"Fehler beim Trennen von '{dev_name}': {e}")

        self.clients.clear()

    def interview_all_ecus(self) -> None:
        """Liest von jeder ECU die Bus-Identifikation (DID 256) und legt sie in devices[ecu]['info'] ab."""
        for ecu in self.devices:
            target_client = self._get_client(ecu)
            if target_client is None:
                self.logger.error(f"interview_all_ecus: Kein aktiver Client fuer Geraet '{ecu}' gefunden.")
                continue

            try:
                self.devices[ecu]['info'] = target_client.read_did(self.BUS_IDENTIFICATION_DID)
            except Exception as e:
                self.logger.error(f"Fehler beim Auslesen von ECU '{ecu}' (DID: {self.BUS_IDENTIFICATION_DID}): {e}")

    # =========================================================================
    # HILFSMETHODEN
    # =========================================================================

    def _get_client(self, ecu: Any) -> Open3EClient | None:
        """Gibt den Open3E-Client fuer eine ECU-Adresse oder einen Geratenamen zurueck."""
        if isinstance(ecu, int) and ecu in self.clients:
            return self.clients[ecu]['client']

        for entry in self.clients.values():
            if entry['name'] == ecu:
                return entry['client']

        return None

    def _resolve_did(self, raw_did) -> Tuple[int | None, str | int | None]:
        """Löst einen rohen DID-Wert in (did_int, sub_path) auf.

        Sub-Path kann str für den Key innerhalb des Dict sein oder int für die Position im Dict.

        Args:
            raw_did: Rohwert aus Item-Config (z.B. "318", "318.Actual" oder "318.0").

        Returns:
            Tuple aus DID-Integer und optionalem Sub-Pfad (str oder int). Bei Fehler (None, None).
        """
        if raw_did is None:
            return None, None

        did_str = str(raw_did).strip()
        did_part, raw_sub_path = did_str.split('.', 1) if '.' in did_str else (did_str, None)

        try:
            did_int = int(did_part)
        except (ValueError, TypeError):
            return None, None

        sub_path = None
        if raw_sub_path is not None:
            try:
                sub_path = int(raw_sub_path)
            except ValueError:
                sub_path = raw_sub_path

        return did_int, sub_path

    @staticmethod
    def _nth_value(data: Dict[Any, Any], idx: int) -> Any:
        """Liefert den Wert an Position ``idx`` eines Dicts, ohne eine Liste aufzubauen."""
        if idx < 0:
            return None
        return next(islice(data.values(), idx, None), None)

    def _resolve_path(self, data: Any, path: str | int) -> Any:
        """Greift auf Daten via Schlüssel/Eigenschaft, verschachtelten Pfad ('BusType.Text')
        oder numerischen Index (bei dict, list, tuple) zu.
        """
        if path is None or data is None:
            return data

        # Fall 1: Zugriff über Integer-Index (Positionsbasiert)
        if isinstance(path, int):
            return self._resolve_index(data, path)

        # Fall 2: Zugriff über String-Pfad (Schlüssel / Attribute)
        for key in str(path).split('.'):
            data = self._resolve_key(data, key)
            if data is None:
                return None

        return data

    def _resolve_index(self, data: Any, index: int) -> Any:
        """Return the element at position *index* of *data*, None if there is none."""
        if isinstance(data, dict):
            return self._nth_value(data, index)
        if isinstance(data, (list, tuple)):
            try:
                return data[index]
            except IndexError:
                return None
        return None

    def _resolve_key(self, data: Any, key: str) -> Any:
        """Return the element of *data* named *key* (one part of a path), None if there is none."""
        if isinstance(data, dict):
            # Key evtl. eine Zahl als String (z.B. "0") und nicht als Schlüssel vorhanden -> Position
            if key.isdigit() and key not in data:
                return self._nth_value(data, int(key))
            return data.get(key)
        if hasattr(data, key):
            return getattr(data, key)
        if isinstance(data, (list, tuple)) and key.isdigit():
            return self._resolve_index(data, int(key))
        return None

    @property
    def _update_active(self) -> bool:
        """Gibt zurück, ob aktuell ein zyklischer Poll-Lauf aktiv ist."""
        return self._poll_lock.locked()

    @property
    def scanner_version(self) -> str:
        """Version des genutzten Open3EScanner (für WebIF/Debugging)."""
        return Open3EScanner.SCANNER_VERSION

    @property
    def open3e_client_version(self) -> str:
        """Installierte Version der Open3E-Bibliothek (Client) (für WebIF/Debugging)."""
        return open3e_installed_version()

    @property
    def open3e_clientlib_version(self) -> str:
        """Version des Plugin-Wrappers client.py (Open3EClient.CLIENT_VERSION)."""
        return Open3EClient.CLIENT_VERSION

    # =========================================================================
    # SCANNER / ENTDECKUNG
    # =========================================================================

    def _get_scanner(self) -> Open3EScanner | None:
        """Hilfsmethode zur Wiederverwendung / Lazy-Instanziierung des Scanners."""
        if self.scanner is None:
            try:
                self.scanner = Open3EScanner(bus=self.canport, logger=self.logger)
            except Exception as ex:
                self.logger.error(f'Initialisierung des Open3EScanner fehlgeschlagen: {ex}', exc_info=True)
                return None
        return self.scanner

    def start_scan(self) -> str:
        """Startet den Gerätescan im Hintergrund, z. B. aus dem Webinterface."""
        if self._scan_lock.locked():
            return 'Es läuft bereits ein Gerätescan.'
        threading.Thread(target=self.depict_system, name=f'{self.get_fullname()}-scan', daemon=True).start()
        return 'Gerätescan im Hintergrund gestartet.'

    def depict_system(self, config_dir: Path | None = None) -> None:
        """Scannt den CAN-Bus nach ECUs und DIDs und lädt danach die Konfiguration neu.

        Das Plugin wird für die Dauer des Scans gestoppt und danach wieder gestartet.

        Args:
            config_dir: Zielverzeichnis für die erzeugten Konfigurationsdateien
                (Standard: das Plugin-Datenverzeichnis).
        """
        if not config_dir:
            config_dir = self.config_data_path

        if not self._scan_lock.acquire(blocking=False):
            self.logger.info('Es läuft bereits ein Gerätescan.')
            return
        try:
            self._depict_system(config_dir)
        finally:
            self._scan_lock.release()

    def _depict_system(self, config_dir: Path) -> None:
        scanner = self._get_scanner()
        if not scanner:
            return

        self._scan_attempts += 1
        self.logger.info('Scan von angeschlossenen ECUs und deren DIDs gestartet.')
        self.logger.warning(f'Plugin {self.get_fullname()} will be stopped for Scan and resumed afterwards.')
        self.stop()
        own_stop = self._stop_count

        try:
            scanner.depict_system(config_dir)
        except client_module.BusGuardBlocked as ex:
            self.logger.warning(f'Scan abgebrochen, ein anderes Gerät programmiert am CAN-Bus: {ex}')
        except Exception as ex:
            self.logger.error(f'Fehler beim Scan: {ex}', exc_info=True)
        else:
            # lade die config files neu
            self.devices = self.load_config()
            if self.devices:
                self._scan_attempts = 0

            # prüfe die non-active Items, ob diese nun bedient werden
            self.check_non_active_items()

        finally:
            self.logger.info('Scan abgeschlossen.')
            # ein Stopp von außen während des Scans (z. B. Beenden von shNG) hat Vorrang
            if self._stop_count == own_stop:
                self.logger.warning(f'Plugin {self.get_fullname()} will be resumed.')
                self.run()

    # =========================================================================
    # ÖFFENTLICHE FUNKTIONEN
    # =========================================================================

    def _scan_with_pause(self, action: Callable[[], Any], label: str) -> Any:
        """Führt einen blockierenden Scan aus, während lebende Clients ruhen.

        Ein paralleler Scan auf denselben CAN-Adressen wie aktive Open3E-Clients
        würde deren UDS-Verkehr stören. Deshalb werden laufende Verbindungen für
        die Dauer des Scans getrennt und danach wieder aufgebaut.

        Args:
            action: Nullarg-Callable, das den Scan durchführt und das Ergebnis
                zurückgibt.
            label: Beschreibung für Logmeldungen.

        Returns:
            Das Ergebnis von ``action``.
        """
        scanner = self._get_scanner()
        if scanner is None:
            return None

        running = self.alive and bool(self.clients)
        if running:
            self.logger.warning(f'{label}: Trenne aktive Verbindungen für die Dauer des Scans.')
            self.stop()

        try:
            return action(scanner)
        except Exception as ex:
            self.logger.error(f'{label}: Scan fehlgeschlagen: {ex}', exc_info=True)
            return None
        finally:
            if running:
                self.logger.warning(f'{label}: Verbindungen werden wieder aufgebaut.')
                self.run()

    def scan_ecus(self, start_cob: int = DEFAULT_COB, last_cob: int = 0x6EF) -> List[Dict[str, Any]]:
        """Plugin-Funktion: Scannt den CAN-Bus nach ECUs und gibt sie als Liste zurück.

        Args:
            start_cob: Erste zu prüfende CAN-Transmitadresse.
            last_cob: Letzte zu prüfende CAN-Transmitadresse.

        Returns:
            List[Dict[str, Any]]: Ein ``{'tx': hex, 'prop': name}`` pro gefundener ECU,
            oder eine leere Liste bei Fehlern/keinen Funden.
        """
        self.logger.info(f'scan_ecus: Suche ECUs im Bereich {hex(start_cob)}..{hex(last_cob)}')

        def _do(scanner: Open3EScanner) -> List[Dict[str, Any]]:
            ecus = scanner.discover_ecus(start_cob, last_cob)
            result = [{'tx': hex(e.tx), 'prop': e.devprop} for e in ecus]
            self.logger.info(f'scan_ecus: {len(result)} ECUs gefunden.')
            return result

        return self._scan_with_pause(_do, 'scan_ecus') or []

    def scan_did_on_ecu(
        self, ecu: int = DEFAULT_COB, start_did: int = BUS_IDENTIFICATION_DID, last_did: int = 4000
    ) -> Dict[int, Dict[str, Any]]:
        """Plugin-Funktion: Scannt einen DID-Bereich einer ECU und gibt ein Dict zurück.

        Args:
            ecu: CAN-Transmitadresse der zu scannenden ECU.
            start_did: Erste zu prüfende DID.
            last_did: Letzte zu prüfende DID.

        Returns:
            Dict[int, Dict[str, Any]]: ``{did: {'length': int, 'raw': hexstr}}`` pro
            gefundener DID, oder ein leeres Dict bei Fehlern/keinen Funden.
        """
        self.logger.info(f'scan_did_on_ecu: Suche DIDs {start_did}..{last_did} auf ECU {hex(ecu)}')

        def _do(scanner: Open3EScanner) -> Dict[int, Dict[str, Any]]:
            found = scanner.scan_dids(ecu, start_did, last_did)
            result = {did: {'length': dlen, 'raw': data.hex()} for did, dlen, data in found}
            self.logger.info(f'scan_did_on_ecu: {len(result)} DIDs auf {hex(ecu)} gefunden.')
            return result

        return self._scan_with_pause(_do, 'scan_did_on_ecu') or {}

    def read_did_at_ecu(self, ecu: Any, raw_did: Any):
        """Liest eine einzelne DID synchron von einer angegebenen ECU."""
        target_client = self._get_client(ecu)
        if target_client is None:
            self.logger.error(f"read_did_at_ecu: Kein aktiver Client fuer Geraet '{ecu}' gefunden.")
            return None

        did, _ = self._resolve_did(raw_did)
        if did is None:
            self.logger.error(f"read_did_at_ecu: Ungültige DID '{raw_did}'.")
            return None

        try:
            return target_client.read_did(did)
        except Exception as e:
            self.logger.error(f"Fehler beim Auslesen von ECU '{ecu}' (DID: {did}): {e}")
            return None

    def install_open3e(self) -> str:
        """Löst die Installation von open3e in einem Hintergrund-Thread an.

        open3e lässt sich nicht über die shNG-Sammelinstallation beziehen, daher
        installiert das Plugin es bei Bedarf selbst von GitHub. Die blockierende
        pip-Installation läuft in einem Worker-Thread; nach Erfolg verbindet sich
        das Plugin über einen Scheduler-Lauf neu (kein shNG-Neustart nötig).

        Returns:
            str: Statusmeldung (trift sofort ein, da nicht blockierend).
        """
        if open3e_available():
            return 'open3e ist bereits installiert.'

        if not self._install_lock.acquire(blocking=False):
            return 'Die Installation von open3e läuft bereits.'

        def _worker() -> None:
            try:
                if install_open3e_blocking():
                    self.logger.info('open3e installiert; Plugin verbindet sich jetzt neu.')
                    self.scheduler_add(
                        name=f'{self.get_fullname()}: open3e_installed_run',
                        obj=self.run,
                        next=self.shtime.now() + datetime.timedelta(seconds=1),
                    )
                else:
                    self.logger.error('Installation von open3e fehlgeschlagen. Details in der pip-Ausgabe im Log.')
            except Exception as ex:
                self.logger.error(f'Fehler bei der open3e-Installation: {ex}', exc_info=True)
            finally:
                self._install_lock.release()

        try:
            threading.Thread(target=_worker, name=f'{self.get_fullname()}-install-open3e', daemon=True).start()
        except Exception as ex:
            self._install_lock.release()
            self.logger.error(f'Installations-Thread konnte nicht gestartet werden: {ex}')
            return f'Fehler: {ex}'

        return 'Installation von open3e wurde im Hintergrund gestartet.'

    def get_open3e_status(self, check_remote: bool = False) -> Dict[str, Any]:
        """Liefert den open3e-Installationsstatus für das Webinterface.

        Args:
            check_remote: True ermittelt die vorgesehene Version neu
                (Netzwerkzugriff, blockierend) und aktualisiert den Cache.
                False nutzt den vom Update-Check gepflegten Cache.

        Returns:
            Dict mit missing/installiert/verfügbar/update_available/restart_required.
        """
        installed = open3e_installed_version()
        if check_remote:
            self._open3e_available_version = open3e_available_version()
        available = self._open3e_available_version

        return {
            'missing': not open3e_available(),
            'installed': installed,
            'available': available,
            'update_available': open3e_update_available(installed, available),
            'restart_required': open3e_restart_required(),
        }

    def update_open3e(self) -> str:
        """Aktualisiert open3e im Hintergrund-Thread auf die verfügbare Version.

        Nach erfolgreichem pip-Update wird open3e im laufenden Prozess neu
        geladen (``reload_open3e``). Schlägt der Reload fehl, ist ein Neustart
        von SmartHomeNG erforderlich, damit die neue Version aktiv wird
        (siehe ``restart_required``).

        Returns:
            str: Statusmeldung (trift sofort ein, da nicht blockierend).
        """
        if not open3e_available():
            return 'open3e ist nicht installiert - bitte zuerst installieren.'

        if not self._install_lock.acquire(blocking=False):
            return 'Es läuft bereits eine open3e-Installation/-Aktualisierung.'

        def _worker() -> None:
            try:
                ok, msg = update_open3e_blocking()
                if ok:
                    self.logger.info('open3e aktualisiert. (pip: %s)', msg[-300:])
                    reload_ok, reload_msg = reload_open3e()
                    self.logger.info(reload_msg)
                    if not reload_ok:
                        self.logger.warning(
                            'open3e-Reload fehlgeschlagen; SmartHomeNG neu starten, '
                            'damit die neue Version aktiv wird. (siehe restart_required)'
                        )
                else:
                    self.logger.error('Aktualisierung von open3e fehlgeschlagen: %s', msg)
            except Exception as ex:
                self.logger.error(f'Fehler bei der open3e-Aktualisierung: {ex}', exc_info=True)
            finally:
                self._install_lock.release()

        try:
            threading.Thread(target=_worker, name=f'{self.get_fullname()}-update-open3e', daemon=True).start()
        except Exception as ex:
            self._install_lock.release()
            self.logger.error(f'Aktualisierungs-Thread konnte nicht gestartet werden: {ex}')
            return f'Fehler: {ex}'

        return 'Aktualisierung von open3e wurde im Hintergrund gestartet.'

    def update_and_rescan(self) -> str:
        """Aktualisiert open3e, lädt es neu, startet das Plugin neu und scannt die Geräte.

        Lässt sich nur anstoßen, wenn tatsächlich eine neuere open3e-Version
        vorgesehen ist (``OPEN3E_VERSION``). Läuft komplett im Hintergrund-Thread; der
        Aufrufer (WebIF) erhält sofort eine Statusmeldung.

        Ablauf:
            1. pip-Update auf die verfügbare Version (blockierend im Thread).
            2. open3e im laufenden Prozess neu laden.
            3. ``depict_system()``: stoppt das Plugin, scannt den CAN-Bus,
               lädt die Konfiguration neu und startet das Plugin wieder.

        Returns:
            str: Statusmeldung (trifft sofort ein, da nicht blockierend).
        """
        if not open3e_available():
            return 'open3e ist nicht installiert - bitte zuerst installieren.'

        installed = open3e_installed_version()
        available = open3e_available_version()
        if not open3e_update_available(installed, available):
            return f'Keine neuere open3e-Version verfügbar (installiert: {installed}).'

        if not self._install_lock.acquire(blocking=False):
            return 'Es läuft bereits eine open3e-Installation/-Aktualisierung.'

        def _worker() -> None:
            try:
                ok, msg = update_open3e_blocking()
                if not ok:
                    self.logger.error(f'open3e-Update fehlgeschlagen: {msg[-300:]}')
                    return

                self.logger.info(f'open3e aktualisiert ({installed} -> {available}).')
                reload_ok, reload_msg = reload_open3e()
                self.logger.info(reload_msg)
                if not reload_ok:
                    self.logger.warning(
                        'open3e-Reload fehlgeschlagen; SmartHomeNG neu starten, '
                        'damit die neue Version vollständig aktiv wird.'
                    )

                # Scanner/Lifecycle an neue Version anpassen
                self.scanner = None
                self._open3e_available_version = available
                self._open3e_update_available = False

                # stoppt das Plugin, scannt und startet es wieder
                self.depict_system()
            except Exception as ex:
                self.logger.error(f'Fehler bei open3e-Update + Scan: {ex}', exc_info=True)
            finally:
                self._install_lock.release()

        try:
            threading.Thread(target=_worker, name=f'{self.get_fullname()}-update-rescan', daemon=True).start()
        except Exception as ex:
            self._install_lock.release()
            self.logger.error(f'Update+Scan-Thread konnte nicht gestartet werden: {ex}')
            return f'Fehler: {ex}'

        return f'open3e-Update ({installed} -> {available}) mit Neustart und Gerätescan gestartet.'
