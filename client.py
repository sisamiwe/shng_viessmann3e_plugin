from __future__ import annotations

import importlib.metadata
import logging
import os
import re
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple

import udsoncan

# WORKAROUND: Blockade von SmartHomeNG durch udsoncan.setup_logging verhindern (vor open3e)
udsoncan.setup_logging = lambda *args, **kwargs: None

from open3e import Open3EbusGuard  # noqa: E402
from open3e.Open3EbusGuard import BusGuardBlocked  # noqa: E402
from open3e.Open3Eclass import O3Eclass  # noqa: E402

from lib.direct_reference import DirectReference, read_direct_references  # noqa: E402


# =============================================================================
# OPEN3E: VERSIONSPRÜFUNG (modulweite Helfer)
# Installation und Update übernimmt SmartHomeNG anhand der requirements.txt.
# =============================================================================

OPEN3E_PACKAGE = 'open3e'
# Quelle und verlangtes Release stehen nur hier
REQUIREMENTS_FILE = Path(__file__).with_name('requirements.txt')
GIT_TIMEOUT = 30  # Sekunden

_module_logger = logging.getLogger('client')

# Lokale Datentyp-Erweiterungen (Runtime-Overlay in O3Eclass.dataIdentifiers).
# Relativ (Paketkontext) zuerst, absolut als Fallback (Standalone-Aufruf).
try:
    from .custom_dids import apply_custom_dids
except ImportError:
    try:
        from custom_dids import apply_custom_dids
    except ImportError:  # Plugin-Datei fehlt/beschädigt -> ohne lokale Erweiterungen weiterarbeiten

        def apply_custom_dids(o3e) -> int:
            return 0


def _open3e_requirement() -> DirectReference | None:
    """Die Zeile für open3e aus requirements.txt oder None."""
    try:
        references = read_direct_references(REQUIREMENTS_FILE)
    except OSError as exc:
        _module_logger.warning('%s nicht lesbar: %s', REQUIREMENTS_FILE, exc)
        return None
    return next((reference for reference in references if reference.name == OPEN3E_PACKAGE), None)


def open3e_installed_version() -> str:
    """Auf der Platte installierte open3e-Version oder 'unknown'."""
    try:
        return importlib.metadata.version(OPEN3E_PACKAGE)
    except importlib.metadata.PackageNotFoundError:
        return 'unknown'


LOADED_VERSION = open3e_installed_version()
"""Version des in diesen Prozess geladenen open3e."""


def _release_tuple(text: str) -> Tuple[int, ...]:
    m = re.match(r'\d+(?:\.\d+)*', text)
    return tuple(int(x) for x in m.group().split('.')) if m else ()


