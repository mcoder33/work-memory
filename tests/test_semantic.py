"""Semantic recall contracts; inference is substituted only at the model boundary."""
import types
import os
import socket
import unittest
from unittest.mock import patch

import test_memory
from semantic import SemanticUnavailable, semantic_search


class SemanticTest(unittest.TestCase):
    setUp = test_memory.MemoryTest.setUp
    tearDown = test_memory.MemoryTest.tearDown
    write = test_memory.MemoryTest.write
    user = test_memory.MemoryTest.user

    def configure(self):
        self.model = self.root / 'model'
        self.model.mkdir()
        self.memory.config['semantic_search'] = {'model_path': str(self.model)}

    def hit(self, path, text, project='pilot', **extra):
        return dict(path=path, project=project, kind='note', status='confirmed',
                    excerpt=text, score=-1, **extra)

    def document(self, path, text, project='pilot', status='confirmed'):
        self.memory.db.execute('INSERT INTO documents VALUES(?,?,?,?,?,?)',
                               (path, 'hash', project, 'note', status, text))

    def embeddings(self, texts, **kwargs):
        # Cross-language paraphrase without any shared lexical tokens.
        return [[1., 0.] if ('автомоб' in t or 'vehicle' in t) else [0., 1.] for t in texts]

    def test_missing_model_is_explicit_without_importing_backend(self):
        with self.assertRaisesRegex(SemanticUnavailable, 'model_path'):
            semantic_search(self.memory, 'query', 'pilot', 5, [])
        self.memory.config['semantic_search'] = {'model_path': '/missing/local-model'}
        with self.assertRaisesRegex(SemanticUnavailable, 'directory'):
            semantic_search(self.memory, 'query', 'pilot', 5, [])

    def test_nonlexical_event_recalled_with_exact_evidence_and_strict_scope(self):
        self.configure()
        self.user('Ремонт автомобиля завершён')
        self.memory.sync()
        with patch('semantic._load_model', return_value=types.SimpleNamespace(encode=self.embeddings)):
            hits = semantic_search(self.memory, 'vehicle repair', 'pilot', 5, [])
        self.assertTrue(hits)
        self.assertEqual(hits[0]['project'], 'pilot')
        self.assertIn('автомобиля', hits[0]['excerpt'])
        self.assertTrue(hits[0]['event_id'])
        self.assertEqual(self.memory.show(hits[0]['event_id'])['role'], 'user')

    def test_filters_candidates_and_input_hits_before_inference(self):
        self.configure()
        self.memory.config['include_projects'] = ['pilot']
        self.document('car', 'Ремонт автомобиля')
        self.document('foreign', 'PRIVATE vehicle', 'other')
        self.document('old', 'ARCHIVED vehicle', status='archived')
        self.document('global', 'Shared vehicle', 'global')
        captured = []
        def encode(texts, **kwargs):
            captured.extend(texts)
            return self.embeddings(texts)
        lexical = [self.hit('foreign-hit', 'SECRET vehicle', 'other')]
        with patch('semantic._load_model', return_value=types.SimpleNamespace(encode=encode)):
            hits = semantic_search(self.memory, 'vehicle', 'pilot', 8, lexical)
        self.assertEqual({h['path'] for h in hits}, {'car', 'global'})
        self.assertFalse(any('PRIVATE' in t or 'ARCHIVED' in t or 'SECRET' in t for t in captured))

    def test_lexical_evidence_retained_and_event_ids_deduplicated(self):
        self.configure()
        lexical = [self.hit('same', 'lexical anchor', event_id='one'),
                   self.hit('same', 'other evidence', event_id='two')]
        with patch('semantic._load_model', return_value=types.SimpleNamespace(encode=self.embeddings)):
            hits = semantic_search(self.memory, 'vehicle', 'pilot', 8, lexical)
        self.assertEqual({h['event_id'] for h in hits}, {'one', 'two'})
        self.assertTrue(all(h['semantic_score'] == 0 for h in hits))

    def test_local_loader_forbids_downloads_and_remote_code(self):
        self.configure()
        from semantic import _load_model
        _load_model.cache_clear()
        ctor = unittest.mock.Mock(return_value=object())
        with patch.dict('sys.modules', {'sentence_transformers': types.SimpleNamespace(SentenceTransformer=ctor)}):
            _load_model(str(self.model), False)
        ctor.assert_called_once_with(str(self.model), device='cpu', local_files_only=True,
                                     trust_remote_code=False)
        _load_model.cache_clear()

    def test_optional_cross_encoder_reranks_real_pairs(self):
        self.configure()
        self.memory.config['semantic_search']['reranker_path'] = str(self.model)
        self.document('b', 'vehicle two')
        self.document('a', 'vehicle one')
        ranker = unittest.mock.Mock()
        ranker.predict.return_value = [0., 10.]
        with patch('semantic._load_model', side_effect=[types.SimpleNamespace(encode=self.embeddings), ranker]):
            hits = semantic_search(self.memory, 'vehicle', 'pilot', 2, [])
        self.assertEqual(hits[0]['path'], 'b')
        self.assertEqual(ranker.predict.call_args.args[0], [('vehicle', 'vehicle one'), ('vehicle', 'vehicle two')])

    def test_missing_dependency_and_inference_failure_are_explicit(self):
        self.configure()
        self.document('a', 'vehicle one')
        from semantic import _load_model
        _load_model.cache_clear()
        with patch.dict('sys.modules', {'sentence_transformers': None}):
            with self.assertRaisesRegex(SemanticUnavailable, 'install sentence-transformers'):
                semantic_search(self.memory, 'vehicle', 'pilot', 2, [])
        encoder = unittest.mock.Mock()
        encoder.encode.side_effect = RuntimeError('bad local weights')
        with patch('semantic._load_model', return_value=encoder):
            with self.assertRaisesRegex(SemanticUnavailable, 'inference failed'):
                semantic_search(self.memory, 'vehicle', 'pilot', 2, [])

    def test_candidate_budget_is_bounded_and_foreign_rows_do_not_consume_it(self):
        self.configure()
        self.memory.config['semantic_search']['candidate_limit'] = 2
        self.document('a', 'vehicle one')
        self.document('b', 'vehicle two')
        self.document('c', 'vehicle three')
        for n in range(4):
            self.document(f'foreign{n}', 'SECRET vehicle', 'other')
        encoder = unittest.mock.Mock()
        encoder.encode.side_effect = self.embeddings
        with patch('semantic._load_model', return_value=encoder):
            hits = semantic_search(self.memory, 'vehicle', 'pilot', 8, [])
        self.assertEqual(len(hits), 2)
        self.assertEqual(len(encoder.encode.call_args.args[0]), 3)
        self.assertTrue(all(hit['project'] == 'pilot' for hit in hits))

    def test_strong_nonlexical_match_beats_full_weak_lexical_results(self):
        self.configure()
        self.document('semantic', 'Ремонт автомобиля' + ' long' * 2000)
        lexical = [self.hit(f'word-{n}', 'merely lexical') for n in range(8)]
        with patch('semantic._load_model', return_value=types.SimpleNamespace(encode=self.embeddings)):
            hits = semantic_search(self.memory, 'vehicle', 'pilot', 1, lexical)
        self.assertEqual(hits[0]['path'], 'semantic')
        self.assertLessEqual(len(hits[0]['excerpt']), 600)
        self.assertNotIn('text', hits[0])

    @unittest.skipUnless(os.environ.get('WORKMEM_TEST_EMBEDDING_MODEL'), 'optional local model not provisioned')
    def test_real_multilingual_model_offline_on_synthetic_events(self):
        import sentence_transformers  # Import before socket guards; no inference substitution.
        self.memory.config['semantic_search'] = {'model_path': os.environ['WORKMEM_TEST_EMBEDDING_MODEL']}
        self.user('Механик заменил двигатель и отремонтировал автомобиль.')
        self.user('На обед приготовили овощной суп и салат.')
        self.memory.sync()
        with patch.object(socket.socket, 'connect', side_effect=AssertionError('network forbidden')) as connect:
            hits = semantic_search(self.memory, 'How was the broken car fixed?', 'pilot', 1, [])
        connect.assert_not_called()
        self.assertEqual(hits[0]['role'], 'user')
        self.assertIn('автомобиль', hits[0]['excerpt'])
        self.assertNotIn('text', hits[0])

    @unittest.skipUnless(os.environ.get('WORKMEM_TEST_EMBEDDING_MODEL') and os.environ.get('WORKMEM_TEST_RERANKER'),
                         'optional local models not provisioned')
    def test_real_cross_encoder_offline_on_synthetic_documents(self):
        import sentence_transformers
        self.memory.config['semantic_search'] = {
            'model_path': os.environ['WORKMEM_TEST_EMBEDDING_MODEL'],
            'reranker_path': os.environ['WORKMEM_TEST_RERANKER']}
        lexical = [self.hit('noise', 'The moon orbits the Earth.'),
                   self.hit('answer', 'Paris is the capital of France.')]
        with patch.object(socket.socket, 'connect', side_effect=AssertionError('network forbidden')) as connect:
            hits = semantic_search(self.memory, 'What is the capital of France?', 'pilot', 2, lexical)
        connect.assert_not_called()
        self.assertEqual(hits[0]['path'], 'answer')
        self.assertGreater(hits[0]['rerank_score'], hits[1]['rerank_score'])


if __name__ == '__main__':
    unittest.main()
