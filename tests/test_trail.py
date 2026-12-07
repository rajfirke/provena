from __future__ import annotations

import asyncio
import csv
import io
import json
import os
import sqlite3
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from provena.models import ContextSource, ProvenanceMetadata
from provena.policy import freshness_check
from provena.trail import ContextTrail


class TestContextTrailLog:
    def test_new_sqlite_record_stores_content_hash_version(self, trail):
        record = trail.log("new content", source="retriever")
        assert record is not None
        assert trail.last_record["content_hash_version"] == 2

    def test_log_basic(self, memory_trail):
        record = memory_trail.log("hello world", source="retriever")
        assert record is not None
        assert record.entry.content_hash_version == 2
        assert memory_trail.last_record["content_hash_version"] == 2
        assert record.entry.content_hash
        assert record.entry.source == ContextSource.RETRIEVER
        assert record.chain_hash
        assert record.provenance_result is not None
        assert record.provenance_result.status == "MISSING"

    def test_log_with_provenance(self, memory_trail):
        prov = ProvenanceMetadata(
            source_url="https://example.com",
            created_at=datetime.now(timezone.utc),
        )
        record = memory_trail.log(
            "data",
            source="tool:api",
            source_name="pricing",
            provenance=prov,
        )
        assert record is not None
        assert record.provenance_result.status == "VALID"

    def test_log_with_metadata(self, memory_trail):
        record = memory_trail.log(
            "data",
            source="retriever",
            source_name="rag",
            metadata={"score": 0.95},
        )
        assert record is not None
        assert record.entry.metadata["score"] == 0.95

    def test_log_bytes(self, memory_trail):
        record = memory_trail.log(b"\x00\x01\x02", source="tool:binary")
        assert record is not None
        assert record.entry.content_type == "bytes"

    def test_sequential_chain_hashes(self, memory_trail):
        r1 = memory_trail.log("first", source="retriever")
        r2 = memory_trail.log("second", source="retriever")
        assert r1 is not None and r2 is not None
        assert r1.chain_hash != r2.chain_hash
        assert r2.previous_hash == r1.chain_hash

    def test_log_increments_ids(self, memory_trail):
        r1 = memory_trail.log("a", source="retriever")
        r2 = memory_trail.log("b", source="retriever")
        r3 = memory_trail.log("c", source="retriever")
        assert r1.id == 1
        assert r2.id == 2
        assert r3.id == 3


