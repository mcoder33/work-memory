import json
import unittest
import test_memory
from work_memory import summary_field,infer_subjects,Memory
from curation_migration import repair_summaries

class CurationTest(unittest.TestCase):
    setUp=test_memory.MemoryTest.setUp
    tearDown=test_memory.MemoryTest.tearDown
    write=test_memory.MemoryTest.write
    user=test_memory.MemoryTest.user
    final=test_memory.MemoryTest.final
    result=test_memory.MemoryTest.result

    def test_nested_and_truncated_summary_rejected_without_advancing(self):
        self.user('Сравнить сборщики логов')
        result=self.result()
        for text in ('{"goal":"old","summary":"nested"}', '{"goal":"old","summary":"broken [Сокращено;', 'x'*6001):
            with self.subTest(text=text[:40]):
                result['summary']=text
                with self.assertRaises(ValueError):self.memory.consolidate(result)
                self.assertEqual(self.memory.db.execute('select through_seq from sessions').fetchone()[0],0)
        result['summary']='Решение содержит JSON-объект {"schema": "logs"}, но это связное объяснение.'
        self.memory.consolidate(result)

    def test_long_events_and_checkpoint_saved_without_silent_truncation(self):
        text='Длинный содержательный отчёт. '*600
        self.user('Запрос')
        self.final(text)
        self.memory.sync()
        self.assertEqual(self.memory.session_events('session-0001')[-1]['text'],text)
        receipt=self.memory.checkpoint('session-0001',text,[])
        from pathlib import Path
        self.assertEqual(json.loads(Path(receipt['checkpoint']).read_text())['report'],text)
        self.assertNotIn('[Сокращено;',self.memory.session_events('session-0001')[-1]['text'])

    def test_subject_is_independent_of_workspace(self):
        self.user('Создать проект стола-консоли EC-01 в FreeCAD')
        result=self.result();result['goal']='Создать стол-консоль EC-01 в FreeCAD'
        self.memory.consolidate(result)
        row=self.memory.db.execute('select * from sessions').fetchone()
        self.assertEqual(row['project'],'pilot')
        self.assertIn('console-table',self.memory.session_subjects(row))
        self.assertEqual(infer_subjects('Оформить Marking SMS-3562'),['marking'])
        self.assertEqual(infer_subjects('Проверить непонятную задачу'),[])
        self.assertTrue((self.vault/'Память/Каталог/Проекты/console-table.md').exists())
        before={p:p.read_bytes() for p in self.vault.rglob('*.md')}
        self.memory.sync()
        self.assertEqual(before,{p:p.read_bytes() for p in self.vault.rglob('*.md')})

    def test_repair_preserves_history_cursor_staleness_and_is_idempotent(self):
        self.user('Исправить stdout')
        self.final('Слиты изменения stdout; релиз и деплой не выполнялись.')
        self.memory.sync()
        old={'goal':'Исправить stdout','summary':'{"goal":"old","summary":"broken [Сокращено;', 'outcome':'Исторический отчёт','next_steps':[]}
        self.memory.db.execute('UPDATE sessions SET summary=?',(json.dumps(old),));self.memory.db.commit()
        with self.memory.write():
            result=repair_summaries(self.memory)
            self.memory.render_sessions();self.memory.render_working();self.memory.render_center()
        self.assertEqual(len(result['repaired']),1)
        row=self.memory.db.execute('select * from sessions').fetchone()
        self.assertEqual(row['through_seq'],0)
        quality=self.memory.session_quality(row)
        self.assertTrue(quality['stale']);self.assertEqual(quality['summary_state'],'incomplete')
        self.assertEqual(json.loads(self.memory.db.execute('select summary from session_summary_history').fetchone()[0]),old)
        with self.memory.write():self.assertEqual(repair_summaries(self.memory)['repaired'],[])

    def test_unrecoverable_summary_remains_honest_and_revision_history_is_retained(self):
        self.user('Исторический запрос')
        result=self.result();self.memory.consolidate(result)
        self.user('Новые требования')
        result=self.result();self.memory.consolidate(result)
        self.assertEqual(self.memory.db.execute('select count(*) from session_summary_history').fetchone()[0],1)
        old=json.dumps({'goal':'Цель','summary':'Повреждено [Сокращено;', 'outcome':'Неизвестно','next_steps':[]})
        self.memory.db.execute('update sessions set summary=?',(old,));self.memory.db.commit()
        with self.memory.write():r=repair_summaries(self.memory)
        self.assertEqual(r['repaired'],[]);self.assertEqual(r['unrecoverable'],['session-0001'])


    def test_full_sources_have_bounded_note_excerpts_and_link_to_full_values(self):
        text='Полный проверяемый текст. '*700
        self.user('Проверить отчёт');self.final(text);self.memory.sync()
        session_note=(self.vault/'Память/Сессии/session-0001.md').read_text()
        self.assertIn('Выдержка для заметки',session_note)
        self.assertNotIn(text,session_note)
        self.assertEqual(self.memory.session_events('session-0001')[-1]['text'],text)
        result=self.result();result['goal']='Цель '*70;result['outcome']='Результат '*120;result['next_steps']=['Шаг '+str(n)+' '+('деталь '*40) for n in range(5)]
        self.memory.consolidate(result)
        working=next((self.vault/'Память/Рабочая').glob('*.md')).read_text()
        self.assertIn('Остальные шаги (2)',working)
        self.assertNotIn(result['outcome'],working)
        self.assertIn(result['outcome'],(self.vault/'Память/Сессии/session-0001.md').read_text())
