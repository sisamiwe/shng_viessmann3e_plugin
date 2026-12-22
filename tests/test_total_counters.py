"""Tests fuer die Gesamtzaehler.

Die Waermepumpe liefert nur Zaehler je Zeitraum (laufendes Jahr, Vorjahr, ...),
die beim Jahreswechsel zurueckspringen. Daraus entsteht ein stets steigender
Gesamtzaehler.
"""

import logging
import tempfile
import unittest

from plugins.priv_viessmann3e.total_counters import EnergyTotalizer

ECU = 0x680
HEATING_IN, DHW_IN, HEATING_OUT = 548, 565, 1211
HEATING_IN_MATRIX = 1316
CLOCK = 923


class TestEnergyTotalizer(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = tmp.name
        self.totalizer = self._new_totalizer()
        self._set_year(2026)

    def _new_totalizer(self) -> EnergyTotalizer:
        return EnergyTotalizer(self.path, logging.getLogger('test'), save_min_interval=0)

    def _set_year(self, year: int) -> None:
        self.totalizer.observe(CLOCK, ECU, {'DateTime': f'{year}-06-15 12:00:00'})

    def _read(self, current: float, past: float, did: int = HEATING_IN) -> dict:
        return self.totalizer.observe(did, ECU, {'CurrentYear': current, 'PastYear': past})

    def test_first_read_includes_previous_year(self):
        self.assertEqual(self._read(100.0, 1000.0), {'heating_in': 1100.0, 'total_in': 1100.0})

    def test_total_follows_current_year(self):
        self._read(100.0, 1000.0)
        self.assertEqual(self._read(150.0, 1000.0)['heating_in'], 1150.0)

    def test_total_never_decreases(self):
        self._read(100.0, 1000.0)
        self.assertEqual(self._read(0.0, 1000.0)['heating_in'], 1100.0)

    def test_year_change_adds_finished_year_exactly_once(self):
        self._read(500.0, 1000.0)
        self._set_year(2027)
        self.assertEqual(self._read(0.0, 500.0)['heating_in'], 1500.0)
        self.assertEqual(self._read(20.0, 500.0)['heating_in'], 1520.0)

    def test_consumption_after_the_last_read_of_a_year_is_counted(self):
        self._read(500.0, 1000.0)
        self._set_year(2027)
        self.assertEqual(self._read(10.0, 530.0)['heating_in'], 1540.0)

    def test_missing_past_year_falls_back_to_last_seen_value(self):
        self._read(500.0, 1000.0)
        self._set_year(2027)
        self.assertEqual(self._read(10.0, 0.0)['heating_in'], 1510.0)

    def test_state_survives_restart(self):
        self._read(500.0, 1000.0)
        self.totalizer.flush()
        self.totalizer = self._new_totalizer()
        self.assertEqual(self._read(510.0, 1000.0)['heating_in'], 1510.0)

    def test_year_change_while_stopped(self):
        self._read(500.0, 1000.0)
        self.totalizer = self._new_totalizer()
        self._set_year(2027)
        self.assertEqual(self._read(40.0, 560.0)['heating_in'], 1600.0)

    def test_sums_for_consumption_and_generation(self):
        self._read(100.0, 0.0, HEATING_IN)
        self._read(20.0, 0.0, DHW_IN)
        result = self._read(400.0, 0.0, HEATING_OUT)
        self.assertEqual(
            result, {'heating_in': 100.0, 'dhw_in': 20.0, 'total_in': 120.0, 'heating_out': 400.0, 'total_out': 400.0}
        )

    def test_irrelevant_values_are_ignored(self):
        self.assertIsNone(self.totalizer.observe(268, ECU, 21.5))
        self.assertIsNone(self.totalizer.observe(HEATING_IN, ECU, None))
        self.assertIsNone(self.totalizer.observe(HEATING_IN, ECU, {'Today': 1.0}))

    def test_crosscheck_warns_when_year_matrix_differs(self):
        self._read(100.0, 0.0)
        with self.assertLogs('test', level='WARNING'):
            self.totalizer.observe(HEATING_IN_MATRIX, ECU, {'CurrentYear': [10.0, 20.0]})
        with self.assertNoLogs('test', level='WARNING'):
            self.totalizer.observe(HEATING_IN_MATRIX, ECU, {'CurrentYear': [60.0, 40.0]})
