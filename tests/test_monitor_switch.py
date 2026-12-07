"""End-to-end tests for the in-take monitor switch protocol (TAKE_MONITOR.md).

These tests drive two independent HTTP services with separate SQLite files
through the provided switch_fixture helpers, mirroring the courier relay of
original documents between the main desk and the monitor desk.
"""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import switch_fixture as fx


def post(base, path, body, status=200):
    return fx.request(base, 'POST', path, body, status=status)


def get(base, path, status=200, **query):
    return fx.request(base, 'GET', path, status=status, **query)


def publish(main, name, start, samples):
    return fx.publish(main, name, start, samples)


def open_trial(main, station, station_id, old_program, *, request_id='open-1',
               start=5, stop=8, offset=0):
    opened = post(main, '/switch-takes', {
        'request_id': request_id, 'station_id': station_id,
        'program_id': old_program['id'], 'start': start, 'stop': stop,
        'effective_offset': offset})
    post(station, '/monitor-exchange',
         {'take_id': opened['take_id'], 'document': opened['documents'][0]})
    return opened['take_id']


class CanonicalScenarioTests(unittest.TestCase):
    def test_station_policy_canonical_flow(self):
        with TemporaryDirectory(prefix='ms-station-') as directory:
            facts = fx.run_canonical_scenario('station', directory)
        self.assertEqual('PASS', facts['result'])
        self.assertEqual([1, 2, 3], facts['film'])
        self.assertEqual([2, 6, 6], facts['seal']['actual'])

    def test_main_policy_canonical_flow(self):
        with TemporaryDirectory(prefix='ms-main-') as directory:
            facts = fx.run_canonical_scenario('main', directory)
        self.assertEqual('PASS', facts['result'])
        self.assertEqual([1, 2, 3], facts['film'])
        self.assertEqual('main', facts['policy'])


