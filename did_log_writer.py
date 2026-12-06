from __future__ import annotations

import datetime
import json
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


EntryKey = Tuple[Any, Any]
DedupKey = Tuple[Any, Any, Any, Any, Any, bool]


class DidLogWriter:
    """Verwaltet das Schreiben und Normalisieren von DID-Status-, Info-, Service-, Warning- und Error-Logs."""

    # Mapping: (Aktuell-DID, Historie-DID, Kategoriename)
    DID_PAIRS: Tuple[Tuple[int, int, str], ...] = (
        (257, 258, "Status"),
        (259, 260, "Info"),
        (261, 262, "Service"),
        (263, 264, "Warning"),
        (265, 266, "Error"),
    )

    ACTIVE_DID_TO_CATEGORY: Dict[int, str] = {
        active_did: category for active_did, _, category in DID_PAIRS
    }
    HISTORY_DID_TO_CATEGORY: Dict[int, str] = {
        history_did: category for _, history_did, category in DID_PAIRS
    }
    SUPPORTED_DIDS: set[int] = set(ACTIVE_DID_TO_CATEGORY) | set(HISTORY_DID_TO_CATEGORY)

    DETAIL_KEYS: Tuple[str, ...] = ("State", "Status", "Error", "Info", "Service", "Warning", "Fault")
    META_KEYS: Tuple[str, ...] = ("DateTime", "Unknown", "Level", "Category", "Active", "ECU")

    # Mindestabstand zwischen Snapshot-Schreibvorgängen (Sekunden), um
    # Schreib-Amplifikation bei schnellen DID-Wechseln zu begrenzen.
    SNAPSHOT_MIN_INTERVAL: float = 5.0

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

    @classmethod
    def supports_did(cls, did_id: Optional[int]) -> bool:
        return did_id in cls.SUPPORTED_DIDS

    def handle_did_update(
        self,
        did_id: int,
        value: Any,
        ecu: Optional[int] = None,
        log_file: Optional[str] = None,
    ) -> bool:
        """Prüft, ob die DID für das DID-Log relevant ist, und schreibt sie ggf. fort."""
        if value is None or not self.supports_did(did_id):
            return False
        self.write_log_did_entries(value, log_file=log_file, did_id=did_id, ecu=ecu)
        return True

    @classmethod
    def _extract_detail_and_level(cls, entry: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[str]]:
        for key in cls.DETAIL_KEYS:
            if isinstance(entry.get(key), dict):
                return entry[key], key

        fallback_key = next((k for k in entry if k not in cls.META_KEYS), None)
        detail = entry.get(fallback_key) if isinstance(entry.get(fallback_key), dict) else {}
        return detail, fallback_key

    @classmethod
    def _normalize_entry(
        cls,
        entry: Any,
        ecu: Optional[int] = None,
        default_category: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        if not isinstance(entry, dict):
            return None

        is_flat = "DateTime" in entry and not isinstance(entry.get("DateTime"), dict)
        if is_flat:
            detail = entry
            dt: Dict[str, Any] = entry
            detected_level = None
        else:
            detail, detected_level = cls._extract_detail_and_level(entry)
            dt = entry.get("DateTime") if isinstance(entry.get("DateTime"), dict) else {}

        level = entry.get("Level") or detected_level or default_category
        return {
            "ID": detail.get("ID"),
            "Text": detail.get("Text"),
            "DateTime": dt.get("DateTime"),
            "Timestamp": dt.get("Timestamp"),
            "Unknown": entry.get("Unknown"),
            "Level": level,
            "Category": entry.get("Category") or default_category or level,
            "ECU": entry.get("ECU") if entry.get("ECU") is not None else ecu,
            "Active": entry.get("Active") if isinstance(entry.get("Active"), bool) else True,
        }

    @staticmethod
    def _entry_key(item: Dict[str, Any]) -> EntryKey:
        return (item.get("ID"), item.get("Unknown"))

    @staticmethod
    def _dedup_key(item: Dict[str, Any]) -> DedupKey:
        return (
            item.get("Category"),
            item.get("ID"),
            item.get("Unknown"),
            item.get("ECU"),
            item.get("Timestamp"),
            bool(item.get("Active")),
        )

    def _snapshot_path(self) -> Path:
        return self.config_data_path / "did_active_snapshot.json"

    def _load_snapshot(self) -> None:
        if self._snapshot_loaded:
            return
        self._snapshot_loaded = True

        snap_path = self._snapshot_path()
        legacy_snap_path = self.config_data_path / "did_257_snapshot.json"
        if not snap_path.exists() and legacy_snap_path.exists():
            snap_path = legacy_snap_path

        if not snap_path.exists():
            return

        try:
            snap_data = json.loads(snap_path.read_text(encoding="utf-8"))
            by_ecu = snap_data.get("ByEcu", {}) if isinstance(snap_data, dict) else {}
            for ecu_str, cat_or_entries in by_ecu.items():
                ecu_int = int(ecu_str)
                categories = {"Status": cat_or_entries} if isinstance(cat_or_entries, list) else cat_or_entries
                if not isinstance(categories, dict):
                    continue

                for category, entries in categories.items():
                    if not isinstance(entries, list):
                        continue
                    cat_map: Dict[EntryKey, Dict[str, Any]] = {}
                    for raw in entries:
                        norm = self._normalize_entry(raw, ecu=ecu_int, default_category=category)
                        if norm and norm.get("ID") is not None:
                            cat_map[self._entry_key(norm)] = norm
                    self._active_by_ecu_cat[ecu_int][category] = cat_map
        except (json.JSONDecodeError, OSError, ValueError) as exc:
            self.logger.warning(f"DID-Active-Snapshot konnte nicht geladen werden: {exc}")

    def _mark_snapshot_dirty(self) -> None:
        """Merkt eine geänderte aktiven Menge und schreibt den Snapshot getaktet."""
        self._snapshot_dirty = True
        if time.monotonic() - self._last_snapshot_save >= self.SNAPSHOT_MIN_INTERVAL:
            self._save_snapshot()

    def flush(self) -> None:
        """Erzwingt das Schreiben eines ausstehenden Snapshots (z. B. beim Stop)."""
        if self._snapshot_dirty:
            self._save_snapshot()

    def _save_snapshot(self) -> None:
        snap_path = self._snapshot_path()
        payload = {
            "UpdatedAt": datetime.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S"),
            "ByEcu": {
                str(ecu): {
                    category: list(entries.values())
                    for category, entries in cat_dict.items()
                }
                for ecu, cat_dict in self._active_by_ecu_cat.items()
            },
        }
        try:
            snap_path.parent.mkdir(parents=True, exist_ok=True)
            snap_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            self._snapshot_dirty = False
            self._last_snapshot_save = time.monotonic()
        except OSError as exc:
            self.logger.error(f"DID-Active-Snapshot schreiben fehlgeschlagen: {exc}")

    def _load_existing_entries(self, path: Path) -> List[Dict[str, Any]]:
        if not path.exists():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            raw_entries = data.get("ListEntries", []) if isinstance(data, dict) else []
            return [norm for e in raw_entries if (norm := self._normalize_entry(e))]
        except (json.JSONDecodeError, OSError):
            return []

    def _build_activated_entry(
        self,
        item: Dict[str, Any],
        hist_map: Dict[EntryKey, Tuple[Any, Any]],
        now_str: str,
        now_ts: int,
    ) -> Dict[str, Any]:
        # Ereignis-Zeitstempel: primär der Eintrag selbst (aktives DID trägt ihn),
        # sonst der Historien-Zeitstempel, zuletzt die Erkennungszeit.
        h_ts, h_dt = hist_map.get(self._entry_key(item), (None, None))
        return {
            **item,
            "DateTime": item.get("DateTime") or h_dt or now_str,
            "Timestamp": item.get("Timestamp") or h_ts or now_ts,
            "Active": True,
        }

    def _process_active_did(
        self,
        raw_entries: List[Any],
        category: str,
        ecu: Optional[int],
        ecu_key: int,
        now_str: str,
        now_ts: int,
    ) -> List[Dict[str, Any]]:
        current_active: Dict[EntryKey, Dict[str, Any]] = {}
        for raw in raw_entries:
            norm = self._normalize_entry(raw, ecu=ecu, default_category=category)
            if norm and norm.get("ID") is not None:
                norm["Active"] = True
                current_active[self._entry_key(norm)] = norm

        ecu_cats = self._active_by_ecu_cat[ecu_key]
        has_prev = category in ecu_cats
        prev_active = ecu_cats.get(category, {})
        hist_map = self._last_hist_ts_by_ecu_cat[ecu_key][category]
        self._active_seen.add((ecu_key, category))

        to_add: List[Dict[str, Any]] = []
        changed = False

        if not has_prev:
            changed = bool(current_active)
            for item in current_active.values():
                to_add.append(self._build_activated_entry(item, hist_map, now_str, now_ts))
        else:
            # neu im aktiven DID -> 'an'
            for k, item in current_active.items():
                if k not in prev_active:
                    changed = True
                    to_add.append(self._build_activated_entry(item, hist_map, now_str, now_ts))

            # aus dem aktiven DID gefallen -> 'aus'
            # Ereignis-Zeitstempel bleibt der des Eintrags, damit das 'aus'-Ereignis
            # mit dem korrespondierenden Historien-Eintrag dedupliziert.
            for k, item in prev_active.items():
                if k not in current_active:
                    changed = True
                    to_add.append({**item, "Active": False})

        if changed or not has_prev:
            ecu_cats[category] = current_active
            self._mark_snapshot_dirty()

        return to_add

    def _process_history_did(
        self,
        raw_entries: List[Any],
        category: Optional[str],
        ecu: Optional[int],
        ecu_key: int,
    ) -> List[Dict[str, Any]]:
        to_add: List[Dict[str, Any]] = []
        # Kategorien-Status für diese ECU.
        active_map = self._active_by_ecu_cat.get(ecu_key, {})
        known = (ecu_key, category) in self._active_seen if category is not None else False
        active_keys = set(active_map.get(category, {})) if (category is not None and known) else set()

        for raw in raw_entries:
            norm = self._normalize_entry(raw, ecu=ecu, default_category=category)
            if not norm or norm.get("ID") is None:
                continue

            k = self._entry_key(norm)
            if category is not None:
                # Historien-Zeitstempel pflegen (Referenz für 'an'-Ereignisse des aktiven DIDs).
                ts = norm.get("Timestamp") or 0
                prev_ts = self._last_hist_ts_by_ecu_cat[ecu_key][category].get(k, (0, None))[0] or 0
                if ts >= prev_ts:
                    self._last_hist_ts_by_ecu_cat[ecu_key][category][k] = (
                        norm.get("Timestamp"),
                        norm.get("DateTime"),
                    )

                # Vor dem ersten aktiven Poll ist der An/Aus-Zustand unbekannt:
                # noch kein 'aus' protokollieren, sonst Fehlereignisse.
                if not known:
                    continue
                # Solange eine Message im aktiven DID steht, ist sie 'an' und wird
                # dort behandelt. Nur wenn sie NICHT aktiv ist, ist sie 'aus'.
                if k in active_keys:
                    continue

            norm["Active"] = False
            to_add.append(norm)

        return to_add

    def write_log_did_entries(
        self,
        value: Any,
        log_file: Optional[str] = None,
        did_id: Optional[int] = None,
        ecu: Optional[int] = None,
    ) -> None:
        if not isinstance(value, dict) or not isinstance(value.get("ListEntries"), list):
            return

        self._load_snapshot()

        ecu_key = ecu if ecu is not None else 0
        now_local = datetime.datetime.now().astimezone()
        now_str = now_local.strftime("%Y-%m-%d %H:%M:%S")
        now_ts = int(now_local.timestamp() * 1000)

        active_category = self.ACTIVE_DID_TO_CATEGORY.get(did_id) if did_id is not None else None
        history_category = self.HISTORY_DID_TO_CATEGORY.get(did_id) if did_id is not None else None

        if active_category is not None:
            to_add = self._process_active_did(
                raw_entries=value["ListEntries"],
                category=active_category,
                ecu=ecu,
                ecu_key=ecu_key,
                now_str=now_str,
                now_ts=now_ts,
            )
        else:
            to_add = self._process_history_did(
                raw_entries=value["ListEntries"],
                category=history_category,
                ecu=ecu,
                ecu_key=ecu_key,
            )

        if not to_add:
            return

        path = Path(log_file) if log_file else self.config_data_path / "log_dids.json"
        existing = self._load_existing_entries(path)
        seen = {self._dedup_key(e) for e in existing}

        added_any = False
        for item in to_add:
            key = self._dedup_key(item)
            if key not in seen:
                existing.append(item)
                seen.add(key)
                added_any = True

        if not added_any and path.exists():
            return

        existing.sort(
            key=lambda e: (
                e.get("Timestamp") if isinstance(e.get("Timestamp"), (int, float)) else 0,
                e.get("DateTime") if isinstance(e.get("DateTime"), str) else "",
            )
        )

        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps({"Count": len(existing), "ListEntries": existing}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError as exc:
            self.logger.error(f"Log-File schreiben fehlgeschlagen: {exc}")
