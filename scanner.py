from __future__ import annotations

import binascii
import importlib.util
import json
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Tuple

from . import client as client_module

# CAN/UDS-Stack. Fehlt eine Komponente, soll nicht der Import des ganzen
# Plugins scheitern, sondern nur der Scan mit einer klaren Meldung.
HAS_CAN_STACK = False
HAS_OPEN3E = False
_CAN_STACK_ERROR = ''


def _load_stack() -> None:
    """Importiert CAN/UDS-Stack und open3e, soweit noch nicht geschehen.

    Laeuft beim Import und erneut vor jedem Scan, damit ein nachtraeglich
    installiertes open3e ohne Neustart von SmartHomeNG nutzbar ist.
    """
    global HAS_CAN_STACK, HAS_OPEN3E, _CAN_STACK_ERROR
    global udsoncan, can, isotp, open3e, SocketcanBus, UdsClient, PythonIsoTpConnection, ReadDataByIdentifier

    if not HAS_CAN_STACK:
        try:
            import udsoncan

            # WORKAROUND: Blockade von SmartHomeNG durch udsoncan.setup_logging verhindern
            udsoncan.setup_logging = lambda *args, **kwargs: None
            import can
            import isotp
            from can.interfaces.socketcan import SocketcanBus
            from udsoncan.client import Client as UdsClient
            from udsoncan.connections import PythonIsoTpConnection
            from udsoncan.services import ReadDataByIdentifier

            HAS_CAN_STACK = True
        except Exception as exc:  # ImportError, aber auch Plattformfehler (z.B. kein SocketCAN)
            _CAN_STACK_ERROR = repr(exc)

    if not HAS_OPEN3E:
        try:
            import open3e.Open3Edatapoints
            import open3e.Open3Eenums

            HAS_OPEN3E = True
        except Exception:
            HAS_OPEN3E = False


_load_stack()

DEFAULT_STARTCOB = 0x680
DEFAULT_LASTCOB = 0x6EF
DEFAULT_STARTDID = 256
DEFAULT_LASTDID = 4000
DEFAULT_MAX_WORKERS = 32
DEFAULT_DELAY_MS = 20

CAN_BITRATE = 250000  # wird von SocketCAN ignoriert; Bitrate setzt das Betriebssystem
ISOTP_PARAMS: dict = {}  # optionale ISO-TP-Parameter (Standardwerte der Bibliothek)
PROBE_P2_TIMEOUT: float | None = None  # None = udsoncan-Standard
SCAN_P2_TIMEOUT: float = 3.0
MAX_CONSECUTIVE_TIMEOUTS = 25  # danach wird der DID-Scan einer ECU abgebrochen (0 = nie)
PROGRESS_LOG_EVERY = 500  # Fortschrittsmeldung alle n DIDs


@dataclass
class EcuInfo:
    tx: int
    devprop: str


class SharedCanContext:
    """One shared SocketcanBus + can.Notifier for all probed/scanned addresses.

    Kann als Context-Manager verwendet werden (``with SharedCanContext('can0') as ctx``).
    """

    def __init__(self, channel: str):
        """Initialize shared CAN context with SocketcanBus and Notifier.

        Args:
            channel: CAN interface name (e.g., 'can0').
        """
        self.channel = channel
        self.bus = SocketcanBus(channel=channel, bitrate=CAN_BITRATE)
        try:
            self.notifier = can.Notifier(self.bus, listeners=[], timeout=1.0)
        except Exception:
            self.bus.shutdown()  # Bus nicht offen lassen, wenn der Notifier scheitert
            raise

    def __enter__(self) -> 'SharedCanContext':
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def open_stack(self, ecutx: int, ecurx: int) -> isotp.NotifierBasedCanStack:
        """Create an ISOTP stack for communication with an ECU.

        Args:
            ecutx: ECU transmission CAN ID.
            ecurx: ECU reception CAN ID.

        Returns:
            isotp.NotifierBasedCanStack: Configured ISOTP stack.
        """
        tp_addr = isotp.Address(isotp.AddressingMode.Normal_11bits, txid=ecutx, rxid=ecurx)
        return isotp.NotifierBasedCanStack(
            bus=self.bus, notifier=self.notifier, address=tp_addr, params=dict(ISOTP_PARAMS)
        )

    def close(self) -> None:
        """Stop the notifier and shutdown the CAN bus (Bus wird auch bei Notifier-Fehlern geschlossen)."""
        try:
            self.notifier.stop()
        finally:
            self.bus.shutdown()


