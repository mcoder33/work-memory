"""Optional, offline multilingual embedding recall and local cross-encoder reranking.

Install sentence-transformers separately and provision a multilingual model directory.
Runtime accepts local directories only: it never fetches model weights or remote code.
Candidates are bounded recent events/documents plus scoped lexical matches, not a full
vector index. Configure semantic_search.model_path; reranker_path is optional.
"""
from functools import lru_cache
import math
from pathlib import Path


class SemanticUnavailable(ValueError):
    """Semantic recall was requested but local inference cannot run."""


def _model_path(value, name):
    if not value:
        raise SemanticUnavailable(f'semantic_search.{name} must name a local model directory')
    path = Path(value).expanduser()
    if not path.is_dir():
        raise SemanticUnavailable(f'semantic_search.{name}: local model directory does not exist: {path}')
    return str(path.resolve())


@lru_cache(maxsize=2)
def _load_model(path, reranker):
    try:
        import sentence_transformers
        model_type = sentence_transformers.CrossEncoder if reranker else sentence_transformers.SentenceTransformer
        return model_type(path, device='cpu', local_files_only=True, trust_remote_code=False)
    except (ImportError, OSError, ValueError, RuntimeError) as exc:
        raise SemanticUnavailable(f'Local semantic model unavailable (install sentence-transformers and provision local weights): {exc}') from exc


def _in_scope(memory, hit, project):
    scope = hit.get('project')
    allowed = memory.config.get('include_projects', [])
    if hit.get('status') in ('superseded', 'archived'):
        return False
    # Global documents are shared; raw events always belong to their own scope.
    shared = scope == 'global' and not hit.get('event_id')
    return (not project or scope == project or shared) and (not allowed or scope in allowed or shared)


def _key(hit):
    return ('event', hit['event_id']) if hit.get('event_id') else ('document', hit['path'])


def _document_candidates(memory, project, bound):
    # Filter in SQL before LIMIT, so foreign projects cannot consume the budget.
    clauses = ["status NOT IN ('superseded','archived')"]
    params = []
    if project:
        clauses.append("project IN (?, 'global')")
        params.append(project)
    allowed = memory.config.get('include_projects', [])
    if allowed:
        clauses.append("project IN (" + ','.join('?' for _ in allowed) + ", 'global')")
        params.extend(allowed)
    params.append(bound)
    rows = memory.db.execute('SELECT path,project,kind,status,body AS excerpt FROM documents WHERE '
                             + ' AND '.join(clauses) + ' ORDER BY rowid DESC LIMIT ?', params)
    return [dict(row) for row in rows]


def _candidates(memory, project, bound, hits):
    from recall import event_candidates
    candidates = {_key(hit): dict(hit) for hit in hits[:bound] if _in_scope(memory, hit, project)}
    documents = _document_candidates(memory, project, bound)
    events = event_candidates(memory, project, limit=bound)
    # Alternate document/event candidates: neither source can starve the other.
    for index in range(max(len(documents), len(events))):
        for source in (events, documents):
            if index < len(source):
                hit = source[index]
                if len(candidates) < bound and _in_scope(memory, hit, project):
                    candidates.setdefault(_key(hit), dict(hit))
    return list(candidates.values())


def _similarities(model, query, texts):
    try:
        vectors = model.encode([query[:4000]] + texts, batch_size=16,
                               show_progress_bar=False, normalize_embeddings=True)
        return [float(sum(a * b for a, b in zip(vectors[0], vector))) for vector in vectors[1:]]
    except (OSError, ValueError, RuntimeError) as exc:
        raise SemanticUnavailable(f'Local embedding inference failed: {exc}') from exc


def _fuse(candidates, scores, lexical, threshold):
    results = []
    for hit, similarity in zip(candidates, scores):
        if not math.isfinite(similarity):
            raise SemanticUnavailable('Local embedding model returned a non-finite similarity')
        lexical_rank = lexical.get(_key(hit))
        if similarity < threshold and lexical_rank is None:
            continue
        # A small lexical rank bonus prevents weak keyword matches from excluding
        # a strong nonlexical match while preserving exact evidence.
        fused = similarity
        if lexical_rank is not None:
            fused += 0.1 * 60 / (60 + lexical_rank)
        result = dict(hit, semantic_score=similarity, score=-fused)
        result.pop('text', None)
        result['excerpt'] = result['excerpt'][:600]
        results.append(result)
    return sorted(results, key=lambda hit: hit['score'])


def _rerank(path, query, results, original_texts):
    ranker = _load_model(_model_path(path, 'reranker_path'), True)
    pairs = [(query[:4000], original_texts[_key(hit)]) for hit in results]
    try:
        reranked = ranker.predict(pairs, batch_size=16, show_progress_bar=False)
        for hit, score in zip(results, reranked):
            hit['rerank_score'] = float(score)
            if not math.isfinite(hit['rerank_score']):
                raise ValueError('non-finite rerank score')
    except (OSError, ValueError, RuntimeError) as exc:
        raise SemanticUnavailable(f'Local reranking failed: {exc}') from exc
    return sorted(results, key=lambda hit: (-hit['rerank_score'], hit['score']))


def _similarity_threshold(settings):
    threshold = float(settings.get('min_similarity', 0.25))
    if not math.isfinite(threshold) or not -1 <= threshold <= 1:
        raise ValueError('semantic_search.min_similarity must be between -1 and 1')
    return threshold


def semantic_search(memory, query, project=None, limit=8, hits=()):
    """Fuse cosine and lexical ranks, optionally reranking with a local CrossEncoder.

    Raises SemanticUnavailable for absent/incomplete local setup. No DB writes,
    background work, downloads or private-text transmission. At most 1024 scoped
    candidates and 4000 characters per candidate are sent to local inference.
    """
    settings = memory.config.get('semantic_search', {})
    path = _model_path(settings.get('model_path'), 'model_path')
    if limit <= 0 or not query.strip():
        return []
    bound = max(1, min(1024, int(settings.get('candidate_limit', 256))))
    threshold = _similarity_threshold(settings)
    candidates = _candidates(memory, project, bound, hits)
    model = _load_model(path, False)
    if not candidates:
        return []
    texts = [str(hit.get('text') or hit['excerpt'])[:4000] for hit in candidates]
    scores = _similarities(model, query, texts)
    lexical = {_key(hit): rank for rank, hit in enumerate(hits[:bound], 1) if _in_scope(memory, hit, project)}
    results = _fuse(candidates, scores, lexical, threshold)
    if settings.get('reranker_path') and results:
        original_texts = {_key(hit): text for hit, text in zip(candidates, texts)}
        results = _rerank(settings['reranker_path'], query, results, original_texts)
    return results[:limit]