class TestContextTrailVerify:
    def test_verify_empty(self, memory_trail):
        verdict = memory_trail.verify_chain()
        assert verdict.intact
        assert verdict.total_records == 0

    def test_verify_single(self, memory_trail):
        memory_trail.log("test", source="retriever")
        verdict = memory_trail.verify_chain()
        assert verdict.intact
        assert verdict.total_records == 1

    def test_verify_multiple(self, memory_trail):
        for i in range(10):
            memory_trail.log(f"entry_{i}", source="retriever")
        verdict = memory_trail.verify_chain()
        assert verdict.intact
        assert verdict.total_records == 10

    def test_verify_streams_without_materializing_all_records(self, memory_trail):
        memory_trail.log("test", source="retriever")

        def fail_all_records():
            raise AssertionError("verify_chain must use iter_records")

        memory_trail._backend.all_records = fail_all_records  # type: ignore[method-assign]
        verdict = memory_trail.verify_chain()
        assert verdict.intact
        assert verdict.total_records == 1

    def test_verify_detects_tamper(self):
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
            db_path = f.name

        try:
            trail = ContextTrail(storage_path=db_path)
            for i in range(5):
                trail.log(f"entry_{i}", source="retriever")

            verdict = trail.verify_chain()
            assert verdict.intact

            conn = sqlite3.connect(db_path)
            conn.execute("UPDATE trail SET content_hash = 'TAMPERED' WHERE id = 3")
            conn.commit()
            conn.close()

            verdict = trail.verify_chain()
            assert not verdict.intact
            assert verdict.broken_at == 3
            trail.close()
        finally:
            os.unlink(db_path)

    def test_verify_null_chain_hash_returns_verdict(self, memory_trail):
        # Regression for #146: a None/malformed chain_hash must be reported
        # as a broken link via ChainVerdict, not raise TypeError out of
        # hmac.compare_digest (which requires both args to be str).
        for i in range(3):
            memory_trail.log(f"entry_{i}", source="retriever")
        memory_trail._backend._records[1]["chain_hash"] = None

        verdict = memory_trail.verify_chain()
        assert not verdict.intact
        assert verdict.broken_at == 2
        assert verdict.total_records == 3
        assert "chain_hash" in verdict.details

    def test_verify_detects_previous_hash_tamper(self, memory_trail):
        # Regression for #195: mutating only the stored previous_hash column
        # (leaving chain_hash and every hashed field untouched) must break
        # the chain. verify_chain() only recomputed chain_hash from its own
        # tracked previous_hash, never checking the stored column against it.
        for i in range(3):
            memory_trail.log(f"entry_{i}", source="retriever")
        memory_trail._backend._records[1]["previous_hash"] = "TAMPERED"

        verdict = memory_trail.verify_chain()
        assert not verdict.intact
        assert verdict.broken_at == 2
        assert verdict.total_records == 3
        assert "Chain broken at record 2" in verdict.details

    def test_verify_signed_chain_rejects_wrong_key(self):
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
            db_path = f.name

        try:
            trail_a = ContextTrail(storage_path=db_path, signing_key="key-a")
            for i in range(5):
                trail_a.log(f"entry_{i}", source="retriever")

            assert trail_a.verify_chain().intact
            trail_a.close()

            trail_b = ContextTrail(storage_path=db_path, signing_key="key-b")
            verdict = trail_b.verify_chain()
            assert not verdict.intact
            assert verdict.total_records == 5
            assert verdict.broken_at == 1
            trail_b.close()
        finally:
            os.unlink(db_path)

    def test_verify_snapshot_excludes_log_blocked_on_trail_lock(self, memory_trail):
        memory_trail.log("seed", source="retriever")
        entered = threading.Event()
        release = threading.Event()
        real_iter_records = memory_trail._backend.iter_records

        def gated_iter_records():
            entered.set()
            assert release.wait(timeout=5)
            return real_iter_records()

        memory_trail._backend.iter_records = gated_iter_records  # type: ignore[method-assign]

        verdicts: list = []

        def run_verify() -> None:
            verdicts.append(memory_trail.verify_chain())

        verifier = threading.Thread(target=run_verify)
        verifier.start()
        assert entered.wait(timeout=5)

        logged = threading.Event()

        def run_log() -> None:
            memory_trail.log("concurrent", source="retriever")
            logged.set()

        logger = threading.Thread(target=run_log)
        logger.start()
        time.sleep(0.05)
        assert not logged.is_set()

        release.set()
        verifier.join(timeout=5)
        logger.join(timeout=5)

        assert verdicts[0].intact
        assert verdicts[0].total_records == 1
        assert logged.is_set()
        memory_trail._backend.iter_records = real_iter_records  # type: ignore[method-assign]
        final = memory_trail.verify_chain()
        assert final.intact
        assert final.total_records == 2

    def test_verify_buffered_snapshot_includes_flushed_prefix_only(self):
        trail = ContextTrail(backend="memory", buffered=True, flush_interval=3600)
        try:
            trail.log("seed", source="retriever")
            entered = threading.Event()
            release = threading.Event()
            real_iter_records = trail._backend.iter_records

            def gated_iter_records():
                entered.set()
                assert release.wait(timeout=5)
                return real_iter_records()

            trail._backend.iter_records = gated_iter_records  # type: ignore[method-assign]
            verdicts: list = []

            def run_verify() -> None:
                verdicts.append(trail.verify_chain())

            verifier = threading.Thread(target=run_verify)
            verifier.start()
            assert entered.wait(timeout=5)

            logged = threading.Event()

            def run_log() -> None:
                trail.log("concurrent", source="retriever")
                logged.set()

            logger = threading.Thread(target=run_log)
            logger.start()
            time.sleep(0.05)
            assert not logged.is_set()

            release.set()
            verifier.join(timeout=5)
            logger.join(timeout=5)

            assert verdicts[0].intact
            assert verdicts[0].total_records == 1
            assert logged.is_set()
            trail._backend.iter_records = real_iter_records  # type: ignore[method-assign]
            final = trail.verify_chain()
            assert final.intact
            assert final.total_records == 2
        finally:
            trail.close()

    def test_verify_stays_intact_while_logging(self, memory_trail):
        errors: list[str] = []
        per_thread = 30

        def logger() -> None:
            for i in range(per_thread):
                record = memory_trail.log(
                    f"{threading.get_ident()}-{i}", source="retriever"
                )
                assert record is not None

        def verifier() -> None:
            for _ in range(20):
                verdict = memory_trail.verify_chain()
                if not verdict.intact:
                    errors.append(verdict.details)

        workers = [threading.Thread(target=logger) for _ in range(4)]
        checker = threading.Thread(target=verifier)
        checker.start()
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        checker.join()

        assert errors == []
        final = memory_trail.verify_chain()
        assert final.intact
        assert final.total_records == 4 * per_thread


class TestBytesFreshness:
    def test_utf8_bytes_match_str_temporal_status(self):
        text = "As of 2020, the old data still applies."
        trail = ContextTrail(backend="memory")
        try:
            as_text = trail.log(text, source="retriever")
            as_bytes = trail.log(text.encode("utf-8"), source="tool:file")
            assert as_text is not None and as_bytes is not None
            assert as_text.freshness_result is not None
            assert as_bytes.freshness_result is not None
            assert as_text.freshness_result.status == "STALE"
            assert as_bytes.freshness_result.status == as_text.freshness_result.status
            assert as_bytes.freshness_result.detected_date is not None
            assert as_bytes.freshness_result.detected_date.year == 2020
        finally:
            trail.close()

    def test_non_utf8_bytes_log_and_skip_temporal(self):
        trail = ContextTrail(backend="memory")
        try:
            record = trail.log(b"\xff\xfe\x00", source="tool:binary")
            assert record is not None
            assert record.entry.content_type == "bytes"
            assert record.freshness_result is not None
            assert record.freshness_result.status == "UNKNOWN"
            assert trail.verify_chain().intact
        finally:
            trail.close()

    def test_metadata_timestamp_wins_for_utf8_bytes(self):
        text = "As of 2020, the old data still applies."
        trail = ContextTrail(backend="memory")
        try:
            record = trail.log(
                text.encode("utf-8"),
                source="retriever",
                provenance=ProvenanceMetadata(created_at=datetime.now(timezone.utc)),
            )
            assert record is not None
            assert record.freshness_result is not None
            assert record.freshness_result.status == "FRESH"
        finally:
            trail.close()


