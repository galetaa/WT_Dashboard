import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import history
from rewards import attach_records


class SessionRecoveryTests(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        patcher=patch('db.DB_PATH',Path(folder.name)/'stats.db')
        patcher.start();self.addCleanup(patcher.stop)
        db.init_db()
        conn=db.get_conn()
        with conn:
            conn.execute("INSERT INTO sessions(id,start_ts,my_name) VALUES (1,1000,'Local')")
            conn.execute("INSERT INTO telemetry_samples(session_id,ts,indicators_json,map_obj_json) VALUES (1,1090,'{}','[]')")
        conn.close()

    def test_second_recorder_cannot_recover_a_live_recording(self):
        with db.recording_lock():
            with self.assertRaises(RuntimeError):
                with db.recording_lock():
                    db.recover_open_sessions()
            self.assertIsNone(db.get_session(1)['session']['end_ts'])
        with db.recording_lock():
            self.assertEqual(db.recover_open_sessions(),1)

    def test_recovery_uses_last_telemetry_not_later_imported_events(self):
        conn=db.get_conn()
        with conn:
            conn.execute("INSERT INTO events(session_id,ts,kind,raw_json) VALUES (1,500000,'damage','{}')")
        conn.close()
        self.assertEqual(db.recover_open_sessions(),1)
        s=db.get_session(1)['session']
        self.assertEqual(s['end_ts'],1090)
        self.assertEqual(s['end_reason'],'interrupted')
        self.assertEqual(db.recover_open_sessions(),0)
        with patch('db.time.time',return_value=600000):
            db.end_session(1)
        self.assertEqual(db.get_session(1)['session']['end_ts'],1090)
        self.assertEqual(history.list_history(now=600000)['totals']['duration_s'],90)

    def test_starting_another_battle_also_closes_orphan_without_losing_samples(self):
        with patch('db.time.time',return_value=500000):
            new=db.start_session('tank','test')
        self.assertEqual(db.get_session(1)['session']['end_ts'],1090)
        self.assertIsNone(db.get_session(new)['session']['end_ts'])
        self.assertEqual(len(db.get_session_telemetry(1)),1)

    def test_empty_orphan_is_closed_at_its_start(self):
        conn=db.get_conn()
        with conn:
            conn.execute("INSERT INTO sessions(id,start_ts) VALUES (2,1200)")
        conn.close()
        db.recover_open_sessions()
        self.assertEqual(db.get_session(2)['session']['end_ts'],1200)

    def test_open_stale_session_cannot_claim_future_rewards_or_combat(self):
        conn=db.get_conn()
        with conn:
            conn.execute("INSERT INTO battle_reward_records VALUES ('log',1,500000,NULL,100,200,'{}')")
            conn.execute("INSERT INTO imported_combat_events VALUES ('log',2,500000,NULL,'future',?)",
                         (json.dumps({'verb':'destroyed','actor_name':'Local','actor_vehicle':'test','target_name':'Enemy','target_vehicle':'test'}),))
            attach_records(conn)
        self.assertIsNone(conn.execute('SELECT session_id FROM battle_reward_records').fetchone()[0])
        self.assertIsNone(conn.execute('SELECT session_id FROM imported_combat_events').fetchone()[0])
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM events').fetchone()[0],0)
        conn.close()

    def test_existing_bad_links_are_quarantined_preserved_and_can_be_reassigned(self):
        parsed={'verb':'destroyed','actor_name':'Local','actor_vehicle':'test','target_name':'Enemy','target_vehicle':'test'}
        conn=db.get_conn()
        with conn:
            conn.execute("UPDATE sessions SET xp=999,silver=888,rewards_ts=500000,rewards_source='clog_session_stats' WHERE id=1")
            conn.execute("INSERT INTO battle_reward_records VALUES ('log',1,500000,1,999,888,'{}')")
            conn.execute("INSERT INTO imported_combat_events VALUES ('log',2,499999,1,'future',?)",(json.dumps(parsed),))
            conn.execute("INSERT INTO events(session_id,ts,kind,msg,verb,actor_name,target_name,raw_json) VALUES (1,499999,'damage','future','destroyed','Local','Enemy',?)",
                         (json.dumps({'source':'clog','msg':'future'}),))
        conn.close()
        db.recover_open_sessions()
        conn=db.get_conn()
        with conn:attach_records(conn)
        self.assertIsNone(db.get_session(1)['session']['xp'])
        self.assertEqual(db.get_session(1)['events'],[])
        export=db.get_session_export(1)
        self.assertEqual(len(export['excluded_events']),1)
        self.assertEqual(export['excluded_events'][0]['msg'],'future')
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM battle_reward_records').fetchone()[0],1)
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM imported_combat_events').fetchone()[0],1)
        with conn:
            conn.execute("INSERT INTO sessions(id,start_ts,end_ts) VALUES (2,499900,500005)")
            attach_records(conn)
            attach_records(conn)
        self.assertEqual(db.get_session(2)['session']['xp'],999)
        self.assertEqual(len(db.get_session(2)['events']),1)
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM events').fetchone()[0],2)
        self.assertEqual(conn.execute('SELECT session_id FROM imported_combat_events').fetchone()[0],2)
        conn.close()

    def test_latest_valid_reward_replaces_a_newer_but_invalid_cached_total(self):
        conn=db.get_conn()
        with conn:
            conn.execute("UPDATE sessions SET xp=999,silver=888,rewards_ts=500000,rewards_source='clog_session_stats' WHERE id=1")
            conn.execute("INSERT INTO battle_reward_records VALUES ('log',1,1080,1,100,200,'{}')")
            conn.execute("INSERT INTO battle_reward_records VALUES ('log',2,500000,1,999,888,'{}')")
            attach_records(conn)
        conn.close()
        session=db.get_session(1)['session']
        self.assertEqual((session['xp'],session['silver'],session['rewards_ts']),(100,200,1080))

    def test_valid_open_battle_can_receive_its_own_current_log_result(self):
        conn=db.get_conn()
        with conn:
            conn.execute("INSERT INTO battle_reward_records VALUES ('log',1,1092,NULL,100,200,'{}')")
            attach_records(conn)
        conn.close()
        self.assertEqual(db.get_session(1)['session']['xp'],100)
        self.assertIsNone(db.get_session(1)['session']['end_ts'])
