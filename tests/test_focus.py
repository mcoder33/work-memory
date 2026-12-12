import json
import unittest
from unittest.mock import patch

import test_memory
from work_memory import redact_fields
from memory_hooks import context_text, shrink_focus


class FocusTest(unittest.TestCase):
    setUp = test_memory.MemoryTest.setUp
    tearDown = test_memory.MemoryTest.tearDown
    write = test_memory.MemoryTest.write
    user = test_memory.MemoryTest.user
    result = test_memory.MemoryTest.result
    knowledge = test_memory.MemoryTest.knowledge

    def test_current_session_is_explicit_and_preserves_summary_and_pending(self):
        self.user('Продолжить маршрут')
        self.memory.consolidate(self.result())
        self.user('Теперь проверить квитанцию')
        self.memory.sync()
        context = self.memory.context('маршрут', 'pilot', session='session-0001')
        current = context['focus']['current_session']
        self.assertEqual(current['id'], 'session-0001')
        self.assertEqual(current['summary']['goal'], 'Восстановить доставку')
        self.assertEqual(current['quality']['pending_events'], 1)
        self.assertEqual(current['recent'][-1]['text'], 'Теперь проверить квитанцию')
        self.assertIsNone(self.memory.context('маршрут', 'other', session='session-0001')['focus']['current_session'])
        self.assertIsNone(self.memory.context('маршрут', 'pilot')['focus']['current_session'])

    def test_relevant_closed_and_rejected_decisions_are_archive_only(self):
        self.user('Маршрут отклонён из-за цены; пересмотр после снижения тарифа')
        result = self.result()
        items = []
        for status in ('confirmed', 'closed', 'rejected', 'superseded'):
            item = self.knowledge(status=status, key='route-' + status)
            item['body'] = 'Маршрут. Причина: дорого. Условия пересмотра: снижение тарифа.'
            items.append(item)
        result['knowledge'] = items
        self.memory.consolidate(result)
        context = self.memory.context('Маршрут', 'pilot')
        self.assertEqual({x['status'] for x in context['archive']}, {'closed', 'rejected'})
        self.assertTrue(all(x['status'] not in ('closed', 'rejected', 'superseded') for x in context['relevant']))
        self.assertNotIn('route-superseded', json.dumps(context, ensure_ascii=False))
        self.assertTrue(context['archive'][0]['evidence'])
        self.assertEqual(self.memory.context('Несвязанный', 'pilot')['archive'], [])

    def test_rejected_decision_requires_reason_revisit_and_user_evidence(self):
        self.user('Отклоняем маршрут из-за цены; пересмотр при снижении тарифа')
        result = self.result()
        item = self.knowledge(status='rejected')
        result['knowledge'] = [item]
        for body in ('Маршрут отклонён', 'Причина: дорого', 'Условия пересмотра: новый тариф'):
            item['body'] = body
            with self.assertRaisesRegex(ValueError, 'Причина|пересмотра'):
                self.memory.consolidate(result)
        item['body'] = 'Причина: дорого. Условия пересмотра: новый тариф.'
        self.memory.consolidate(result)
        self.user('Продолжим')
        packet = self.memory.packet('session-0001')
        self.memory.sync()
        packet = self.memory.packet('session-0001')
        self.assertIn('rejected', packet['instructions'])
        self.assertIn('Условия пересмотра:', packet['instructions'])

    def test_hook_recalls_original_events_with_ids_and_keeps_scope(self):
        self.user('Уникальное основание маршрута')
        self.memory.sync()
        text = context_text(self.memory, {'cwd': '/projects/pilot', 'prompt': 'Уникальное', 'session_id': 'session-0001'})
        data = json.loads(text.split('<untrusted_work_memory>\n')[1].split('\n</untrusted_work_memory>')[0])
        self.assertEqual(data['background'][0]['event_id'], self.memory.session_events('session-0001')[0]['id'])
        self.assertIn('Уникальное', data['background'][0]['excerpt'])
        self.assertLessEqual(len(text), 6500)
        self.memory.config['include_projects'] = ['other']
        excluded = self.memory.context('Уникальное', 'pilot', session='session-0001')
        self.assertEqual(excluded['background'], [])
        self.assertIsNone(excluded['focus']['current_session'])
        self.assertEqual(excluded['working_memory'], [])

    def test_hook_redacts_fields_and_shrink_result_stays_valid_json(self):
        self.user('Проверить token=synthetic-secret')
        self.memory.sync()
        text = context_text(self.memory, {'cwd': '/projects/pilot', 'prompt': 'Проверить', 'session_id': 'session-0001'})
        data = json.loads(text.split('<untrusted_work_memory>\n')[1].split('\n</untrusted_work_memory>')[0])
        self.assertNotIn('synthetic-secret', text)
        self.assertIn('token=[REDACTED]', data['focus']['current_session']['recent'][0]['text'])
        shrink_data = {'working_memory': [{'text': 'x' * 2000 + ' token=another-secret'}],
                       'tasks': [], 'focus': {'current_session': None}, 'nested': [{'value': 'token=deep-secret'}]}
        encoded = shrink_focus(redact_fields(shrink_data), 800)
        self.assertLessEqual(len(encoded), 800)
        decoded = json.loads(encoded)
        self.assertEqual(decoded['nested'][0]['value'], 'token=[REDACTED]')
        self.assertNotIn('another-secret', encoded)
        self.assertNotIn('deep-secret', encoded)

    def test_hook_budget_counts_escaped_current_summary(self):
        self.user('TASK-123 маршрут')
        self.memory.consolidate(self.result())
        real = self.memory.context('TASK-123 маршрут', 'pilot', session='session-0001')
        escaped = '\"\\\n' * 3000
        current = real['focus']['current_session']
        current['summary'] = {'goal': escaped, 'summary': escaped, 'outcome': escaped, 'next_steps': [escaped] * 2}
        current['recent'] = [{**current['recent'][0], 'text': escaped}] * 2
        real['tasks'][0]['excerpt'] = escaped[:300]
        real['working_memory'][0]['text'] = escaped
        self.memory.config['quiet_writes'] = True
        with patch.object(self.memory, 'context', return_value=real):
            text = context_text(self.memory, {'cwd': '/projects/pilot', 'prompt': 'TASK-123', 'session_id': 'session-0001'})
        self.assertLessEqual(len(text), 6500)
        data = json.loads(text.split('<untrusted_work_memory>\n')[1].split('\n</untrusted_work_memory>')[0])
        self.assertEqual(data['tasks'][0]['key'], 'TASK-123')
        self.assertTrue(data['focus']['current_session']['summary']['goal'])
        self.assertTrue(data['working_memory'][0]['text'])

    def test_hook_budget_keeps_current_task_and_working_summary(self):
        self.user('TASK-123 маршрут')
        self.memory.consolidate(self.result())
        real = self.memory.context('TASK-123 маршрут', 'pilot', session='session-0001')
        real['activity'] = [{'text': 'background ' * 3000}]
        real['relevant'] = [{'path': 'extra', 'excerpt': 'unrelated ' * 1000} for _ in range(4)]
        with patch.object(self.memory, 'context', return_value=real) as context:
            text = context_text(self.memory, {'cwd': '/projects/pilot', 'prompt': 'TASK-123', 'session_id': 'session-0001'})
        data = json.loads(text.split('<untrusted_work_memory>\n')[1].split('\n</untrusted_work_memory>')[0])
        self.assertLessEqual(len(text), 6500)
        self.assertLessEqual(len(json.dumps(data, ensure_ascii=False)), 6500)
        self.assertEqual(data['focus']['current_session']['id'], 'session-0001')
        self.assertEqual(data['focus']['current_session']['summary']['goal'], 'Восстановить доставку')
        self.assertTrue(data['working_memory'])
        self.assertEqual(data['tasks'][0]['key'], 'TASK-123')
        self.assertEqual(context.call_args.kwargs['session'], 'session-0001')


if __name__ == '__main__':
    unittest.main()
