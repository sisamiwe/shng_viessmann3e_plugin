"""Tests fuer die Gesamtzaehler.

Die Waermepumpe liefert nur Zaehler je Zeitraum (laufendes Jahr, Vorjahr, ...),
die beim Jahreswechsel zurueckspringen. Daraus entsteht ein stets steigender
Gesamtzaehler.
"""

import json
import logging
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from plugins.priv_viessmann3e.total_counters import EnergyTotalizer

ECU = 0x680
HEATING_IN, DHW_IN, HEATING_OUT = 548, 565, 1211
HEATING_IN_MATRIX = 1316


class TestEnergyTotalizer(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = tmp.name
        self.year = 2026
        patcher = mock.patch.object(EnergyTotalizer, '_current_year', lambda totalizer: self.year)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.totalizer = self._new_totalizer()

    def _new_totalizer(self) -> EnergyTotalizer:
        return EnergyTotalizer(self.path, logging.getLogger('test'), save_min_interval=0)

    def _read(self, current: float, past: float, did: int = HEATING_IN) -> dict:
        return self.totalizer.observe(did, ECU, {'CurrentYear': current, 'PastYear': past})

    def test_first_read_includes_previous_year(self):
        self.assertEqual(self._read(100.0, 1000.0), {'heating_in': 1100.0, 'total_in': 1100.0})

    def test_lost_state_does_not_start_below_the_item_value(self):
        self.totalizer.set_floor(ECU, 'heating_in', 2000.0)
        self.assertEqual(self._read(100.0, 1000.0)['heating_in'], 2000.0)
        self.assertEqual(self._read(150.0, 1000.0)['heating_in'], 2050.0)

    def test_stored_state_wins_over_the_item_value(self):
        self._read(100.0, 1000.0)
        self.totalizer = self._new_totalizer()
        self.totalizer.set_floor(ECU, 'heating_in', 5000.0)
        self.assertEqual(self._read(150.0, 1000.0)['heating_in'], 1150.0)

    def test_total_follows_current_year(self):
        self._read(100.0, 1000.0)
        self.assertEqual(self._read(150.0, 1000.0)['heating_in'], 1150.0)

    def test_total_never_decreases(self):
        self._read(100.0, 1000.0)
        self.assertEqual(self._read(0.0, 1000.0)['heating_in'], 1100.0)

    def test_year_change_adds_finished_year_exactly_once(self):
        self._read(500.0, 1000.0)
        self.year = 2027
        self.assertEqual(self._read(0.0, 500.0)['heating_in'], 1500.0)
        self.assertEqual(self._read(20.0, 500.0)['heating_in'], 1520.0)

    def test_consumption_after_the_last_read_of_a_year_is_counted(self):
        self._read(500.0, 1000.0)
        self.year = 2027
        self.assertEqual(self._read(10.0, 530.0)['heating_in'], 1540.0)

    def test_reset_of_the_device_statistics_is_added_after_confirmation(self):
        self._read(500.0, 1000.0)
        self.assertEqual(self._read(10.0, 1000.0)['heating_in'], 1500.0)
        self.assertEqual(self._read(12.0, 1000.0)['heating_in'], 1512.0)

    def test_reset_that_also_clears_the_past_year(self):
        self._read(500.0, 1000.0)
        self._read(10.0, 0.0)
        self.assertEqual(self._read(10.0, 0.0)['heating_in'], 1510.0)

    def test_single_wrong_low_value_is_not_counted(self):
        self._read(500.0, 1000.0)
        self._read(0.0, 1000.0)
        self.assertEqual(self._read(501.0, 1000.0)['heating_in'], 1501.0)

    def test_new_calendar_year_before_the_counters_change(self):
        self._read(3000.0, 1000.0)
        self.year = 2027
        self.assertEqual(self._read(3000.0, 1000.0)['heating_in'], 4000.0)
        self.assertEqual(self._read(100.0, 3000.0)['heating_in'], 4100.0)

    def test_counters_change_before_the_calendar_year(self):
        self._read(3000.0, 1000.0)
        self.assertEqual(self._read(100.0, 3000.0)['heating_in'], 4100.0)

    def test_late_correction_of_the_past_year_is_not_added_twice(self):
        self._read(3000.0, 1000.0)
        self.year = 2027
        self._read(100.0, 3000.0)
        self.assertEqual(self._read(110.0, 3000.2)['heating_in'], 4110.0)

    def test_new_year_already_above_the_last_seen_value(self):
        self._read(100.0, 1000.0)
        self.year = 2027
        self.assertEqual(self._read(300.0, 800.0)['heating_in'], 2100.0)

    def test_unreadable_state_is_kept_and_nothing_is_published(self):
        state = Path(self.path, 'energy_totals.json')
        state.write_text('{broken', encoding='utf-8')
        with self.assertLogs('test', level='ERROR'):
            self.assertIsNone(self._read(10.0, 0.0))
        self.totalizer.flush()
        self.assertEqual(state.read_text(encoding='utf-8'), '{broken')

    def test_state_of_version_1_is_taken_over(self):
        old = {'Version': 1, 'ByEcu': {str(ECU): {'heating_in': {'baseline': 1000.0, 'year': 2026, 'last': 1500.0}}}}
        Path(self.path, 'energy_totals.json').write_text(json.dumps(old), encoding='utf-8')
        self.assertEqual(self._read(510.0, 1000.0)['heating_in'], 1510.0)
        self.assertEqual(self._read(20.0, 520.0)['heating_in'], 1540.0)

    def test_state_survives_restart(self):
        self._read(500.0, 1000.0)
        self.totalizer.flush()
        self.totalizer = self._new_totalizer()
        self.assertEqual(self._read(510.0, 1000.0)['heating_in'], 1510.0)

    def test_year_change_while_stopped(self):
        self._read(500.0, 1000.0)
        self.totalizer = self._new_totalizer()
        self.year = 2027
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
