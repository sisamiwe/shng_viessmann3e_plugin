from __future__ import annotations

import importlib
import importlib.metadata
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

# WORKAROUND: Blockade von SmartHomeNG durch udsoncan.setup_logging verhindern
try:
    import udsoncan
    udsoncan.setup_logging = lambda *args, **kwargs: None
except ImportError:
    pass


# =============================================================================
# OPEN3E: INSTALLATION, VERSIONSPRÜFUNG, UPDATE (modulweite Helfer)
# =============================================================================

OPEN3E_PACKAGE = "open3e"
OPEN3E_PIP_SPEC = "git+https://github.com/open3e/open3e.git"
OPEN3E_URL = "https://raw.githubusercontent.com/open3e/open3e/master/pyproject.toml"
PIP_TIMEOUT = 300   # Sekunden
HTTP_TIMEOUT = 10   # Sekunden

_module_logger = logging.getLogger("client")
_pip_lock = threading.Lock()  # nie zwei pip-Läufe gleichzeitig

# Lokale Datentyp-Erweiterungen (Runtime-Overlay in O3Eclass.dataIdentifiers).
# Eigener Import ist unabhängig von open3e und damit in der Anlaufphase sicher.
# Relativ (Paketkontext) zuerst, absolut als Fallback (Standalone-Aufruf).
try:
    from .custom_dids import apply_custom_dids
except ImportError:
    try:
        from custom_dids import apply_custom_dids
    except ImportError:  # Plugin-Datei fehlt/beschädigt -> ohne lokale Erweiterungen weiterarbeiten
        def apply_custom_dids(o3e) -> int:
            return 0

HAS_OPEN3E = False
O3Eclass = None
LOADED_VERSION = "unknown"


def _run_pip_install(spec: str, upgrade: bool = False, timeout: int = PIP_TIMEOUT) -> Tuple[bool, str]:
    """Führt ``pip install`` mit dem aktuellen Interpreter aus.

    Zentrale Stelle für Erstinstallation und Update. Wirft nie, sondern
    liefert (Erfolg, Meldung) zurück.

    Args:
        spec: pip-Spezifikation (z.B. 'git+https://...').
        upgrade: True fügt ``--upgrade`` hinzu.
        timeout: Maximale Laufzeit in Sekunden.

    Returns:
        Tuple (ok, message). Bei Erfolg die pip-Ausgabe, sonst die Fehlermeldung.
    """
    if spec.startswith("git+") and shutil.which("git") is None:
        return False, "git ist nicht installiert (für 'git+https://...' erforderlich)."

    cmd = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--no-input"]
    if upgrade:
        cmd.append("--upgrade")
    cmd.append(spec)

    # Verhindert, dass git/pip auf eine interaktive Eingabe warten
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", PIP_NO_INPUT="1")

    with _pip_lock:
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        except subprocess.TimeoutExpired:
            return False, f"pip-Timeout nach {timeout}s"
        except OSError as exc:
            return False, f"pip konnte nicht gestartet werden: {exc}"

    if proc.returncode != 0:
        output = (proc.stderr or proc.stdout or "").strip()
        tail = "\n".join(output.splitlines()[-15:])
        hint = ""
        if "externally-managed-environment" in output:
            hint = "\nHinweis: System-Python ohne venv. Bitte in einer virtuellen Umgebung installieren."
        return False, f"pip Exit-Code {proc.returncode}:\n{tail}{hint}"

    importlib.invalidate_caches()  # frisch installiertes Paket ohne Neustart auffindbar machen
    return True, (proc.stdout or "").strip()