def open3e_latest_release() -> str:
    """Höchstes Release-Tag im open3e-Repository (Netzwerkzugriff) oder 'unknown'."""
    requirement = _open3e_requirement()
    if requirement is None:
        return 'unknown'
    env = dict(os.environ, GIT_TERMINAL_PROMPT='0')
    try:
        proc = subprocess.run(
            ['git', 'ls-remote', '--tags', '--refs', requirement.base_url],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        _module_logger.debug('open3e-Releases nicht abrufbar: %s', exc)
        return 'unknown'
    if proc.returncode != 0:
        _module_logger.debug('open3e-Releases nicht abrufbar: %s', proc.stderr.strip())
        return 'unknown'
    releases = re.findall(r'refs/tags/v(\d+(?:\.\d+)*)$', proc.stdout, re.MULTILINE)
    return max(releases, key=_release_tuple, default='unknown')


def open3e_update_available(installed: str, available: str) -> bool:
    """True, wenn die installierte open3e-Version älter als die verfügbare ist."""
    if 'unknown' in (installed, available):
        return False
    return _release_tuple(available) > _release_tuple(installed)


def _release_of(requirement: DirectReference | None) -> str:
    """Version des Release-Tags einer Anforderung oder 'unknown'."""
    match = re.fullmatch(r'v(\d+(?:\.\d+)*)', (requirement and requirement.ref) or '')
    return match[1] if match else 'unknown'


def open3e_required_version() -> str:
    """In requirements.txt verlangte open3e-Version oder 'unknown'."""
    return _release_of(_open3e_requirement())


def set_open3e_required_version(version: str) -> None:
    """Trägt das Release-Tag der Version in requirements.txt ein.

    SmartHomeNG installiert es beim nächsten Start.

    Args:
        version: Version ohne führendes 'v', z. B. '0.10.0'.

    Raises:
        OSError: Wenn die Datei nicht gelesen oder geschrieben werden kann.
        ValueError: Wenn die Datei keine Zeile für open3e mit Release-Tag enthält.
    """
    requirement = _open3e_requirement()
    if _release_of(requirement) == 'unknown':
        raise ValueError(f'{REQUIREMENTS_FILE} enthält keine Zeile für open3e mit Release-Tag')
    text = REQUIREMENTS_FILE.read_bytes().decode('utf-8')  # Zeilenenden bleiben erhalten
    url = requirement.url.replace(f'@{requirement.ref}', f'@v{version}')
    # erst vollständig schreiben, dann ersetzen
    temporary = REQUIREMENTS_FILE.with_suffix('.tmp')
    temporary.write_bytes(text.replace(requirement.url, url).encode('utf-8'))
    temporary.replace(REQUIREMENTS_FILE)


def open3e_restart_required() -> bool:
    """True, wenn erst ein Neustart von SmartHomeNG die verlangte oder installierte Version lädt."""
    if open3e_required_version() not in ('unknown', LOADED_VERSION):
        return True
    return open3e_installed_version() != LOADED_VERSION


def stop_bus_guard(channel: str) -> None:
    """Beendet den Überwachungs-Thread des Bus-Wächters für eine CAN-Schnittstelle.

    open3e startet ihn beim ersten Verbinden, beendet ihn aber nie und bietet dafür
    keine öffentliche Funktion. Der Eintrag wird entfernt, damit die nächste
    Verbindung einen neuen Wächter startet.
    """
    guard = getattr(Open3EbusGuard, '_guards', {}).pop(channel, None)
    if guard is not None:
        guard.stop()


CallbackType = Callable[[int, str, Any], None]
"""Signatur: ``callback(did_id: int, did_name: str, value: Any) -> None``."""


class Open3EClient:
    """Kompakter Wrapper um :class:`open3e.Open3Eclass.O3Eclass`."""

    CLIENT_VERSION = '0.1.3'

    # =========================================================================
    # LEBENSZYKLUS & VERBINDUNG (Lifecycle & Connection)
    # =========================================================================

    def __init__(
        self,
        bus: str = 'can0',
        devtype: str | None = None,
        e3_address: int = 0x680,
        logger: logging.Logger | None = None,
    ) -> None:
        """Initialisiert den Open3E-Client.

        Args:
            bus: CAN-Schnittstellenname (z.B. 'can0').
            devtype: Pfad zur Datenpunktliste (DpFile).
            e3_address: Transmit-Adresse der ECU (Standard: 0x680).
            logger: Logger-Instanz. Wird bei None automatisch erstellt.
        """
        self.bus_name: str = bus
        self.devtype: str | None = devtype
        self.e3_address: int = e3_address
        self.logger: logging.Logger = logger or logging.getLogger('client')

        self.logger.debug(
            "Initialisiere Client für Bus='%s', devtype='%s', E3-Adresse=%s",
            self.bus_name,
            self.devtype,
            hex(self.e3_address),
        )

        self.o3e: O3Eclass | None = None
        self.data_callbacks: List[CallbackType] = []
        self._cb_lock: threading.Lock = threading.Lock()
        self._conn_lock: threading.Lock = threading.Lock()
        self._cached_list_dids: Dict[int, Dict[str, Any]] | None = None

        # Lokaler Datenspeicher: did -> {'value': ..., 'idstr': ...}
        self.data: Dict[int, Dict[str, Any]] = {}

    @property
    def connected(self) -> bool:
        """Prüft, ob eine aktive Verbindung zur ECU besteht.

        Returns:
            bool: True wenn verbunden, False otherwise.
        """
        return self.o3e is not None

    def connect(self) -> None:
        """Baut die UDS/CAN-Verbindung auf und initialisiert O3Eclass.

        Erstellt eine neue O3Eclass-Instanz mit den beim Konstruktor
        angegebenen Parametern.

        Raises:
            Exception: Wenn die Verbindung nicht hergestellt werden kann.
        """
        self.logger.debug(
            f"Starte O3Eclass für Bus='{self.bus_name}', devtype='{self.devtype}', E3-Adresse={hex(self.e3_address)}"
        )
        with self._conn_lock:
            try:
                self.o3e = O3Eclass(can=self.bus_name, dev=self.devtype, ecutx=self.e3_address)
                apply_custom_dids(self.o3e)
                self._cached_list_dids = None
                self.logger.info(f"Verbunden mit Bus '{self.bus_name}' ({self.devtype})")
            except Exception:
                self.o3e = None
                self._cached_list_dids = None
                raise

    def disconnect(self) -> None:
        """Trennt die Verbindung und gibt die O3Eclass-Instanz frei.

        Schließt die CAN-Verbindung, bereinigt den Cache und setzt den
        internen State zurück. Ist kein Fehler, wenn bereits getrennt.

        Returns:
            None
        """
        with self._conn_lock:
            if self.o3e is None:
                return

            try:
                self.o3e.close()
            except Exception as exc:
                self.logger.warning(f'Fehler beim Schließen der Verbindung: {exc}')

            self.o3e = None
            self._cached_list_dids = None

        self.logger.debug('Verbindung getrennt.')

    # =========================================================================
    # CALLBACK-VERWALTUNG & EVENT-DISPATCHING
    # =========================================================================

    def add_callback(self, callback_func: CallbackType) -> None:
        """Registriert einen Callback thread-sicher.

        Args:
            callback_func: Funktion mit Signatur (did_id: int, did_name: str, value: Any).
        """
        with self._cb_lock:
            if callback_func not in self.data_callbacks:
                self.data_callbacks.append(callback_func)

    def remove_callback(self, callback_func: CallbackType) -> None:
        """Entfernt einen registrierten Callback thread-sicher.

        Args:
            callback_func: Der vorher registrierte Callback.
        """
        with self._cb_lock:
            if callback_func in self.data_callbacks:
                self.data_callbacks.remove(callback_func)

    def _emit(self, did_id: int, did_name: str, value: Any) -> None:
        """Ruft alle registrierten Callbacks isoliert und thread-sicher auf.

        Args:
            did_id: DID-Nummer.
            did_name: Name der DID.
            value: Gelesener Wert.
        """
        with self._cb_lock:
            callbacks = list(self.data_callbacks)

        for cb in callbacks:
            try:
                cb(did_id, did_name, value)
            except Exception as exc:
                self.logger.error(f'Fehler im Callback für DID {did_id} ({did_name}): {exc}', exc_info=True)

    def _process_read_result(self, result: Any) -> Any | None:
        """Verarbeitet ein O3Eclass-Leseergebnis und emittiert Callbacks.

        Args:
            result: Rohresultat von O3Eclass.readByDid() oder readAll().

        Returns:
            Den extrahierten Wert oder None bei Fehler/ungueltigem Format.
        """
        if isinstance(result, tuple) and len(result) == 3:
            val, idstr, idid = result

            if isinstance(idstr, str) and idstr.startswith('ERR/'):
                self.logger.error(f'Fehler bei DID {idid}: {val}')
                return None

            self.data[idid] = {'value': val, 'idstr': idstr}
            self._emit(idid, idstr, val)
            return val

        self.logger.error(f'Unerwartetes Rückgabeformat: {result}')
        return None

    # =========================================================================
    # DATEN ZUGRIFF PER ID (Read & Write by DID-ID)
    # =========================================================================

    @staticmethod
    def _err_text(result: Any) -> str:
        """Fehlertext aus einem ``('...', 'ERR/..', did)``-Ergebnis ziehen."""
        try:
            return str(result[0])
        except Exception:
            return str(result)

    _DECODE_MARKERS = (
        'codec',
        'decode',
        'unicode',
        'utf-8',
        'utf8',
        'utf-16',
        'utf-32',
        'start byte',
        'surrogate',
        'unexpected end',
        "can't decode",
    )

    @classmethod
    def _is_decode_error(cls, result: Any) -> bool:
        """True, wenn open3e einen Codec-/Dekodierungsfehler als ERR/ zurückgibt.

        Solche Fehler sind datenbedingt (z. B. Nicht-UTF-8-Bytes) und nicht
        gravierend -> als warnender Roh-Fallback statt als ERROR behandeln.
        """
        if isinstance(result, (tuple, list)) and len(result) >= 2:
            val, idstr = result[0], result[1]
            if isinstance(idstr, str) and idstr.startswith('ERR/'):
                low = str(val).lower()
                return any(marker in low for marker in cls._DECODE_MARKERS)
        return False

    def _read_and_emit_raw(self, did: int) -> Any | None:
        """Liest ein DID roh (hex) und emittiert den Rohwert als Fallback."""
        try:
            raw_val, idstr = self.read_did_raw(did, binary=False)
        except BusGuardBlocked as exc:
            self.logger.info(f'DID {did} nicht gelesen: {exc}')
            return None
        except Exception as exc:
            self.logger.error(f'DID {did}: Rohlesen als Fallback fehlgeschlagen: {exc}')
            return None
        self.data[did] = {'value': raw_val, 'idstr': idstr}
        self._emit(did, idstr, raw_val)
        return raw_val

    def bus_hold(self) -> str | None:
        """Meldungstext, solange der Bus-Wächter von open3e das Senden sperrt, sonst None."""
        guard = getattr(self.o3e, 'guard', None)
        if guard is None or not guard.blocked():
            return None
        return str(BusGuardBlocked(guard.status()))

    def read_did(self, did: int) -> Any | None:
        """Liest ein einzelnes DID per UDS, emittiert den Wert und gibt ihn zurueck.

        Schlägt die Codec-Dekodierung fehl (z. B. Nicht-UTF-8-Daten), wird nur
        eine Warnung protokolliert und stattdessen der Rohwert (hex) emittiert.

        Args:
            did: Die DID-Nummer.

        Returns:
            Den gelesenen Wert oder None bei Fehler.
        """
        with self._conn_lock:
            o3e = self.o3e
            if o3e is None:
                raise RuntimeError('Client ist nicht verbunden. Bitte erst connect() aufrufen.')

            try:
                result = o3e.readByDid(did, raw=False)
            except BusGuardBlocked as exc:
                self.logger.info(f'DID {did} nicht gelesen: {exc}')
                return None
            except Exception as exc:
                self.logger.error(f'Fehler beim Lesen von DID {did}: {exc}', exc_info=True)
                return None

        if self._is_decode_error(result):
            self.logger.warning(
                f'DID {did}: Dekodierung fehlgeschlagen ({self._err_text(result)}); lese Rohwert als Fallback.'
            )
            return self._read_and_emit_raw(did)

        self.logger.debug(f'Lese DID {did}: Ergebnis = {result}')
        return self._process_read_result(result)

    def read_dids(self, dids: List[int], keep_running: Callable[[], bool] = lambda: True) -> bool:
        """Liest eine Liste von DIDs per UDS und emittiert deren Werte.

        Args:
            dids: Liste von DID-Nummern.

        Returns:
            False, wenn das Lesen vorzeitig endete (Bus-Wächter oder ``keep_running``), sonst True.
        """
        for did in dids:
            if not keep_running():
                return False
            self.read_did(did)
            if self.bus_hold():
                return False
        return True

    def read_all_dids(self) -> List[List[Any]]:
        """Liest alle verfuegbaren DIDs per UDS und emittiert die Werte.

        Returns:
            Liste von [did, value, idstr]_tuples.
        """
        with self._conn_lock:
            o3e = self.o3e
            if o3e is None:
                raise RuntimeError('Client ist nicht verbunden. Bitte erst connect() aufrufen.')

            try:
                data_list = o3e.readAll(raw=False) or []
            except BusGuardBlocked as exc:
                self.logger.warning(f'Lesen aller DIDs abgebrochen: {exc}')
                return []
            except Exception as exc:
                self.logger.error(f'Fehler beim Lesen aller DIDs: {exc}', exc_info=True)
                return []

        self.logger.debug('Lese alle DIDs: %d Eintraege', len(data_list))

        for item in data_list:
            self._handle_read_item(item)
        return data_list

    def _handle_read_item(self, item: Any) -> None:
        """Store and emit one entry of the result of ``readAll``."""
        if not isinstance(item, (tuple, list)) or len(item) < 3:
            self.logger.warning('Unerwartetes DID-Format in readAll: %r', item)
            return

        did, value, idstr = item[:3]
        if isinstance(idstr, str) and idstr.startswith('ERR/'):
            # Decode-Fehler -> Rohwert nachziehen; sonstiger ERR -> überspringen.
            probe = (value, idstr, did)
            if self._is_decode_error(probe):
                self.logger.warning(f'DID {did}: Dekodierung fehlgeschlagen ({value}); lese Rohwert als Fallback.')
                self._read_and_emit_raw(did)
            else:
                self.logger.error(f'Fehler bei DID {did}: {value}')
            return
        self.data[did] = {'value': value, 'idstr': idstr}
        self._emit(did, idstr, value)

    def read_did_raw(self, did: int, binary: bool = False) -> Tuple[Any, str]:
        """Liest rohe DID-Daten ohne Codec-Decodierung.

        Nuetzlich fur DIDs ohne Datapunkt-Definition oder Debugging.

        Args:
            did: Die DID-Nummer.
            binary: True fuer rohe Bytes, False fuer hex-String.

        Returns:
            Tuple aus Wert und ID-String.

        Raises:
            RuntimeError: Wenn der Client nicht verbunden ist.
        """
        with self._conn_lock:
            o3e = self.o3e
            if o3e is None:
                raise RuntimeError('Client ist nicht verbunden. Bitte erst connect() aufrufen.')
            return o3e.readPure(did, binary=binary)

    def write_did(
        self,
        did: int,
        value: Any,
        raw: bool = False,
        use_service_77: bool = False,
        sub: Any | None = None,
        read_ecu: Any | None = None,
    ) -> bool:
        """Schreibt einen Wert auf ein DID per UDS.

        Args:
            did: Die DID-Nummer.
            value: Der zu schreibende Wert.
            raw: Rohwert ohne Konvertierung verwenden.
            use_service_77: Service 77 statt 0x2E verwenden.
            sub: Sub-Parameter für verschachtelte Werte.
            read_ecu: ECU-Parameter.

        Returns:
            True bei Erfolg, False bei Fehler.
        """
        with self._conn_lock:
            o3e = self.o3e
            if o3e is None:
                raise RuntimeError('Client ist nicht verbunden. Bitte erst connect() aufrufen.')

            try:
                success, code = o3e.writeByDid(
                    did=did, val=value, raw=raw, useService77=use_service_77, sub=sub, readecu=read_ecu
                )
            except BusGuardBlocked as exc:
                self.logger.warning(f'DID {did} nicht geschrieben: {exc}')
                return False
            except Exception as exc:
                self.logger.error(f'Fehler beim Schreiben auf DID {did}: {exc}', exc_info=True)
                return False

        if isinstance(code, str) and code.startswith('ERR/'):
            self.logger.error(f'Schreibfehler auf DID {did}: {success} ({code})')
            return False

        self.logger.info(f'Schreiben erfolgreich auf DID {did}: {value}')
        return True

    # =========================================================================
    # DATENZUGRIFF PER KLARTEXT-NAME (Name-based Access)
    # =========================================================================

    def lookup_did(self, name: str) -> int | None:
        """Liefert die DID-Nummer zu einem Klartext-Namen oder None.

        open3e wertet die Eingabe mit eval() aus, um Zahlen zu verstehen:
        hier nie Text von aussen uebergeben.
        """
        if self.o3e is None:
            return None
        try:
            return self.o3e.get_did_as_int(name)
        except ValueError:
            return None

    def read_by_name(self, name: str) -> Any | None:
        """Liest einen einzelnen Datenpunkt anhand seines Klartext-Namens.

        Args:
            name: Klartext-Name der DID.

        Returns:
            Den gelesenen Wert oder None.
        """
        did = self.lookup_did(name)
        return self.read_did(did) if did is not None else None

    def read_dids_by_name(self, names: List[str]) -> Dict[str, Any]:
        """Liest mehrere Datenpunkte, unbekannte Namen ergeben None."""
        return {name: self.read_by_name(name) for name in names}

    # =========================================================================
    # METADATEN & INSPEKTION (Schema, Codecs & Cache)
    # =========================================================================

    def describe_did(self, did: int) -> Dict[str, Any] | None:
        """Liefert die Struktur einer DID (Sub-Felder, Typen, Einheiten).

        Args:
            did: Die DID-Nummer.

        Returns:
            Codec-Info-Dict oder None.
        """
        dids = self._get_data_identifiers()
        codec = dids.get(did) if dids else None
        get_info = getattr(codec, 'getCodecInfo', None) if codec else None
        return get_info() if callable(get_info) else None

    def describe_by_name(self, name: str) -> Dict[str, Any] | None:
        """Liefert die Struktur einer DID anhand ihres Klartext-Namens.

        Args:
            name: Klartext-Name der DID.

        Returns:
            Codec-Info-Dict oder None.
        """
        did = self.lookup_did(name)
        return self.describe_did(did) if did is not None else None

    def list_dids(self) -> Dict[int, Dict[str, Any]]:
        """Listet alle DIDs des aktuellen DpSets auf (ergebnisgecacht).

        Das Ergebnis bleibt bis zum nächsten ``connect()``/``disconnect()``
        gültig, da sich die Datenpunktliste einer verbundenen ECU nicht ändert.
        So wird der teure ``getCodecInfo()``-Durchlauf nicht bei jedem
        Webinterface-Aufruf wiederholt.

        Returns:
            Dictionary mit DID-Nummern als Schluessel und Codec-Info-Dicts.
        """
        with self._conn_lock:
            if self._cached_list_dids is not None:
                return dict(self._cached_list_dids)

            dids = self._get_data_identifiers()
            if not dids:
                return {}

            result: Dict[int, Dict[str, Any]] = {}
            for did, codec in sorted(dids.items()):
                get_info = getattr(codec, 'getCodecInfo', None)
                if callable(get_info):
                    info = get_info()  # nur einmal aufrufen
                    if info:
                        result[did] = info

            self._cached_list_dids = result
            return dict(result)

    def _get_data_identifiers(self) -> Dict[int, Any] | None:
        """Datenpunktliste der verbundenen ECU oder None."""
        return getattr(self.o3e, 'dataIdentifiers', None)
