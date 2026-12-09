from __future__ import annotations

"""Abgeleitete, monoton steigende Gesamtzaehler fuer die Energie.

Die Viessmann-3E-Waermepumpe fuehrt keinen Lebenszeit-Gesamtzaehler. Pro
Energieart liefert sie nur zeitraumbezogene Bucket-Zaehler (Tag/Monat/Jahr),
die am jeweiligen Periodenwechsel auf 0 zuruecksetzen (z. B. ``CurrentYear``
springt am 1. Januar auf 0).

Dieses Modul baut daraus pro Geraet (ECU) und Energieart einen stets
steigenden Gesamtzaehler in kWh:

    total = baseline + CurrentYear

``baseline`` ist die Summe aller bereits abgeschlossenen Jahre und wird
persistiert. Beim Jahreswechsel wird das von der Heizung gelieferte
``PastYear`` (authoritativ, auch wenn der Jahresend-Peak verpasst wurde)
genau einmal in ``baseline`` eingebucht. Da ``CurrentYear``/``PastYear`` bei
jedem Read neu aus der Heizung abgeleitet werden und nur ``baseline`` aus dem
Zustand kommt, ist die Berechnung restart-sicher und innerhalb eines Jahres
idempotent.

Es werden zwei Gruppen von Zaehlern gebildet:

* Verbrauchte Energie (Eingang): ``heating_in``, ``dhw_in``, ``cooling_in``
  -> Summenwert ``total_in``.
* Erzeugte Waerme (Ausgang): ``heating_out``, ``dhw_out``, ``cooling_out``
  -> Summenwert ``total_out``.

Beide Gruppen verwenden exakt denselben Algorithmus; sie teilen sich nur den
Zustandsschluessel, damit Verbrauch und Erzeugung getrennt auflaufen.

Reine Kernlogik ohne SmartHomeNG-Abhaengigkeit: Logger und Persistenzpfad
werden injiziert, damit die Klasse unabhaengig getestet werden kann.
"""

import datetime
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

_module_logger = logging.getLogger("total_counters")

# Energiearten und ihre Quell-DIDs.
#
# Aggregat-DIDs liefern 6 skalare kWh-Felder (heute/7Tage/Monat/Monat_prev/
# Jahr/Jahr_prev) und sind die Primaerquelle. Die Jahres-Matrizen werden nur
# fuer eine optionale Kreuzpruefung (``crosscheck``) gelesen.
#
# Verbrauchte Energie (Eingang: Strom/Gas in die Waermepumpe)
# Erzeugte Energie  (Ausgang: Waerme/Strom, die das Geraet bereitstellt)
AGGREGATE_DIDS: Dict[int, str] = {
    # --- Verbrauch ---
    548: "heating_in",   # EnergyConsumptionCentralHeating
    565: "dhw_in",       # EnergyConsumptionDomesticHotWater
    566: "cooling_in",   # EnergyConsumptionCooling
    # --- Erzeugung ---
    1211: "heating_out",     # GeneratedCentralHeatingOutput
    1391: "dhw_out",         # GeneratedDomesticHotWaterOutput
    2529: "cooling_out",     # GeneratedCoolingOutput
}
YEAR_MATRIX_DIDS: Dict[int, str] = {
    # --- Verbrauch ---
    1316: "heating_in",  # EnergyConsumptionCentralHeatingYearMatrix
    1333: "dhw_in",      # EnergyConsumptionDomesticHotWaterYearMatrix
    1334: "cooling_in",  # EnergyConsumptionCoolingYearMatrix
    # --- Erzeugung ---
    1337: "heating_out",     # GeneratedCentralHeatingOutputYearMatrix
    1393: "dhw_out",         # GeneratedDomesticHotWaterOutputYearMatrix
    2528: "cooling_out",     # GeneratedCoolingOutputYearMatrix
}

CLOCK_DID: int = 923  # RealTimeClockStatus (Jahr fuer Roll-Over-Erkennung)

# Die Aggregat-Felder enthalten schon den skalaren Wert (open3e wendet
# scale=10 an) und muessen nur unter diesem Schluessel ausgelesen werden.
CUR_FIELD = "CurrentYear"
PREV_FIELD = "PastYear"

# Feldnamen in den Jahres-Matrizen.
MATRIX_CUR_FIELD = "CurrentYear"
MATRIX_PREV_FIELD = "LastYear"

