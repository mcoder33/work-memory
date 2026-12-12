import json
import unittest

from recall import document_search, event_search
import test_recall


class RecallBoundariesTest(unittest.TestCase):
    setUp = test_recall.RecallTest.setUp
    tearDown = test_recall.RecallTest.tearDown
    add = test_recall.RecallTest.add

    def test_public_event_search_empty_query_and_zero_one_limits(self):
        self.add('Кварц первый источник')
        self.add('Кварц второй источник')
        for search in (self.m.find, lambda q, p, limit=8: event_search(self.m, q, p, limit)):
            with self.subTest(search=search):
                self.assertEqual(search('', 'pilot'), [])
                self.assertEqual(search('Кварц', 'pilot', limit=0), [])
                self.assertEqual(len(search('Кварц', 'pilot', limit=1)), 1)

    def test_late_match_excerpt_contains_leading_context_and_real_suffix(self):
        self.add('x' * 1000 + ' Кварц ' + 'z' * 700)
        hit = next(h for h in self.m.find('Кварц', 'pilot') if h.get('event_id'))
        self.assertEqual(hit['excerpt'], '… ' + 'x' * 119 + ' Кварц ' + 'z' * 474 + ' …')

    def test_first_of_start_and_late_terms_keeps_start_without_leading_ellipsis(self):
        text = 'Кварц ' + 'x' * 1000 + ' Янтарь'
        self.add(text)
        hit = next(h for h in self.m.find('Кварц Янтарь', 'pilot') if h.get('event_id'))
        self.assertEqual(hit['excerpt'], text[:600] + ' …')

    def test_exact_600_character_source_has_no_ellipsis(self):
        text = 'Кварц ' + 'x' * 594
        self.assertEqual(len(text), 600)
        self.add(text)
        hit = next(h for h in self.m.find('Кварц', 'pilot') if h.get('event_id'))
        self.assertEqual(hit['excerpt'], text)

    def test_interaction_cyrillic_questions_and_answers_stay_readable(self):
        for payload in ({'questions': [{'question': 'Кварц или янтарь?'}]},
                        {'questions': [], 'answers': [{'answer': 'Кварц выбран'}]}):
            with self.subTest(payload=payload):
                self.add({'kind': 'answered', 'origin': {'line': 7}, **payload}, role='interaction')
                expected = payload.get('questions') or payload['answers']
                hits = self.m.find('Кварц', 'pilot')
                hit = next(h for h in hits if h['excerpt'] == json.dumps(expected, ensure_ascii=False))
                self.assertEqual(hit['kind'], 'interaction')
                self.assertEqual(hit['status'], 'answered')
                self.assertEqual(hit['origin'], {'line': 7})
                self.assertNotIn('\\u', hit['excerpt'])

    def test_document_empty_query_limits_and_closed_rejected_allowlist(self):
        with self.m.db:
            for status in ('confirmed', 'closed', 'rejected', 'superseded', 'archived'):
                self.m.db.execute('INSERT INTO documents VALUES(?,?,?,?,?,?)',
                                  (status, status, 'pilot', 'decision', status, 'Кварц'))
                self.m.db.execute('INSERT INTO search VALUES(?,?,?)', (status, 'pilot', 'Кварц'))
        self.assertEqual(document_search(self.m, '', 'pilot'), [])
        self.assertEqual(document_search(self.m, 'Кварц', 'pilot', limit=0), [])
        self.assertEqual(len(document_search(self.m, 'Кварц', 'pilot', limit=1)), 1)
        self.assertEqual(len(self.m.find('Кварц', 'pilot', limit=1)), 1)
        self.assertEqual(self.m.find('Кварц', 'pilot', limit=0), [])
        self.assertEqual(document_search(self.m, 'Кварц', 'pilot', statuses=()), [])
        hits = document_search(self.m, 'Кварц', 'pilot', statuses=('closed', 'rejected'))
        self.assertEqual({h['status'] for h in hits}, {'closed', 'rejected'})
        self.assertEqual(len(hits), 2)


if __name__ == '__main__':
    unittest.main()