class TestContextTrailTrack:
    def test_track_sync_function(self, memory_trail):
        @memory_trail.track(source="retriever", source_name="search")
        def search(query):
            return f"result for {query}"

        result = search("test")
        assert result == "result for test"

        summary = memory_trail.summary()
        assert summary["total"] == 1

    def test_track_returns_list(self, memory_trail):
        @memory_trail.track(source="retriever", source_name="multi")
        def multi_search(query):
            return ["result1", "result2", "result3"]

        results = multi_search("test")
        assert len(results) == 3

        summary = memory_trail.summary()
        assert summary["total"] == 3

    def test_track_returns_dict(self, memory_trail):
        @memory_trail.track(source="tool:api")
        def get_data():
            return {"price": 99.99, "currency": "USD"}

        data = get_data()
        assert data["price"] == 99.99

        summary = memory_trail.summary()
        assert summary["total"] == 1

    def test_track_returns_none(self, memory_trail):
        @memory_trail.track(source="tool:api")
        def no_result():
            return None

        result = no_result()
        assert result is None

        summary = memory_trail.summary()
        assert summary["total"] == 0

    def test_track_with_content_extractor(self, memory_trail):
        @memory_trail.track(
            source="retriever",
            content_extractor=lambda x: [item["text"] for item in x],
        )
        def search(query):
            return [{"text": "doc1", "score": 0.9}, {"text": "doc2", "score": 0.8}]

        results = search("test")
        assert len(results) == 2

        summary = memory_trail.summary()
        assert summary["total"] == 2

    def test_track_preserves_function_name(self, memory_trail):
        @memory_trail.track(source="retriever")
        def my_function():
            """My docstring."""
            return "hello"

        assert my_function.__name__ == "my_function"
        assert my_function.__doc__ == "My docstring."

    def test_track_with_page_content(self, memory_trail):
        class MockDocument:
            def __init__(self, text):
                self.page_content = text
                self.metadata = {"source": "test.pdf"}

        @memory_trail.track(source="retriever")
        def search(query):
            return MockDocument("LangChain document content")

        doc = search("test")
        assert doc.page_content == "LangChain document content"
        assert memory_trail.summary()["total"] == 1

    class _Doc:
        """Minimal stand-in for a LangChain/LlamaIndex Document."""

        def __init__(self, text, metadata=None):
            self.page_content = text
            self.metadata = metadata or {}

    def test_track_list_extracts_per_document_provenance(self, memory_trail):
        # _extract_provenance used to run on the list itself. Lists have no
        # .metadata, so every document in a retrieved batch was recorded as
        # MISSING even when each carried its own source.
        @memory_trail.track(source="retriever")
        def search(query):
            now = datetime.now(timezone.utc).isoformat()
            return [
                self._Doc("a", {"source": "https://example.com/a", "created_at": now}),
                self._Doc("b", {"source": "https://example.com/b", "created_at": now}),
            ]

        search("test")
        records = memory_trail.query()

        assert len(records) == 2
        assert [r["provenance_status"] for r in records] == ["VALID", "VALID"]
        urls = [json.loads(r["provenance_json"])["source_url"] for r in records]
        assert urls == ["https://example.com/a", "https://example.com/b"]

    def test_track_list_runs_freshness_per_document(self, memory_trail):
        # The point of per-document provenance: a stale document in a batch
        # must be flagged, not hidden behind a batch-wide UNKNOWN.
        fresh = datetime.now(timezone.utc)
        stale = datetime.now(timezone.utc) - timedelta(days=400)

        @memory_trail.track(source="retriever")
        def search(query):
            return [
                self._Doc(
                    "recent",
                    {
                        "source": "https://example.com/a",
                        "created_at": fresh.isoformat(),
                    },
                ),
                self._Doc(
                    "old",
                    {
                        "source": "https://example.com/b",
                        "created_at": stale.isoformat(),
                    },
                ),
            ]

        search("test")
        records = memory_trail.query()

        assert [r["freshness_status"] for r in records] == ["FRESH", "STALE"]

    def test_track_single_document_provenance_unchanged(self, memory_trail):
        # A non-sequence result still reads provenance from the result itself.
        @memory_trail.track(source="retriever")
        def search(query):
            return self._Doc(
                "only",
                {
                    "source": "https://example.com/solo",
                    "created_at": datetime.now(timezone.utc).isoformat(),
                },
            )

        search("test")
        records = memory_trail.query()

        assert len(records) == 1
        assert records[0]["provenance_status"] == "VALID"
        prov = json.loads(records[0]["provenance_json"])
        assert prov["source_url"] == "https://example.com/solo"

    def test_track_reshaping_extractor_does_not_mispair_provenance(self, memory_trail):
        # An extractor that collapses a batch into one item leaves no way to
        # map content back to a document, so provenance falls back to the
        # result as a whole rather than being paired with the wrong document.
        @memory_trail.track(
            source="retriever",
            content_extractor=lambda docs: " ".join(d.page_content for d in docs),
        )
        def search(query):
            return [
                self._Doc("a", {"source": "https://example.com/a"}),
                self._Doc("b", {"source": "https://example.com/b"}),
            ]

        search("test")
        records = memory_trail.query()

        assert len(records) == 1
        assert records[0]["provenance_status"] == "MISSING"

    def test_track_async_function(self, memory_trail):
        @memory_trail.track(source="retriever", source_name="async_search")
        async def async_search(query):
            return f"async result for {query}"

        result = asyncio.run(async_search("test"))
        assert result == "async result for test"
        assert memory_trail.summary()["total"] == 1