def _installed_version() -> str:
    """Liefert die auf der Platte installierte open3e-Version oder 'unknown'."""
    try:
        return importlib.metadata.version(OPEN3E_PACKAGE)
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def _try_import_open3e() -> bool:
    """Versucht, ``O3Eclass`` zu importieren, ohne zu installieren.

    Setzt bei Erfolg die Modul-Globals ``O3Eclass`` und ``HAS_OPEN3E``.
    Löst weder pip noch Netzwerkzugriff aus und ist damit als Import-Neben-
    effekt sicher.

    Returns:
        True, wenn ``O3Eclass`` verfügbar ist.
    """
    global O3Eclass, HAS_OPEN3E

    if HAS_OPEN3E:
        return True
    try:
        from open3e.Open3Eclass import O3Eclass as cls
    except ImportError:  # schließt ModuleNotFoundError ein
        return False

    # Auch nach einer Nachinstallation noetig: O3Eclass ruft udsoncan.setup_logging auf
    import udsoncan
    udsoncan.setup_logging = lambda *args, **kwargs: None

    O3Eclass = cls
    HAS_OPEN3E = True
    global LOADED_VERSION
    LOADED_VERSION = _installed_version()
    return True


def _load_open3e(auto_install: bool = True) -> bool:
    """Stellt ``O3Eclass`` bereit und installiert open3e bei Bedarf automatisch.

    Blockierend (pip-Lauf bis zu ``PIP_TIMEOUT`` Sekunden); daher nicht im
    Haupt-/Import-Thread aufrufen, sondern bewusst aus einem Worker-Thread.

    Args:
        auto_install: True installiert open3e von GitHub, falls es fehlt.

    Returns:
        True, wenn ``O3Eclass`` verfügbar ist.
    """
    if _try_import_open3e():
        return True
    if not auto_install:
        return False

    _module_logger.warning("Open3E nicht gefunden. Versuche automatische Installation von GitHub...")
    ok, msg = _run_pip_install(OPEN3E_PIP_SPEC)
    if not ok:
        _module_logger.error("Automatische Installation von Open3E fehlgeschlagen: %s", msg)
        return False

    if not _try_import_open3e():
        _module_logger.error("Open3E installiert, Import aber fehlgeschlagen.")
        return False

    _module_logger.info("Open3E erfolgreich automatisch installiert und geladen.")
    return True


def open3e_available() -> bool:
    """Aktueller Status: ist open3e importierbar? Löst keine Installation aus."""
    return _try_import_open3e()


def install_open3e_blocking() -> bool:
    """Installiert open3e per pip und importiert es. Blockierend – nur im Thread."""
    return _load_open3e(auto_install=True)


def open3e_installed_version() -> str:
    """Auf der Platte installierte open3e-Version oder 'unknown'."""
    return _installed_version()


def open3e_available_version(timeout: float = HTTP_TIMEOUT) -> str:
    """Verfügbare open3e-Version von GitHub (Netzwerk) oder 'unknown' bei Fehlern."""
    try:
        return _fetch_remote_version(timeout)
    except Exception:
        return "unknown"


def open3e_update_available(installed: Optional[str] = None, available: Optional[str] = None) -> bool:
    """True, wenn auf GitHub eine neuere open3e-Version verfügbar ist."""
    if installed is None:
        installed = _installed_version()
    if available is None:
        available = open3e_available_version()
    if "unknown" in (installed, available):
        return False
    return _is_newer(available, installed)


def open3e_restart_required() -> bool:
    """True, wenn die Platten-Version von der im Speicher geladenen abweicht."""
    return LOADED_VERSION not in ("unknown", None) and _installed_version() != LOADED_VERSION


def update_open3e_blocking() -> Tuple[bool, str]:
    """Aktualisiert open3e per pip (upgrade). Blockierend – nur im Thread."""
    return _run_pip_install(OPEN3E_PIP_SPEC, upgrade=True)


# Reihenfolge: Abhängigkeiten vor Open3Eclass neu laden.
_OPEN3E_SUBMODULES = (
    "Open3Ecodecs",
    "Open3Edatapoints",
    "Open3Evariants",
    "Open3Eenums",
    "Open3Eclass",
)