# Verbrauchte Energie: Einzelarten und der daraus gebildete Summenwert "total_in".
CONSUMPTION_ARTS: Tuple[str, ...] = ("heating_in", "dhw_in", "cooling_in")
# Erzeugte Waerme: Einzelarten und der Summenwert "total_out".
GENERATED_HEAT_ARTS: Tuple[str, ...] = ("heating_out", "dhw_out", "cooling_out")

# Alle Zustandsarten (Verbrauch + Erzeugung).
ARTS: Tuple[str, ...] = CONSUMPTION_ARTS + GENERATED_HEAT_ARTS

# Summenwerte, die zusaetzlich zu den Einzelarten berechnet werden.
TOTAL_ARTS: Tuple[str, ...] = CONSUMPTION_ARTS
OUT_TOTAL_ARTS: Tuple[str, ...] = GENERATED_HEAT_ARTS

STATE_VERSION = 1


def _scalar_field(value: Any, name: str) -> Optional[float]:
    """Liest ein skalares numerisches Feld aus einem dekodierten Dict."""
    if not isinstance(value, dict):
        return None
    raw = value.get(name)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return float(raw)


def _sum_numeric(node: Any) -> Optional[float]:
    """Summiert rekursiv alle numerischen Blaetter unter ``node``.

    Robust gegen die wechselnden Dekodier-Formen von open3e (dict nach Name,
    dict mit ``ListEntries`` oder schlichte Liste). Liefert None, wenn keine
    numerischen Werte gefunden werden.
    """
    total = 0.0
    found = False

    def walk(obj: Any) -> None:
        nonlocal total, found
        if isinstance(obj, bool):
            return
        if isinstance(obj, (int, float)):
            total += float(obj)
            found = True
        elif isinstance(obj, dict):
            for v in obj.values():
                walk(v)
        elif isinstance(obj, (list, tuple)):
            for v in obj:
                walk(v)

    walk(node)
    return total if found else None


def _extract_year(value: Any) -> Optional[int]:
    """Versucht, ein 4-stelliges Jahr aus einem RealTimeClock-Wert zu lesen.

    Bevorzugt Datumsfelder; maessig defensiv, da der Rechner als Fallback
    dient. Findet kein plausibles Jahr (2000-2099), wird None zurueckgegeben.
    """
    text = ""
    if isinstance(value, dict):
        for key in ("DateTime", "Date", "Year"):
            if key in value:
                text = str(value[key])
                break
        if not text:
            text = str(value)
    else:
        text = str(value)

    match = re.search(r"\b(20\d{2})\b", text)
    return int(match.group(1)) if match else None