class TestContextTrailErrorHandling:
    def test_governance_error_does_not_crash(self):
        trail = ContextTrail(backend="memory")
        trail._backend = MagicMock()
        trail._backend.append.side_effect = RuntimeError("Storage failed")
        trail._backend.get_last.return_value = None

        record = trail.log("test", source="retriever")
        assert record is None
        assert trail.error_count == 1

    def test_strict_mode_raises(self):
        trail = ContextTrail(backend="memory", strict_mode=True)
        trail._backend = MagicMock()
        trail._backend.append.side_effect = RuntimeError("Storage failed")
        trail._backend.get_last.return_value = None

        with pytest.raises(RuntimeError, match="Storage failed"):
            trail.log("test", source="retriever")

    def test_on_error_callback(self):
        errors = []
        trail = ContextTrail(backend="memory", on_error=errors.append)
        trail._backend = MagicMock()
        trail._backend.append.side_effect = RuntimeError("oops")
        trail._backend.get_last.return_value = None

        trail.log("test", source="retriever")
        assert len(errors) == 1
        assert str(errors[0]) == "oops"

    def test_track_decorator_error_does_not_crash(self, memory_trail):
        memory_trail._backend = MagicMock()
        memory_trail._backend.append.side_effect = RuntimeError("Storage failed")

        @memory_trail.track(source="retriever")
        def search(query):
            return f"result for {query}"

        result = search("test")
        assert result == "result for test"


class TestStrictSource:
    def test_unknown_source_remains_permissive_by_default(self):
        trail = ContextTrail(backend="memory")
        try:
            record = trail.log("test", source="retreiver:pinecone")
            assert record is not None
            assert record.entry.source == ContextSource.CUSTOM
            assert record.entry.source_name == "pinecone"
        finally:
            trail.close()

    def test_strict_source_rejects_unknown_source_independently_of_strict_mode(self):
        trail = ContextTrail(backend="memory", strict_source=True)
        try:
            with pytest.raises(ValueError, match="Unknown context source"):
                trail.log("test", source="retreiver:pinecone")

            assert trail.summary()["total"] == 0
            assert trail.error_count == 0
        finally:
            trail.close()

    def test_strict_source_rejects_unknown_decorator_source(self):
        trail = ContextTrail(backend="memory", strict_source=True)
        try:
            with pytest.raises(ValueError, match="Unknown context source"):
                trail.track(source="retreiver:pinecone")
        finally:
            trail.close()

    def test_disabled_track_skips_strict_source_validation(self, monkeypatch):
        from provena import trail as trail_module

        monkeypatch.setattr(trail_module, "_DISABLED", True)
        trail = ContextTrail(backend="memory", strict_source=True)
        try:
            tracked = trail.track(source="retreiver:pinecone")(lambda: "result")
            assert tracked() == "result"
            assert trail.summary()["total"] == 0
        finally:
            trail.close()


class TestContextTrailQuery:
    def test_query_all(self, memory_trail):
        memory_trail.log("a", source="retriever")
        memory_trail.log("b", source="tool:api")
        memory_trail.log("c", source="retriever")

        results = memory_trail.query()
        assert len(results) == 3

    def test_query_by_source_enum(self, memory_trail):
        memory_trail.log("a", source="retriever")
        memory_trail.log("b", source="tool:api")

        results = memory_trail.query(source=ContextSource.RETRIEVER)
        assert len(results) == 1

    def test_query_by_source_string(self, memory_trail):
        memory_trail.log("a", source="retriever")
        memory_trail.log("b", source="tool:api")

        results = memory_trail.query(source="retriever")
        assert len(results) == 1

    def test_query_limit(self, memory_trail):
        for i in range(10):
            memory_trail.log(f"entry_{i}", source="retriever")

        results = memory_trail.query(limit=3)
        assert len(results) == 3

    def test_query_rejects_zero_limit(self, trail):
        # limit=0 previously returned no records silently (SQLite "LIMIT 0").
        trail.log("a", source="retriever")
        with pytest.raises(ValueError, match="limit must be >= 1"):
            trail.query(limit=0)

    def test_query_rejects_negative_limit(self, trail):
        # limit=-1 previously returned ALL records silently (SQLite "LIMIT -1"),
        # while PostgreSQL would raise — this pins one cross-backend behaviour.
        trail.log("a", source="retriever")
        with pytest.raises(ValueError, match="limit must be >= 1"):
            trail.query(limit=-1)

    def test_query_limit_one_is_allowed(self, trail):
        # The boundary: 1 is the smallest valid limit and must still work.
        trail.log("a", source="retriever")
        trail.log("b", source="retriever")
        assert len(trail.query(limit=1)) == 1

    def test_query_by_governance_status(self, memory_trail):
        memory_trail.log("missing", source="retriever")
        memory_trail.log(
            "valid and fresh",
            source="retriever",
            provenance=ProvenanceMetadata(
                source_url="https://example.com",
                created_at=datetime.now(timezone.utc),
            ),
        )

        missing = memory_trail.query(provenance_status="MISSING")
        assert len(missing) == 1
        assert missing[0]["provenance_status"] == "MISSING"

        fresh = memory_trail.query(freshness_status="FRESH")
        assert len(fresh) == 1
        assert fresh[0]["freshness_status"] == "FRESH"

    def test_query_order_asc_and_desc(self, trail):
        for i in range(1, 9):
            trail.log(f"entry_{i}", source="retriever", source_name=f"src_{i}")

        assert [r["source_name"] for r in trail.query(limit=3)] == [
            "src_1",
            "src_2",
            "src_3",
        ]
        assert [r["source_name"] for r in trail.query(limit=3, order="asc")] == [
            "src_1",
            "src_2",
            "src_3",
        ]
        assert [r["source_name"] for r in trail.query(limit=3, order="desc")] == [
            "src_8",
            "src_7",
            "src_6",
        ]
        assert [
            r["source_name"] for r in trail.query(limit=3, offset=2, order="desc")
        ] == ["src_6", "src_5", "src_4"]

    @pytest.mark.parametrize("bad_order", ["invalid", "ASC", "DESC", ""])
    def test_query_rejects_invalid_order(self, memory_trail, bad_order):
        memory_trail.log("entry", source="retriever")
        with pytest.raises(ValueError, match="order must be 'asc' or 'desc'"):
            memory_trail.query(order=bad_order)