def reload_open3e() -> Tuple[bool, str]:
    """Lädt das open3e-Paket im laufenden Prozess neu, damit eine per pip
    aktualisierte Version wirksam wird, ohne SmartHomeNG neu zu starten.

    Schlägt der Reload fehl (z. B. weil Abhängigkeiten hart verdrahtet sind),
    bleibt die Platten-Version die neue; ein SmartHomeNG-Neustart aktiviert sie
    dann endgültig (siehe ``open3e_restart_required``).

    Returns:
        Tuple (ok, message).
    """
    global O3Eclass, LOADED_VERSION, HAS_OPEN3E

    if not HAS_OPEN3E:
        ok = _try_import_open3e()
        return ok, ("open3e importiert" if ok else "open3e nicht importierbar")

    try:
        import importlib
        for sub in _OPEN3E_SUBMODULES:
            try:
                importlib.reload(importlib.import_module(f"{OPEN3E_PACKAGE}.{sub}"))
            except (ImportError, ModuleNotFoundError):
                continue
        module = importlib.import_module(f"{OPEN3E_PACKAGE}.Open3Eclass")
        O3Eclass = module.O3Eclass
        LOADED_VERSION = _installed_version()
        return True, f"open3e im Prozess neu geladen ({LOADED_VERSION})"
    except Exception as exc:  # noqa: BLE001 - bewusst breit für Reload-Fehler
        return False, f"open3e-Reload fehlgeschlagen, SmartHomeNG-Neustart nötig: {exc}"


# Import-Nebeneffekt: rein lesender Import-Versuch, KEIN pip / Netzwerk.
# Eine etwaige Installation erfolgt bewusst erst über install_open3e_blocking().
_try_import_open3e()


def _parse_pyproject_version(text: str) -> str:
    """Extrahiert die Version aus dem Text einer pyproject.toml.

    Nutzt tomllib/tomli, falls vorhanden, sonst einen Regex-Fallback.

    Returns:
        Versionsstring oder 'unknown' (z.B. bei dynamischer Version).
    """
    try:
        import tomllib            # Python 3.11+
    except ModuleNotFoundError:
        m = re.search(r'''^version\s*=\s*["']([^"']+)["']''', text, re.M)
        return m.group(1) if m else "unknown"

    data = tomllib.loads(text)
    return (
        data.get("project", {}).get("version")
        or data.get("tool", {}).get("poetry", {}).get("version")
        or "unknown"
    )


def _fetch_remote_version(timeout: float = HTTP_TIMEOUT) -> str:
    """Lädt die pyproject.toml von GitHub (nur Standardbibliothek) und liest die Version.

    Raises:
        Exception: Bei Netzwerk- oder Parse-Fehlern (vom Aufrufer abzufangen).
    """
    with urllib.request.urlopen(OPEN3E_URL, timeout=timeout) as resp:
        return _parse_pyproject_version(resp.read().decode("utf-8"))


def _release_tuple(text: str) -> Tuple[int, ...]:
    m = re.match(r"\d+(?:\.\d+)*", text)
    return tuple(int(x) for x in m.group().split(".")) if m else ()


