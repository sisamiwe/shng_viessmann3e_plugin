from __future__ import annotations

import datetime
import json
import os
import shutil
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Tuple


EntryKey = Tuple[Any, Any]
DedupKey = Tuple[Any, Any, Any, Any, Any, bool]


class DidLogWriter:
    """Verwaltet das Schreiben und Normalisieren von DID-Status-, Info-, Service-, Warning- und Error-Logs."""

    # Mapping: (Aktuell-DID, Historie-DID, Kategoriename)
    DID_PAIRS: Tuple[Tuple[int, int, str], ...] = (
        (257, 258, 'Status'),
        (259, 260, 'Info'),
        (261, 262, 'Service'),
        (263, 264, 'Warning'),
        (265, 266, 'Error'),
    )

    ACTIVE_DID_TO_CATEGORY: Dict[int, str] = {active_did: category for active_did, _, category in DID_PAIRS}
    HISTORY_DID_TO_CATEGORY: Dict[int, str] = {history_did: category for _, history_did, category in DID_PAIRS}
    SUPPORTED_DIDS: set[int] = set(ACTIVE_DID_TO_CATEGORY) | set(HISTORY_DID_TO_CATEGORY)

    DETAIL_KEYS: Tuple[str, ...] = ('State', 'Status', 'Error', 'Info', 'Service', 'Warning', 'Fault')
    META_KEYS: Tuple[str, ...] = ('DateTime', 'Unknown', 'Level', 'Category', 'Active', 'ECU')

    # Mindestabstand zwischen Snapshot-Schreibvorgängen (Sekunden), um
    # Schreib-Amplifikation bei schnellen DID-Wechseln zu begrenzen.
    SNAPSHOT_MIN_INTERVAL: float = 5.0

    # Kompaktes Log-Format: eine Zeile je Ereignis, die ID einmal je Text.
    LOG_VERSION: int = 3
    LOG_FIELDS: Tuple[str, ...] = ('DateTime', 'Category', 'Text', 'Active', 'Unknown', 'ECU')

    def __init__(self, config_data_path: Path, logger: Any) -> None:
        self.config_data_path = Path(config_data_path)
        self.logger = logger
        # Struktur: {ecu: {category: {(id, unknown): normalized_entry}}}
        self._active_by_ecu_cat: Dict[int, Dict[str, Dict[EntryKey, Dict[str, Any]]]] = defaultdict(dict)
        # Struktur: {ecu: {category: {(id, unknown): (timestamp, datetime_str)}}}
        self._last_hist_ts_by_ecu_cat: Dict[int, Dict[str, Dict[EntryKey, Tuple[Any, Any]]]] = defaultdict(
            lambda: defaultdict(dict)
        )
        self._snapshot_loaded: bool = False
        # Kategorien, deren aktives DID in dieser Sitzung schon gelesen wurde
        # -> verhindert Fehl-'aus' durch Historien-Poll vor erstem aktivem Poll.
        self._active_seen: set = set()
        self._snapshot_dirty: bool = False
        self._last_snapshot_save: float = 0.0
        # Ereignislog im Speicher; flush() schreibt es gesammelt
        self._log_entries: List[Dict[str, Any]] | None = None
        self._log_seen: set = set()
        self._log_dirty: bool = False
        # Poll, Nachlesen und Webinterface liefern aus verschiedenen Threads
        self._log_lock = threading.Lock()

    @classmethod
    def supports_did(cls, did_id: int | None) -> bool:
        return did_id in cls.SUPPORTED_DIDS

    def handle_did_update(self, did_id: int, value: Any, ecu: int | None = None) -> bool:
        """Prüft, ob die DID für das DID-Log relevant ist, und schreibt sie ggf. fort."""
        if value is None or not self.supports_did(did_id):
            return False
        with self._log_lock:
            self.write_log_did_entries(value, did_id=did_id, ecu=ecu)
        return True

    @classmethod
    def _extract_detail_and_level(cls, entry: Dict[str, Any]) -> Tuple[Dict[str, Any], str | None]:
        for key in cls.DETAIL_KEYS:
            if isinstance(entry.get(key), dict):
                return entry[key], key

        fallback_key = next((k for k in entry if k not in cls.META_KEYS), None)
        detail = entry.get(fallback_key) if isinstance(entry.get(fallback_key), dict) else {}
        return detail, fallback_key

    @classmethod
    def _normalize_entry(
        cls, entry: Any, ecu: int | None = None, default_category: str | None = None
    ) -> Dict[str, Any] | None:
        if not isinstance(entry, dict):
            return None

        is_flat = 'DateTime' in entry and not isinstance(entry.get('DateTime'), dict)
        if is_flat:
            detail = entry
            dt: Dict[str, Any] = entry
            detected_level = None
        else:
            detail, detected_level = cls._extract_detail_and_level(entry)
            dt = entry.get('DateTime') if isinstance(entry.get('DateTime'), dict) else {}

        level = entry.get('Level') or detected_level or default_category
        return {
            'ID': detail.get('ID'),
            'Text': detail.get('Text'),
            'DateTime': dt.get('DateTime'),
            'Timestamp': dt.get('Timestamp'),
            'Unknown': entry.get('Unknown'),
            'Level': level,
            'Category': entry.get('Category') or default_category or level,
            'ECU': entry.get('ECU') if entry.get('ECU') is not None else ecu,
            'Active': entry.get('Active') if isinstance(entry.get('Active'), bool) else True,
        }

    @staticmethod
    def _entry_key(item: Dict[str, Any]) -> EntryKey:
        return (item.get('ID'), item.get('Unknown'))

    @staticmethod
    def _dedup_key(item: Dict[str, Any]) -> DedupKey:
        return (
            item.get('Category'),
            item.get('ID'),
            item.get('Unknown'),
            item.get('ECU'),
            item.get('Timestamp'),
            bool(item.get('Active')),
        )

    def _log_path(self) -> Path:
        return self.config_data_path / 'log_dids.json'

    def _snapshot_path(self) -> Path:
        return self.config_data_path / 'log_dids_active_snapshot.json'

    @classmethod
    def _snapshot_entries(cls, data: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Liefert die aktiven Meldungen eines Snapshots, aus jedem bisherigen Format.

        Raises:
            ValueError, KeyError, TypeError, AttributeError: Wenn der Inhalt nicht lesbar ist.
        """
        if data.get('Version') == cls.LOG_VERSION:
            return cls.decode_log(data)

        entries = []
        for ecu_str, categories in data['ByEcu'].items():
            if isinstance(categories, list):
                categories = {'Status': categories}
            for category, raw_entries in categories.items():
                for raw in raw_entries:
                    norm = cls._normalize_entry(raw, ecu=int(ecu_str), default_category=category)
                    if norm and norm.get('ID') is not None:
                        entries.append(norm)
        return entries

    def _load_snapshot(self) -> None:
        if self._snapshot_loaded:
            return
        self._snapshot_loaded = True

        snap_path = self._snapshot_path()
        legacy_snap_path = self.config_data_path / 'did_257_snapshot.json'
        if not snap_path.exists() and legacy_snap_path.exists():
            snap_path = legacy_snap_path

        if not snap_path.exists():
            return

        try:
            entries = self._snapshot_entries(json.loads(snap_path.read_text(encoding='utf-8')))
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            self.logger.warning(f'DID-Active-Snapshot konnte nicht geladen werden: {exc}')
            return

        for entry in entries:
            categories = self._active_by_ecu_cat[entry.get('ECU') or 0]
            categories.setdefault(entry.get('Category'), {})[self._entry_key(entry)] = entry

    def _mark_snapshot_dirty(self) -> None:
        """Merkt eine geänderte aktiven Menge und schreibt den Snapshot getaktet."""
        self._snapshot_dirty = True
        if time.monotonic() - self._last_snapshot_save >= self.SNAPSHOT_MIN_INTERVAL:
            self._save_snapshot()

    def flush(self) -> None:
        """Schreibt ausstehende Änderungen an Log und Snapshot (Ende eines Poll-Laufs, Stop)."""
        with self._log_lock:
            if self._log_dirty and self._write_log(self._log_path(), self._log_entries):
                self._log_dirty = False
            if self._snapshot_dirty:
                self._save_snapshot()

    def _save_snapshot(self) -> None:
        entries = [
            entry
            for categories in self._active_by_ecu_cat.values()
            for active in categories.values()
            for entry in active.values()
        ]
        if self._write_log(self._snapshot_path(), entries):
            self._snapshot_dirty = False
            self._last_snapshot_save = time.monotonic()

    @staticmethod
    def _local_datetime(timestamp: Any) -> str | None:
        """Lokale Zeit zu einem Zeitstempel in Millisekunden oder None."""
        if not isinstance(timestamp, (int, float)):
            return None
        try:
            return datetime.datetime.fromtimestamp(timestamp // 1000).strftime('%Y-%m-%d %H:%M:%S')
        except (OverflowError, OSError, ValueError):
            return None

    @staticmethod
    def _default_level(category: Any) -> Any:
        return 'State' if category == 'Status' else category

    @classmethod
    def _timestamp_text(cls, timestamp: Any) -> str | None:
        """Lokale Zeit mit Millisekunden, sofern der Zeitstempel welche hat."""
        text = cls._local_datetime(timestamp)
        if text is None or not timestamp % 1000:
            return text
        return f'{text}.{int(timestamp % 1000):03d}'

    @staticmethod
    def _parse_timestamp(text: str | None) -> int | None:
        """Gegenstueck zu _timestamp_text: Zeitstempel in Millisekunden."""
        if text is None:
            return None
        seconds, _, millis = text.partition('.')
        moment = datetime.datetime.strptime(seconds, '%Y-%m-%d %H:%M:%S')
        return int(moment.timestamp()) * 1000 + int(millis or 0)

    @classmethod
    def encode_log(cls, entries: List[Dict[str, Any]]) -> str:
        """Serialisiert Ereignisse verlustfrei und zeilenweise.

        Die ``ID`` steht einmal je Text in ``IDs``, ``Timestamp`` und ``Level``
        werden beim Lesen abgeleitet. Weicht ein Wert davon ab, steht er als
        Dict am Ende der jeweiligen Zeile.
        """

        def dump(value: Any) -> str:
            return json.dumps(value, ensure_ascii=False, separators=(', ', ': '))

        ids: Dict[str, Any] = {}
        rows: List[str] = []
        for entry in entries:
            name = entry.get('Text')
            if isinstance(name, str):
                ids.setdefault(name, entry.get('ID'))
            when = cls._timestamp_text(entry.get('Timestamp'))
            derived = {
                'ID': ids.get(name),
                'Timestamp': cls._parse_timestamp(when),
                'DateTime': when.partition('.')[0] if when else None,
                'Level': cls._default_level(entry.get('Category')),
            }
            active = 'an' if entry.get('Active') else 'aus'
            row = [when, entry.get('Category'), name, active, entry.get('Unknown'), entry.get('ECU')]
            extra = {key: entry.get(key) for key, value in derived.items() if entry.get(key) != value}
            if extra:
                row.append(extra)
            rows.append(dump(row))

        id_lines = ',\n'.join(f'  {dump(name)}: {dump(value)}' for name, value in sorted(ids.items()))
        return (
            f'{{"Version":{cls.LOG_VERSION},\n'
            f'"Count": {len(rows)},\n'
            f'"Fields": {dump(cls.LOG_FIELDS)},\n'
            f'"IDs": {{\n{id_lines}\n}},\n'
            '"ListEntries": [\n' + ',\n'.join(rows) + '\n]}\n'
        )

    @classmethod
    def decode_log(cls, data: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Liefert die Ereignisse als Dicts, aus jedem bisherigen Format.

        Raises:
            ValueError, KeyError, TypeError: Wenn der Inhalt nicht lesbar ist.
        """
        if data.get('Version') != cls.LOG_VERSION:
            entries = [cls._normalize_entry(raw) for raw in data['ListEntries']]
            if not all(entries):
                raise ValueError('unbekannter Eintrag im Log')
            return entries

        fields = data['Fields']
        entries = []
        for row in data['ListEntries']:
            entry = dict(zip(fields, row))
            when = entry['DateTime']
            entry['Active'] = entry['Active'] == 'an'
            entry['ID'] = data['IDs'].get(entry['Text'])
            entry['Timestamp'] = cls._parse_timestamp(when)
            entry['DateTime'] = when.partition('.')[0] if when else None
            entry['Level'] = cls._default_level(entry['Category'])
            if len(row) > len(fields):
                entry.update(row[len(fields)])
            entries.append(entry)
        return entries

    def _load_existing_entries(self, path: Path) -> List[Dict[str, Any]] | None:
        """Liest das Log. None bedeutet: vorhanden, aber nicht lesbar."""
        if not path.exists():
            return []
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            entries = self.decode_log(data)
            if data.get('Version') != self.LOG_VERSION:
                # Original einmalig behalten, bevor es im neuen Format ueberschrieben wird
                backup = path.with_name(f'{path.stem}.v1{path.suffix}')
                if not backup.exists():
                    shutil.copy2(path, backup)
            return entries
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            self.logger.error(f'Log-File {path} nicht lesbar, es wird nicht ueberschrieben: {exc}')
            return None

    def _write_log(self, path: Path, entries: List[Dict[str, Any]]) -> bool:
        """Schreibt Meldungen atomar im Zeilenformat, True bei Erfolg."""
        tmp_path = path.with_name(path.name + '.tmp')
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path.write_text(self.encode_log(entries), encoding='utf-8')
            os.replace(tmp_path, path)
        except OSError as exc:
            self.logger.error(f'{path.name} schreiben fehlgeschlagen: {exc}')
            return False
        return True

    def _needs_conversion(self, path: Path) -> bool:
        """True, wenn die Datei vorhanden ist und nicht im aktuellen Format vorliegt."""
        marker = f'{{"Version":{self.LOG_VERSION},'
        try:
            with path.open(encoding='utf-8') as fh:
                return fh.read(len(marker)) != marker
        except FileNotFoundError:
            return False
        except (OSError, UnicodeDecodeError):
            return True  # das Laden meldet die Ursache

    def convert_log(self) -> None:
        """Stellt Ereignislog und Snapshot auf das aktuelle Format um."""
        log_path = self.config_data_path / 'log_dids.json'
        with self._log_lock:
            old_snapshot = self.config_data_path / 'did_active_snapshot.json'
            if old_snapshot.exists() and not self._snapshot_path().exists():
                try:
                    os.replace(old_snapshot, self._snapshot_path())
                except OSError as exc:
                    self.logger.error(f'{old_snapshot.name} umbenennen fehlgeschlagen: {exc}')

            if self._needs_conversion(log_path):
                entries = self._load_existing_entries(log_path)
                if entries is not None and self._write_log(log_path, entries):
                    self.logger.info(f'Ereignislog auf das aktuelle Format umgestellt ({len(entries)} Eintraege).')

            if self._needs_conversion(self._snapshot_path()):
                try:
                    self._snapshot_entries(json.loads(self._snapshot_path().read_text(encoding='utf-8')))
                except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                    self.logger.warning(f'DID-Active-Snapshot nicht lesbar, keine Umstellung: {exc}')
                    return
                self._load_snapshot()
                self._save_snapshot()

    def _build_activated_entry(
        self, item: Dict[str, Any], hist_map: Dict[EntryKey, Tuple[Any, Any]], now_str: str, now_ts: int
    ) -> Dict[str, Any]:
        # Ereignis-Zeitstempel: primär der Eintrag selbst (aktives DID trägt ihn),
        # sonst der Historien-Zeitstempel, zuletzt die Erkennungszeit.
        h_ts, h_dt = hist_map.get(self._entry_key(item), (None, None))
        return {
            **item,
            'DateTime': item.get('DateTime') or h_dt or now_str,
            'Timestamp': item.get('Timestamp') or h_ts or now_ts,
            'Active': True,
        }

    def _process_active_did(
        self, raw_entries: List[Any], category: str, ecu: int | None, ecu_key: int, now_str: str, now_ts: int
    ) -> List[Dict[str, Any]]:
        current_active: Dict[EntryKey, Dict[str, Any]] = {}
        for raw in raw_entries:
            norm = self._normalize_entry(raw, ecu=ecu, default_category=category)
            if norm and norm.get('ID') is not None:
                norm['Active'] = True
                current_active[self._entry_key(norm)] = norm

        ecu_cats = self._active_by_ecu_cat[ecu_key]
        has_prev = category in ecu_cats
        prev_active = ecu_cats.get(category, {})
        hist_map = self._last_hist_ts_by_ecu_cat[ecu_key][category]
        self._active_seen.add((ecu_key, category))

        # neu im aktiven DID -> 'an' (beim ersten Poll alle)
        to_add = [
            self._build_activated_entry(item, hist_map, now_str, now_ts)
            for k, item in current_active.items()
            if k not in prev_active
        ]
        # aus dem aktiven DID gefallen -> 'aus'
        # Ereignis-Zeitstempel bleibt der des Eintrags, damit das 'aus'-Ereignis
        # mit dem korrespondierenden Historien-Eintrag dedupliziert.
        to_add += [{**item, 'Active': False} for k, item in prev_active.items() if k not in current_active]
        changed = bool(to_add)

        if changed or not has_prev:
            ecu_cats[category] = current_active
            self._mark_snapshot_dirty()

        return to_add

    def _process_history_did(
        self, raw_entries: List[Any], category: str | None, ecu: int | None, ecu_key: int
    ) -> List[Dict[str, Any]]:
        to_add: List[Dict[str, Any]] = []
        # Kategorien-Status für diese ECU.
        active_map = self._active_by_ecu_cat.get(ecu_key, {})
        known = (ecu_key, category) in self._active_seen if category is not None else False
        active_keys = set(active_map.get(category, {})) if (category is not None and known) else set()

        for raw in raw_entries:
            norm = self._normalize_entry(raw, ecu=ecu, default_category=category)
            if not norm or norm.get('ID') is None:
                continue

            k = self._entry_key(norm)
            if category is not None:
                self._remember_history_timestamp(ecu_key, category, k, norm)

                # Vor dem ersten aktiven Poll ist der An/Aus-Zustand unbekannt:
                # noch kein 'aus' protokollieren, sonst Fehlereignisse.
                # Solange eine Message im aktiven DID steht, ist sie 'an' und wird
                # dort behandelt. Nur wenn sie NICHT aktiv ist, ist sie 'aus'.
                if not known or k in active_keys:
                    continue

            norm['Active'] = False
            to_add.append(norm)

        return to_add

    def _remember_history_timestamp(self, ecu_key: int, category: str, k: EntryKey, norm: Dict[str, Any]) -> None:
        """Keep the newest history timestamp of a message, used for 'on' events of the active DID."""
        ts = norm.get('Timestamp') or 0
        hist = self._last_hist_ts_by_ecu_cat[ecu_key][category]
        prev_ts = hist.get(k, (0, None))[0] or 0
        if ts >= prev_ts:
            hist[k] = (norm.get('Timestamp'), norm.get('DateTime'))

    def write_log_did_entries(self, value: Any, did_id: int | None = None, ecu: int | None = None) -> None:
        if not isinstance(value, dict) or not isinstance(value.get('ListEntries'), list):
            return

        self._load_snapshot()

        ecu_key = ecu if ecu is not None else 0
        now_local = datetime.datetime.now().astimezone()
        now_str = now_local.strftime('%Y-%m-%d %H:%M:%S')
        now_ts = int(now_local.timestamp() * 1000)

        active_category = self.ACTIVE_DID_TO_CATEGORY.get(did_id) if did_id is not None else None
        history_category = self.HISTORY_DID_TO_CATEGORY.get(did_id) if did_id is not None else None

        if active_category is not None:
            to_add = self._process_active_did(
                raw_entries=value['ListEntries'],
                category=active_category,
                ecu=ecu,
                ecu_key=ecu_key,
                now_str=now_str,
                now_ts=now_ts,
            )
        else:
            to_add = self._process_history_did(
                raw_entries=value['ListEntries'], category=history_category, ecu=ecu, ecu_key=ecu_key
            )

        if not to_add or not self._ensure_log_entries():
            return

        if not self._add_new_entries(to_add) and self._log_path().exists():
            return

        self._log_entries.sort(key=self._sort_key)
        self._log_dirty = True

    def _ensure_log_entries(self) -> bool:
        """Load the existing log once; False if it cannot be read."""
        if self._log_entries is None:
            self._log_entries = self._load_existing_entries(self._log_path())
            if self._log_entries is None:
                return False
            self._log_seen = {self._dedup_key(e) for e in self._log_entries}
        return True

    def _add_new_entries(self, entries: List[Dict[str, Any]]) -> bool:
        """Append the entries not logged yet; True if there was any."""
        added_any = False
        for item in entries:
            key = self._dedup_key(item)
            if key not in self._log_seen:
                self._log_entries.append(item)
                self._log_seen.add(key)
                added_any = True
        return added_any

    @staticmethod
    def _sort_key(entry: Dict[str, Any]) -> Tuple[float, str]:
        """Order of the log: by timestamp, then by date and time."""
        timestamp, date_time = entry.get('Timestamp'), entry.get('DateTime')
        if not isinstance(timestamp, (int, float)):
            timestamp = 0
        if not isinstance(date_time, str):
            date_time = ''
        return timestamp, date_time
