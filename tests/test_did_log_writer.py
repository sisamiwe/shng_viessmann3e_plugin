"""Tests fuer das kompakte, verlustfreie Ereignislog."""

import json
import logging
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from plugins.priv_viessmann3e.did_log_writer import DidLogWriter

STATUS_DID = 257
TIMESTAMP = 1797926278123


def _entry(**changes) -> dict:
    entry = {
        'ID': 125,
        'Text': 'HeatPumpHeatingActive',
        'DateTime': DidLogWriter._local_datetime(TIMESTAMP),
        'Timestamp': TIMESTAMP,
        'Unknown': '0100',
        'Level': 'State',
        'Category': 'Status',
        'ECU': 1664,
        'Active': True,
    }
    entry.update(changes)
    return entry


def _value(event_id: int) -> dict:
    state = {'ID': event_id, 'Text': f'Event{event_id}'}
    return {'ListEntries': [{'DateTime': {'DateTime': '2026-12-22 08:57:58', 'Timestamp': TIMESTAMP}, 'State': state}]}


class TestDidLog(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'log_dids.json'
        self.writer = DidLogWriter(Path(tmp.name), logging.getLogger('test'))

    def _read(self) -> list:
        return DidLogWriter.decode_log(json.loads(self.path.read_text(encoding='utf-8')))

    def test_roundtrip_is_lossless(self):
        entries = [
            _entry(),
            _entry(Active=False, Text='anderer Text'),
            _entry(DateTime='2001-01-01 00:00:00', Level='Info', ECU=None),
            _entry(Timestamp=None, DateTime=None),
            _entry(Timestamp=TIMESTAMP - 123, DateTime=DidLogWriter._local_datetime(TIMESTAMP - 123)),
            _entry(ID=999),
            _entry(Text=None),
        ]
        decoded = DidLogWriter.decode_log(json.loads(DidLogWriter.encode_log(entries)))
        self.assertEqual(decoded, entries)

    def test_old_format_is_converted_and_kept(self):
        old = json.dumps({'Count': 1, 'ListEntries': [_entry()]}, indent=2)
        self.path.write_text(old, encoding='utf-8')
        self.writer.handle_did_update(STATUS_DID, _value(7), ecu=1664)
        self.writer.flush()
        self.assertEqual([e['ID'] for e in self._read()], [125, 7])
        self.assertEqual(self.path.with_name('log_dids.v1.json').read_text(encoding='utf-8'), old)

    def test_log_is_written_once_per_flush(self):
        with mock.patch.object(self.writer, '_write_log', wraps=self.writer._write_log) as write_log:
            self.writer.handle_did_update(STATUS_DID, _value(7), ecu=1664)
            self.writer.handle_did_update(STATUS_DID, _value(8), ecu=1664)
            self.assertFalse(self.path.exists())
            self.writer.flush()
            self.writer.flush()
        self.assertEqual([call.args[0] for call in write_log.call_args_list].count(self.path), 1)
        self.assertEqual([(e['ID'], e['Active']) for e in self._read()], [(7, True), (8, True), (7, False)])

    def test_unreadable_log_is_not_overwritten(self):
        self.path.write_text('{"ListEntries": [', encoding='utf-8')
        with self.assertLogs('test', level='ERROR'):
            self.writer.handle_did_update(STATUS_DID, _value(7), ecu=1664)
        self.assertEqual(self.path.read_text(encoding='utf-8'), '{"ListEntries": [')

    def test_convert_log_rewrites_old_format_once(self):
        old = json.dumps({'Count': 1, 'ListEntries': [_entry()]}, indent=2)
        self.path.write_text(old, encoding='utf-8')
        self.writer.convert_log()
        converted = self.path.read_text(encoding='utf-8')
        self.assertEqual(json.loads(converted)['Version'], DidLogWriter.LOG_VERSION)
        self.assertEqual(self._read(), [_entry()])
        with mock.patch.object(self.writer, '_write_log') as write_log:
            self.writer.convert_log()
        write_log.assert_not_called()

    def test_old_snapshot_is_converted(self):
        old = self.path.with_name('did_active_snapshot.json')
        snapshot = self.path.with_name('log_dids_active_snapshot.json')
        old.write_text(json.dumps({'ByEcu': {'1664': {'Status': [_entry()]}}}, indent=2), encoding='utf-8')
        self.writer.convert_log()
        self.assertFalse(old.exists())
        data = json.loads(snapshot.read_text(encoding='utf-8'))
        self.assertEqual(data['Version'], DidLogWriter.LOG_VERSION)
        self.assertEqual(DidLogWriter.decode_log(data), [_entry()])

    def test_snapshot_prevents_repeated_events_after_restart(self):
        self.writer.handle_did_update(STATUS_DID, _value(7), ecu=1664)
        self.writer.flush()
        restarted = DidLogWriter(self.path.parent, logging.getLogger('test'))
        restarted.handle_did_update(STATUS_DID, {'ListEntries': []}, ecu=1664)
        restarted.flush()
        self.assertEqual([(e['ID'], e['Active']) for e in self._read()], [(7, True), (7, False)])