class RefusalAndDisqualificationTests(unittest.TestCase):
    def test_main_policy_refusal_keeps_original_bed_from_cut(self):
        with TemporaryDirectory(prefix='ms-refuse-') as directory:
            directory = Path(directory)
            main_db, station_db = directory / 'main.sqlite', directory / 'station.sqlite'
            with fx.running(station_db, policy='main') as station, \
                    fx.running(main_db, policy='main') as main:
                old = publish(main, '原底', 5, [2, 2, 2])
                new = publish(main, '新底', 5, [6, 6, 6])
                silent = publish(main, '静底', 5, [0, 0, 0])
                station_row = post(main, '/stations',
                                   {'shift': '拒办班', 'position': '话筒'})
                take_id = open_trial(main, station, station_row['id'], old)

                sent_5 = post(station, '/monitor-sends', {
                    'take_id': take_id, 'send_id': 'send-5', 'start': 5, 'stop': 6})
                self.assertEqual([2], sent_5['receipt']['samples'])
                post(main, '/monitor-exchange',
                     {'take_id': take_id, 'document': sent_5['documents'][0]})

                switch = post(main, '/monitor-switches', {
                    'request_id': 'sw-refuse', 'take_id': take_id,
                    'program_id': new['id'], 'effective_offset': 0, 'earliest': 6})
                ingested = post(station, '/monitor-exchange',
                                {'take_id': take_id, 'document': switch['documents'][0]})
                self.assertEqual('pending', ingested['status'])
                self.assertEqual(6, ingested['hold'])
                post(main, '/monitor-exchange',
                     {'take_id': take_id, 'document': ingested['documents'][0]})

                decision = post(main, '/monitor-decisions', {
                    'request_id': 'dec-refuse', 'take_id': take_id, 'approve': False})
                self.assertEqual('refused', decision['status'])
                post(station, '/monitor-exchange',
                     {'take_id': take_id, 'document': decision['documents'][0]})

                # After refusal the segment from 6 uses the opening original bed.
                sent_67 = post(station, '/monitor-sends', {
                    'take_id': take_id, 'send_id': 'send-67', 'start': 6, 'stop': 8})
                receipt = sent_67['receipt']
                self.assertEqual(old['id'], receipt['program_id'])
                self.assertEqual([2, 2], receipt['samples'])
                self.assertEqual(2, receipt['sequence'])
                post(main, '/monitor-exchange',
                     {'take_id': take_id, 'document': sent_67['documents'][0]})

                post(main, '/switch-meter', {
                    'take_id': take_id, 'send_id': 'send-67', 'start': 6, 'samples': [8, 9]})
                post(main, '/switch-meter', {
                    'take_id': take_id, 'send_id': 'send-5', 'start': 5, 'samples': [3]})

                seal = post(main, '/seals', {'take_id': take_id})
                self.assertEqual([3, 8, 9], seal['meter'])
                self.assertEqual([2, 2, 2], seal['actual'])
                self.assertEqual('refused', seal['provenance']['status'])
                self.assertEqual(6, seal['provenance']['cut'])
                self.assertTrue(all(seg['program_id'] == old['id']
                                    for seg in seal['provenance']['segments']))

                post(main, '/retirements', {'take_id': take_id})
                audition = post(main, '/auditions', {
                    'seal_id': seal['id'], 'program_id': silent['id'],
                    'start': 5, 'stop': 8})
                # Deducting with the opening bed everywhere yields the trap film.
                self.assertEqual([1, 6, 7], audition['samples'])
                film = post(main, '/films', {
                    'request_id': 'film-refuse', 'audition_id': audition['id']})
                self.assertEqual([1, 6, 7], film['film']['samples'])

    def test_intent_after_full_send_is_disqualified_409(self):
        with TemporaryDirectory(prefix='ms-dq-') as directory:
            directory = Path(directory)
            main_db, station_db = directory / 'main.sqlite', directory / 'station.sqlite'
            with fx.running(station_db, policy='station') as station, \
                    fx.running(main_db, policy='station') as main:
                old = publish(main, '原底', 5, [2, 2, 2])
                new = publish(main, '新底', 5, [6, 6, 6])
                station_row = post(main, '/stations',
                                   {'shift': '失格班', 'position': '话筒'})
                take_id = open_trial(main, station, station_row['id'], old)

                whole = post(station, '/monitor-sends', {
                    'take_id': take_id, 'send_id': 'send-all', 'start': 5, 'stop': 8})
                self.assertEqual([2, 2, 2], whole['receipt']['samples'])

                switch = post(main, '/monitor-switches', {
                    'request_id': 'sw-dq', 'take_id': take_id,
                    'program_id': new['id'], 'effective_offset': 0, 'earliest': 6})
                refusal = post(station, '/monitor-exchange',
                                {'take_id': take_id, 'document': switch['documents'][0]},
                                status=409)
                self.assertEqual('switch_disqualified', refusal['error']['code'])

                # Established actual sends are untouched and still re-claimable.
                again = post(station, '/monitor-sends', {
                    'take_id': take_id, 'send_id': 'send-all', 'start': 5, 'stop': 8})
                self.assertEqual(whole['receipt'], again['receipt'])

    def test_wrong_take_original_with_identical_values_is_rejected_409(self):
        with TemporaryDirectory(prefix='ms-bind-') as directory:
            directory = Path(directory)
            main_db, station_db = directory / 'main.sqlite', directory / 'station.sqlite'
            with fx.running(station_db, policy='station') as station, \
                    fx.running(main_db, policy='station') as main:
                old = publish(main, '原底', 5, [2, 2, 2])
                station_row = post(main, '/stations',
                                   {'shift': '错绑班', 'position': '话筒'})
                take_a = open_trial(main, station, station_row['id'], old, request_id='open-a')
                take_b = open_trial(main, station, station_row['id'], old, request_id='open-b')
                self.assertNotEqual(take_a, take_b)

                send_a = post(station, '/monitor-sends', {
                    'take_id': take_a, 'send_id': 'send-a', 'start': 5, 'stop': 6})
                send_b = post(station, '/monitor-sends', {
                    'take_id': take_b, 'send_id': 'send-b', 'start': 5, 'stop': 8})
                # Both originals carry the same bed values; the B original must
                # not fill A's slot when delivered against trial A.
                misdelivered = post(main, '/monitor-exchange',
                                    {'take_id': take_a,
                                     'document': send_b['documents'][0]}, status=409)
                self.assertEqual('document_take_mismatch', misdelivered['error']['code'])
                # The A original still binds correctly.
                post(main, '/monitor-exchange',
                     {'take_id': take_a, 'document': send_a['documents'][0]})
                coverage_a = get(main, '/takes', take_id=take_a)['coverage']
                # Legacy-compatible 'missing' is the meter-header gap; the
                # send coverage gap is exposed as missing_send_positions.
                self.assertEqual([5, 6, 7], coverage_a['missing_meter'])
                self.assertEqual([5, 6, 7], coverage_a['missing'])
                self.assertEqual([6, 7], coverage_a['missing_send_positions'])
                self.assertEqual([], coverage_a['missing_sends'])


