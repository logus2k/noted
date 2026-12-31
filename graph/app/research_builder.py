"""GraphRAG global-layer builder.

Orchestrates Phase 1C pipeline for the cross-project thematic graph:
  1. md_scanner walks documents/** + data/documents/** -> markdown_doc
     entities + extraction-purpose markdown_chunk entities + chunked_into
     relationships.
  2. For each chunk, Gemma extracts entities (concept, person, organization,
     term). Entities above the confidence floor become nodes; each one
     gets a :mentions edge from the originating chunk.
  3. Results are atomically swapped into ArcadeDB under project_id='__global__'.

Phases 1D-1E will extend this orchestrator with sameAs, Leiden, PageRank,
and community summaries. The shape of this file will evolve.
"""

from __future__ import annotations

import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone

from app import state as domain_state
from app.analytics.graph_metrics import (
    apply_metrics_to_entities,
    build_community_entities,
    compute_pagerank_and_communities,
    compute_pagerank_and_communities_arcadedb,
)
from app.analytics.sameas import compute_sameas_edges, compute_similar_to_edges
from app.arcadedb_client import ArcadeDBError
from app.config import (
    ENTITY_EXTRACT_PARALLELISM,
    GLOBAL_PROJECT_ID,
    GRAPH_ANALYTICS_BACKEND,
    USE_GRAPHBATCH_V2,
)
from app.extractors.gemma_community_summarizer import summarize_communities
from app.extractors.gemma_entity_extractor import GemmaEntityExtractor
from app.graph_storage import GraphStorage
from app.models import Entity, Relationship
from app.rag_client import RagClient, RagClientError
from app.scanners.md_scanner import MdChunk, MdScanner, _process_file as _scan_one_file
from app.progress_events import emit_progress


# Cache collection names. retriever.py reads these.
ENTITY_CACHE_COLLECTION = 'gr_entities'
SUMMARY_CACHE_COLLECTION = 'gr_summaries'

logger = logging.getLogger(__name__)


@dataclass
class ResearchBuildStats:
    """Counts + timing for a single rebuild run."""
    started_at: str
    finished_at: str
    md_docs: int = 0
    extraction_chunks: int = 0
    extracted_entities: int = 0
    accepted_entities: int = 0
    below_floor: int = 0
    sameas_edges: int = 0
    similar_to_edges: int = 0
    communities: int = 0
    community_summaries: int = 0
    entities_written: int = 0
    relationships_written: int = 0
    duration_seconds: float = 0.0

    def to_dict(self) -> dict:
        return self.__dict__.copy()