def _is_newer(available: str, installed: str) -> bool:
    """True, wenn ``available`` neuer ist als ``installed``.

    Verwendet ``packaging``, falls vorhanden, sonst einen einfachen
    Vergleich der numerischen Release-Segmente. Wirft nie.
    """
    try:
        from packaging.version import Version
        return Version(installed) < Version(available)
    except ImportError:
        return _release_tuple(available) > _release_tuple(installed)
    except Exception:  # InvalidVersion u.ä.
        return False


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
        bus: str = "can0",
        devtype: Optional[str] = None,
        e3_address: int = 0x680,
        logger: Optional[logging.Logger] = None
    ) -> None:
        """Initialisiert den Open3E-Client.

        Args:
            bus: CAN-Schnittstellenname (z.B. 'can0').
            devtype: Pfad zur Datenpunktliste (DpFile).
            e3_address: Transmit-Adresse der ECU (Standard: 0x680).
            logger: Logger-Instanz. Wird bei None automatisch erstellt.
        """
        self.bus_name: str = bus
        self.devtype: Optional[str] = devtype
        self.e3_address: int = e3_address
        self.logger: logging.Logger = logger or logging.getLogger("client")

        self.logger.debug(
            "Initialisiere Client für Bus='%s', devtype='%s', E3-Adresse=%s",
            self.bus_name, self.devtype, hex(self.e3_address)
        )

        self.o3e: Optional[O3Eclass] = None
        self.data_callbacks: List[CallbackType] = []
        self._cb_lock: threading.Lock = threading.Lock()
        self._conn_lock: threading.Lock = threading.Lock()
        self._cached_data_identifiers: Optional[Dict[int, Any]] = None
        self._cached_list_dids: Optional[Dict[int, Dict[str, Any]]] = None

        # Performance-Cache für name -> did Lookups O(1)
        self._name_to_did_map: Dict[str, int] = {}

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
        angegebenen Parametern und baut das interne Name-to-DID-Mapping auf.

        Raises:
            RuntimeError: Wenn open3e nicht installiert/ladbar ist.
            Exception: Wenn die Verbindung nicht hergestellt werden kann.
        """
        if not _try_import_open3e():
            raise RuntimeError(
                "open3e ist nicht installiert oder nicht ladbar "
                "(Installation über das Plugin-Webinterface auslösen)."
            )

        self.logger.debug(
            f"Starte O3Eclass für Bus='{self.bus_name}', "
            f"devtype='{self.devtype}', E3-Adresse={hex(self.e3_address)}"
        )
        with self._conn_lock:
            try:
                self.o3e = O3Eclass(can=self.bus_name, dev=self.devtype, ecutx=self.e3_address)
                apply_custom_dids(self.o3e)
                self._cached_data_identifiers = None
                self._cached_list_dids = None
                self._build_name_cache()
                self.logger.info(f"Verbunden mit Bus '{self.bus_name}' ({self.devtype})")
            except Exception:
                self.o3e = None
                self._cached_data_identifiers = None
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
                self.logger.warning(f"Fehler beim Schließen der Verbindung: {exc}")

            self.o3e = None
            self._cached_data_identifiers = None
            self._cached_list_dids = None

        with self._cb_lock:
            self._name_to_did_map.clear()

        self.logger.debug("Verbindung getrennt.")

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
                self.logger.error(
                    f"Fehler im Callback für DID {did_id} ({did_name}): {exc}",
                    exc_info=True
                )

    def _process_read_result(self, result: Any) -> Optional[Any]:
        """Verarbeitet ein O3Eclass-Leseergebnis und emittiert Callbacks.

        Args:
            result: Rohresultat von O3Eclass.readByDid() oder readAll().

        Returns:
            Den extrahierten Wert oder None bei Fehler/ungueltigem Format.
        """
        if isinstance(result, tuple) and len(result) == 3:
            val, idstr, idid = result

            if isinstance(idstr, str) and idstr.startswith("ERR/"):
                self.logger.error(f"Fehler bei DID {idid}: {val}")
                return None

            self.data[idid] = {"value": val, "idstr": idstr}
            self._emit(idid, idstr, val)
            return val

        self.logger.error(f"Unerwartetes Rückgabeformat: {result}")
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
        'codec', 'decode', 'unicode', 'utf-8', 'utf8', 'utf-16', 'utf-32',
        'start byte', 'surrogate', 'unexpected end', 'can\'t decode',
    )

    @classmethod
    def _is_decode_error(cls, result: Any) -> bool:
        """True, wenn open3e einen Codec-/Dekodierungsfehler als ERR/ zurückgibt.

        Solche Fehler sind datenbedingt (z. B. Nicht-UTF-8-Bytes) und nicht
        gravierend -> als warnender Roh-Fallback statt als ERROR behandeln.
        """
        if isinstance(result, (tuple, list)) and len(result) >= 2:
            val, idstr = result[0], result[1]
            if isinstance(idstr, str) and idstr.startswith("ERR/"):
                low = str(val).lower()
                return any(marker in low for marker in cls._DECODE_MARKERS)
        return False

    def _read_and_emit_raw(self, did: int) -> Optional[Any]:
        """Liest ein DID roh (hex) und emittiert den Rohwert als Fallback."""
        try:
            raw_val, idstr = self.read_did_raw(did, binary=False)
        except Exception as exc:
            self.logger.error(f"DID {did}: Rohlesen als Fallback fehlgeschlagen: {exc}")
            return None
        self.data[did] = {"value": raw_val, "idstr": idstr}
        self._emit(did, idstr, raw_val)
        return raw_val

    def read_did(self, did: int) -> Optional[Any]:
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
                raise RuntimeError("Client ist nicht verbunden. Bitte erst connect() aufrufen.")

            try:
                result = o3e.readByDid(did, raw=False)
            except Exception as exc:
                self.logger.error(f"Fehler beim Lesen von DID {did}: {exc}", exc_info=True)
                return None

        if self._is_decode_error(result):
            self.logger.warning(
                f"DID {did}: Dekodierung fehlgeschlagen ({self._err_text(result)}); lese Rohwert als Fallback."
            )
            return self._read_and_emit_raw(did)

        self.logger.debug(f"Lese DID {did}: Ergebnis = {result}")
        return self._process_read_result(result)

    def read_dids(self, dids: List[int]) -> None:
        """Liest eine Liste von DIDs per UDS und emittiert deren Werte.

        Args:
            dids: Liste von DID-Nummern.
        """
        for did in dids:
            self.read_did(did)

    def read_all_dids(self) -> List[List[Any]]:
        """Liest alle verfuegbaren DIDs per UDS und emittiert die Werte.

        Returns:
            Liste von [did, value, idstr]_tuples.
        """
        with self._conn_lock:
            o3e = self.o3e
            if o3e is None:
                raise RuntimeError("Client ist nicht verbunden. Bitte erst connect() aufrufen.")

            try:
                data_list = o3e.readAll(raw=False) or []
            except Exception as exc:
                self.logger.error(f"Fehler beim Lesen aller DIDs: {exc}", exc_info=True)
                return []

        self.logger.debug("Lese alle DIDs: %d Eintraege", len(data_list))

        for item in data_list:
            if isinstance(item, (tuple, list)) and len(item) >= 3:
                did, value, idstr = item[:3]
                if isinstance(idstr, str) and idstr.startswith("ERR/"):
                    # Decode-Fehler -> Rohwert nachziehen; sonstiger ERR -> überspringen.
                    probe = (value, idstr, did)
                    if self._is_decode_error(probe):
                        self.logger.warning(
                            f"DID {did}: Dekodierung fehlgeschlagen ({value}); lese Rohwert als Fallback."
                        )
                        self._read_and_emit_raw(did)
                    else:
                        self.logger.error(f"Fehler bei DID {did}: {value}")
                    continue
                self.data[did] = {"value": value, "idstr": idstr}
                self._emit(did, idstr, value)
            else:
                self.logger.warning("Unerwartetes DID-Format in readAll: %r", item)
        return data_list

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
                raise RuntimeError("Client ist nicht verbunden. Bitte erst connect() aufrufen.")
            return o3e.readPure(did, binary=binary)

    def write_did(
        self,
        did: int,
        value: Any,
        raw: bool = False,
        use_service_77: bool = False,
        sub: Optional[Any] = None,
        read_ecu: Optional[Any] = None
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
                raise RuntimeError("Client ist nicht verbunden. Bitte erst connect() aufrufen.")

            try:
                success, code = o3e.writeByDid(
                    did=did,
                    val=value,
                    raw=raw,
                    useService77=use_service_77,
                    sub=sub,
                    readecu=read_ecu
                )
            except Exception as exc:
                self.logger.error(f"Fehler beim Schreiben auf DID {did}: {exc}", exc_info=True)
                return False

        if isinstance(code, str) and code.startswith("ERR/"):
            self.logger.error(f"Schreibfehler auf DID {did}: {success} ({code})")
            return False

        self.logger.info(f"Schreiben erfolgreich auf DID {did}: {value}")
        return True

    # =========================================================================
    # DATENZUGRIFF PER KLARTEXT-NAME (Name-based Access)
    # =========================================================================

    def lookup_did(self, name: str) -> Optional[int]:
        """Liefert die DID-Nummer zu einem Klartext-Namen in O(1).

        Args:
            name: Klartext-Name der DID.

        Returns:
            Die DID-Nummer oder None, falls nicht gefunden.
        """
        if not isinstance(name, str) or not name:
            return None
        with self._cb_lock:
            return self._name_to_did_map.get(name.lower())

    def read_by_name(self, name: str) -> Optional[Any]:
        """Liest einen einzelnen Datenpunkt anhand seines Klartext-Namens.

        Args:
            name: Klartext-Name der DID.

        Returns:
            Den gelesenen Wert oder None.
        """
        did = self.lookup_did(name)
        return self.read_did(did) if did is not None else None

    def read_dids_by_name(self, names: List[str]) -> Dict[str, Any]:
        """Liest mehrere Datenpunkte anhand ihrer Klartext-Namen.

        Args:
            names: Liste von Klartext-Namen.

        Returns:
            Dictionary mit Namen als Schluessel und Werten.
        """
        results: Dict[str, Any] = {}
        for name in names:
            did = self.lookup_did(name)
            if did is not None:
                results[name] = self.read_did(did)
            else:
                self.logger.warning(f"Name '{name}' keiner DID zuordenbar.")
                results[name] = None
        return results

    # =========================================================================
    # METADATEN & INSPEKTION (Schema, Codecs & Cache)
    # =========================================================================

    def describe_did(self, did: int) -> Optional[Dict[str, Any]]:
        """Liefert die Struktur einer DID (Sub-Felder, Typen, Einheiten).

        Args:
            did: Die DID-Nummer.

        Returns:
            Codec-Info-Dict oder None.
        """
        dids = self._get_data_identifiers()
        codec = dids.get(did) if dids else None
        get_info = getattr(codec, "getCodecInfo", None) if codec else None
        return get_info() if callable(get_info) else None

    def describe_by_name(self, name: str) -> Optional[Dict[str, Any]]:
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
                get_info = getattr(codec, "getCodecInfo", None)
                if callable(get_info):
                    info = get_info()  # nur einmal aufrufen
                    if info:
                        result[did] = info

            self._cached_list_dids = result
            return dict(result)

    def _get_data_identifiers(self) -> Optional[Dict[int, Any]]:
        """Gibt das dataIdentifiers-Dict der O3Eclass-Instanz zurück.

        Nutzt einen Cache, um wiederholte Attribut-Zugriffe zu vermeiden.
        Das Dictionary wird beim erstmaligen Zugriff gecacht und bis zum
        nächsten disconnect() wiederverwendet.

        Returns:
            Optional[Dict[int, Any]]: Dictionary mit DID-Nummern als Keys
            und Codec-Objekten als Values, oder None falls nicht verbunden.
        """
        if self.o3e:
            if self._cached_data_identifiers is None:
                self._cached_data_identifiers = getattr(self.o3e, "dataIdentifiers", None)
            return self._cached_data_identifiers
        return None

    def _build_name_cache(self) -> None:
        """Baut das Name-to-DID Mapping für schnellen O(1) Zugriff auf.

        Erstellt ein Dictionary, das Klartext-DID-Namen auf ihre numerischen
        IDs abbildet. Thread-sicher durch internen Lock geschützt.

        Returns:
            None
        """
        dids = self._get_data_identifiers()
        with self._cb_lock:
            if not dids:
                self._name_to_did_map.clear()
                return

            self._name_to_did_map = {
                str(getattr(codec, "id", None)).lower(): did
                for did, codec in dids.items()
                if getattr(codec, "id", None)
            }