class TestContextTrailAnnotate:
    def test_annotate_record(self, memory_trail):
        memory_trail.log("test", source="retriever")
        ann_id = memory_trail.annotate(
            record_id=1,
            note="Reviewed and confirmed current",
            reviewer="jane.doe@company.com",
        )
        assert ann_id >= 1

    def test_buffered_log_returns_placeholder_id(self):
        # Buffered records have not reached the backend yet, so log() cannot
        # know the persisted row id. Pinning the sentinel keeps the annotate()
        # guard below meaningful.
        trail = ContextTrail(backend="memory", buffered=True)
        try:
            record = trail.log("pending", source="retriever")
            assert record.id == -1
        finally:
            trail.close()

    @pytest.mark.parametrize("bad_id", [-1, 0])
    def test_annotate_rejects_non_positive_record_id(self, memory_trail, bad_id):
        memory_trail.log("test", source="retriever")
        with pytest.raises(ValueError, match="record_id must be >= 1"):
            memory_trail.annotate(bad_id, "note", reviewer="alice")

    def test_annotate_buffered_sentinel_error_mentions_flush(self):
        # The old failure was backend-specific and never mentioned buffering:
        # sqlite3.IntegrityError on SQLite, a different ValueError in memory.
        # The message must point at the actual cause and the way out.
        trail = ContextTrail(backend="memory", buffered=True)
        try:
            record = trail.log("pending", source="retriever")
            with pytest.raises(ValueError) as exc:
                trail.annotate(record.id, "Reviewed by human", reviewer="alice")
            assert "buffered mode" in str(exc.value)
            assert "flush()" in str(exc.value)
        finally:
            trail.close()

    def test_annotate_sqlite_sentinel_raises_value_error(self):
        # Previously sqlite3.IntegrityError ("FOREIGN KEY constraint failed")
        # surfaced raw from the storage layer. All backends now agree.
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
            db_path = f.name
        try:
            trail = ContextTrail(storage_path=db_path, buffered=True)
            record = trail.log("pending", source="retriever")
            with pytest.raises(ValueError, match="record_id must be >= 1"):
                trail.annotate(record.id, "note", reviewer="alice")
            trail.close()
        finally:
            os.unlink(db_path)

    def test_annotate_works_after_flush(self):
        # The path the error message tells callers to take must actually work.
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
            db_path = f.name
        try:
            trail = ContextTrail(storage_path=db_path, buffered=True)
            trail.log("needs review", source="retriever")
            trail.flush()

            record_id = trail.last_record["id"]
            ann_id = trail.annotate(record_id, "Reviewed by human", reviewer="alice")

            assert ann_id >= 1
            annotations = trail.get_annotations(record_id)
            assert len(annotations) == 1
            assert annotations[0]["note"] == "Reviewed by human"
            trail.close()
        finally:
            os.unlink(db_path)


class TestContextTrailGetAnnotations:
    def test_empty_initially(self, memory_trail):
        memory_trail.log("test", source="retriever")
        assert memory_trail.get_annotations(1) == []

    def test_returns_annotation_after_annotate(self, memory_trail):
        memory_trail.log("test", source="retriever")
        memory_trail.annotate(
            record_id=1,
            note="Reviewed and confirmed",
            reviewer="jane.doe@company.com",
        )
        anns = memory_trail.get_annotations(1)
        assert len(anns) == 1
        assert anns[0]["note"] == "Reviewed and confirmed"
        assert anns[0]["reviewer"] == "jane.doe@company.com"
        assert anns[0]["timestamp"]

    def test_multiple_annotations_in_order(self, memory_trail):
        memory_trail.log("test", source="retriever")
        memory_trail.annotate(record_id=1, note="first", reviewer="alice")
        memory_trail.annotate(record_id=1, note="second", reviewer="bob")
        anns = memory_trail.get_annotations(1)
        assert [a["note"] for a in anns] == ["first", "second"]

    def test_nonexistent_record_returns_empty(self, memory_trail):
        assert memory_trail.get_annotations(999) == []

    def test_does_not_break_hash_chain(self, memory_trail):
        memory_trail.log("first", source="retriever")
        memory_trail.annotate(record_id=1, note="review", reviewer="alice")
        memory_trail.log("second", source="retriever")
        verdict = memory_trail.verify_chain()
        assert verdict.intact
        assert verdict.total_records == 2

    def test_get_annotations_persists_across_close_reopen_sqlite(self):
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
            db_path = f.name

        try:
            trail = ContextTrail(storage_path=db_path)
            trail.log("test", source="retriever")
            trail.annotate(
                record_id=1,
                note="Reviewed and confirmed",
                reviewer="jane.doe@company.com",
            )
            assert len(trail.get_annotations(1)) == 1
            trail.close()

            reopened = ContextTrail(storage_path=db_path)
            anns = reopened.get_annotations(1)
            assert len(anns) == 1
            assert anns[0]["note"] == "Reviewed and confirmed"
            assert anns[0]["reviewer"] == "jane.doe@company.com"
            assert anns[0]["timestamp"]
            reopened.close()
        finally:
            os.unlink(db_path)


class TestContextTrailSummary:
    def test_summary_empty(self, memory_trail):
        s = memory_trail.summary()
        assert s["total"] == 0

    def test_summary_with_records(self, memory_trail):
        prov = ProvenanceMetadata(
            source_url="https://example.com",
            created_at=datetime.now(timezone.utc),
        )
        memory_trail.log("a", source="retriever")
        memory_trail.log("b", source="retriever", provenance=prov)
        memory_trail.log("c", source="tool:api")

        s = memory_trail.summary()
        assert s["total"] == 3
        assert s["provenance"]["MISSING"] == 2
        assert s["provenance"]["VALID"] == 1
        assert s["sources"]["retriever"] == 2
        assert s["sources"]["tool"] == 1