class ResearchBuilder:
    """Builds the GraphRAG thematic layer for one KB.

    P3.2: parameterized at construction with a per-KB context (kb_id +
    project_id + collection names). One ResearchBuilder per KB, held by
    the matching KBContext. Multiple KBs run independently (each has its
    own builder, its own progress dict, its own GraphStorage instance).
    """

    def __init__(
        self,
        kb_id: str | None = None,
        project_id: str | None = None,
        arcadedb_database: str | None = None,
        corpus_collection: str | None = None,
        entity_cache_collection: str | None = None,
        summary_cache_collection: str | None = None,
        scanner: MdScanner | None = None,
        extractor: GemmaEntityExtractor | None = None,
        storage: GraphStorage | None = None,
        rag_client: RagClient | None = None,
    ):
        # Per-Domain config. The ArcadeDB database for this Domain lives
        # inside the shared noted-arcadedb container; `project_id` is the
        # legacy alias and resolves to the same value.
        self.kb_id = kb_id or 'noted'
        db = arcadedb_database or project_id or GLOBAL_PROJECT_ID
        self.arcadedb_database = db
        self.project_id = db  # back-compat alias
        self.corpus_collection = corpus_collection or f'{self.kb_id}__corpus'
        self.entity_cache_collection = entity_cache_collection or ENTITY_CACHE_COLLECTION
        self.summary_cache_collection = summary_cache_collection or SUMMARY_CACHE_COLLECTION

        self._scanner = scanner or MdScanner(kb_id=self.kb_id)
        self._extractor = extractor or GemmaEntityExtractor()
        self._storage = storage or GraphStorage(arcadedb_database=db)
        self._rag = rag_client or RagClient()
        # Live progress, mutated during build(). Single-writer single-reader
        # (rebuild is serialized by the caller's lock), no synchronization
        # needed. Eventual consistency is fine for progress reporting.
        self.progress: dict = {'phase': 'idle'}

        # SUSPEND/RESUME state. When the cache push (or another
        # recoverable phase) exhausts retries, we don't raise — the
        # build worker thread blocks on this event with all extracted
        # state still in local variables. The operator can fix the
        # underlying issue (e.g. restart embeddings-server so the embedder comes
        # back), then hit Resume to set _suspend_action='resume' and
        # signal the event. Or hit Abort to give up.
        #
        # Holding the event in memory means a noted-graph restart loses
        # the suspended state — the build can't be resumed from a fresh
        # process. That's an acceptable tradeoff: the operator's window
        # to fix-and-resume is typically <5 min, and a graph restart
        # implies bigger problems. Persistence-based suspend is a
        # separate, larger refactor we explicitly chose to defer.
        import threading as _threading
        self._suspend_event = _threading.Event()
        self._suspend_action: str | None = None  # 'resume' | 'abort' | None
        # Default suspend timeout: 60 min. Configurable per-call if
        # needed. After timeout, the wait returns False and the
        # builder treats it as an abort.
        self._suspend_timeout_seconds = 3600

    def request_resume(self) -> bool:
        """Wake a suspended build. Returns True iff the build was
        actually suspended; False otherwise (call ignored)."""
        if self.progress.get('phase') != 'suspended':
            return False
        self._suspend_action = 'resume'
        self._suspend_event.set()
        return True

    def request_abort(self) -> bool:
        """Wake a suspended build with an abort signal. Returns True
        iff the build was actually suspended; False otherwise."""
        if self.progress.get('phase') != 'suspended':
            return False
        self._suspend_action = 'abort'
        self._suspend_event.set()
        return True

    def _suspend_for(
        self, suspended_phase: str, payload: dict,
    ) -> str:
        """Block the worker thread until the operator resumes or
        aborts. `payload` describes the failure context for the UI
        and is merged into self.progress.

        Returns the resume action: 'resume' (caller should retry the
        failed step) or 'abort' (caller should raise).
        """
        # Reset the event + action for this suspension cycle.
        self._suspend_event.clear()
        self._suspend_action = None

        # Snapshot the suspend payload to disk so the operator can see
        # context survived a noted-graph restart, even though the
        # worker thread itself can't resume across restart.
        try:
            from app.config import DOMAIN_HOME_DIR as _DHD
            state_dir = os.path.join(_DHD, self.kb_id, 'state')
            os.makedirs(state_dir, exist_ok=True)
            import json as _json
            from datetime import datetime as _dt, timezone as _tz
            with open(os.path.join(state_dir, 'suspended.json'), 'w') as f:
                _json.dump({
                    'suspended_phase': suspended_phase,
                    'suspended_at': _dt.now(_tz.utc).isoformat(),
                    **payload,
                }, f, indent=2, sort_keys=True)
        except Exception as _e:
            logger.warning('Domain %s: could not persist suspended.json: %s',
                           self.kb_id, _e)

        prev_phase = self.progress.get('phase', 'unknown')
        self._set_phase(
            'suspended',
            suspended_phase=suspended_phase,
            suspended_at_phase=prev_phase,
            **payload,
        )
        logger.warning(
            'Domain %s: SUSPENDED at phase=%s — waiting for resume/abort '
            '(timeout=%ds). Payload: %s',
            self.kb_id, suspended_phase, self._suspend_timeout_seconds, payload,
        )

        # Block. Returns False on timeout.
        signaled = self._suspend_event.wait(self._suspend_timeout_seconds)
        action = self._suspend_action or ('abort' if not signaled else 'abort')
        # Clear the suspended.json marker - we're moving on either way.
        try:
            from app.config import DOMAIN_HOME_DIR as _DHD
            os.remove(os.path.join(_DHD, self.kb_id, 'state', 'suspended.json'))
        except Exception:
            pass
        if not signaled:
            logger.warning(
                'Domain %s: suspend timeout (%ds) elapsed without resume; '
                'treating as abort.',
                self.kb_id, self._suspend_timeout_seconds,
            )
        return action

    def _set_sub_phase(self, sub_phase: str, done: int, total: int) -> None:
        """Promote per-chunk progress from `graph_storage`'s long writing
        loops up to `self.progress` so the UI can render it. Without this
        the user sees `phase: writing` for ~12 minutes with no movement;
        sub-phase fields make each step's progress visible.

        Field shape (consumed by DomainKnowledgeTab):
          sub_phase: str — short label (e.g. 'writing.mention_edges')
          sub_done: int  — completed units (chunks of UNWIND batches)
          sub_total: int — total units in this sub-phase
          sub_pct: float — convenience for the bar (0..100)

        Cleared (set to None) by the next `_set_phase` transition so
        stale fields from a prior sub-phase don't carry over."""
        self.progress['sub_phase'] = sub_phase
        self.progress['sub_done'] = done
        self.progress['sub_total'] = total
        if total and total > 0:
            self.progress['sub_pct'] = round(100 * done / total, 1)

    def _set_phase(self, phase: str, **extra):
        """Update the progress dict. Thread-safe enough (see __init__ note)."""
        # Clear sub-phase fields when the top-level phase changes — they're
        # specific to the prior phase and would mislead the UI otherwise.
        for key in ('sub_phase', 'sub_done', 'sub_total', 'sub_pct'):
            self.progress.pop(key, None)
        old_phase = self.progress.get('phase')
        self.progress['phase'] = phase
        self.progress.update(extra)
        # Log every transition so a stuck-or-wrong Monitor reading can be
        # correlated against the source of the change in container logs.
        # Cheap (one log line per phase change, not per chunk), high value
        # for diagnosis.
        if old_phase != phase:
            extras_str = ''
            if extra:
                pairs = [f'{k}={v}' for k, v in extra.items() if k != 'started_at']
                if pairs:
                    extras_str = f' ({", ".join(pairs)})'
            logger.info(
                'phase[%s]: %s -> %s%s',
                self.kb_id, old_phase, phase, extras_str,
            )
        # Live progress to subscribers (Socket.IO room kb:<domain>); best-effort.
        emit_progress(self.kb_id, self.progress)

    def build(
        self,
        dry_run: bool = False,
        limit_chunks: int | None = None,
        skip_analytics: bool = False,
        skip_community_summaries: bool = False,
    ) -> ResearchBuildStats:
        """Run the pipeline.

        dry_run: skip Gemma extraction entirely; commit doc + chunk nodes.
        limit_chunks: cap extraction to first N chunks.
        skip_analytics: skip sameAs + Leiden + PageRank (leaves graph as-is).
        skip_community_summaries: skip the Gemma community-summary pass
            (useful for fast incremental tests once analytics are stable).
        """
        started = datetime.now(timezone.utc)
        t0 = _now()
        self.progress = {
            'phase': 'starting',
            'operation': 'rebuild',
            'started_at': started.isoformat(),
            'md_docs': 0,
            'extraction_chunks_total': 0,
            'extraction_chunks_done': 0,
            'entities_accepted': 0,
            'communities_total': 0,
            'communities_summarized': 0,
        }
        try:
            stats = self._build_body(
                started, t0,
                dry_run=dry_run,
                limit_chunks=limit_chunks,
                skip_analytics=skip_analytics,
                skip_community_summaries=skip_community_summaries,
            )
        except Exception as e:
            # Surface the failure in the progress dict so /status reflects
            # it (the next caller of /status sees `phase: 'error'` plus the
            # specific message). The phase that was active when the error
            # raised is preserved as `failed_phase` so KB Monitor can show
            # WHERE the build broke (e.g. failed_phase=caching for the
            # entity-cache push timeout that took down the `ml` domain).
            failed_phase = self.progress.get('phase', 'unknown')
            self._set_phase('error',
                            error=f'{type(e).__name__}: {e}',
                            failed_phase=failed_phase)
            logger.exception('Research build failed at phase %s', failed_phase)
            raise

        # Fresh-domain analytics fix. The `arcadedb` analytics backend runs
        # algo.pagerank / algo.louvain against the *persisted* graph, but a
        # full rebuild only persists the graph in its 'writing' phase — AFTER
        # analytics has already run inside `_build_body`. On a fresh domain
        # the graph is still empty when analytics runs, so it yields 0
        # communities / 0 PageRank. Detect that signature (analytics was
        # requested, entities were extracted, yet 0 communities came out) and
        # re-run analytics now that the graph IS persisted, via the standard
        # recluster path. Existing domains see communities > 0 here (analytics
        # ran on their prior persisted graph) so this is a no-op for them.
        if (not dry_run and not skip_analytics
                and GRAPH_ANALYTICS_BACKEND == 'arcadedb'
                and stats.communities == 0
                and stats.accepted_entities > 0):
            logger.info(
                'Research build: 0 communities on a non-empty graph with the '
                'arcadedb analytics backend — analytics ran pre-write against '
                'an empty graph. Running a recluster pass over the now-'
                'persisted graph.'
            )
            try:
                rc = self.recluster()
                stats.communities = rc.get('communities', stats.communities)
                stats.community_summaries = rc.get(
                    'community_summaries', stats.community_summaries)
                logger.info(
                    'Research build: post-rebuild recluster produced %d '
                    'communities, %d community summaries.',
                    stats.communities, stats.community_summaries,
                )
            except Exception:
                # The base graph is fully written and usable; only the
                # community layer is missing. Don't fail the whole rebuild —
                # the user can still trigger "Recluster Now" manually.
                logger.exception(
                    'Research build: post-rebuild recluster pass failed; the '
                    'graph is written but has no communities. A manual '
                    'recluster will fix it.'
                )
        return stats

    def _build_body(
        self,
        started,
        t0: float,
        dry_run: bool,
        limit_chunks: int | None,
        skip_analytics: bool,
        skip_community_summaries: bool,
    ) -> ResearchBuildStats:

        # 1. Scan markdown.
        self._set_phase('scanning')
        md_entities, md_rels, chunks = self._scanner.scan(
            progress_writer=self.progress.update,
        )
        md_docs = sum(1 for e in md_entities if e.type == 'markdown_doc')
        logger.info(
            'Research build: md_scanner produced %d entities, %d rels, %d chunks',
            len(md_entities), len(md_rels), len(chunks),
        )
        if limit_chunks is not None:
            chunks = chunks[:limit_chunks]
            logger.info('Limited extraction to first %d chunks', len(chunks))

        if dry_run:
            logger.info('Dry run: skipping Gemma extraction entirely.')
            chunks_to_process: list = []
        else:
            chunks_to_process = chunks

        # 2. Extract entities per chunk (shared helper - same loop as add_doc).
        extracted_nodes, mention_rels, extracted_count, accepted_count = (
            self._extract_from_chunks(chunks_to_process, md_docs=md_docs)
        )
        below_floor = self._extractor.drain_below_floor()
        logger.info(
            'Extraction: %d accepted, %d below floor, %d distinct entities',
            accepted_count, len(below_floor), len(extracted_nodes),
        )

        # 3. sameAs + identity-merge + similar_to + PageRank + Leiden + summaries.
        # `mention_rels` and `thematic_entities` are mutated in place by the
        # merge step so the persist payload below sees the redirected data.
        thematic_entities = list(extracted_nodes.values())
        sameas_rels, similar_rels, community_entities, community_member_rels, \
            summary_entities, summary_rels = self._run_analytics_and_summaries(
                thematic_entities,
                md_entities,
                mention_rels,
                md_rels,
                skip_analytics=skip_analytics,
                skip_community_summaries=skip_community_summaries,
            )

        # 4. Push caches.
        if not skip_analytics and thematic_entities:
            self._set_phase('caching')
            self._push_caches(thematic_entities, summary_entities, replace=True)

        # 4b. Push DOCLING-derived chunks (PDF/DOCX/PPTX/HTML) to noted-rag's
        # per-KB corpus collection. Without this, a fresh full rebuild leaves
        # `<kb>__corpus` empty for any non-MD doc - users would have to
        # re-upload through `add_doc_pdf` to repopulate. .md is skipped here
        # because noted-rag's own /ingest scanner handles it (and using both
        # paths would create duplicate chunks with different ids).
        if not dry_run:
            self._push_corpus_chunks_for_docling(chunks)

        # 5. Atomic swap into ArcadeDB under the __global__ project.
        self._set_phase('writing')
        all_entities = (
            md_entities
            + thematic_entities
            + community_entities
            + summary_entities
        )
        all_rels = (
            md_rels
            + mention_rels
            + sameas_rels
            + similar_rels
            + community_member_rels
            + summary_rels
        )
        self._storage.ensure_ready()
        counts = self._storage.replace_project_graph(
            all_entities, all_rels,
            progress_cb=self._set_sub_phase,
        )

        finished = datetime.now(timezone.utc)
        stats = ResearchBuildStats(
            started_at=started.isoformat(),
            finished_at=finished.isoformat(),
            md_docs=md_docs,
            extraction_chunks=len(chunks),
            extracted_entities=extracted_count,
            accepted_entities=accepted_count,
            below_floor=len(below_floor),
            sameas_edges=len(sameas_rels),
            similar_to_edges=len(similar_rels),
            communities=len(community_entities),
            community_summaries=len(summary_entities),
            entities_written=counts['entities'],
            relationships_written=counts['relationships'],
            duration_seconds=_now() - t0,
        )
        self._set_phase('done',
                        entities_written=counts['entities'],
                        relationships_written=counts['relationships'],
                        duration_seconds=stats.duration_seconds)
        logger.info('Research build complete: %s', stats.to_dict())
        return stats

    # ── Shared extraction loop (used by build + add_doc) ──────────────

    def _extract_from_chunks(
        self,
        chunks: list,
        md_docs: int = 0,
    ) -> tuple[dict[str, Entity], list[Relationship], int, int]:
        """Run Gemma extraction over `chunks`, build merged entity nodes
        with mention strength sorting. Returns
        (extracted_nodes, mention_rels, extracted_count, accepted_count).
        """
        extracted_nodes: dict[str, Entity] = {}
        mention_rels: list[Relationship] = []
        extracted_count = 0
        accepted_count = 0
        # Per-mention strength scores so the retriever can pick chunks where
        # the entity is the topic, not just incidentally named. Keyed by
        # entity_id -> chunk_id -> score. Score = case-insensitive occurrence
        # count of the canonical name in the chunk text + a +5 bonus when
        # the name appears in the chunk's section_path.
        mention_strength: dict[str, dict[str, int]] = {}

        n_total = len(chunks)
        n_done = 0
        _PROGRESS_EVERY = 25
        self._set_phase('extracting',
                        md_docs=md_docs,
                        extraction_chunks_total=n_total,
                        extraction_chunks_done=0,
                        entities_accepted=0)
        if n_total:
            logger.info('Extraction starting: %d chunks to process (parallelism=%d)',
                        n_total, ENTITY_EXTRACT_PARALLELISM)

        # Stage 1: parallel LLM extraction. The per-chunk Gemma call is
        # network-bound (HTTP to agent_server → llama-server). With 4
        # llama-server slots configured for gemma-4 a serial loop wastes
        # 75% of throughput. ThreadPoolExecutor here matches GIL semantics
        # for sync `requests.post` (releases during I/O) without forcing
        # the whole research_builder onto an asyncio event loop. Order is
        # preserved by submitting in chunk order and consuming results in
        # the same order; the aggregation loop below STAYS SERIAL because
        # it mutates `extracted_nodes` / `mention_strength` which would
        # need locks otherwise.
        def _extract_one(chunk):
            return chunk, self._extractor.extract(chunk.text or '')

        with ThreadPoolExecutor(
            max_workers=max(1, ENTITY_EXTRACT_PARALLELISM),
            thread_name_prefix='gemma-extract',
        ) as pool:
            extraction_iter = pool.map(_extract_one, chunks)

            for chunk, extracted in extraction_iter:
                chunk_id = _chunk_id_for(chunk)
                self.progress['current_doc'] = chunk.doc_path
                self.progress['current_chunk_in_doc'] = chunk.chunk_index
                extracted_count += len(extracted)
                chunk_text_lower = (chunk.text or '').lower()
                section_path_lower = (chunk.section_path or '').lower()
                for item in extracted:
                    key = _canonical_key(item['type'], item['name'])
                    entity_id = f'{item["type"]}:{key}'
                    name_lower = (item['name'] or '').lower()
                    if name_lower:
                        freq = chunk_text_lower.count(name_lower)
                        header_bonus = 5 if name_lower in section_path_lower else 0
                        score = freq + header_bonus
                    else:
                        score = 0
                    mention_strength.setdefault(entity_id, {})[chunk_id] = max(
                        score, mention_strength.get(entity_id, {}).get(chunk_id, 0)
                    )
                    existing = extracted_nodes.get(entity_id)
                    if existing is None:
                        extracted_nodes[entity_id] = Entity(
                            id=entity_id,
                            type=item['type'],
                            label=item['name'],
                            properties={
                                'canonical_name': item['name'],
                                'description': item['description'],
                                'extraction_confidence': item['confidence'],
                                'aliases': [],
                                'mention_count': 1,
                                'mentioned_in_chunks': [chunk_id],
                                'source_doc_paths': [chunk.doc_path],
                            },
                        )
                    else:
                        existing.properties['mention_count'] = (
                            int(existing.properties.get('mention_count', 1)) + 1
                        )
                        if item['confidence'] > existing.properties.get('extraction_confidence', 0):
                            existing.properties['extraction_confidence'] = item['confidence']
                            if item['description']:
                                existing.properties['description'] = item['description']
                        mc = existing.properties.setdefault('mentioned_in_chunks', [])
                        if chunk_id not in mc and len(mc) < 50:
                            mc.append(chunk_id)
                        sp = existing.properties.setdefault('source_doc_paths', [])
                        if chunk.doc_path not in sp and len(sp) < 20:
                            sp.append(chunk.doc_path)
                    mention_rels.append(Relationship(
                        source=chunk_id,
                        target=entity_id,
                        type='mentions',
                        properties={'confidence': item['confidence']},
                    ))
                    accepted_count += 1
                n_done += 1
                self.progress['extraction_chunks_done'] = n_done
                self.progress['entities_accepted'] = accepted_count
                if n_done % _PROGRESS_EVERY == 0 or n_done == n_total:
                    pct = (n_done / n_total) * 100 if n_total else 100.0
                    logger.info(
                        'Extraction progress: %d/%d chunks (%.1f%%), %d entities accepted so far',
                        n_done, n_total, pct, accepted_count,
                    )
                    # Push the same cadence to Socket.IO subscribers (best-effort).
                    emit_progress(self.kb_id, self.progress)

        # Sort each entity's mentioned_in_chunks by descending strength so
        # the retriever's top-N pick is the strongest evidence first.
        for ent_id, ent in extracted_nodes.items():
            chunk_ids = ent.properties.get('mentioned_in_chunks') or []
            scores = mention_strength.get(ent_id, {})
            ent.properties['mentioned_in_chunks'] = sorted(
                chunk_ids, key=lambda cid: scores.get(cid, 0), reverse=True,
            )

        return extracted_nodes, mention_rels, extracted_count, accepted_count

    # ── Shared analytics + summaries (used by build + recluster) ──────

    def _run_analytics_and_summaries(
        self,
        thematic_entities: list[Entity],
        md_entities: list[Entity],
        mention_rels: list[Relationship],
        other_rels: list[Relationship],
        skip_analytics: bool = False,
        skip_community_summaries: bool = False,
        merge_sameas_identity: bool = True,
    ) -> tuple[
        list[Relationship], list[Relationship],
        list[Entity], list[Relationship],
        list[Entity], list[Relationship],
    ]:
        """Run sameAs + (optional merge) + similar_to + PageRank + Leiden +
        community summaries.

        Mutates the passed lists in place:
          - `thematic_entities`: rank/community_id added; absorbed nodes
            removed when `merge_sameas_identity` is True.
          - `mention_rels`: chunk -> absorbed edges redirected to canonical
            when `merge_sameas_identity` is True.

        Returns (sameas_rels, similar_rels, community_entities,
        community_member_rels, summary_entities, summary_rels).
        sameas_rels is empty after the merge step (every pair was absorbed
        into a single canonical node).

        `merge_sameas_identity=False` skips the merge — used by recluster
        to preserve existing-graph entities until users do a Full Rebuild.
        """
        sameas_rels: list[Relationship] = []
        similar_rels: list[Relationship] = []
        community_entities: list[Entity] = []
        community_member_rels: list[Relationship] = []
        summary_entities: list[Entity] = []
        summary_rels: list[Relationship] = []

        if skip_analytics or not thematic_entities:
            return (sameas_rels, similar_rels, community_entities,
                    community_member_rels, summary_entities, summary_rels)

        # Phase 0 instrumentation: per-step timing breakdown so we can
        # see which sub-step of the analytics pass dominates the recluster
        # wall-clock. Logged as a single summary line at the end.
        phase_t0 = _now()
        timings: dict[str, float] = {}

        self._set_phase('sameas')
        t0 = _now()
        sameas_rels = compute_sameas_edges(thematic_entities)
        timings['sameas'] = _now() - t0

        # Collapse sameAs equivalence classes BEFORE PageRank/Leiden so the
        # rank score for "AI agent" / "AI agents" lands on a single node
        # rather than being split across two. Mutates thematic_entities and
        # mention_rels in place via clear+extend so the caller's references
        # see the redirected data when assembling the persist payload.
        if merge_sameas_identity:
            self._set_phase('merge_identity')
            t0 = _now()
            survivors, sameas_rels, redirected_mentions = (
                _merge_sameas_identity_classes(
                    thematic_entities, sameas_rels, mention_rels,
                )
            )
            n_absorbed = len(thematic_entities) - len(survivors)
            n_mention_drops = len(mention_rels) - len(redirected_mentions)
            thematic_entities.clear()
            thematic_entities.extend(survivors)
            mention_rels.clear()
            mention_rels.extend(redirected_mentions)
            timings['merge_identity'] = _now() - t0
            logger.info(
                'sameAs merge: absorbed %d entities into canonicals, redirected mention edges (%d duplicates dropped)',
                n_absorbed, n_mention_drops,
            )

        self._set_phase('similar_to')
        t0 = _now()
        sameas_pairs = [(r.source, r.target) for r in sameas_rels]
        similar_rels = compute_similar_to_edges(thematic_entities, sameas_pairs=sameas_pairs)
        timings['similar_to'] = _now() - t0

        self._set_phase('analytics')
        t0 = _now()
        chunk_and_doc_entities = [
            e for e in md_entities if e.type in ('markdown_chunk', 'markdown_doc')
        ]
        # Phase 4 dispatcher: server-side ArcadeDB algo.pagerank +
        # algo.leiden (default), or the legacy Python networkx +
        # leidenalg path. Choice is via GRAPH_ANALYTICS_BACKEND env
        # (see config.py). The arcadedb path reads from the persisted
        # graph (so it sees PRIOR-recluster sameAs/similar_to edges,
        # not the freshly-computed ones from this run — these get
        # persisted via replace_analytics_layer afterwards and
        # contribute to the NEXT recluster).
        if GRAPH_ANALYTICS_BACKEND == 'arcadedb':
            ranks, communities_dict = compute_pagerank_and_communities_arcadedb(
                thematic_entities,
                sameas_rels,
                similar_rels,
                self._storage._c,
                self._storage.project_id,
            )
        else:
            working_rels = mention_rels + other_rels + sameas_rels + similar_rels
            ranks, communities_dict = compute_pagerank_and_communities(
                thematic_entities,
                working_rels,
                bridge_entities=chunk_and_doc_entities,
            )
        apply_metrics_to_entities(thematic_entities, ranks, communities_dict)

        entity_by_id = {e.id: e for e in thematic_entities}
        community_entities, community_member_rels = build_community_entities(
            communities_dict, entity_by_id,
        )
        self.progress['communities_total'] = len(community_entities)
        timings['analytics'] = _now() - t0

        summary_attempted = 0
        summary_failed = 0
        if not skip_community_summaries:
            self._set_phase('summarizing')
            t0 = _now()
            summary_entities, summary_rels, summary_attempted, summary_failed = summarize_communities(
                community_entities, communities_dict, entity_by_id,
            )
            self.progress['communities_summarized'] = len(summary_entities)
            self.progress['community_summaries_attempted'] = summary_attempted
            self.progress['community_summaries_failed'] = summary_failed
            timings['summarizing'] = _now() - t0

        total = _now() - phase_t0
        # Single summary line for easy log-grep. Format: key=Xs key=Ys ...
        breakdown = ' '.join(f'{k}={v:.1f}s' for k, v in timings.items())
        logger.info(
            'analytics_and_summaries.timing: total=%.1fs (thematic=%d, sameas_edges=%d, similar_edges=%d, communities=%d) | %s',
            total, len(thematic_entities), len(sameas_rels), len(similar_rels),
            len(community_entities), breakdown,
        )
        # Stash on self.progress so /status (and the KB Monitor UI) can
        # display the per-phase breakdown without parsing docker logs.
        self.progress['analytics_timings_seconds'] = {
            k: round(v, 3) for k, v in timings.items()
        }
        self.progress['analytics_total_seconds'] = round(total, 3)

        return (sameas_rels, similar_rels, community_entities,
                community_member_rels, summary_entities, summary_rels)

    # ── ChromaDB cache push (used by build + recluster + add_doc) ─────

    # Chunk size for the per-batch cache_upsert calls. 5000 strings ×
    # ~10ms-per-string embedding ≈ 50s of GPU embed plus Chroma upsert -
    # well inside the 300s noted-rag client timeout, with headroom for
    # GPU contention. Was 28699 in one shot for the `ml` domain on
    # 2026-05-07, blew the timeout and silently emptied the cache.
    _CACHE_PUSH_CHUNK_SIZE = 5000
    # Per-chunk retry. cache_upsert is now atomic (write-to-temp +
    # rename inside noted-rag), so retrying after a transient HTTP
    # blip won't leave partial state - it just writes a fresh temp.
    _CACHE_PUSH_RETRIES = 3

    def _push_cache_chunked(
        self,
        collection: str,
        ids: list[str],
        texts: list[str],
        replace: bool,
        kind: str,  # 'entities' / 'summaries' - for log labels only
    ) -> None:
        """Chunked cache_upsert with retry. The first chunk uses the
        caller-supplied `replace` flag; subsequent chunks always use
        replace=False so they append to (rather than wipe) what the
        first chunk just wrote."""
        if not ids:
            return
        n = len(ids)
        chunks = max(1, (n + self._CACHE_PUSH_CHUNK_SIZE - 1) // self._CACHE_PUSH_CHUNK_SIZE)
        t_start = _now()
        logger.info('caching.%s: cache_upsert %d ids in %d chunk(s) (replace=%s) — start',
                    kind, n, chunks, replace)
        i = 0
        starts = list(range(0, n, self._CACHE_PUSH_CHUNK_SIZE))
        while i < len(starts):
            start = starts[i]
            end = min(start + self._CACHE_PUSH_CHUNK_SIZE, n)
            chunk_ids = ids[start:end]
            chunk_texts = texts[start:end]
            # Only the FIRST chunk respects the caller's `replace` flag
            # (atomic-replace via temp collection on the noted-rag side).
            # Subsequent chunks always append (replace=False) so they
            # don't wipe what the previous chunks just wrote.
            chunk_replace = replace and i == 0
            attempt = 1
            chunk_succeeded = False
            while not chunk_succeeded and attempt <= self._CACHE_PUSH_RETRIES:
                try:
                    self._rag.cache_upsert(
                        collection, chunk_ids, chunk_texts, replace=chunk_replace,
                    )
                    chunk_succeeded = True
                except RagClientError as e:
                    if attempt < self._CACHE_PUSH_RETRIES:
                        backoff = 2 ** (attempt - 1)
                        logger.warning(
                            'caching.%s: chunk %d/%d (rows %d-%d) attempt %d failed (%s); '
                            'retrying in %ds',
                            kind, i + 1, chunks, start, end - 1, attempt, e, backoff,
                        )
                        time.sleep(backoff)
                        attempt += 1
                        continue
                    # Retries exhausted. Don't raise — suspend instead.
                    # All extracted state is still in the caller's
                    # locals; the operator can fix the underlying
                    # service (typically: restart llama-vision so
                    # the embedder comes back) and hit Resume to retry from
                    # this same chunk. Or Abort to give up.
                    logger.error(
                        'caching.%s: chunk %d/%d (rows %d-%d) exhausted %d attempts; '
                        'suspending build so the operator can investigate.',
                        kind, i + 1, chunks, start, end - 1, attempt,
                    )
                    action = self._suspend_for(
                        suspended_phase='caching',
                        payload={
                            'caching_kind': kind,
                            'collection': collection,
                            'failed_chunk': i + 1,
                            'total_chunks': chunks,
                            'failed_rows': f'{start}-{end - 1}',
                            'last_error': str(e)[:500],
                        },
                    )
                    if action == 'abort':
                        raise
                    # action == 'resume': reset attempt counter and retry
                    # the SAME chunk (don't advance `i`).
                    logger.info(
                        'caching.%s: resumed; retrying chunk %d/%d from attempt 1.',
                        kind, i + 1, chunks,
                    )
                    # Re-set phase back to caching so /status reflects
                    # the resumed build.
                    self._set_phase('caching')
                    attempt = 1
            i += 1
        logger.info('caching.%s: end (%.2fs, %d chunks)',
                    kind, _now() - t_start, chunks)

    def _push_caches(
        self,
        thematic_entities: list[Entity],
        summary_entities: list[Entity],
        replace: bool = True,
    ) -> None:
        """Push entity-name and community-summary embeddings to noted-rag's
        ChromaDB caches. Chunked (5k per call) and retried (3 attempts
        with exponential backoff) so a single transient blip can't take
        down the whole build's cache push.

        Failures (after retries are exhausted) are RAISED. Pre-2026-05-07
        behavior swallowed them with a misleading "queries will fall
        back to per-call embed" warning - they don't, the retriever
        takes the empty-cache branch ("No thematic entities. Trigger a
        rebuild first.") regardless. The `ml` domain spent 24h in this
        state with a fully-built graph behind a silently-empty cache."""
        # Dedup by id before caching. The same entity recurs across a
        # document's chunks and `_canonical_key` collapses case/whitespace
        # variants, so one build can carry the same id more than once.
        # ChromaDB's cache_upsert requires unique ids per request; the
        # /rebuild path dedups upstream (unique_entities) but the incremental
        # doc/add path does not — collapse to one entity per id here so both
        # paths are safe (keep first occurrence; mention aggregation lives on
        # the graph side, not the vector cache).
        _seen: set[str] = set()
        _unique: list[Entity] = []
        for _e in thematic_entities:
            if _e.id in _seen:
                continue
            _seen.add(_e.id)
            _unique.append(_e)
        thematic_entities = _unique
        ent_ids = [e.id for e in thematic_entities]
        ent_texts = [
            f"{(e.properties.get('canonical_name') or e.label)}. "
            f"{e.properties.get('description') or ''}".strip()
            for e in thematic_entities
        ]
        self._push_cache_chunked(
            self.entity_cache_collection, ent_ids, ent_texts, replace, 'entities',
        )
        if summary_entities:
            sum_ids = [s.id for s in summary_entities]
            sum_texts = [s.properties.get('text', '') for s in summary_entities]
            self._push_cache_chunked(
                self.summary_cache_collection, sum_ids, sum_texts, replace, 'summaries',
            )
        logger.info('Cache push: %d entities, %d summaries (replace=%s)',
                    len(ent_ids), len(summary_entities), replace)

    def _push_corpus_chunks_for_docling(self, chunks: list[MdChunk]) -> None:
        """Group Docling-derived chunks (PDF / DOCX / PPTX / HTML) by
        source path, push each doc's chunks to noted-rag's `/upsert_chunks`
        for the per-KB corpus collection. .md chunks are skipped (handled
        by noted-rag's own /ingest path).

        Best-effort: failures logged, never raised. The graph side already
        committed by the time this runs, so a noted-rag failure shouldn't
        roll back the rebuild."""
        _PDF_LIKE = {'.pdf', '.docx', '.pptx', '.html', '.htm'}

        # Group chunks by doc_path, keep only Docling-derived.
        by_doc: dict[str, list[MdChunk]] = {}
        for c in chunks:
            ext = os.path.splitext(c.doc_path or '')[1].lower()
            if ext not in _PDF_LIKE:
                continue
            by_doc.setdefault(c.doc_path, []).append(c)

        if not by_doc:
            return

        from app import corpus
        sources_root = corpus.sources_dir(self.kb_id)
        n_docs = 0
        n_indexed = 0
        n_skipped = 0
        for doc_path, doc_chunks in by_doc.items():
            abs_path = os.path.join(sources_root, doc_path)
            try:
                stat = os.stat(abs_path)
                mtime = stat.st_mtime
            except OSError:
                mtime = 0
            last_modified = datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()
            fmt = os.path.splitext(doc_path)[1].lower().lstrip('.') or 'pdf'
            rag_chunks = [{
                'chunk_index': c.chunk_index,
                'section_path': c.section_path,
                'text': c.text,
                'page_no': c.page_no,
                'bbox': c.bbox,
                'regions': getattr(c, 'regions', None),
                'section_level': c.section_level,
            } for c in doc_chunks]
            try:
                t0 = _now()
                logger.info('rebuild.corpus_push: %s (%d chunks, %s) — start',
                            doc_path, len(rag_chunks), fmt)
                result = self._rag.upsert_chunks(
                    source_path=doc_path,
                    tags=[self.kb_id],
                    last_modified=last_modified,
                    chunks=rag_chunks,
                    format=fmt,
                    collection=self.corpus_collection,
                )
                logger.info('rebuild.corpus_push: %s end (%.2fs) indexed=%d skipped=%d',
                            doc_path, _now() - t0,
                            result.get('indexed', 0),
                            result.get('skipped_unchanged', 0))
                n_docs += 1
                n_indexed += result.get('indexed', 0)
                n_skipped += result.get('skipped_unchanged', 0)
            except RagClientError as e:
                logger.warning(
                    'rebuild: upsert_chunks failed for %s (%s): %s',
                    doc_path, fmt, e,
                )
        logger.info(
            'Rebuild corpus push: %d Docling docs, %d new chunks indexed, %d unchanged',
            n_docs, n_indexed, n_skipped,
        )

    # ── Per-doc incremental ops (P2) ──────────────────────────────────

    def add_doc(
        self,
        rel_path: str,
        *,
        chunking_profile_id: str | None = None,
    ) -> dict:
        """Markdown per-doc add. Scans the file (md_scanner) then routes
        through the shared `_add_doc_from_chunks` pipeline.

        rel_path is relative to data/domains/<kb_id>/sources/.
        doc_entity.id ends up as `markdown_doc:<rel_path>`, consistent
        with what the full scanner produces.

        `chunking_profile_id` flows through to `_chunk_markdown` so
        the per-document profile choice from the Document Import modal
        takes effect on graph-side chunks.
        """
        from app import corpus
        sources_root = corpus.sources_dir(self.kb_id)
        self.progress['operation'] = 'doc_add'
        self.progress['started_at'] = datetime.now(timezone.utc).isoformat()
        self._set_phase('adding_doc', current_doc=rel_path)
        abs_path = os.path.join(sources_root, rel_path)
        try:
            doc_entity, chunks = _scan_one_file(
                abs_path, sources_root,
                chunking_profile_id=chunking_profile_id,
            )
        except FileNotFoundError:
            self._set_phase('idle')
            raise
        except Exception as e:
            self._set_phase('idle')
            logger.exception('add_doc: scanning %s failed', rel_path)
            raise RuntimeError(f'scan failed: {type(e).__name__}: {e}')
        return self._add_doc_from_chunks(
            rel_path, doc_entity, chunks,
            chunking_profile_id=chunking_profile_id,
        )

    def add_doc_pdf(
        self,
        rel_path: str,
        *,
        chunking_profile_id: str | None = None,
    ) -> dict:
        """Per-doc add for non-markdown formats (PDF / DOCX / PPTX / HTML).

        Parses the source via Docling (`pdf_scanner.scan_pdf`), runs the
        same shared pipeline as `add_doc`, then ships the chunks to
        noted-rag's `/upsert_chunks` so the vector DB picks them up.
        Plan B: noted-graph is the only Docling-equipped container.

        Vector upsert is best-effort: a noted-rag failure logs + records
        the error in the response but does not roll back the graph side
        (entity extraction already committed; Recluster will reflect it).
        """
        from app import corpus
        from app.scanners.pdf_scanner import scan_pdf

        sources_root = corpus.sources_dir(self.kb_id)
        self.progress['operation'] = 'doc_add'
        self.progress['started_at'] = datetime.now(timezone.utc).isoformat()
        self._set_phase('adding_doc', current_doc=rel_path)
        abs_path = os.path.join(sources_root, rel_path)
        if not os.path.isfile(abs_path):
            self._set_phase('idle')
            raise FileNotFoundError(abs_path)

        # Indeterminate sub-phase for Docling — it's a single op (no
        # per-page callback) so we surface a label without done/total
        # so the UI can show "Parsing source document" instead of dead
        # space during the 30-90s parse.
        self.progress['sub_phase'] = 'parsing'
        try:
            chunks = scan_pdf(
                abs_path,
                repo_root=sources_root,
                progress_writer=self.progress.update,
                chunking_profile_id=chunking_profile_id,
            )
        except Exception as e:
            self._set_phase('idle')
            logger.exception('add_doc_pdf: scanning %s failed', rel_path)
            raise RuntimeError(f'pdf scan failed: {type(e).__name__}: {e}')
        self.progress.pop('sub_phase', None)

        # Mirror md_scanner._process_file's doc_entity shape so downstream
        # code (storage, retriever, UI) treats PDF docs identically.
        try:
            stat = os.stat(abs_path)
            mtime = stat.st_mtime
            size = stat.st_size
        except OSError:
            mtime = 0
            size = 0
        doc_entity = Entity(
            id=f'markdown_doc:{rel_path}',
            type='markdown_doc',
            label=rel_path,
            properties={
                'path': rel_path,
                'last_modified': mtime,
                'size': size,
                'chunk_count': len(chunks),
            },
        )

        out = self._add_doc_from_chunks(
            rel_path, doc_entity, chunks,
            chunking_profile_id=chunking_profile_id,
        )

        # Ship the same chunks to noted-rag for embedding + ChromaDB upsert.
        last_modified = datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()
        fmt = os.path.splitext(rel_path)[1].lower().lstrip('.') or 'pdf'
        rag_chunks = [{
            'chunk_index': c.chunk_index,
            'section_path': c.section_path,
            'text': c.text,
            'page_no': c.page_no,
            'bbox': c.bbox,
            'regions': getattr(c, 'regions', None),
            'section_level': c.section_level,
        } for c in chunks]
        try:
            t0 = _now()
            logger.info('add_doc_pdf.rag_upsert: ship %d chunks to noted-rag (collection=%s) — start',
                        len(rag_chunks), self.corpus_collection)
            result = self._rag.upsert_chunks(
                source_path=rel_path,
                tags=[self.kb_id],  # P3.2: KB id as the default tag.
                last_modified=last_modified,
                chunks=rag_chunks,
                format=fmt,
                collection=self.corpus_collection,
                chunking_profile_id=chunking_profile_id,
            )
            logger.info('add_doc_pdf.rag_upsert: end (%.2fs) indexed=%d skipped=%d deleted_stale=%d',
                        _now() - t0,
                        result.get('indexed', 0),
                        result.get('skipped_unchanged', 0),
                        result.get('deleted_stale', 0))
            out['rag'] = {
                'indexed': result.get('indexed', 0),
                'skipped_unchanged': result.get('skipped_unchanged', 0),
                'deleted_stale': result.get('deleted_stale', 0),
            }
        except RagClientError as e:
            logger.warning('add_doc_pdf: rag upsert_chunks failed: %s', e)
            out['rag'] = {'error': str(e)}
        return out

    def _add_doc_from_chunks(
        self, rel_path: str, doc_entity: Entity, chunks: list[MdChunk],
        *,
        chunking_profile_id: str | None = None,
    ) -> dict:
        """Shared pipeline used by both `add_doc` (markdown) and
        `add_doc_pdf` (Docling). Takes pre-built doc_entity + chunks,
        runs entity extraction + ArcadeDB merge + cache refresh + sets
        the noted KB's pending_recluster marker.

        `chunking_profile_id` is accepted for symmetry with `add_doc` /
        `add_doc_pdf` (and may be persisted into chunk metadata later);
        the actual chunking already happened upstream of this call.
        """
        _ = chunking_profile_id  # reserved for future per-chunk metadata stamping
        started = datetime.now(timezone.utc)
        t0 = _now()
        # Reset the progress dict so the Monitor's elapsed timer starts
        # from this op (not whatever stale started_at remained from the
        # previous build/recluster). `operation` is preserved from the
        # add_doc/add_doc_pdf entry point so the stepper keeps rendering
        # the doc-add sequence (resetting would lose the marker before
        # _add_doc_from_chunks transitions through extracting → writing).
        self.progress = {
            'phase': 'starting',
            'operation': 'doc_add',
            'started_at': started.isoformat(),
        }

        # Build chunk_entities + chunked_into edges (same shape md_scanner
        # would produce for a full scan).
        chunk_entities: list[Entity] = []
        chunked_into_rels: list[Relationship] = []
        for c in chunks:
            chunk_id = _chunk_id_for(c)
            chunk_entities.append(Entity(
                id=chunk_id,
                type='markdown_chunk',
                label=f'{c.doc_path}#{c.chunk_index}',
                properties={
                    'doc_path': c.doc_path,
                    'chunk_index': c.chunk_index,
                    'section_path': c.section_path,
                    'text': c.text,
                    'token_count': c.token_count,
                    'page_no': c.page_no,
                    'bbox': c.bbox,
                    'regions': c.regions,
                    'section_level': c.section_level,
                    # See md_scanner equivalent — these flow through to
                    # citations so the chat icon-family branching can
                    # render fa-image / fa-table for caption chunks.
                    'kind': c.kind,
                    'caption_for': c.caption_for,
                    'purpose': 'extraction',
                    'parent_embedding_chunk_id': None,
                    'embedding_id': None,
                },
            ))
            chunked_into_rels.append(Relationship(
                source=doc_entity.id,
                target=chunk_id,
                type='chunked_into',
            ))

        # Run extraction over just these chunks.
        extracted_nodes, mention_rels, extracted_count, accepted_count = (
            self._extract_from_chunks(chunks, md_docs=1)
        )
        self._extractor.drain_below_floor()
        thematic_new = list(extracted_nodes.values())

        # Merge into ArcadeDB. With USE_GRAPHBATCH_V2 the bulk path uses
        # ArcadeDB's GraphBatch HTTP endpoint (CREATE-only) + a small UNWIND
        # UPDATE for property-merge on entities that already exist; ~10×
        # faster on the mention-edge step. Off by default; legacy path is
        # the fallback. See documents/kb/kb_import_export.md Phase 2.
        # `progress_cb` lets storage report per-chunk progress so the UI
        # can render movement during the otherwise-silent ~12 minute
        # writing phase (Phase 0b).
        self._set_phase('writing', current_doc=rel_path)
        self._storage.ensure_ready()
        if USE_GRAPHBATCH_V2:
            merge_stats = self._storage.add_doc_merge_v2(
                doc_entity, chunk_entities, chunked_into_rels,
                thematic_new, mention_rels,
                progress_cb=self._set_sub_phase,
            )
        else:
            merge_stats = self._storage.add_doc_merge(
                doc_entity, chunk_entities, chunked_into_rels,
                thematic_new, mention_rels,
                progress_cb=self._set_sub_phase,
            )

        # Cache update: upsert (don't replace) so other entities stay.
        if thematic_new:
            self._set_phase('caching', current_doc=rel_path)
            # Pull the merged versions back from storage so the cache
            # reflects what's now in the graph (description / source_doc_paths
            # may differ from what extraction alone produced).
            try:
                merged = self._storage.load_thematic_entities(
                    ids=[e.id for e in thematic_new],
                )
                self._push_caches(merged, summary_entities=[], replace=False)
            except ArcadeDBError as e:
                logger.warning('add_doc: cache refresh skipped: %s', e)

        domain_state.set_recluster_pending(self.kb_id, reason=f'doc add: {rel_path}')
        finished = datetime.now(timezone.utc)
        out = {
            'doc_path': rel_path,
            'chunks': len(chunk_entities),
            'extracted': extracted_count,
            'accepted': accepted_count,
            'distinct_entities': len(thematic_new),
            'entities_written': merge_stats.get('entities_upserted', 0),
            'mentions_written': merge_stats.get('mentions_written', 0),
            'duration_seconds': _now() - t0,
            'started_at': started.isoformat(),
            'finished_at': finished.isoformat(),
            'pending_recluster': True,
        }
        self._set_phase('done', **{k: v for k, v in out.items() if k != 'started_at'})
        logger.info('add_doc complete: %s', out)
        return out

    def remove_doc(self, rel_path: str) -> dict:
        """Remove a doc from the graph: delete the markdown_doc + its
        chunks (and mentions edges via DETACH DELETE), subtract the doc's
        path + chunk_ids from every thematic entity's source_doc_paths /
        mentioned_in_chunks, and delete entities whose source_doc_paths
        becomes empty. Sets pending_recluster.
        """
        started = datetime.now(timezone.utc)
        t0 = _now()
        self.progress = {
            'phase': 'starting',
            'operation': 'doc_remove',
            'started_at': started.isoformat(),
        }
        self._set_phase('removing_doc', current_doc=rel_path)
        self._storage.ensure_ready()
        result = self._storage.remove_doc_cleanup(rel_path)

        # Cache cleanup: drop the deleted entities + refresh the surviving
        # ones whose properties changed.
        deleted_ids = result.get('deleted_entity_ids') or []
        changed_ids = result.get('updated_entity_ids') or []
        if deleted_ids or changed_ids:
            self._set_phase('caching', current_doc=rel_path)
            try:
                # noted-rag's /cache/upsert with the same ids overwrites
                # them. There's no per-id /cache/delete today; deleted
                # entity ids will linger in the gr_entities collection
                # until the next full /recluster (which uses replace=True).
                # For per-doc remove this is fine - vector search of stale
                # ids ranks them low because their text is unchanged but
                # the entity itself no longer exists in ArcadeDB and gets
                # filtered out at retrieval time.
                if changed_ids:
                    refreshed = self._storage.load_thematic_entities(ids=changed_ids)
                    self._push_caches(refreshed, summary_entities=[], replace=False)
            except ArcadeDBError as e:
                logger.warning('remove_doc: cache refresh skipped: %s', e)

        domain_state.set_recluster_pending(self.kb_id, reason=f'doc remove: {rel_path}')

        finished = datetime.now(timezone.utc)
        out = {
            'doc_path': rel_path,
            'doc_deleted': result.get('doc_deleted', False),
            'chunks_deleted': result.get('chunks_deleted', 0),
            'entities_deleted': len(deleted_ids),
            'entities_updated': len(changed_ids),
            'duration_seconds': _now() - t0,
            'started_at': started.isoformat(),
            'finished_at': finished.isoformat(),
            'pending_recluster': True,
        }

        # Symmetric vector cleanup: add_doc_pdf ships chunks to noted-rag,
        # so remove_doc must drop them. Idempotent on noted-rag side, so
        # safe for any format (markdown chunks land here too — kb.py used
        # to do this separately; redundant call is a no-op).
        try:
            rag_result = self._rag.delete_source(rel_path, collection=self.corpus_collection)
            out['rag'] = {'deleted_chunks': rag_result.get('deleted_chunks', 0)}
        except RagClientError as e:
            logger.warning('remove_doc: rag delete failed: %s', e)
            out['rag'] = {'error': str(e)}

        self._set_phase('done', **{k: v for k, v in out.items() if k != 'started_at'})
        logger.info('remove_doc complete: %s', out)
        return out

    def recluster(self) -> dict:
        """Re-run analytics (sameAs + similar_to + PageRank + Leiden) and
        community summaries over the CURRENT graph state. Drops old
        community / community_summary nodes + member_of / summarizes /
        sameAs / similar_to edges and writes new ones. Updates rank +
        community_id on existing thematic entities. Clears the
        pending_recluster marker on success.
        """
        started = datetime.now(timezone.utc)
        t0 = _now()
        self.progress = {
            'phase': 'starting',
            'operation': 'recluster',
            'started_at': started.isoformat(),
        }
        self._set_phase('recluster_loading')
        self._storage.ensure_ready()

        thematic_entities = self._storage.load_thematic_entities()
        md_entities, mention_rels, chunked_into_rels = (
            self._storage.load_md_layer()
        )
        logger.info(
            'Recluster: loaded %d thematic entities, %d md entities, %d mention edges, %d chunked_into edges',
            len(thematic_entities), len(md_entities),
            len(mention_rels), len(chunked_into_rels),
        )

        # Recluster runs over already-persisted entities; the sameAs merge
        # step would need a graph_storage primitive to absorb-and-delete
        # entities in ArcadeDB (out of scope for the build-path fix).
        # Existing graphs pick up the merge on the next Full Rebuild.
        sameas_rels, similar_rels, community_entities, community_member_rels, \
            summary_entities, summary_rels = self._run_analytics_and_summaries(
                thematic_entities,
                md_entities,
                mention_rels,
                chunked_into_rels,
                skip_analytics=False,
                skip_community_summaries=False,
                merge_sameas_identity=False,
            )

        self._set_phase('writing')
        write_counts = self._storage.replace_analytics_layer(
            thematic_entities,
            community_entities,
            community_member_rels,
            summary_entities,
            summary_rels,
            sameas_rels,
            similar_rels,
            progress_cb=self._set_sub_phase,
        )

        if thematic_entities:
            self._set_phase('caching')
            self._push_caches(thematic_entities, summary_entities, replace=True)

        # LLM-gap check before clearing the pending marker. The summarizer
        # skips communities with <2 thematic members BY DESIGN (no point
        # summarizing a singleton) — those are not gaps. Real gaps are
        # communities the summarizer ATTEMPTED but failed on (LLMError
        # mid-run). Only those flip the recluster banner; otherwise the
        # banner would persist forever after every recluster, since the
        # eligibility-skipped count is permanent in the data.
        n_communities = len(community_entities)
        n_summaries = len(summary_entities)
        n_attempted = self.progress.get('community_summaries_attempted', n_summaries)
        n_failed = self.progress.get('community_summaries_failed', 0)
        recluster_pending_final = False
        if n_failed > 0:
            gap_reason = (
                f'community summaries: {n_failed} of {n_attempted} attempted '
                f'failed to generate (check generation service health)'
            )
            domain_state.set_recluster_pending(self.kb_id, reason=gap_reason)
            recluster_pending_final = True
            logger.warning(
                'Recluster finished with LLM gap on %s: %s', self.kb_id, gap_reason,
            )
        else:
            domain_state.clear_recluster_pending(self.kb_id)

        finished = datetime.now(timezone.utc)
        out = {
            'thematic_entities': len(thematic_entities),
            'sameas_edges': len(sameas_rels),
            'similar_to_edges': len(similar_rels),
            'communities': n_communities,
            'community_summaries': n_summaries,
            'community_summaries_attempted': n_attempted,
            'community_summaries_failed': n_failed,
            'duration_seconds': _now() - t0,
            'started_at': started.isoformat(),
            'finished_at': finished.isoformat(),
            **write_counts,
            'pending_recluster': recluster_pending_final,
        }
        self._set_phase('done', **{k: v for k, v in out.items() if k != 'started_at'})
        logger.info('Recluster complete: %s', out)
        return out

    def backfill_descriptions(self) -> dict:
        """One-shot backfill of picture + table captions for an existing
        corpus that was ingested before ENABLE_DOC_DESCRIPTIONS was on.

        For every doc in the corpus:
          - Re-parse with Docling (fast — ~30s, no LLM cost).
          - Caption every PictureItem and TableItem we haven't seen before,
            detected via the `caption_for=<self_ref>` chunk-metadata marker.
          - Augment existing chunks (or emit new caption-only chunks) and
            run entity extraction over just the new caption text.
          - Write the new chunks + entities + relationships into the graph
            and the vector store.
        Sets pending_recluster on success so the user can fire Recluster
        Now afterwards to fold the new entities into communities.

        Idempotent. Re-running on a doc that already has captions for all
        its pictures/tables is a no-op.

        NOTE: this method is a stub for the implementation that the
        backfill endpoint will wire up after the main captioning path is
        validated end-to-end. It currently raises so the endpoint surfaces
        a clean 'not yet implemented' message rather than silently doing
        nothing.
        """
        raise NotImplementedError(
            'backfill_descriptions is staged but not yet implemented; '
            'expected to land after the main captioning pipeline is '
            'validated on a fresh import.'
        )


def _canonical_key(type_: str, name: str) -> str:
    """Normalize for dedup inside a single build.

    Phase 1D's sameAs pass handles semantic equivalence across spellings;
    here we just collapse case + whitespace variants per type so we don't
    mint `concept:Knowledge Graph` and `concept:knowledge graph` as two
    nodes from the same build.
    """
    return ' '.join(name.lower().split())


def _merge_sameas_identity_classes(
    thematic_entities: list[Entity],
    sameas_rels: list[Relationship],
    mention_rels: list[Relationship],
) -> tuple[list[Entity], list[Relationship], list[Relationship]]:
    """Collapse sameAs equivalence classes into a single canonical entity each.

    For every connected component in the sameAs graph, pick a canonical
    entity and absorb the others into it. Side effects per absorbed
    entity:
      - Its label + canonical_name + existing aliases append to the
        canonical's `properties['aliases']`.
      - Its `mentioned_in_chunks`, `source_doc_paths` union into the
        canonical's lists (capped at the same limits as extraction).
      - Its `mention_count` is summed onto the canonical's count.
      - Description: keep the longer non-empty form.
      - extraction_confidence: keep the higher value.

    Mention edges from chunks to absorbed entities are redirected to the
    canonical entity, deduplicated by `(source, type, target)`.

    Returns (surviving_entities, dropped_sameas_rels, redirected_mention_rels).
    `dropped_sameas_rels` is the empty list on the assumption that any pair
    sameAs flagged at all is identity enough to merge — keeping the edge
    after merging would point a node to itself. If you want to keep some
    pairs as edges (e.g. only merge above a threshold), tighten the input
    list before calling.
    """
    if not sameas_rels:
        # Return COPIES, not the caller's own lists. The caller repopulates via
        # `thematic_entities.clear(); thematic_entities.extend(survivors)` — if
        # survivors aliased thematic_entities, clear() would empty it and the
        # extend() would add nothing, silently wiping every entity (and likewise
        # mention_rels). This only bit domains with zero sameAs edges.
        return list(thematic_entities), sameas_rels, list(mention_rels)

    by_id = {e.id: e for e in thematic_entities}

    # Union-find over sameAs pairs.
    parent: dict[str, str] = {}

    def _find(x: str) -> str:
        while parent.get(x, x) != x:
            parent[x] = parent.get(parent[x], parent[x])
            x = parent[x]
        return x

    def _union(a: str, b: str) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[ra] = rb

    # Digit-guard against template-shaped false matches.
    # Levenshtein over labels like "Directive 2014/90/EU" vs
    # "Directive 2013/32/EU" returns ~0.92+ because the "Directive YYYY/NN/EU"
    # template dominates the character distance — but those references are
    # SEMANTICALLY DIFFERENT documents. Same shape applies to "Article 5" /
    # "Article 6", "MLflow 2.0" / "MLflow 2.1", "Type 1 diabetes" /
    # "Type 2 diabetes", etc. Pure morphological merges (singular/plural,
    # hyphen/space, casing) never have digits in the label.
    # Rule: when either label contains a digit, require score >= 0.99
    # (essentially identical strings) to merge. Pure-text concepts use the
    # existing sameAs threshold (0.92).
    DIGIT_LABEL_THRESHOLD = 0.99

    def _label_has_digits(label: str) -> bool:
        return any(c.isdigit() for c in (label or ''))

    skipped_id_like = 0
    for r in sameas_rels:
        if r.source not in by_id or r.target not in by_id:
            continue
        src_e = by_id[r.source]
        tgt_e = by_id[r.target]
        score = float((r.properties or {}).get('score', 0.0))
        if (_label_has_digits(src_e.label) or _label_has_digits(tgt_e.label)):
            if score < DIGIT_LABEL_THRESHOLD:
                skipped_id_like += 1
                continue
        _union(r.source, r.target)

    if skipped_id_like:
        logger.info(
            'sameAs merge: skipped %d digit-label pairs below 0.99 (template-shape protection)',
            skipped_id_like,
        )

    # Group entities by their root.
    classes: dict[str, list[Entity]] = {}
    for e in thematic_entities:
        root = _find(e.id) if e.id in parent else e.id
        classes.setdefault(root, []).append(e)

    absorbed_to_canonical: dict[str, str] = {}
    surviving: list[Entity] = []

    for members in classes.values():
        if len(members) == 1:
            surviving.append(members[0])
            continue
        canonical = _pick_canonical_label(members)
        for m in members:
            if m.id == canonical.id:
                continue
            _absorb_into(canonical, m)
            absorbed_to_canonical[m.id] = canonical.id
        surviving.append(canonical)

    # Redirect mention edges to the canonical, dedup by (source, type, target).
    seen: set[tuple[str, str, str]] = set()
    redirected: list[Relationship] = []
    for r in mention_rels:
        target = absorbed_to_canonical.get(r.target, r.target)
        key = (r.source, r.type, target)
        if key in seen:
            continue
        seen.add(key)
        if target == r.target:
            redirected.append(r)
        else:
            redirected.append(Relationship(
                source=r.source, target=target, type=r.type,
                properties=r.properties,
            ))

    # Keep only sameAs edges whose endpoints didn't get merged. Pairs that
    # were skipped by the digit-guard remain as edges (the LLM still gets
    # a hint that two regulatory references are string-similar) but their
    # endpoints stay as distinct entities. Re-resolve through union-find:
    # if both endpoints map to the same canonical, the edge is redundant.
    surviving_ids = {e.id for e in surviving}
    kept_sameas: list[Relationship] = []
    for r in sameas_rels:
        if r.source not in by_id or r.target not in by_id:
            continue
        canon_s = absorbed_to_canonical.get(r.source, r.source)
        canon_t = absorbed_to_canonical.get(r.target, r.target)
        if canon_s == canon_t:
            continue  # both ends merged into the same node — edge redundant
        if canon_s in surviving_ids and canon_t in surviving_ids:
            kept_sameas.append(r)

    return surviving, kept_sameas, redirected


def _pick_canonical_label(members: list[Entity]) -> Entity:
    """Choose the canonical entity for a sameAs equivalence class.

    Selection rules in order of priority:
      1. Higher `mention_count` (most frequent form in the corpus).
      2. Fewer uppercase characters in label (prefer naturally-lowercase).
      3. Singular over plural — when this label is exactly `other_label + s`
         or `other_label + es` of another member, prefer the other.
      4. Shorter label.
      5. Alphabetical id (deterministic tiebreaker).

    All other labels get added as aliases on the canonical so source
    fidelity is preserved.
    """
    member_labels_lower = {(m.label or '').lower() for m in members}

    def _score(e: Entity) -> tuple:
        label = e.label or ''
        lower = label.lower()
        upper_count = sum(1 for c in label if c.isupper())
        mention_count = int((e.properties or {}).get('mention_count', 1))
        is_plural_of_another = False
        if lower.endswith('s') and len(lower) > 3:
            stem = lower[:-1]
            if stem in member_labels_lower:
                is_plural_of_another = True
            elif lower.endswith('es') and len(lower) > 4:
                stem2 = lower[:-2]
                if stem2 in member_labels_lower:
                    is_plural_of_another = True
        return (
            -mention_count,
            upper_count,
            1 if is_plural_of_another else 0,
            len(label),
            e.id,
        )

    return min(members, key=_score)


def _absorb_into(canonical: Entity, absorbed: Entity) -> None:
    """Merge `absorbed` into `canonical` by mutating canonical's properties.

    Caller is responsible for redirecting edges and dropping `absorbed`
    from the entity list afterwards.
    """
    can_props = canonical.properties
    abs_props = absorbed.properties or {}

    # mentioned_in_chunks: union, preserve canonical's existing order,
    # append absorbed's new entries. Cap matches extraction-time cap (50).
    can_chunks = can_props.get('mentioned_in_chunks') or []
    seen = set(can_chunks)
    for cid in (abs_props.get('mentioned_in_chunks') or []):
        if cid not in seen:
            can_chunks.append(cid)
            seen.add(cid)
    can_props['mentioned_in_chunks'] = can_chunks[:50]

    # source_doc_paths: union (cap 20).
    can_paths = can_props.get('source_doc_paths') or []
    seen_p = set(can_paths)
    for p in (abs_props.get('source_doc_paths') or []):
        if p not in seen_p:
            can_paths.append(p)
            seen_p.add(p)
    can_props['source_doc_paths'] = can_paths[:20]

    # mention_count: sum.
    can_props['mention_count'] = (
        int(can_props.get('mention_count', 1))
        + int(abs_props.get('mention_count', 1))
    )

    # aliases: collect absorbed's label + canonical_name + its own aliases.
    aliases = can_props.setdefault('aliases', [])
    for candidate in (
        absorbed.label,
        abs_props.get('canonical_name'),
        *(abs_props.get('aliases') or []),
    ):
        if candidate and candidate != canonical.label and candidate not in aliases:
            aliases.append(candidate)

    # Description: keep the longer non-empty.
    can_desc = can_props.get('description') or ''
    abs_desc = abs_props.get('description') or ''
    if len(abs_desc) > len(can_desc):
        can_props['description'] = abs_desc

    # extraction_confidence: keep the higher.
    if float(abs_props.get('extraction_confidence', 0.0)) > float(can_props.get('extraction_confidence', 0.0)):
        can_props['extraction_confidence'] = abs_props['extraction_confidence']


def _chunk_id_for(chunk: MdChunk) -> str:
    # Mirror md_scanner._chunk_id() logic without importing private helper.
    import hashlib
    h = hashlib.sha1(
        f'{chunk.doc_path}#{chunk.chunk_index}'.encode()
    ).hexdigest()[:12]
    return f'markdown_chunk:{h}'


def _now() -> float:
    import time
    return time.monotonic()
