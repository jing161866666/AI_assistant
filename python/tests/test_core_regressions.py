import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from study_core.academic import AUTUMN_2026
from study_core.db import open_store
from study_core.llm import LlmClient
from study_core.repo_term import import_calendar
from study_core.repo_subject import register_subject, set_active
from study_core.repo_todo import create_todo
from study_core.repo_mistake import add_mistake, add_attempt, get_mistake
from study_core.repo_progress import advance_to
from study_core.repo_schedule import insert_schedule
from study_core import router, timetable
from study_core.webapi import create_web_app


class CoreRegressionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = open_store(self.root / 'learner.db')
        import_calendar(self.store, AUTUMN_2026)
        register_subject(self.store, 'PY', 'Python', ai_enabled=False)
        self.calls = []

        def transport(role, messages, json_mode):
            self.calls.append((role, messages))
            if role == 'extract':
                return json.dumps({'subject_guess': 'PY'})
            return '[[META]]{"verdict":"wrong","input_kind":"answer","error_type":"concept","subject_guess":"PY"}[[/META]]\nUse a copy.'

        self.client = TestClient(create_web_app(self.store, textbook_dir=self.root,
            client=LlmClient(transport=transport)))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_ai_flag_does_not_gate_local_progress_or_routing(self):
        self.assertEqual([c.code for c in router.ai_candidates(self.store)], ['PY'])
        r = self.client.post('/api/progress', json={'course': 'PY', 'chapterNo': 2, 'status': 'done'})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn(2, self.client.get('/api/progress?course=PY').json()['learned'])
        self.assertEqual(self.client.post('/api/progress', json={'course': 'BOGUS', 'chapterNo': 2}).status_code, 404)
        set_active(self.store, 'PY', False)
        self.assertEqual(router.ai_candidates(self.store), [])

    def test_unknown_course_cannot_receive_mistakes(self):
        r = self.client.post('/api/mistakes', json={'course': 'BOGUS', 'title': 'Question'})
        self.assertEqual(r.status_code, 404)
        self.assertEqual(self.store.one('SELECT count(*) n FROM mistake')['n'], 0)

    def test_local_mistake_needs_no_ai_or_textbook(self):
        r = self.client.post('/api/mistakes', json={'course': 'PY', 'title': 'Question'})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(len(self.client.get('/api/mistakes?course=PY').json()['mistakes']), 1)

    def test_attempt_updates_history_status_and_stats(self):
        m = add_mistake(self.store, course_code='PY', raw_text='Question')
        for correct, expected in [(True, 1), (False, 0), (True, 1)]:
            r = self.client.post(f'/api/mistakes/{m.id}/attempt', json={'correct': correct})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(int(r.json()['resolved']), expected)
            self.assertEqual(int(get_mistake(self.store, m.id).resolved), expected)
            stats = self.client.get('/api/mistakes?course=PY').json()['stats']
            self.assertEqual(stats['unresolved'], 1 - expected)
        self.assertEqual(r.json()['attempts'], 3)
        self.assertEqual(self.client.post('/api/mistakes/999/attempt', json={'correct': True}).status_code, 404)
        self.assertEqual(self.client.post(f'/api/mistakes/{m.id}/attempt', json={'correct': 'false'}).status_code, 400)

    def test_attempt_rolls_back_if_status_update_fails(self):
        m = add_mistake(self.store, course_code='PY', raw_text='Question')
        self.store.conn.execute("CREATE TRIGGER reject_status BEFORE UPDATE ON mistake BEGIN SELECT RAISE(ABORT, 'test'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            add_attempt(self.store, m.id, correct=True)
        self.assertEqual(self.store.one('SELECT count(*) n FROM mistake_attempt')['n'], 0)

    def test_empty_course_ask_routes_before_retrieving_and_profiles(self):
        with sqlite3.connect(self.root / 'py.db') as c:
            c.execute('CREATE TABLE chapter (chapter_no INTEGER, title TEXT)')
            c.execute("INSERT INTO chapter VALUES (1, 'Basics')")
        c.close()
        register_subject(self.store, 'PY', 'Python', textbook_file='py.db', ai_enabled=False)
        advance_to(self.store, 'PY', 1)
        with patch('study_core.webapi.retrieve', return_value=[]) as retrieve, \
             patch('study_core.llm.LlmClient.embed', return_value=[[1.0]]), \
             patch('study_core.rag.ask', return_value={'answer': 'Answer', 'model': 'fake', 'citations': []}) as ask:
            r = self.client.post('/api/ask', json={'question': 'List copy', 'course': ''})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()['course'], 'PY')
            self.assertEqual(r.json()['subject']['code'], 'PY')
            self.assertFalse(r.json()['subject']['mismatch'])
            self.assertTrue(retrieve.called)
            self.assertIn('Python', ask.call_args.kwargs['profile'])
            self.assertIn('1', ask.call_args.kwargs['profile'])

    def test_empty_course_stream_can_archive_correct_course(self):
        r = self.client.post('/api/stream', json={'question': 'List copy', 'myAnswer': 'wrong', 'course': ''})
        events = [json.loads(l[6:]) for l in r.text.splitlines() if l.startswith('data: ')]
        route = next(e['route'] for e in events if e['type'] == 'subject')
        self.assertEqual(route['code'], 'PY')
        self.assertTrue(any(e['type'] == 'done' for e in events), r.text)
        self.assertIn('Python', str(self.calls[-1]))
        self.assertEqual(self.store.one('SELECT course_code FROM conversation')['course_code'], 'PY')

    def test_unregistered_model_guess_does_not_expand_whitelist(self):
        with patch('study_core.router.route_question', return_value='BOGUS'):
            r = self.client.post('/api/stream', json={'question': 'Unknown', 'myAnswer': 'wrong'})
        events = [json.loads(l[6:]) for l in r.text.splitlines() if l.startswith('data: ')]
        self.assertIsNone(next(e['route']['code'] for e in events if e['type'] == 'subject'))
        self.assertIsNone(self.store.one("SELECT * FROM subject WHERE course_code='BOGUS'"))

    def test_timetable_rejects_bad_rows_and_bad_week_ranges(self):
        rows = [{'title': 'Bad', 'weekday': 1, 'start': '10:00', 'end': '09:00'},
                {'title': 'Equal', 'weekday': 1, 'start': '10:00', 'end': '10:00'},
                {'title': 'Good', 'weekday': 2, 'start': '10:00', 'end': '11:00'}]
        r = self.client.post('/api/timetable/apply', json={'rows': rows})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()['written'], 1)
        self.assertEqual(len(r.json()['skipped']), 2)
        self.assertEqual(self.store.one('SELECT count(*) n FROM schedule')['n'], 1)
        for first, last in [(5, 2), (1, 19), (0, 4)]:
            self.assertEqual(self.client.post('/api/timetable/apply', json={'rows': rows, 'weekStart': first, 'weekEnd': last}).status_code, 400)
        with self.assertRaises(ValueError):
            timetable.apply_timetable(self.store, rows, week_start=5, week_end=2)

    def test_rule_plan_respects_deadlines_windows_budget_and_reports_shortfall(self):
        t = create_todo(self.store, title='Experiment', course_code='PY', due_date='2026-09-23', est_minutes=90, prefer_window='evening')
        late = create_todo(self.store, title='Late', due_date='2026-09-21', est_minutes=30)
        insert_schedule(self.store, title='Busy', date='2026-09-21', start_time='18:00', end_time='19:00', type='other', category='life')
        with patch('study_core.webapi._today', return_value='2026-09-21'):
            r = self.client.post('/api/plan', json={'week': 1, 'mode': 'rule', 'perDayMinutes': 60, 'maxBlockMinutes': 30, 'maxBreakMinutes': 5})
        self.assertEqual(r.status_code, 200, r.text)
        blocks = [b for b in r.json()['blocks'] if b['todo_id'] == t.id]
        self.assertEqual(sum(b['minutes'] for b in blocks), 90)
        for b in blocks:
            self.assertLess(b['date'], t.due_date)
            self.assertGreaterEqual(b['start'], '18:00')
            self.assertLessEqual(b['minutes'], 30)
            if b['date'] == '2026-09-21': self.assertGreaterEqual(b['start'], '19:00')
        self.assertTrue(any(x['todo_id'] == late.id for x in r.json()['todoShortfall']))
        self.assertEqual(r.json()['source'], 'rule')

    def test_ai_failure_fallback_preserves_todo_shortfalls(self):
        t = create_todo(self.store, title='Too late', due_date='2026-09-21', est_minutes=60)
        with patch('study_core.webapi._today', return_value='2026-09-21'), \
             patch('study_core.plan_llm.propose_plan', side_effect=RuntimeError('offline')):
            r = self.client.post('/api/plan', json={'week': 1, 'mode': 'llm'})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()['todoShortfall'][0]['todo_id'], t.id)
        self.assertEqual(r.json()['todoShortfall'][0]['planned'], 0)
        self.assertIn('AI', r.json()['hint'])

if __name__ == '__main__':
    unittest.main()