class TestContextTrailHealth:
    def test_health_healthy(self, memory_trail):
        h = memory_trail.health()
        assert h["status"] == "healthy"
        assert h["record_count"] == 0
        assert h["errors"] == 0

    def test_health_with_records(self, memory_trail):
        memory_trail.log("test", source="retriever")
        h = memory_trail.health()
        assert h["record_count"] == 1


class TestContextTrailExport:
    def test_export_json(self, memory_trail):
        memory_trail.log("test", source="retriever")
        exported = memory_trail.export(format="json")
        data = json.loads(exported)
        assert len(data) == 1
        assert data[0]["content_hash"]

    def test_export_csv(self, memory_trail):
        memory_trail.log("first", source="retriever", source_name="source_1")
        memory_trail.log("second", source="tool:api", source_name="source_2")

        exported = memory_trail.export(format="csv")
        rows = list(csv.reader(io.StringIO(exported)))

        assert rows[0] == [
            "id",
            "timestamp",
            "source",
            "source_name",
            "content_hash",
            "provenance_status",
            "freshness_status",
            "chain_hash",
        ]
        assert len(rows) == 3

    def test_export_json_with_annotations(self, memory_trail):
        memory_trail.log("test", source="retriever")
        memory_trail.annotate(
            record_id=1,
            note="Reviewed and confirmed",
            reviewer="alice",
        )
        exported = memory_trail.export(format="json_with_annotations")
        data = json.loads(exported)
        assert isinstance(data, dict)
        assert len(data["records"]) == 1
        assert data["annotations"]["1"]
        assert len(data["annotations"]["1"]) == 1
        assert data["annotations"]["1"][0]["note"] == "Reviewed and confirmed"

    def test_export_json_with_annotations_omits_key_when_empty(self, memory_trail):
        memory_trail.log("test", source="retriever")
        exported = memory_trail.export(format="json_with_annotations")
        data = json.loads(exported)
        assert isinstance(data, dict)
        assert len(data["records"]) == 1
        assert "annotations" not in data

    def test_export_json_unchanged_by_new_format(self, memory_trail):
        memory_trail.log("test", source="retriever")
        memory_trail.annotate(record_id=1, note="review", reviewer="alice")
        exported = memory_trail.export(format="json")
        data = json.loads(exported)
        assert isinstance(data, list)
        assert len(data) == 1

    def test_export_json_with_annotations_on_empty_trail(self):
        trail = ContextTrail(backend="memory")
        try:
            exported = trail.export(format="json_with_annotations")
            data = json.loads(exported)
            assert isinstance(data, dict)
            assert data["records"] == []
            assert "annotations" not in data
        finally:
            trail.close()

    def test_export_json_with_annotations_sqlite_backend(self):
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
            db_path = f.name

        try:
            trail = ContextTrail(storage_path=db_path)
            trail.log("test", source="retriever")
            trail.annotate(
                record_id=1,
                note="Reviewed and confirmed",
                reviewer="alice",
            )
            exported = trail.export(format="json_with_annotations")
            data = json.loads(exported)
            assert isinstance(data, dict)
            assert len(data["records"]) == 1
            assert data["records"][0]["content_hash"]
            assert "annotations" in data
            assert len(data["annotations"]["1"]) == 1
            assert data["annotations"]["1"][0]["note"] == "Reviewed and confirmed"
            assert data["annotations"]["1"][0]["reviewer"] == "alice"
            trail.close()
        finally:
            os.unlink(db_path)

    def test_export_invalid_format_raises(self, memory_trail):
        memory_trail.log("test", source="retriever")
        with pytest.raises(ValueError, match="Unsupported export format"):
            memory_trail.export(format="xml")


class TestContextTrailSigning:
    def test_empty_signed_trail_summary_includes_signed(self):
        trail = ContextTrail(backend="memory", signing_key="supersecret")
        summary = trail.summary()
        assert summary["total"] == 0
        assert summary["signed"] is True

    def test_signed_trail(self):
        trail = ContextTrail(backend="memory", signing_key="test-secret")
        assert trail.is_signed

        trail.log("test", source="retriever")
        verdict = trail.verify_chain()
        assert verdict.intact

    def test_unsigned_trail(self, memory_trail):
        assert not memory_trail.is_signed

    def test_signing_key_from_env(self, monkeypatch):
        monkeypatch.setenv("PROVENA_SIGNING_KEY", "env-secret")
        trail = ContextTrail(backend="memory")
        assert trail.is_signed
        trail.close()


