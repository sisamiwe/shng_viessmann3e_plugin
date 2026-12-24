from __future__ import annotations

"""Abgeleitete, monoton steigende Gesamtzaehler fuer die Energie.

Die Viessmann-3E-Waermepumpe fuehrt keinen Lebenszeit-Gesamtzaehler. Pro
Energieart liefert sie nur zeitraumbezogene Bucket-Zaehler (Tag/Monat/Jahr),
die am jeweiligen Periodenwechsel auf 0 zuruecksetzen (z. B. ``CurrentYear``
springt am 1. Januar auf 0).

Dieses Modul baut daraus pro Geraet (ECU) und Energieart einen stets
steigenden Gesamtzaehler in kWh:

    total = baseline + CurrentYear

``baseline`` ist die Summe aller bereits abgeschlossenen Zeitraeume und wird
persistiert. ``CurrentYear`` und ``PastYear`` kommen in derselben Antwort, der
Jahreswechsel wird deshalb an den Zaehlern selbst erkannt, ohne Uhr:

* ``PastYear`` hat sich geaendert, ``CurrentYear`` ist gesunken und ``PastYear``
  enthaelt mindestens den zuletzt gesehenen Stand: Jahreswechsel, ``PastYear``
  wird eingebucht.
* ``CurrentYear`` ist ohne Jahreswechsel gesunken: Statistik an der Heizung
  zurueckgesetzt, der zuletzt gesehene Stand wird eingebucht. Erst wenn ein
  zweites Lesen das bestaetigt, damit ein einzelner Fehlwert nicht zaehlt.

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
import time
from pathlib import Path
from typing import Any, Dict, Tuple

_module_logger = logging.getLogger('total_counters')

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
    548: 'heating_in',  # EnergyConsumptionCentralHeating
    565: 'dhw_in',  # EnergyConsumptionDomesticHotWater
    566: 'cooling_in',  # EnergyConsumptionCooling
    # --- Erzeugung ---
    1211: 'heating_out',  # GeneratedCentralHeatingOutput
    1391: 'dhw_out',  # GeneratedDomesticHotWaterOutput
    2529: 'cooling_out',  # GeneratedCoolingOutput
}
YEAR_MATRIX_DIDS: Dict[int, str] = {
    # --- Verbrauch ---
    1316: 'heating_in',  # EnergyConsumptionCentralHeatingYearMatrix
    1333: 'dhw_in',  # EnergyConsumptionDomesticHotWaterYearMatrix
    1334: 'cooling_in',  # EnergyConsumptionCoolingYearMatrix
    # --- Erzeugung ---
    1337: 'heating_out',  # GeneratedCentralHeatingOutputYearMatrix
    1393: 'dhw_out',  # GeneratedDomesticHotWaterOutputYearMatrix
    2528: 'cooling_out',  # GeneratedCoolingOutputYearMatrix
}

# Die Aggregat-Felder enthalten schon den skalaren Wert (open3e wendet
# scale=10 an) und muessen nur unter diesem Schluessel ausgelesen werden.
CUR_FIELD = 'CurrentYear'
PREV_FIELD = 'PastYear'

# Feldnamen in den Jahres-Matrizen.
MATRIX_CUR_FIELD = 'CurrentYear'

# Verbrauchte Energie: Einzelarten und der daraus gebildete Summenwert "total_in".
CONSUMPTION_ARTS: Tuple[str, ...] = ('heating_in', 'dhw_in', 'cooling_in')
# Erzeugte Waerme: Einzelarten und der Summenwert "total_out".
GENERATED_HEAT_ARTS: Tuple[str, ...] = ('heating_out', 'dhw_out', 'cooling_out')

# Alle Zustandsarten (Verbrauch + Erzeugung).
ARTS: Tuple[str, ...] = CONSUMPTION_ARTS + GENERATED_HEAT_ARTS

STATE_VERSION = 2
EPSILON = 0.05  # kWh, kleinere Abweichungen sind Rundung


def _scalar_field(value: Any, name: str) -> float | None:
    """Liest ein skalares numerisches Feld aus einem dekodierten Dict."""
    if not isinstance(value, dict):
        return None
    raw = value.get(name)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return float(raw)


def _sum_numeric(node: Any) -> float | None:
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
        self.crosscheck = crosscheck
        self.save_min_interval = save_min_interval

        # { (ecu, art) -> {"baseline", "current", "past", "year", "last"} }
        self._state: Dict[Tuple[int, str], Dict[str, Any]] = {}
        # { (ecu, art) -> letzter berechneter Gesamtstand (kWh) } fuer Summenbildung.
        self._totals: Dict[Tuple[int, str], float] = {}
        # Staende der Items (aus dem Item-Cache), Untergrenze beim Erstlauf.
        self._floors: Dict[Tuple[int, str], float] = {}
        # Gesunkene Werte, die noch ein zweites Lesen brauchen.
        self._unconfirmed_drops: set = set()

        self._loaded = False
        self._load_failed = False
        self._dirty = False
        self._last_save = 0.0

    # ------------------------------------------------------------------ #
    # Konfiguration / Quellen
    # ------------------------------------------------------------------ #
    @property
    def source_dids(self) -> set:
        """DIDs, die dieses Modul zum Berechnen/Betrieb benoetigt."""
        dids = set(AGGREGATE_DIDS)
        if self.crosscheck:
            dids |= set(YEAR_MATRIX_DIDS)
        return dids

    # ------------------------------------------------------------------ #
    # Oeffentliche API
    # ------------------------------------------------------------------ #
    def observe(self, did_id: int, ecu: int, value: Any) -> Dict[str, float] | None:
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
        if self._load_failed:
            return None

        if did_id in AGGREGATE_DIDS:
            art = AGGREGATE_DIDS[did_id]
            cur = _scalar_field(value, CUR_FIELD)
            prev = _scalar_field(value, PREV_FIELD)
            if cur is None or prev is None:
                return None
            self._update_art(ecu, art, cur, prev)
            return self._snapshot(ecu)

        if self.crosscheck and did_id in YEAR_MATRIX_DIDS:
            art = YEAR_MATRIX_DIDS[did_id]
            cur = _sum_numeric(value.get(MATRIX_CUR_FIELD)) if isinstance(value, dict) else None
            if cur is not None:
                self._crosscheck(ecu, art, cur)
            return None

        return None

    def set_floor(self, ecu: int, art: str, value: float) -> None:
        """Meldet einen frueher erreichten Gesamtstand, z. B. den Item-Wert aus dem Cache.

        Er wirkt nur, wenn fuer den Zaehler nichts gespeichert ist: Der Gesamtzaehler
        beginnt dann nicht unterhalb dieses Standes.
        """
        key = (ecu, art)
        self._floors[key] = max(value, self._floors.get(key, 0.0))

    def flush(self) -> None:
        """Erzwingt das Schreiben eines ausstehenden Zustands (z. B. bei Stop)."""
        if self._dirty:
            self._save()

    # ------------------------------------------------------------------ #
    # Kernlogik
    # ------------------------------------------------------------------ #
    def _current_year(self) -> int:
        return datetime.datetime.now().astimezone().year

    def _finished_amount(self, key: Tuple[int, str], st: Dict[str, Any], cur: float, past: float) -> float | None:
        """Ermittelt, was seit dem letzten Lesen abgeschlossen wurde.

        Returns:
            In die Basis einzubuchende kWh, oder None, wenn der gesunkene Wert
            erst noch bestaetigt werden muss.
        """
        ecu, art = key
        dropped = cur < st['current'] - EPSILON
        # Die Jahreszahl zaehlt nur, wenn so lange nicht gelesen wurde, dass das
        # neue Jahr den letzten Stand schon wieder ueberholt hat.
        rolled_over = (
            abs(past - st['past']) > EPSILON
            and past >= st['current'] - EPSILON
            and (dropped or self._current_year() > (st['year'] or self._current_year()))
        )
        if rolled_over:
            self.logger.info(
                'Energie-Gesamtzaehler [%s/ecu=%s]: Jahreswechsel, %.1f kWh in Basis uebernommen.', art, ecu, past
            )
            return past
        if not dropped:
            return 0.0
        if key not in self._unconfirmed_drops:
            self._unconfirmed_drops.add(key)
            return None
        self.logger.warning(
            'Energie-Gesamtzaehler [%s/ecu=%s]: Jahreszaehler zurueckgesetzt, %.1f kWh in Basis uebernommen.',
            art,
            ecu,
            st['current'],
        )
        return st['current']

    def _update_art(self, ecu: int, art: str, cur: float, past: float) -> None:
        key = (ecu, art)
        st = self._state.get(key)

        if st is None:
            # Erstlauf: das Vorjahr gehoert zur Basis, nach Verlust der Zustandsdatei
            # auch alles, was das Item darueber hinaus schon gezaehlt hatte.
            baseline = max(past, self._floors.get(key, 0.0) - cur)
            st = {'baseline': baseline, 'current': cur, 'past': past, 'last': 0.0}
            self._state[key] = st
            self.logger.info('Energie-Gesamtzaehler [%s/ecu=%s] initialisiert (basis=%.1f kWh).', art, ecu, baseline)
        else:
            if st['current'] is None:  # Zustand aus Version 1
                st['current'] = max(st['last'] - st['baseline'], 0.0)
                st['past'] = past
            finished = self._finished_amount(key, st, cur, past)
            if finished is None:
                return
            st['baseline'] += finished

        self._unconfirmed_drops.discard(key)
        total = max(st['baseline'] + cur, st['last'])
        changed = total - st['last'] > EPSILON or cur != st['current'] or past != st['past']
        st.update(current=cur, past=past, year=self._current_year(), last=total)
        if changed:
            self._mark_dirty()
        self._totals[key] = total

    def _snapshot(self, ecu: int) -> Dict[str, float]:
        """Liefert die bekannten Gesamtstaende einer ECU plus kombinierter Wert.

        ``total_in`` summiert alle bekannten Verbrauchsarten (Heizen, Warmwasser,
        Kuehlung), ``total_out`` die erzeugte Waerme (Heizen, Warmwasser,
        Kuehlung).
        Noch unbekannte Arten werden uebersprungen.
        """
        result: Dict[str, float] = {}
        for sum_key, arts in (('total_in', CONSUMPTION_ARTS), ('total_out', GENERATED_HEAT_ARTS)):
            known = {art: self._totals[(ecu, art)] for art in arts if (ecu, art) in self._totals}
            if known:
                result.update(known)
                result[sum_key] = sum(known.values())
        return result

    def _crosscheck(self, ecu: int, art: str, matrix_cur: float) -> None:
        agg_cur = self._totals.get((ecu, art))
        if agg_cur is None:
            return
        # Grobe Plausibilitaet: Matrix-Jahressumme und Aggregat-CurrentYear
        # sollten nahe beieinander liegen (gleiches Kalenderjahr).
        baseline = self._state.get((ecu, art), {}).get('baseline', 0.0)
        agg_year_part = agg_cur - baseline
        if abs(agg_year_part - matrix_cur) > max(5.0, 0.05 * max(matrix_cur, 1.0)):
            self.logger.warning(
                'Energie-Kreuzcheck [%s/ecu=%s]: Aggregat-Jahr=%.1f kWh, Jahresmatrix=%.1f kWh weichen ab.',
                art,
                ecu,
                agg_year_part,
                matrix_cur,
            )

    # ------------------------------------------------------------------ #
    # Persistenz
    # ------------------------------------------------------------------ #
    def _state_path(self) -> Path:
        return self.config_data_path / 'energy_totals.json'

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
            data = json.loads(path.read_text(encoding='utf-8'))
            for ecu_str, arts in data['ByEcu'].items():
                for art, st in arts.items():
                    if art not in ARTS:
                        continue
                    entry = {
                        'baseline': float(st['baseline']),
                        'current': float(st['current']) if 'current' in st else None,
                        'past': float(st['past']) if 'past' in st else None,
                        'year': st.get('year'),
                        'last': float(st['last']),
                    }
                    self._state[(int(ecu_str), art)] = entry
                    self._totals[(int(ecu_str), art)] = entry['last']
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            # Nicht mit neu begonnenen Staenden weiterrechnen oder die Datei ersetzen
            self._load_failed = True
            self._state.clear()
            self._totals.clear()
            self.logger.error(
                'Energie-Gesamtzaehler-Zustand %s nicht lesbar, Gesamtzaehler bleiben unveraendert: %s', path, exc
            )
            return

        self.logger.debug('Energie-Gesamtzaehler-Zustand geladen: %d Eintraege.', len(self._state))

    def _save(self) -> None:
        payload = {
            'Version': STATE_VERSION,
            'UpdatedAt': datetime.datetime.now().astimezone().strftime('%Y-%m-%d %H:%M:%S'),
            'ByEcu': {},
        }
        by_ecu = payload['ByEcu']
        for (ecu, art), st in self._state.items():
            # noch nicht gelesene Eintraege aus Version 1 haben weder current noch past
            by_ecu.setdefault(str(ecu), {})[art] = {
                name: round(number, 2) if isinstance(number, float) else number
                for name, number in st.items()
                if number is not None
            }

        path = self._state_path()
        tmp_path = path.with_suffix(path.suffix + '.tmp')
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
            os.replace(tmp_path, path)
            self._dirty = False
            self._last_save = time.monotonic()
        except OSError as exc:
            self.logger.error('Energie-Gesamtzaehler-Zustand schreiben fehlgeschlagen: %s', exc)