def make_client_config(p2_timeout: float | None = None) -> dict:
    """Create a udsoncan client configuration dictionary.

    Args:
        p2_timeout: Optional P2 timeout override in seconds.

    Returns:
        dict: Client configuration dictionary.
    """
    config = dict(udsoncan.configs.default_client_config)
    if p2_timeout is not None:
        config['p2_timeout'] = p2_timeout
    return config


class Open3EScanner:
    """Spezialisierte Klasse zum Abscannen des CAN-Busses nach verfügbaren ECUs und DIDs."""

    SCANNER_VERSION = '0.2.1'

    #: number in brackets of a line 'name (number)'; the name is what precedes it
    _ENUM_NUMBER = re.compile(r'\(\s*(?P<num>\d+)\s*\)')

    def __init__(self, bus: str = 'can0', logger: logging.Logger | None = None, write_simul_file: bool = True) -> None:
        """Initialize the Open3E scanner.

        Args:
            bus: CAN interface name (default: 'can0').
            logger: Optional logger instance.
            write_simul_file: Whether to write simulation data files (default: True).
        """
        self.bus_name: str = bus
        self.logger: logging.Logger = logger or logging.getLogger('scanner')
        self.logger.debug('Open3EScanner initialisiert')

        self.write_simul_file: bool = write_simul_file

    # ~~~~~~~~~~~~~~~~~~~~~~ utils ~~~~~~~~~~~~~~~~~~~~~~

    def read_didenums(self, path: Path) -> dict:
        """Read DID enumerations from a text file.

        Parses a file with format 'Name(ID)' lines and returns a dictionary
        mapping numeric IDs to names.

        Args:
            path: Path to the DidEnums.txt file.

        Returns:
            dict: Mapping of DID numbers to descriptive names.
        """
        self.logger.info('read DID enums ...')
        try:
            lines = Path(path).read_text(encoding='utf-8').splitlines()
        except Exception as ex:
            self.logger.warning('could not read DID enums file %s: %s', path, ex)
            lines = []

        dicenums = {}
        for line in lines:
            text = line.strip()
            m = self._ENUM_NUMBER.search(text)
            name = text[: m.start()].rstrip() if m else ''
            if name:
                dicenums[int(m.group('num'))] = name
        self.logger.info('%d DIDs listed.', len(dicenums))
        return dicenums

    def get_variants_dict(self, o3e_path: Path) -> dict:
        """Load codec variants from Open3EdatapointsVariants.py if present.

        Args:
            o3e_path: Path to the open3e package directory.

        Returns:
            dict: Dictionary of DID variants or empty dict if file not found.
        """
        module_name = 'Open3EdatapointsVariants'
        source = Path(o3e_path, f'{module_name}.py')
        if not source.is_file():
            self.logger.info('no codec variants - %s.py not found', module_name)
            return {}
        try:
            spec = importlib.util.spec_from_file_location(module_name, source)
            variants_temp = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(variants_temp)
            return variants_temp.dataIdentifiers['dids']
        except Exception as e:
            self.logger.error('ERROR getting DID variants: %s', e)
            return {}

    def prop_str(self, iprop: int, e3_devices: dict) -> str:
        """Resolve device property ID to a human-readable name.

        Args:
            iprop: Device property ID (integer).
            e3_devices: Dictionary mapping property IDs to device names.

        Returns:
            str: Device name or 'Unknown Device (iprop)' if not found.
        """
        return e3_devices.get(iprop, f'Unknown Device ({iprop})')

    @staticmethod
    def did_info(did: int, data_identifiers: dict, did_enums: dict) -> Tuple[int, str]:
        """Get the expected length and identifier string for a DID.

        Args:
            did: Data Identifier to look up.
            data_identifiers: Dictionary of known DIDs from Open3E.
            did_enums: Dictionary of DID enum names.

        Returns:
            Tuple[int, str]: (expected_length, identifier_string).
        """
        if did in data_identifiers:
            attrs = vars(data_identifiers[did])
            return (attrs['string_len'], attrs['id'])
        if did in did_enums:
            return (0, did_enums[did])
        return (0, 'Unknown')

    @staticmethod
    def shex(nbr: int) -> str:
        """Convert an integer to a 3-digit lowercase hex string.

        Args:
            nbr: Integer to convert.

        Returns:
            str: Zero-padded 3-character hex string (e.g., '680').
        """
        return format(nbr, '03x')

    # ~~~~~~~~~~~~~~~~~~~~~~ file writers ~~~~~~~~~~~~~~~~~~~~~~

    @staticmethod
    def _atomic_write(path: Path, text: str) -> None:
        """Schreibt eine Datei atomar (erst .tmp, dann Austausch).

        Ein Abbruch mitten im Schreiben hinterlässt so nie eine halbe Datei,
        und eine vorhandene gültige Datei bleibt bis zuletzt erhalten.
        """
        tmp = path.with_name(path.name + '.tmp')
        try:
            tmp.write_text(text, encoding='utf-8')
            os.replace(tmp, path)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise

    def write_devices_json(self, ecus: list, config_dir: Path) -> bool:
        """Write discovered ECUs to a JSON configuration file.

        Args:
            ecus: List of EcuInfo objects to write.
            config_dir: Directory where devices.json will be written.

        Returns:
            bool: True bei Erfolg.
        """
        json_path = config_dir / 'devices.json'

        self.logger.info('[SCANNER] write %s ...', json_path)
        result_dict = {}

        for ecu in sorted(ecus, key=lambda e: e.tx):
            scob = hex(ecu.tx)
            sdplist = 'Open3Edatapoints_' + self.shex(ecu.tx) + '.py'
            result_dict[scob] = {'tx': scob, 'dpList': sdplist, 'prop': ecu.devprop}

        try:
            self._atomic_write(json_path, json.dumps(result_dict, indent=2))
        except Exception as exc:
            self.logger.error('[SCANNER] Schreiben der devices.json fehlgeschlagen: %s', exc)
            return False

        self.logger.info('[SCANNER] devices.json geschrieben mit %d Geräten', len(result_dict))
        return True

    def write_simul_datafile(self, lstdids: list, cobid: int, devprop: str, config_dir: Path) -> bool:
        """Write simulation data file for debugging/replay purposes.

        Args:
            lstdids: List of (did, dlen, data) tuples.
            cobid: CAN ID of the ECU.
            devprop: Device property string.
            config_dir: Directory where the file will be written.

        Returns:
            bool: True bei Erfolg.
        """
        filename = config_dir / ('virtdata_' + self.shex(cobid) + '.txt')

        self.logger.info('[SCANNER] write simulation data file %s ...', filename)

        lines = [f'# {hex(cobid)}:{devprop}']
        lines += [f'{did} {binascii.hexlify(data).decode("utf-8")}' for did, _dlen, data in lstdids]

        try:
            self._atomic_write(filename, '\n'.join(lines) + '\n')
        except Exception as exc:
            self.logger.error('[SCANNER] Schreiben der Simulationsdatei %s fehlgeschlagen: %s', filename, exc)
            return False

        self.logger.info('[SCANNER] writing simulation file done.')
        return True

    def write_datapoints_file(
        self,
        lstdids: list,
        cobid: int,
        devprop: str,
        dicvariants: dict,
        data_identifiers: dict,
        did_enums: dict,
        config_dir: Path,
    ) -> bool:
        """Write Python datapoints file for the discovered DIDs.

        Args:
            lstdids: List of (did, dlen, data) tuples.
            cobid: CAN ID of the ECU.
            devprop: Device property string.
            dicvariants: Dictionary of codec variants.
            data_identifiers: Dictionary of known DIDs.
            did_enums: Dictionary of DID enum names.
            config_dir: Directory where the file will be written.

        Returns:
            bool: True bei Erfolg.
        """
        filename = config_dir / ('Open3Edatapoints_' + self.shex(cobid) + '.py')

        self.logger.info('[SCANNER] write datapoints file %s ...', filename)

        # json.dumps maskiert Anführungszeichen/Sonderzeichen sicher für das erzeugte Python-Literal
        lines = [
            'from open3e.Open3Ecodecs import *',
            '',
            'dataIdentifiers = {',
            f'    "name": {json.dumps(str(devprop), ensure_ascii=False)},',
            '    "dids" :',
            '    {',
        ]
        for did, dlen, _data in lstdids:
            genlen, idstr = self.did_info(did, data_identifiers, did_enums)
            if dlen == genlen:
                codec = 'None'
            elif varitem := dicvariants.get(did, {}).get(dlen):
                codec = varitem.getCodecString()
            else:
                codec = f'RawCodec({dlen}, {json.dumps(idstr, ensure_ascii=False)})'
            lines.append(f'        {did} : {codec},')
        lines += ['    }', '}', '']

        try:
            self._atomic_write(filename, '\n'.join(lines))
        except Exception as exc:
            self.logger.error('[SCANNER] Schreiben der Datenpunktdatei %s fehlgeschlagen: %s', filename, exc)
            return False

        self.logger.info('[SCANNER] writing datapoints file done.')
        return True

    # ~~~~~~~~~~~~~~~~~~~~~~ scan workers ~~~~~~~~~~~~~~~~~~~~~~

    def _connection(self, shared: SharedCanContext, tx: int, rx: int):
        """UDS-Verbindung zu einer ECU, ab open3e 0.8.0 mit dessen Bus-Wächter.

        Der Wächter wirft ``BusGuardBlocked``, solange ein anderes Gerät programmiert;
        der Scan bricht dann ab, ohne die Konfiguration zu ändern.
        """
        stack = shared.open_stack(tx, rx)
        try:
            from open3e.Open3EbusGuard import GuardedIsoTpConnection, get_guard
        except ImportError:
            return PythonIsoTpConnection(stack)
        return GuardedIsoTpConnection(stack, get_guard(self.bus_name), rx, txid=tx)

    def probe_ecu(self, shared: SharedCanContext, tx: int, e3_devices: dict) -> EcuInfo | None:
        """Probe one ECU address for DID 256 (BusIdentification) via SocketCAN.

        Args:
            shared: Shared CAN context for SocketCAN communication.
            tx: Transmission CAN ID of the ECU being probed.
            e3_devices: Dictionary containing device property mappings.

        Returns:
            EcuInfo | None: An EcuInfo object containing the ECU transmission ID
            and resolved device property if it responds successfully; otherwise, None.
        """
        rx, t0 = tx + 0x10, time.monotonic()
        try:
            conn = self._connection(shared, tx, rx)
            with UdsClient(conn, config=make_client_config(PROBE_P2_TIMEOUT)) as client:
                try:
                    response = client.send_request(udsoncan.Request(service=ReadDataByIdentifier, data=b'\x01\x00'))
                except udsoncan.exceptions.TimeoutException:
                    self.logger.debug('[SCANNER] probe %s: no response (%.3fs)', hex(tx), time.monotonic() - t0)
                    return None
                except udsoncan.exceptions.NegativeResponseException as ex:
                    self.logger.debug(
                        '[SCANNER] probe %s: negative response %s (%.3fs)',
                        hex(tx),
                        getattr(ex.response, 'code', 'unknown'),
                        time.monotonic() - t0,
                    )
                    return None

            if not response.positive:
                self.logger.debug('[SCANNER] probe %s: negative response %s', hex(tx), response.code)
                return None

            try:
                iprop = response.data[4]
            except IndexError:
                self.logger.warning(
                    '[SCANNER] probe %s: malformed positive response (too short): %r', hex(tx), response.data
                )
                return None

            devprop = self.prop_str(iprop, e3_devices)
            self.logger.info('[SCANNER] ECU found: %s : %s (%.3fs)', hex(tx), devprop, time.monotonic() - t0)
            return EcuInfo(tx=tx, devprop=devprop)
        except client_module.BusGuardBlocked:
            raise
        except Exception as e:
            self.logger.warning('[SCANNER] probe %s failed: %s', hex(tx), e)
            return None

    def scan_ecu_dids(
        self,
        shared: SharedCanContext,
        tx: int,
        startdid: int,
        lastdid: int,
        delay_ms: int = 0,
        max_consecutive_timeouts: int = MAX_CONSECUTIVE_TIMEOUTS,
    ) -> List[Tuple[int, int, bytes]]:
        """Scan DIDs startdid..lastdid on one ECU via SocketCAN.

        Antwortet eine ECU während des Scans nicht mehr (z.B. vom Bus getrennt),
        würde der Scan sonst bis zu (lastdid-startdid+1) x p2_timeout dauern.
        Daher wird nach ``max_consecutive_timeouts`` Timeouts in Folge abgebrochen.

        Args:
            shared: Shared CAN context for SocketCAN communication.
            tx: Transmission CAN ID of the ECU being scanned.
            startdid: Starting Data Identifier (DID).
            lastdid: Ending Data Identifier (DID).
            delay_ms: Optional pacing pause in milliseconds between requests.
            max_consecutive_timeouts: Abbruch nach so vielen Timeouts in Folge (0 = nie abbrechen).

        Returns:
            List[Tuple[int, int, bytes]]: A list of tuples containing found (did, dlen, data).
        """
        rx, lstfounds = tx + 0x10, []
        total = lastdid - startdid + 1
        consecutive_timeouts = 0
        try:
            conn = self._connection(shared, tx, rx)
            with UdsClient(conn, config=make_client_config(p2_timeout=SCAN_P2_TIMEOUT)) as client:
                for did in range(startdid, lastdid + 1):
                    t0 = time.monotonic()
                    timed_out = self._probe_did(client, tx, did, lstfounds, t0)
                    if timed_out is not None:
                        consecutive_timeouts = consecutive_timeouts + 1 if timed_out else 0
                    if timed_out and self._too_many_timeouts(
                        tx, did, consecutive_timeouts, max_consecutive_timeouts, len(lstfounds)
                    ):
                        break

                    self._log_scan_progress(tx, did - startdid + 1, total, len(lstfounds))

                    if delay_ms > 0:
                        time.sleep(delay_ms / 1000.0)
        except client_module.BusGuardBlocked:
            raise
        except Exception as e:
            self.logger.error('[SCANNER] ECU %s: scan setup failed: %s', hex(tx), e)
            return []

        self.logger.info('[SCANNER] %d DIDs found on %s.', len(lstfounds), hex(tx))
        return lstfounds

    def _log_scan_progress(self, tx: int, done: int, total: int, found: int) -> None:
        """Log the progress of a scan every PROGRESS_LOG_EVERY DIDs, not at the end."""
        if done % PROGRESS_LOG_EVERY == 0 and done < total:
            self.logger.info('[SCANNER] ECU %s: %d/%d DIDs geprüft, %d gefunden.', hex(tx), done, total, found)

    def _too_many_timeouts(self, tx: int, did: int, in_a_row: int, limit: int, found: int) -> bool:
        """Log a timeout; True if the scan of the ECU is to be aborted."""
        self.logger.debug('[SCANNER] DID %s/%d: timeout (%d in a row)', hex(tx), did, in_a_row)
        if not limit or in_a_row < limit:
            return False
        self.logger.warning(
            '[SCANNER] ECU %s: %d Timeouts in Folge bei DID %d - Scan abgebrochen (%d DIDs bisher gefunden).',
            hex(tx),
            in_a_row,
            did,
            found,
        )
        return True

    def _probe_did(self, client: Any, tx: int, did: int, found: List[Tuple[int, int, bytes]], t0: float) -> bool | None:
        """
        Request one DID and append it to *found* if the ECU has it.

        :return: True on a timeout, False if the ECU answered, None on another error
        """
        try:
            response = client.send_request(
                udsoncan.Request(service=ReadDataByIdentifier, data=did.to_bytes(2, byteorder='big'))
            )
            if response.positive:
                self._add_found(tx, did, response, found, t0)
        except udsoncan.exceptions.NegativeResponseException:
            self.logger.debug('[SCANNER] DID %s/%d: not present (%.3fs)', hex(tx), did, time.monotonic() - t0)
        except udsoncan.exceptions.TimeoutException:
            return True
        except client_module.BusGuardBlocked:
            raise
        except Exception as e:
            self.logger.warning('[SCANNER] DID %s/%d: error %s', hex(tx), did, e)
            return None
        return False

    def _add_found(self, tx: int, did: int, response: Any, found: List[Tuple[int, int, bytes]], t0: float) -> None:
        """Append the data of a positive response to *found*, if there is any."""
        dlen = len(response) - 3
        if dlen > 0:
            found.append((did, dlen, response.data[2:]))
            self.logger.debug('[SCANNER] DID %s/%d: found len=%d (%.3fs)', hex(tx), did, dlen, time.monotonic() - t0)
        else:
            self.logger.debug(
                '[SCANNER] DID %s/%d: empty positive response, treated as not present (%.3fs)',
                hex(tx),
                did,
                time.monotonic() - t0,
            )

    # ~~~~~~~~~~~~~~~~~~~~~~ orchestration ~~~~~~~~~~~~~~~~~~~~~~

    def run_discovery(
        self, startcob: int, lastcob: int, shared: SharedCanContext, workers: int, e3_devices: dict
    ) -> List[EcuInfo]:
        """Run discovery to scan a range of CAN IDs for active ECUs via SocketCAN.

        Args:
            startcob: Starting CAN ID.
            lastcob: Ending CAN ID.
            shared: Shared CAN context for SocketCAN communication.
            workers: Maximum number of worker threads.
            e3_devices: Dictionary containing device property mappings.

        Returns:
            List[EcuInfo]: A sorted list of EcuInfo objects representing responding ECUs.
        """
        found = []
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix='probe') as ex:
            futures = [ex.submit(self.probe_ecu, shared, tx, e3_devices) for tx in range(startcob, lastcob + 1)]
            for fut in as_completed(futures):
                info = fut.result()
                if info is not None:
                    found.append(info)
        found.sort(key=lambda e: e.tx)
        return found

    def run_did_scans(
        self,
        ecus: list,
        shared: SharedCanContext,
        startdid: int,
        lastdid: int,
        workers: int,
        delay_ms: int = 0,
        max_consecutive_timeouts: int = MAX_CONSECUTIVE_TIMEOUTS,
    ) -> Dict[int, List[Tuple[int, int, bytes]]]:
        """Run DID scans across multiple ECUs concurrently via SocketCAN.

        Args:
            ecus: List of EcuInfo objects to scan.
            shared: Shared CAN context for SocketCAN communication.
            startdid: Starting Data Identifier (DID).
            lastdid: Ending Data Identifier (DID).
            workers: Maximum number of worker threads.
            delay_ms: Optional pacing pause in milliseconds between requests.
            max_consecutive_timeouts: Abbruch pro ECU nach so vielen Timeouts in Folge (0 = nie).

        Returns:
            Dict[int, List[Tuple[int, int, bytes]]]: A dictionary mapping ECU transmission IDs to their found DIDs.
            ECUs, deren Scan mit einer Exception endete, fehlen im Ergebnis.
        """
        results = {}
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix='didscan') as ex:
            futures = {
                ex.submit(self.scan_ecu_dids, shared, e.tx, startdid, lastdid, delay_ms, max_consecutive_timeouts): e
                for e in ecus
            }
            for fut in as_completed(futures):
                e = futures[fut]
                try:
                    results[e.tx] = fut.result()
                except client_module.BusGuardBlocked:
                    raise
                except Exception as e_inner:
                    self.logger.error('ECU %s: DID scan failed: %s', hex(e.tx), e_inner)
        return results

    # ~~~~~~~~~~~~~~~~~~~~~~ standalone scan helpers ~~~~~~~~~~~~~~~~~~~~~~

    def _ensure_can_stack(self) -> None:
        """Prüft, ob der CAN/UDS-Stack verfügbar ist, sonst RuntimeError."""
        _load_stack()
        if not HAS_CAN_STACK:
            raise RuntimeError(f'CAN/UDS-Bibliotheken fehlen oder sind nicht ladbar ({_CAN_STACK_ERROR}).')

    def discover_ecus(
        self, startcob: int = DEFAULT_STARTCOB, lastcob: int = DEFAULT_LASTCOB, workers: int = DEFAULT_MAX_WORKERS
    ) -> List[EcuInfo]:
        """Suchet den CAN-ID-Bereich eigenständig nach antwortenden ECUs.

        Öffnet und schließt den gemeinsamen CAN-Context selbst (blockierend).

        Args:
            startcob / lastcob: Zu prüfender CAN-ID-Bereich.
            workers: Maximale Anzahl paralleler Probe-Threads.

        Returns:
            List[EcuInfo]: Nach ``tx`` sortierte Liste gefundener ECUs.

        Raises:
            RuntimeError: Wenn der CAN/UDS-Stack fehlt oder ``open3e`` nicht
                geladen werden kann.
        """
        self._ensure_can_stack()
        if not HAS_OPEN3E:
            raise RuntimeError('Open3E-Paket fehlt; ECUs können nicht zugeordnet werden.')

        e3_devices = open3e.Open3Eenums.E3Enums['Devices']
        discovery_workers = min(workers, lastcob - startcob + 1)
        with SharedCanContext(self.bus_name) as shared:
            return self.run_discovery(startcob, lastcob, shared, discovery_workers, e3_devices)

    def scan_dids(
        self,
        tx: int,
        startdid: int = DEFAULT_STARTDID,
        lastdid: int = DEFAULT_LASTDID,
        delay_ms: int = DEFAULT_DELAY_MS,
        max_consecutive_timeouts: int = MAX_CONSECUTIVE_TIMEOUTS,
    ) -> List[Tuple[int, int, bytes]]:
        """Scannt einen DID-Bereich einer einzelnen ECU eigenständig.

        Öffnet und schließt den gemeinsamen CAN-Context selbst (blockierend).
        Liefert die rohen Funde als ``(did, dlen, data)``-Tuples zurück; der
        Rückgabewert kann direkt :meth:`scan_ecu_dids` ersetzt werden, wenn kein
        :class:`SharedCanContext` vom Aufrufer verwaltet wird.

        Args:
            tx: Transmission-CAN-ID der ECU.
            startdid / lastdid: Zu prüfender DID-Bereich.
            delay_ms: Pause zwischen zwei DID-Anfragen in Millisekunden.
            max_consecutive_timeouts: Abbruch nach so vielen Timeouts in Folge (0 = nie).

        Returns:
            List[Tuple[int, int, bytes]]: Gefundene ``(did, dlen, data)``-Einträge.

        Raises:
            RuntimeError: Wenn der CAN/UDS-Stack fehlt.
        """
        self._ensure_can_stack()
        with SharedCanContext(self.bus_name) as shared:
            return self.scan_ecu_dids(
                shared, tx, startdid, lastdid, delay_ms=delay_ms, max_consecutive_timeouts=max_consecutive_timeouts
            )

    # ~~~~~~~~~~~~~~~~~~~~~~ depict ~~~~~~~~~~~~~~~~~~~~~~

    def depict_system(
        self,
        config_dir: Path,
        startcob: int = DEFAULT_STARTCOB,
        lastcob: int = DEFAULT_LASTCOB,
        startdid: int = DEFAULT_STARTDID,
        lastdid: int = DEFAULT_LASTDID,
        max_workers: int = DEFAULT_MAX_WORKERS,
        delay_ms: int = DEFAULT_DELAY_MS,
        max_consecutive_timeouts: int = MAX_CONSECUTIVE_TIMEOUTS,
    ) -> None:
        """Depict the system by scanning the CAN bus for active ECUs and their DIDs,
        then writing configuration and data files.

        Eine bestehende Konfiguration wird nur ersetzt, wenn der Scan brauchbare
        Ergebnisse liefert: Werden keine ECUs gefunden, bleibt alles unverändert.
        Die devices.json wird zuletzt geschrieben und listet nur ECUs, deren
        Datenpunktdatei erfolgreich erzeugt wurde.

        Args:
            config_dir: Directory path where output configuration files are stored.
            startcob / lastcob: CAN-ID-Bereich für die ECU-Suche.
            startdid / lastdid: DID-Bereich für den DID-Scan.
            max_workers: Maximale Anzahl paralleler Threads.
            delay_ms: Pause zwischen zwei DID-Anfragen in Millisekunden.
            max_consecutive_timeouts: Abbruch des DID-Scans einer ECU nach so vielen Timeouts in Folge.
        """
        _load_stack()
        if not HAS_CAN_STACK:
            self.logger.error(
                'CAN/UDS-Bibliotheken fehlen oder sind nicht ladbar (%s). Cannot depict system.', _CAN_STACK_ERROR
            )
            return
        if not HAS_OPEN3E:
            self.logger.error('Open3E package is missing. Cannot depict system.')
            return

        config_dir = Path(config_dir)
        config_dir.mkdir(parents=True, exist_ok=True)

        t_start = time.monotonic()
        data_identifiers = dict(open3e.Open3Edatapoints.dataIdentifiers['dids'])
        e3_devices = open3e.Open3Eenums.E3Enums['Devices']

        open3e_path = Path(open3e.Open3Eenums.__file__).parent
        did_enums = self.read_didenums(open3e_path / 'DidEnums.txt')
        did_variants = self.get_variants_dict(open3e_path)

        with SharedCanContext(self.bus_name) as shared:
            discovery_workers = min(max_workers, lastcob - startcob + 1)
            ecus = self.run_discovery(startcob, lastcob, shared, discovery_workers, e3_devices)
            self.logger.info('[SCANNER] %d responding ECUs found.', len(ecus))

            if not ecus:
                self.logger.warning('[SCANNER] Keine ECU gefunden. Bestehende Konfiguration bleibt unverändert.')
                return

            did_workers = min(max_workers, len(ecus))
            results = self.run_did_scans(
                ecus,
                shared,
                startdid,
                lastdid,
                did_workers,
                delay_ms=delay_ms,
                max_consecutive_timeouts=max_consecutive_timeouts,
            )

        written: List[EcuInfo] = []
        for e in ecus:
            lstdids = results.get(e.tx)
            if not lstdids:
                self.logger.warning(
                    '[SCANNER] ECU %s (%s): keine DIDs gefunden, Dateien werden nicht geschrieben.',
                    hex(e.tx),
                    e.devprop,
                )
                continue
            if self.write_simul_file:
                self.write_simul_datafile(lstdids, e.tx, e.devprop, config_dir=config_dir)
            if self.write_datapoints_file(
                lstdids, e.tx, e.devprop, did_variants, data_identifiers, did_enums, config_dir=config_dir
            ):
                written.append(e)

        if written:
            self.write_devices_json(written, config_dir=config_dir)
        else:
            self.logger.warning('[SCANNER] Keine verwertbaren Ergebnisse. devices.json bleibt unverändert.')

        elapsed = time.monotonic() - t_start
        summary = {hex(e.tx): len(results.get(e.tx, [])) for e in ecus}
        self.logger.info(
            '[SCANNER] depict system finalized within %ds: %d/%d ECUs geschrieben, DIDs je ECU: %s',
            int(elapsed),
            len(written),
            len(ecus),
            summary,
        )