class TestContextTrailFreshness:
    def test_log_returns_freshness_result(self, memory_trail):
        record = memory_trail.log("hello world", source="retriever")
        assert record is not None
        assert record.freshness_result is not None
        assert record.freshness_result.status == "UNKNOWN"

    def test_fresh_content_with_provenance(self):
        trail = ContextTrail(backend="memory", max_age_days=90)
        prov = ProvenanceMetadata(
            source_url="https://example.com",
            created_at=datetime.now(timezone.utc) - timedelta(days=5),
        )
        record = trail.log("data", source="retriever", provenance=prov)
        assert record is not None
        assert record.freshness_result.status == "FRESH"
        trail.close()

    def test_stale_content_with_provenance(self):
        trail = ContextTrail(backend="memory", max_age_days=30)
        prov = ProvenanceMetadata(
            source_url="https://example.com",
            created_at=datetime.now(timezone.utc) - timedelta(days=60),
        )
        record = trail.log("data", source="retriever", provenance=prov)
        assert record is not None
        assert record.freshness_result.status == "STALE"
        trail.close()

    def test_stale_via_temporal_detection(self):
        trail = ContextTrail(backend="memory", max_age_days=90)
        record = trail.log(
            "This policy was last updated in January 2023.",
            source="retriever",
        )
        assert record is not None
        assert record.freshness_result.status == "STALE"
        trail.close()

    def test_freshness_in_summary(self):
        trail = ContextTrail(backend="memory", max_age_days=90)
        prov = ProvenanceMetadata(
            source_url="https://example.com",
            created_at=datetime.now(timezone.utc) - timedelta(days=5),
        )
        trail.log("no provenance", source="retriever")
        trail.log("with provenance", source="retriever", provenance=prov)
        s = trail.summary()
        assert "freshness" in s
        assert s["freshness"].get("UNKNOWN", 0) >= 1
        assert s["freshness"].get("FRESH", 0) >= 1
        trail.close()

    def test_custom_max_age_days(self):
        trail = ContextTrail(backend="memory", max_age_days=7)
        prov = ProvenanceMetadata(
            source_url="https://example.com",
            created_at=datetime.now(timezone.utc) - timedelta(days=10),
        )
        record = trail.log("data", source="retriever", provenance=prov)
        assert record is not None
        assert record.freshness_result.status == "STALE"
        trail.close()

    def test_config_dict_freshness(self):
        trail = ContextTrail(
            config={
                "storage": {"backend": "memory"},
                "freshness": {"max_age_days": 30, "temporal_detection": False},
            }
        )
        assert trail._freshness.max_age_days == 30
        trail.close()


class TestContextTrailConfig:
    def test_config_dict(self):
        trail = ContextTrail(
            config={
                "storage": {"backend": "memory"},
                "provenance": {"required_fields": ["author"]},
            }
        )
        assert trail._validator.required_fields == ("author",)
        trail.close()


class TestContextTrailContextManager:
    def test_context_manager(self):
        with ContextTrail(backend="memory") as trail:
            trail.log("test", source="retriever")
            assert trail.summary()["total"] == 1

    def test_repr(self, memory_trail):
        r = repr(memory_trail)
        assert "ContextTrail" in r
        assert "InMemoryBackend" in r


class TestResultReprs:
    def test_chain_verdict_intact(self):
        from provena.models import ChainVerdict

        v = ChainVerdict(intact=True, total_records=42)
        assert repr(v) == "ChainVerdict(intact=True, records=42)"

    def test_chain_verdict_broken(self):
        from provena.models import ChainVerdict

        v = ChainVerdict(intact=False, total_records=42, broken_at=7)
        assert repr(v) == "ChainVerdict(intact=False, broken_at=7, records=42)"

    def test_validation_result_valid(self):
        from provena.models import ValidationResult

        assert repr(ValidationResult(status="VALID")) == "ValidationResult(VALID)"

    def test_validation_result_missing_fields(self):
        from provena.models import ValidationResult

        r = ValidationResult(
            status="MISSING", missing_fields=("source_url", "created_at")
        )
        assert (
            repr(r) == "ValidationResult(MISSING, fields=('source_url', 'created_at'))"
        )

    def test_freshness_result_fresh(self):
        from provena.models import FreshnessResult

        assert repr(FreshnessResult(status="FRESH")) == "FreshnessResult(FRESH)"

    def test_freshness_result_stale_with_date(self):
        from datetime import datetime, timezone

        from provena.models import FreshnessResult

        r = FreshnessResult(
            status="STALE",
            detected_date=datetime(2023, 1, 15, tzinfo=timezone.utc),
        )
        assert repr(r) == "FreshnessResult(STALE, date=2023-01-15)"

    def test_policy_evaluation_allow(self):
        from provena.policy import EnforcementLevel, PolicyCheckResult, PolicyEvaluation

        checks = tuple(
            PolicyCheckResult(
                policy_name=f"p{i}",
                passed=True,
                enforcement=EnforcementLevel.LOG,
            )
            for i in range(3)
        )
        ev = PolicyEvaluation(decision="ALLOW", results=checks)
        assert repr(ev) == "PolicyEvaluation(ALLOW, 3 checks)"

    def test_policy_evaluation_deny(self):
        from provena.policy import EnforcementLevel, PolicyCheckResult, PolicyEvaluation

        checks = (
            PolicyCheckResult(
                policy_name="block",
                passed=False,
                enforcement=EnforcementLevel.BLOCK,
            ),
        )
        ev = PolicyEvaluation(decision="DENY", results=checks)
        assert repr(ev) == "PolicyEvaluation(DENY, 1 violation)"


class TestRecordCountAndLastRecord:
    def test_record_count_empty(self, memory_trail):
        assert memory_trail.record_count == 0

    def test_record_count_after_log(self, memory_trail):
        memory_trail.log("a", source="retriever")
        memory_trail.log("b", source="tool")
        assert memory_trail.record_count == 2

    def test_last_record_empty(self, memory_trail):
        assert memory_trail.last_record is None

    def test_last_record_after_log(self, memory_trail):
        memory_trail.log("first", source="retriever")
        memory_trail.log("second", source="tool")
        last = memory_trail.last_record
        assert last is not None
        assert last["source"] == "tool"