class ReferencesAndValidationTests(unittest.TestCase):
    def test_unknown_references_are_404_and_bad_inputs_keep_original_codes(self):
        with TemporaryDirectory(prefix='ms-ref-') as directory:
            db = Path(directory) / 'main.sqlite'
            with fx.running(db) as main:
                old = publish(main, '原底', 5, [2, 2, 2])
                station_row = post(main, '/stations',
                                   {'shift': '引用班', 'position': '话筒'})

                bad_station = post(main, '/switch-takes', {
                    'request_id': 'open-x1', 'station_id': 999999,
                    'program_id': old['id'], 'start': 5, 'stop': 8,
                    'effective_offset': 0}, status=404)
                self.assertEqual('station_not_found', bad_station['error']['code'])
                bad_program = post(main, '/switch-takes', {
                    'request_id': 'open-x2', 'station_id': station_row['id'],
                    'program_id': 999999, 'start': 5, 'stop': 8,
                    'effective_offset': 0}, status=404)
                self.assertEqual('program_not_found', bad_program['error']['code'])
                bad_range = post(main, '/switch-takes', {
                    'request_id': 'open-x3', 'station_id': station_row['id'],
                    'program_id': old['id'], 'start': 6, 'stop': 9,
                    'effective_offset': 0}, status=422)
                self.assertEqual('invalid_range', bad_range['error']['code'])

                opened = post(main, '/switch-takes', {
                    'request_id': 'open-ok', 'station_id': station_row['id'],
                    'program_id': old['id'], 'start': 5, 'stop': 8,
                    'effective_offset': 0})
                take_id = opened['take_id']

                unknown_take_meter = post(main, '/switch-meter', {
                    'take_id': 999999, 'send_id': 's', 'start': 5, 'samples': [1]},
                    status=404)
                self.assertEqual('switch_take_not_found', unknown_take_meter['error']['code'])

                bad_meter = post(main, '/switch-meter', {
                    'take_id': take_id, 'send_id': 'send-5', 'start': 5,
                    'samples': [11]}, status=422)
                self.assertEqual('invalid_meter', bad_meter['error']['code'])
                bad_meter_range = post(main, '/switch-meter', {
                    'take_id': take_id, 'send_id': 'send-5', 'start': 7,
                    'samples': [1, 2]}, status=422)
                self.assertEqual('invalid_range', bad_meter_range['error']['code'])

                bad_send_range = post(main, '/monitor-sends', {
                    'take_id': take_id, 'send_id': 's', 'start': 4, 'stop': 6},
                    status=422)
                self.assertEqual('invalid_range', bad_send_range['error']['code'])

                unknown_switch = get(main, '/monitor-switches', status=404,
                                     request_id='missing')
                self.assertEqual('switch_request_not_found', unknown_switch['error']['code'])

                no_intent_decision = post(main, '/monitor-decisions', {
                    'request_id': 'dec-early', 'take_id': take_id, 'approve': True},
                    status=409)
                self.assertEqual('switch_not_registered', no_intent_decision['error']['code'])

                unknown_exchange = post(main, '/monitor-exchange', {
                    'take_id': 999999,
                    'document': {'kind': 'send', 'take_id': 999999,
                                 'receipt': {'take_id': 999999, 'send_id': 's',
                                             'program_id': old['id'], 'start': 5, 'stop': 6,
                                             'samples': [2], 'sequence': 1}}}, status=404)
                self.assertEqual('switch_take_not_found', unknown_exchange['error']['code'])

    def test_open_document_redelivery_is_idempotent(self):
        with TemporaryDirectory(prefix='ms-redeliver-') as directory:
            directory = Path(directory)
            main_db, station_db = directory / 'main.sqlite', directory / 'station.sqlite'
            with fx.running(station_db) as station, fx.running(main_db) as main:
                old = publish(main, '原底', 5, [2, 2, 2])
                station_row = post(main, '/stations',
                                   {'shift': '重送班', 'position': '话筒'})
                opened = post(main, '/switch-takes', {
                    'request_id': 'open-1', 'station_id': station_row['id'],
                    'program_id': old['id'], 'start': 5, 'stop': 8,
                    'effective_offset': 0})
                document = opened['documents'][0]
                first = post(station, '/monitor-exchange',
                             {'take_id': opened['take_id'], 'document': document})
                second = post(station, '/monitor-exchange',
                              {'take_id': opened['take_id'], 'document': document})
                self.assertEqual('open', first['ingested'])
                self.assertEqual('open', second['ingested'])
                send = post(station, '/monitor-sends', {
                    'take_id': opened['take_id'], 'send_id': 'send-1',
                    'start': 5, 'stop': 7})
                self.assertEqual([2, 2], send['receipt']['samples'])


class StationRestartTests(unittest.TestCase):
    def test_station_restart_reclaims_original_by_number(self):
        with TemporaryDirectory(prefix='ms-restart-') as directory:
            directory = Path(directory)
            main_db, station_db = directory / 'main.sqlite', directory / 'station.sqlite'
            with fx.running(station_db, policy='station') as station, \
                    fx.running(main_db, policy='station') as main:
                old = publish(main, '原底', 5, [2, 2, 2])
                station_row = post(main, '/stations',
                                   {'shift': '重开班', 'position': '话筒'})
                take_id = open_trial(main, station, station_row['id'], old)
                sent = post(station, '/monitor-sends', {
                    'take_id': take_id, 'send_id': 'send-5', 'start': 5, 'stop': 6})
                receipt = sent['receipt']
            with fx.running(station_db, policy='station') as reopened_station:
                reclaimed = post(reopened_station, '/monitor-sends', {
                    'take_id': take_id, 'send_id': 'send-5', 'start': 5, 'stop': 6})
                self.assertEqual(receipt, reclaimed['receipt'])
                self.assertEqual(1, reclaimed['receipt']['sequence'])


class LegacyFixtureStillPasses(unittest.TestCase):
    def test_baseline_contrast(self):
        fx.baseline()


if __name__ == '__main__':
    unittest.main()
