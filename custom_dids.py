from __future__ import annotations

"""Lokale Datentyp-Erweiterungen/-Ueberschreibungen fuer open3e.

open3e wird per ``git+https://github.com/open3e/open3e.git`` installiert und
bei Updates erneut geladen. Deshalb wird die Paket-Quelle NICHT gepatcht.
Stattdessen werden eigene Codec-Definitionen zur Laufzeit in die
``dataIdentifiers``-Instanz einer ``O3Eclass`` geschrieben (Runtime-Overlay).

Das Dict ``o3e.dataIdentifiers`` ist dasselbe Objekt, das open3e als
``config['data_identifiers']`` an udsoncan weiterreicht. Ein spaeter
gesetzter Eintrag wirkt daher sofort auf ``readByDid``/``readAll``.

Die open3e-Importe erfolgen bewusst erst beim Aufbau der Definitionen, damit
der Import dieses Moduls nicht scheitert, solange open3e noch nicht
installiert ist (Anlaufphase des Plugins).
"""

import logging

_module_logger = logging.getLogger("custom_dids")

# Schema-Tabelle: did -> (open3e-Name, Anzahl Int16-Felder, Einheit, Zugriff)
# Reine Daten, keine open3e-Importe -> in der Anlaufphase des Plugins sicher.
# Jede Zeile ersetzt einen offenen RawCodec(...) aus Open3Edatapoints.py durch
# einen O3EComplexType aus n x O3EInt16 (little endian, Faktor 0.1 / scale=10).
SCHEMAS = {
    # 6 x Int16 = 12 Bytes: Minimum/Maximum Flow Set Temperature Cooling.
    2409: ("MixerOneCircuitMinimumMaximumFlowSetTemperatureCooling", 6, "°C", "ro"),
    2410: ("MixerTwoCircuitMinimumMaximumFlowSetTemperatureCooling", 6, "°C", "ro"),
    2411: ("MixerThreeCircuitMinimumMaximumFlowSetTemperatureCooling", 6, "°C", "ro"),
    2412: ("MixerFourCircuitMinimumMaximumFlowSetTemperatureCooling", 6, "°C", "ro"),
    # 3 x Int16 = 6 Bytes: Target Value Relative Humidity Cooling.
    2417: ("MixerOneCircuitTargetValueRelativeHumidityCooling", 3, "%", "rw"),
    2418: ("MixerTwoCircuitTargetValueRelativeHumidityCooling", 3, "%", "rw"),
    2419: ("MixerThreeCircuitTargetValueRelativeHumidityCooling", 3, "%", "rw"),
    2420: ("MixerFourCircuitTargetValueRelativeHumidityCooling", 3, "%", "rw"),
}


def _build_definitions() -> dict:
    """Erzeugt die eigene DID -> Codec-Abbildung aus SCHEMAS.

    Returns:
        Dict[int, codec]: Zu injizierende Datentyp-Definitionen. Ersetzt
        vorhandene open3e-Eintraege (z. B. RawCodec-Platzhalter) mit derselben
        DID-Nummer.
    """
    from open3e.Open3Ecodecs import O3EComplexType, O3EInt16, O3EDateTime

    definitions = {}
    for did, (name, count, unit, acc) in SCHEMAS.items():
        # Sub-Feldnamen bitte an die tatsaechliche Fachbedeutung anpassen.
        subs = [
            O3EInt16(2, f"Value{i}", scale=10, unit=unit, acc=acc)
            for i in range(1, count + 1)
        ]
        definitions[did] = O3EComplexType(count * 2, name, subs, acc=acc)

    # Spezialisierung: Einzel-Codecs, die nicht dem Int16-Reihen-Schema folgen.
    # 923 RealTimeClockStatus: 8 Byte VM-Datum/Zeit (Jahr=b0*100+b1, Mon, Tag,
    # [WD], Std, Min, Sek) -> 2026-12-09 15:23:50.
    definitions[923] = O3EDateTime(8, "RealTimeClockStatus", "VM", acc="ro")
    return definitions


def apply_custom_dids(o3e) -> int:
    """Injiziert die lokalen Definitionen in eine vorhandene O3Eclass-Instanz.

    Muss nach ``O3Eclass(...)`` und vor dem Aufbau des Name-Caches aufgerufen
    werden, damit ``lookup_did``/``list_dids`` die neue Definition kennen.

    Args:
        o3e: ``open3e.Open3Eclass.O3Eclass``-Instanz oder None.

    Returns:
        Anzahl der geschriebenen DIDs (0, wenn keine Instanz/kein Zugriff).
    """
    data_identifiers = getattr(o3e, "dataIdentifiers", None)
    if not data_identifiers:
        return 0

    count = 0
    for did, codec in _build_definitions().items():
        existing = data_identifiers.get(did)
        if existing is not None and type(existing).__name__ == type(codec).__name__:
            _module_logger.debug("DID %d: gleicher Codec-Typ %s - ersetzt.", did, type(codec).__name__)
        data_identifiers[did] = codec
        count += 1

    _module_logger.info("Lokale open3e-Datentypen angewendet: %d DID(s).", count)
    return count