class EnergyTotalizer:
    """Berechnet und persistiert monotone Gesamtzaehler je ECU und Energieart.

    Verhalten: Beim Erstlauf wird das von der Heizung gelieferte Vorjahr stets in
    die Basis uebernommen (feste Regel, nicht konfigurierbar).

    Args:
        config_data_path: Verzeichnis fuer die Zustandsdatei.
        logger: Logger (kann None sein -> Modul-Logger).
        crosscheck: Jahres-Matrizen gegen die Aggregate abgleichen und bei
            Abweichung warnen (erfordert Lesen der Matrix-DIDs).
        save_min_interval: Mindestabstand zwischen Zustandsschreibvorgaengen (s).
    """

    def __init__(
        self,
        config_data_path: Path | str,
        logger: Any = None,
        *,
        crosscheck: bool = True,
        save_min_interval: float = 30.0,
    ) -> None:
        self.config_data_path = Path(config_data_path)
        self.logger = logger or _module_logger
        # Vorjahr beim Erstlauf immer in die Basis uebernehmen (feste Regel).
        self.seed_prev_year = True
        self.crosscheck = crosscheck
        self.save_min_interval = save_min_interval

        # { (ecu:int, art:str) -> {"baseline":float,"year":int|None,"last":float} }
        self._state: Dict[Tuple[int, str], Dict[str, Any]] = {}
        # { (ecu, art) -> letzter berechneter Gesamtstand (kWh) } fuer Summenbildung.
        self._totals: Dict[Tuple[int, str], float] = {}
        # Zuletzt aus der Heizung (DID 923) ermitteltes Kalenderjahr.
        self._clock_year: Optional[int] = None

        self._loaded = False
        self._dirty = False
        self._last_save = 0.0

    # ------------------------------------------------------------------ #
    # Konfiguration / Quellen
    # ------------------------------------------------------------------ #
    @property
    def source_dids(self) -> set:
        """DIDs, die dieses Modul zum Berechnen/Betrieb benoetigt."""
        dids = set(AGGREGATE_DIDS) | {CLOCK_DID}
        if self.crosscheck:
            dids |= set(YEAR_MATRIX_DIDS)
        return dids

    # ------------------------------------------------------------------ #
    # Oeffentliche API
    # ------------------------------------------------------------------ #
    def observe(self, did_id: int, ecu: int, value: Any) -> Optional[Dict[str, float]]:
        """Nimmt einen gelesenen DID-Wert entgegen.

        Returns:
            Dict mit den aktuellen Gesamtstaenden der betroffenen ECU
            (Schluessel: Energiearten und ggf. ``total_in``/``total_out``) oder None,
            wenn die
            DID nicht relevant war oder nichts berechnet wurde.
        """
        if value is None:
            return None

        self._ensure_loaded()

        if did_id == CLOCK_DID:
            year = _extract_year(value)
            if year is not None:
                self._clock_year = year
            return None

        if did_id in AGGREGATE_DIDS:
            art = AGGREGATE_DIDS[did_id]
            cur = _scalar_field(value, CUR_FIELD)
            prev = _scalar_field(value, PREV_FIELD)
            if cur is None:
                return None
            self._update_art(ecu, art, cur, prev if prev is not None else 0.0)
            return self._snapshot(ecu)

        if self.crosscheck and did_id in YEAR_MATRIX_DIDS:
            art = YEAR_MATRIX_DIDS[did_id]
            cur = _sum_numeric(self._matrix_node(value, MATRIX_CUR_FIELD))
            prev = _sum_numeric(self._matrix_node(value, MATRIX_PREV_FIELD))
            if cur is not None:
                self._crosscheck(ecu, art, cur)
            return None

        return None

    def flush(self) -> None:
        """Erzwingt das Schreiben eines ausstehenden Zustands (z. B. bei Stop)."""
        if self._dirty:
            self._save()

    # ------------------------------------------------------------------ #
    # Kernlogik
    # ------------------------------------------------------------------ #
    def _current_year(self) -> int:
        return self._clock_year or datetime.datetime.now().astimezone().year

    def _update_art(self, ecu: int, art: str, cur: float, prev: float) -> None:
        year_now = self._current_year()
        st = self._state.get((ecu, art))

        if st is None:
            # Erstlauf fuer diese ECU/Art.
            st = {
                "baseline": prev if self.seed_prev_year else 0.0,
                "year": year_now,
                "last": 0.0,
            }
            self._state[(ecu, art)] = st
            self.logger.info(
                "Energie-Gesamtzaehler [%s/ecu=%s] initialisiert (basis=%.1f kWh, jahr=%s).",
                art, ecu, st["baseline"], year_now,
            )
        elif year_now > st["year"]:
            # Jahreswechsel: abgeschlossenes Vorjahr genau einmal einbuchen.
            folded = prev
            # Falls ``prev`` unplausibel klein ist (z. B. Read unmittelbar nach
            # Reset), das zuletzt gesehene CurrentYear als konservativeres
            # Abschlussjahr verwenden.
            if folded <= 0 and st.get("last", 0) >= st["baseline"]:
                folded = st["last"] - st["baseline"]
            st["baseline"] += folded
            st["year"] = year_now
            self.logger.info(
                "Energie-Gesamtzaehler [%s/ecu=%s]: Jahr %d abgeschlossen, %.1f kWh "
                "in Basis uebernommen (neue basis=%.1f kWh).",
                art, ecu, year_now - 1, folded, st["baseline"],
            )
        # year_now == st.year: idempotent, kein Fold.
        # year_now <  st.year: Uhr-Anomalie -> bewusst kein Fold.

        total = max(st["baseline"] + cur, st.get("last", 0.0))
        if abs(total - st.get("last", 0.0)) > 0.05:
            st["last"] = total
            self._mark_dirty()
        else:
            st["last"] = total
        self._totals[(ecu, art)] = total

    def _snapshot(self, ecu: int) -> Dict[str, float]:
        """Liefert die bekannten Gesamtstaende einer ECU plus kombinierter Wert.

        ``total_in`` summiert alle bekannten Verbrauchsarten (Heizen, Warmwasser,
        Kuehlung), ``total_out`` die erzeugte Waerme (Heizen, Warmwasser,
        Kuehlung).
        Noch unbekannte Arten werden uebersprungen.
        """
        result: Dict[str, float] = {}
        combined = 0.0
        known = False
        for art in TOTAL_ARTS:
            total = self._totals.get((ecu, art))
            if total is None:
                continue
            result[art] = total
            combined += total
            known = True
        if known:
            result["total_in"] = combined

        out_combined = 0.0
        out_known = False
        for art in OUT_TOTAL_ARTS:
            total = self._totals.get((ecu, art))
            if total is None:
                continue
            result[art] = total
            out_combined += total
            out_known = True
        if out_known:
            result["total_out"] = out_combined

        return result

    def _crosscheck(self, ecu: int, art: str, matrix_cur: float) -> None:
        agg_cur = self._totals.get((ecu, art))
        if agg_cur is None:
            return
        # Grobe Plausibilitaet: Matrix-Jahressumme und Aggregat-CurrentYear
        # sollten nahe beieinander liegen (gleiches Kalenderjahr).
        baseline = self._state.get((ecu, art), {}).get("baseline", 0.0)
        agg_year_part = agg_cur - baseline
        if abs(agg_year_part - matrix_cur) > max(5.0, 0.05 * max(matrix_cur, 1.0)):
            self.logger.warning(
                "Energie-Kreuzcheck [%s/ecu=%s]: Aggregat-Jahr=%.1f kWh, "
                "Jahresmatrix=%.1f kWh weichen ab.",
                art, ecu, agg_year_part, matrix_cur,
            )

    @staticmethod
    def _matrix_node(value: Any, name: str) -> Any:
        return value.get(name) if isinstance(value, dict) else None

    # ------------------------------------------------------------------ #
    # Persistenz
    # ------------------------------------------------------------------ #
    def _state_path(self) -> Path:
        return self.config_data_path / "energy_totals.json"

    def _mark_dirty(self) -> None:
        self._dirty = True
        if time.monotonic() - self._last_save >= self.save_min_interval:
            self._save()

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True

        path = self._state_path()
        if not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            self.logger.warning("Energie-Gesamtzaehler-Zustand laden fehlgeschlagen: %s", exc)
            return

        by_ecu = data.get("ByEcu", {}) if isinstance(data, dict) else {}
        for ecu_str, arts in by_ecu.items():
            try:
                ecu = int(ecu_str)
            except (TypeError, ValueError):
                continue
            if not isinstance(arts, dict):
                continue
            for art, st in arts.items():
                if art not in ARTS or not isinstance(st, dict):
                    continue
                try:
                    entry = {
                        "baseline": float(st.get("baseline", 0.0)),
                        "year": int(st["year"]) if st.get("year") is not None else None,
                        "last": float(st.get("last", 0.0)),
                    }
                except (TypeError, ValueError):
                    continue
                self._state[(ecu, art)] = entry
                self._totals[(ecu, art)] = entry["last"]

        clock_year = data.get("ClockYear") if isinstance(data, dict) else None
        if clock_year is not None:
            try:
                self._clock_year = int(clock_year)
            except (TypeError, ValueError):
                pass

        self.logger.debug(
            "Energie-Gesamtzaehler-Zustand geladen: %d Eintraege.", len(self._state)
        )

    def _save(self) -> None:
        payload = {
            "Version": STATE_VERSION,
            "UpdatedAt": datetime.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S"),
            "ClockYear": self._clock_year,
            "ByEcu": {},
        }
        by_ecu = payload["ByEcu"]
        for (ecu, art), st in self._state.items():
            by_ecu.setdefault(str(ecu), {})[art] = {
                "baseline": round(st["baseline"], 2),
                "year": st["year"],
                "last": round(st["last"], 2),
            }

        path = self._state_path()
        tmp_path = path.with_suffix(path.suffix + ".tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp_path, path)
            self._dirty = False
            self._last_save = time.monotonic()
        except OSError as exc:
            self.logger.error("Energie-Gesamtzaehler-Zustand schreiben fehlgeschlagen: %s", exc)