class TestContextTrailConfigHash:
    def test_config_hash_is_recorded(self, memory_trail):
        # config_hash was documented, stored, and plumbed through to_dict(),
        # but never computed — every record was written with "".
        record = memory_trail.log("data", source="retriever")
        stored = memory_trail.query()[0]

        assert record.config_hash != ""
        assert stored["config_hash"] == record.config_hash

    @pytest.mark.parametrize(
        "governance_change",
        [
            {"max_age_days": 30},
            {"required_fields": ["source_url"]},
            {"temporal_detection": False},
            {"strict_source": True},
            {"policies": [freshness_check(status="STALE")]},
        ],
    )
    def test_config_hash_changes_with_governance_config(self, governance_change):
        # The whole point of the field: a reviewer can tell that governance
        # settings changed partway through a trail.
        baseline = ContextTrail(backend="memory")
        changed = ContextTrail(backend="memory", **governance_change)

        assert changed._config_hash != baseline._config_hash

    def test_config_hash_is_stable_across_instances(self):
        # A hash that varies run to run would be useless for comparison, so
        # policies are sorted and only their stable identity is included —
        # never the Policy.check callable, whose repr embeds a memory address.
        first = ContextTrail(backend="memory", max_age_days=30)
        second = ContextTrail(backend="memory", max_age_days=30)

        assert first._config_hash == second._config_hash

    def test_config_hash_matches_across_config_paths(self):
        # ContextTrail has two config paths — kwargs and config=. Equivalent
        # settings must hash identically, or the field would appear to change
        # merely because a trail was constructed differently.
        from_kwargs = ContextTrail(
            backend="memory",
            required_fields=["source_url", "created_at"],
            max_age_days=30,
            temporal_detection=False,
        )
        from_config = ContextTrail(
            config={
                "storage": {"backend": "memory"},
                "provenance": {"required_fields": ["source_url", "created_at"]},
                "freshness": {"max_age_days": 30, "temporal_detection": False},
            }
        )

        assert from_kwargs._config_hash == from_config._config_hash


class TestDisabledMode:
    def test_disabled_via_env(self, monkeypatch):
        monkeypatch.setenv("PROVENA_DISABLED", "1")
        from provena import trail as trail_module

        original = trail_module._DISABLED
        trail_module._DISABLED = True
        try:
            t = ContextTrail(storage_path="should_not_be_created.db")
            assert isinstance(t._backend, type(ContextTrail(backend="memory")._backend))
            t.close()
        finally:
            trail_module._DISABLED = original


class TestContextTrailBufferedReads:
    def test_record_count_with_unflushed_buffer(self, trail_with_buffer):
        trail_with_buffer.log("buffered entry", source="retriever")
        assert trail_with_buffer.record_count == trail_with_buffer._backend.count() + 1

    def test_summary_with_unflushed_buffer(self, trail_with_buffer):
        trail_with_buffer.log("buffered entry", source="retriever")
        s = trail_with_buffer.summary()
        assert s["total"] == trail_with_buffer._backend.count() + 1

    def test_export_flushes_unflushed_buffer(self, trail_with_buffer):
        trail_with_buffer.log("buffered entry", source="retriever")
        trail_with_buffer.export(format="json")
        assert len(trail_with_buffer._buffer) == 0

    def test_verify_chain_flushes_and_checks_pending_records(self, trail_with_buffer):
        trail_with_buffer.log("persisted entry", source="retriever")
        trail_with_buffer.flush()
        trail_with_buffer.log("tampered pending entry", source="retriever")
        trail_with_buffer._buffer._buffer[0]["chain_hash"] = "tampered"

        verdict = trail_with_buffer.verify_chain()

        assert not verdict.intact
        assert verdict.total_records == 2
        assert verdict.broken_at == 2
        assert trail_with_buffer._buffer.pending == 0


class TestContextSourceMcpAndMemory:
    def test_log_and_query_mcp_source(self, memory_trail):
        r1 = memory_trail.log("tool output from mcp", source="mcp:filesystem")
        assert r1 is not None
        assert r1.entry.source == ContextSource.MCP
        assert r1.entry.source_name == "filesystem"

        r2 = memory_trail.log(
            "explicit enum mcp", source=ContextSource.MCP, source_name="github"
        )
        assert r2 is not None
        assert r2.entry.source == ContextSource.MCP
        assert r2.entry.source_name == "github"

        mcp_records = memory_trail.query(source=ContextSource.MCP)
        assert len(mcp_records) == 2
        assert all(r["source"] == "mcp" for r in mcp_records)

        mcp_str_records = memory_trail.query(source="mcp")
        assert len(mcp_str_records) == 2

    def test_log_and_query_memory_source(self, memory_trail):
        r1 = memory_trail.log("recalled context", source="memory:long_term")
        assert r1 is not None
        assert r1.entry.source == ContextSource.MEMORY
        assert r1.entry.source_name == "long_term"

        r2 = memory_trail.log(
            "working memory", source=ContextSource.MEMORY, source_name="working"
        )
        assert r2 is not None
        assert r2.entry.source == ContextSource.MEMORY
        assert r2.entry.source_name == "working"

        mem_records = memory_trail.query(source=ContextSource.MEMORY)
        assert len(mem_records) == 2
        assert all(r["source"] == "memory" for r in mem_records)

    def test_mcp_and_memory_in_summary_and_export(self, memory_trail):
        memory_trail.log("mcp content", source="mcp:filesystem")
        memory_trail.log("memory content", source="memory:agent_memory")

        summary = memory_trail.summary()
        assert summary.get("total") == 2
        sources = summary.get("sources", {})
        assert sources.get("mcp") == 1
        assert sources.get("memory") == 1

        json_export = memory_trail.export(format="json")
        data = json.loads(json_export)
        assert len(data) == 2
        assert data[0]["source"] == "mcp"
        assert data[1]["source"] == "memory"
