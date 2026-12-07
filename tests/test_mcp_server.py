"""Tests for the MCP governance server."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import patch

import pytest

from provena import ContextTrail, ProvenanceMetadata
from provena.mcp_server import configure, create_server, get_trail


@pytest.fixture
def trail_with_data():
    trail = ContextTrail(backend="memory")
    prov = ProvenanceMetadata(
        source_url="https://example.com",
        created_at=datetime.now(timezone.utc) - timedelta(days=5),
    )
    trail.log("fresh data", source="retriever", source_name="docs", provenance=prov)
    trail.log("no provenance", source="tool", source_name="api")
    trail.log("agent message", source="agent", source_name="planner")
    configure(trail)
    yield trail
    trail.close()


@pytest.fixture
def trail_empty():
    trail = ContextTrail(backend="memory")
    configure(trail)
    yield trail
    trail.close()


@pytest.fixture
def trail_summary_data():
    trail = ContextTrail(backend="memory")
    now = datetime.now(timezone.utc)
    for index in range(3):
        trail.log(
            f"valid record {index}",
            source="retriever",
            source_name=f"docs-{index}",
            provenance=ProvenanceMetadata(
                source_url="https://example.com",
                created_at=now - timedelta(days=index + 1),
            ),
        )
    trail.log("missing provenance", source="tool", source_name="api")
    trail.log(
        "incomplete provenance",
        source="agent",
        source_name="planner",
        provenance=ProvenanceMetadata(source_url="https://example.com"),
    )
    configure(trail)
    yield trail
    trail.close()


@pytest.fixture
def trail_all_valid():
    trail = ContextTrail(backend="memory")
    now = datetime.now(timezone.utc)
    for index in range(2):
        trail.log(
            f"valid record {index}",
            source="retriever",
            source_name=f"docs-{index}",
            provenance=ProvenanceMetadata(
                source_url="https://example.com",
                created_at=now - timedelta(days=index + 1),
            ),
        )
    configure(trail)
    yield trail
    trail.close()


@pytest.fixture
def trail_all_violations():
    trail = ContextTrail(backend="memory")
    trail.log(
        "Data as of 2000-01-01",
        source="mcp",
        source_name="stale-missing",
    )
    trail.log(
        "partial provenance",
        source="tool",
        source_name="partial",
        provenance=ProvenanceMetadata(source_url="https://example.com"),
    )
    configure(trail)
    yield trail
    trail.close()


_has_fastmcp = False
try:
    import fastmcp  # noqa: F401

    _has_fastmcp = True
except ImportError:
    pass


def _call_tool(
    server: Any,
    name: str,
    arguments: dict[str, Any] | None = None,
) -> dict[str, Any]:
    result = asyncio.run(server.call_tool(name, arguments or {}))
    assert not result.is_error
    assert result.content
    return json.loads(result.content[0].text)


class TestMCPServerCreation:
    @pytest.mark.skipif(not _has_fastmcp, reason="fastmcp not installed")
    def test_create_server(self, trail_with_data):
        server = create_server()
        assert server is not None

    @pytest.mark.skipif(_has_fastmcp, reason="fastmcp IS installed")
    def test_create_server_import_error(self):
        with pytest.raises(ImportError, match="fastmcp"):
            create_server()


class TestConfigureAndGetTrail:
    def test_configure_sets_trail(self):
        trail = ContextTrail(backend="memory")
        configure(trail)
        assert get_trail() is trail
        trail.close()

    def test_get_trail_creates_default(self, tmp_path, monkeypatch):
        import provena.mcp_server as mod

        mod._trail = None
        monkeypatch.setenv("PROVENA_DB", str(tmp_path / "test.db"))
        t = get_trail()
        assert t is not None
        t.close()
        mod._trail = None


class TestMCPToolFunctions:
    """Test the tool functions directly (without FastMCP transport)."""

    @pytest.mark.skipif(not _has_fastmcp, reason="fastmcp not installed")
    def test_list_violations_deduplicates_records(self):
        trail = ContextTrail(backend="memory")
        trail.log(
            "Data as of 2000-01-01",
            source="mcp",
            source_name="stale-missing",
        )
        trail.log(
            "partial provenance",
            source="tool",
            source_name="partial",
            provenance=ProvenanceMetadata(source_url="https://example.com"),
        )
        configure(trail)
        try:
            result = _call_tool(create_server(), "list_violations")
        finally:
            trail.close()

        assert result["total_violations"] == 2
        assert len(result["violations"]) == 2
        assert len({item["id"] for item in result["violations"]}) == 2
        assert {
            (item["provenance_status"], item["freshness_status"])
            for item in result["violations"]
        } == {("MISSING", "STALE"), ("INCOMPLETE", "UNKNOWN")}

    @pytest.mark.skipif(not _has_fastmcp, reason="fastmcp not installed")
    def test_get_summary_reports_percentages(self, trail_summary_data):
        result = _call_tool(create_server(), "get_summary")

        assert result["total"] == 5
        assert result["provenance"] == {"VALID": 3, "MISSING": 1, "INCOMPLETE": 1}
        assert result["freshness"] == {"FRESH": 3, "UNKNOWN": 2}
        assert result["provenance_valid_pct"] == 60
        assert result["freshness_fresh_pct"] == 60
        assert result["recommendation"] == "60% provenance valid, 60% fresh."

    @pytest.mark.skipif(not _has_fastmcp, reason="fastmcp not installed")
    def test_check_freshness_filters_and_reports_stale_entries(self):
        trail = ContextTrail(backend="memory")
        now = datetime.now(timezone.utc)
        trail.log(
            "old data",
            source="retriever",
            source_name="old-docs",
            provenance=ProvenanceMetadata(
                source_url="https://example.com/old",
                created_at=now - timedelta(days=180),
            ),
        )
        trail.log(
            "fresh data",
            source="retriever",
            source_name="new-docs",
            provenance=ProvenanceMetadata(
                source_url="https://example.com/new",
                created_at=now - timedelta(days=1),
            ),
        )
        trail.log("other source", source="tool", source_name="api")
        configure(trail)
        try:
            result = _call_tool(
                create_server(),
                "check_freshness",
                {"source": "retriever", "limit": 10},
            )
        finally:
            trail.close()

        assert result["total_checked"] == 2
        assert result["fresh"] == 1
        assert result["stale"] == 1
        assert result["unknown"] == 0
        assert result["stale_entries"] == [
            {"id": 1, "source": "retriever", "source_name": "old-docs"}
        ]
        assert "1 stale entries detected" in result["recommendation"]

    @pytest.mark.skipif(not _has_fastmcp, reason="fastmcp not installed")
    def test_check_provenance_filters_and_counts_statuses(self):
        trail = ContextTrail(backend="memory")
        now = datetime.now(timezone.utc)
        trail.log(
            "valid tool data",
            source="tool",
            source_name="api-valid",
            provenance=ProvenanceMetadata(
                source_url="https://example.com",
                created_at=now,
            ),
        )
        trail.log("missing tool data", source="tool", source_name="api-missing")
        trail.log(
            "incomplete retriever data",
            source="retriever",
            source_name="docs-partial",
            provenance=ProvenanceMetadata(source_url="https://example.com"),
        )
        configure(trail)
        try:
            result = _call_tool(
                create_server(),
                "check_provenance",
                {"source": "tool", "limit": 10},
            )
        finally:
            trail.close()

        assert result == {
            "total_checked": 2,
            "valid": 1,
            "missing": 1,
            "incomplete": 0,
            "recommendation": "1 missing, 0 incomplete — attach provenance metadata.",
        }

    @pytest.mark.skipif(not _has_fastmcp, reason="fastmcp not installed")
    @pytest.mark.parametrize("backend", ["memory", "sqlite"])
    def test_recent_records_checked_when_trail_exceeds_limit(self, tmp_path, backend):
        trail = ContextTrail(
            backend=backend,
            storage_path=str(tmp_path / "mcp.db"),
        )
        now = datetime.now(timezone.utc)
        stale_prov = ProvenanceMetadata(
            source_url="https://example.com/stale",
            created_at=now - timedelta(days=180),
        )
        for i in range(1, 13):
            trail.log(
                f"old stale {i}",
                source="retriever",
                source_name=f"old-stale-{i}",
                provenance=stale_prov,
            )
        for i in range(1, 4):
            trail.log(
                f"new stale {i}",
                source="retriever",
                source_name=f"new-stale-{i}",
                provenance=stale_prov,
            )
        trail.log(
            "newest without provenance",
            source="retriever",
            source_name="newest-missing",
        )

        configure(trail)
        try:
            server = create_server()

            freshness = _call_tool(server, "check_freshness", {"limit": 5})
            assert freshness["total_checked"] == 5
            assert freshness["stale"] == 4
            assert freshness["fresh"] == 0
            assert freshness["unknown"] == 1
            assert [e["id"] for e in freshness["stale_entries"]] == [15, 14, 13, 12]

            provenance = _call_tool(server, "check_provenance", {"limit": 5})
            assert provenance["total_checked"] == 5
            assert provenance["valid"] == 4
            assert provenance["missing"] == 1
            assert provenance["incomplete"] == 0

            violations = _call_tool(server, "list_violations", {"limit": 5})
            assert len(violations["violations"]) == 5
            assert [v["id"] for v in violations["violations"]] == [16, 15, 14, 13, 12]
            assert [v["source_name"] for v in violations["violations"]] == [
                "newest-missing",
                "new-stale-3",
                "new-stale-2",
                "new-stale-1",
                "old-stale-12",
            ]
        finally:
            trail.close()

    @pytest.mark.skipif(not _has_fastmcp, reason="fastmcp not installed")
    def test_recent_records_checked_in_buffered_trail(self):
        trail = ContextTrail(
            backend="memory", buffered=True, buffer_size=100, flush_interval=60
        )
        now = datetime.now(timezone.utc)
        stale_prov = ProvenanceMetadata(
            source_url="https://example.com/stale",
            created_at=now - timedelta(days=180),
        )
        for i in range(1, 13):
            trail.log(
                f"flushed stale {i}",
                source="retriever",
                source_name=f"flushed-stale-{i}",
                provenance=stale_prov,
            )
        trail.flush()
        trail.log(
            "pending without provenance",
            source="retriever",
            source_name="pending-missing",
        )

        configure(trail)
        try:
            server = create_server()

            freshness = _call_tool(server, "check_freshness", {"limit": 5})
            assert freshness["total_checked"] == 5
            assert freshness["stale"] == 4
            assert freshness["unknown"] == 1
            assert [e["id"] for e in freshness["stale_entries"]] == [12, 11, 10, 9]

            provenance = _call_tool(server, "check_provenance", {"limit": 5})
            assert provenance["total_checked"] == 5
            assert provenance["valid"] == 4
            assert provenance["missing"] == 1

            violations = _call_tool(server, "list_violations", {"limit": 5})
            assert len(violations["violations"]) == 5
            assert [v["id"] for v in violations["violations"]] == [-1, 12, 11, 10, 9]
            assert violations["violations"][0]["source_name"] == "pending-missing"
        finally:
            trail.close()

    @pytest.mark.skipif(not _has_fastmcp, reason="fastmcp not installed")
    def test_recent_valid_entries_clear_freshness_and_provenance_checks(self):
        trail = ContextTrail(backend="memory")
        now = datetime.now(timezone.utc)
        fresh_prov = ProvenanceMetadata(
            source_url="https://example.com/fresh",
            created_at=now - timedelta(days=1),
        )
        for i in range(1, 7):
            trail.log(
                f"old violation Data as of 2000-01-01 #{i}",
                source="retriever",
                source_name=f"old-{i}",
            )
        for i in range(1, 7):
            trail.log(
                f"recent valid fresh #{i}",
                source="retriever",
                source_name=f"recent-{i}",
                provenance=fresh_prov,
            )
            trail.log(
                f"unrelated tool missing #{i}",
                source="tool",
                source_name=f"tool-{i}",
            )

        configure(trail)
        try:
            server = create_server()

            freshness = _call_tool(
                server, "check_freshness", {"source": "retriever", "limit": 5}
            )
            assert freshness["total_checked"] == 5
            assert freshness["fresh"] == 5
            assert freshness["stale"] == 0
            assert freshness["recommendation"] == "All context is fresh."

            provenance = _call_tool(
                server, "check_provenance", {"source": "retriever", "limit": 5}
            )
            assert provenance == {
                "total_checked": 5,
                "valid": 5,
                "missing": 0,
                "incomplete": 0,
                "recommendation": "All entries have valid provenance.",
            }

            violations = _call_tool(
                server, "list_violations", {"source": "retriever", "limit": 4}
            )
            assert [v["id"] for v in violations["violations"]] == [6, 5, 4, 3]
        finally:
            trail.close()

    @pytest.mark.skipif(not _has_fastmcp, reason="fastmcp not installed")
    def test_list_violations_buffered_preserves_and_orders_multiple_pending(self):
        trail = ContextTrail(
            backend="memory", buffered=True, buffer_size=100, flush_interval=60
        )
        base = datetime.now(timezone.utc)
        timestamps = [base + timedelta(seconds=i) for i in range(6)]
        stale_prov = ProvenanceMetadata(
            source_url="https://example.com/stale",
            created_at=base - timedelta(days=180),
        )

        with patch("provena.models.datetime") as clock:
            clock.now.side_effect = timestamps
            # 2 flushed violations
            trail.log(
                "flushed stale",
                source="retriever",
                source_name="flushed-stale",
                provenance=stale_prov,
            )
            trail.log(
                "flushed missing",
                source="retriever",
                source_name="flushed-missing",
            )
            trail.flush()

            # 4 pending (unflushed) violations interleaved across violation types,
            # starting with one that matches BOTH stale and missing.
            trail.log(
                "Data as of 2000-01-01",
                source="retriever",
                source_name="pending-stale-missing",
            )
            trail.log(
                "pending missing only",
                source="retriever",
                source_name="pending-missing",
            )
            trail.log(
                "pending stale only",
                source="retriever",
                source_name="pending-stale",
                provenance=stale_prov,
            )
            trail.log(
                "pending incomplete newest",
                source="retriever",
                source_name="pending-incomplete",
                provenance=ProvenanceMetadata(source_url="https://example.com"),
            )

        configure(trail)
        try:
            server = create_server()

            full = _call_tool(server, "list_violations", {"limit": 10})
            assert full["total_violations"] == 6
            assert [v["source_name"] for v in full["violations"]] == [
                "pending-incomplete",
                "pending-stale",
                "pending-missing",
                "pending-stale-missing",
                "flushed-missing",
                "flushed-stale",
            ]
            assert [v["id"] for v in full["violations"]] == [-1, -1, -1, -1, 2, 1]
            expected_keys = {
                "id",
                "source",
                "source_name",
                "provenance_status",
                "freshness_status",
            }
            assert all(set(v.keys()) == expected_keys for v in full["violations"])

            capped = _call_tool(server, "list_violations", {"limit": 3})
            assert [v["source_name"] for v in capped["violations"]] == [
                "pending-incomplete",
                "pending-stale",
                "pending-missing",
            ]
        finally:
            trail.close()

    @pytest.mark.skipif(not _has_fastmcp, reason="fastmcp not installed")
    def test_list_violations_handles_missing_timestamps_and_cross_flush_dedupe(self):
        class StubTrail:
            def __init__(self) -> None:
                self.calls = 0

            def query(
                self,
                *,
                source: str | None = None,
                freshness_status: str | None = None,
                provenance_status: str | None = None,
                limit: int = 20,
                order: str = "asc",
            ) -> list[dict[str, Any]]:
                self.calls += 1
                if freshness_status == "STALE":
                    return [
                        # Pending row flushed before the next query call
                        {
                            "id": -1,
                            "chain_hash": "hash-flushed-mid-call",
                            "source": "retriever",
                            "source_name": "flushed-mid-call",
                            "provenance_status": "MISSING",
                            "freshness_status": "STALE",
                            "timestamp": "2026-12-05T00:00:02+00:00",
                        },
                        # Synthetic pending row without chain_hash or valid timestamp
                        {
                            "id": -1,
                            "source": "retriever",
                            "source_name": "mock-no-ts-a",
                            "provenance_status": "VALID",
                            "freshness_status": "STALE",
                            "timestamp": "not-a-timestamp",
                        },
                    ]
                if provenance_status == "MISSING":
                    return [
                        # Same record now persisted with id=5 and same chain_hash
                        {
                            "id": 5,
                            "chain_hash": "hash-flushed-mid-call",
                            "source": "retriever",
                            "source_name": "flushed-mid-call",
                            "provenance_status": "MISSING",
                            "freshness_status": "STALE",
                            "timestamp": "2026-12-05T00:00:02+00:00",
                        },
                        # Second synthetic pending row without chain_hash
                        {
                            "id": -1,
                            "source": "tool",
                            "source_name": "mock-no-hash-b",
                            "provenance_status": "MISSING",
                            "freshness_status": "UNKNOWN",
                            "timestamp": "2026-12-05T00:00:05Z",
                        },
                    ]
                return [
                    {
                        "id": 3,
                        "chain_hash": "hash-persisted-3",
                        "source": "agent",
                        "source_name": "persisted-3",
                        "provenance_status": "INCOMPLETE",
                        "freshness_status": "UNKNOWN",
                        "timestamp": "2026-12-05T00:00:01+00:00",
                    }
                ]

        import provena.mcp_server as mod

        configure(StubTrail())  # type: ignore[arg-type]
        try:
            result = _call_tool(create_server(), "list_violations", {"limit": 10})
            assert result["total_violations"] == 4
            assert [v["source_name"] for v in result["violations"]] == [
                "mock-no-hash-b",
                "flushed-mid-call",
                "mock-no-ts-a",
                "persisted-3",
            ]
        finally:
            mod._trail = None

    def test_check_freshness(self, trail_with_data):
        from provena.mcp_server import create_server

        if not _has_fastmcp:
            pytest.skip("fastmcp not installed")

        server = create_server()
        tools = {t.name: t for t in asyncio.run(server.list_tools())}
        assert "check_freshness" in tools

    def test_check_freshness_logic(self, trail_with_data):
        trail = get_trail()
        records = trail.query(limit=10)
        stale = [r for r in records if r.get("freshness_status") == "STALE"]
        fresh = [r for r in records if r.get("freshness_status") == "FRESH"]
        assert len(records) == 3
        assert len(fresh) == 1
        assert len(stale) == 0

    def test_verify_chain_logic(self, trail_with_data):
        trail = get_trail()
        verdict = trail.verify_chain()
        assert verdict.intact
        assert verdict.total_records == 3

    def test_summary_logic(self, trail_with_data):
        trail = get_trail()
        s = trail.summary()
        assert s["total"] == 3
        assert "VALID" in s["provenance"] or "MISSING" in s["provenance"]

    def test_violations_logic(self, trail_with_data):
        trail = get_trail()
        missing = trail.query(provenance_status="MISSING")
        assert len(missing) == 2

    def test_provenance_check_logic(self, trail_with_data):
        trail = get_trail()
        records = trail.query(limit=10)
        valid = [r for r in records if r.get("provenance_status") == "VALID"]
        missing = [r for r in records if r.get("provenance_status") == "MISSING"]
        assert len(valid) == 1
        assert len(missing) == 2

    def test_empty_trail(self, trail_empty):
        trail = get_trail()
        assert trail.summary()["total"] == 0
        assert trail.verify_chain().intact

    @pytest.mark.skipif(not _has_fastmcp, reason="fastmcp not installed")
    def test_empty_tool_responses(self, trail_empty):
        server = create_server()

        assert _call_tool(server, "list_violations")["total_violations"] == 0
        assert _call_tool(server, "get_summary")["recommendation"] == (
            "No records in the audit trail."
        )
        assert _call_tool(server, "check_freshness") == {
            "total_checked": 0,
            "fresh": 0,
            "stale": 0,
            "unknown": 0,
            "recommendation": "All context is fresh.",
        }
        assert _call_tool(server, "check_provenance") == {
            "total_checked": 0,
            "valid": 0,
            "missing": 0,
            "incomplete": 0,
            "recommendation": "All entries have valid provenance.",
        }

    @pytest.mark.skipif(not _has_fastmcp, reason="fastmcp not installed")
    def test_all_valid_tool_responses(self, trail_all_valid):
        server = create_server()

        assert _call_tool(server, "list_violations")["total_violations"] == 0
        summary = _call_tool(server, "get_summary")
        assert summary["provenance_valid_pct"] == 100
        assert summary["freshness_fresh_pct"] == 100
        assert _call_tool(server, "check_freshness")["stale"] == 0
        assert _call_tool(server, "check_provenance") == {
            "total_checked": 2,
            "valid": 2,
            "missing": 0,
            "incomplete": 0,
            "recommendation": "All entries have valid provenance.",
        }

    @pytest.mark.skipif(not _has_fastmcp, reason="fastmcp not installed")
    def test_all_violation_tool_responses(self, trail_all_violations):
        server = create_server()

        violations = _call_tool(server, "list_violations")
        assert violations["total_violations"] == 2
        assert "2 violations" in violations["recommendation"]
        summary = _call_tool(server, "get_summary")
        assert summary["provenance_valid_pct"] == 0
        freshness = _call_tool(server, "check_freshness")
        assert freshness["stale"] == 1
        assert freshness["unknown"] == 1
        provenance = _call_tool(server, "check_provenance")
        assert provenance["missing"] == 1
        assert provenance["incomplete"] == 1


class TestMCPCLI:
    @pytest.mark.skipif(not _has_fastmcp, reason="fastmcp not installed")
    def test_mcp_serve_with_fastmcp(self, monkeypatch, tmp_path):
        import fastmcp
        from click.testing import CliRunner

        from provena.cli.main import cli

        # Prevent FastMCP from taking over stdio streams during CLI testing
        monkeypatch.setattr(fastmcp.FastMCP, "run", lambda self, transport=None: None)

        # serve refuses to create a missing SQLite file, so the path must exist.
        db_path = tmp_path / "audit.db"
        db_path.write_bytes(b"")

        runner = CliRunner()
        result = runner.invoke(cli, ["--db", str(db_path), "mcp", "serve"])
        assert result.exit_code == 0, result.output

    def test_mcp_help(self):
        from click.testing import CliRunner

        from provena.cli.main import cli

        runner = CliRunner()
        result = runner.invoke(cli, ["mcp", "--help"])
        assert result.exit_code == 0
        assert "serve" in result.output


class TestMCPResources:
    """Test all MCP resource endpoints (health, summary, chain status)."""

    @staticmethod
    def _read_resource_json(server, uri: str):
        import asyncio
        import json

        async def read_res(uri: str):
            res = await server.read_resource(uri)

            if hasattr(res, "contents"):
                res = res.contents

            if isinstance(res, list):
                if not res:
                    return {}
                item = res[0]
                content = getattr(item, "content", item)
            elif hasattr(res, "content"):
                content = res.content
            else:
                content = res

            if isinstance(content, (bytes, bytearray)):
                content = content.decode("utf-8")

            if isinstance(content, str):
                return json.loads(content)
            return content

        return asyncio.run(read_res(uri))

    @pytest.mark.skipif(not _has_fastmcp, reason="fastmcp not installed")
    def test_mcp_server_resources(self, trail_with_data):
        server = create_server()

        # 1. Verify provena://health
        health_data = self._read_resource_json(server, "provena://health")
        assert health_data["healthy"] is True

        # 2. Verify provena://summary (Populated Trail)
        summary_data = self._read_resource_json(server, "provena://summary")
        assert summary_data["total"] == 3

        # 3. Verify provena://chain/status (Intact)
        chain_data = self._read_resource_json(server, "provena://chain/status")
        assert chain_data["intact"] is True
        assert chain_data["total_records"] == 3

    @pytest.mark.skipif(not _has_fastmcp, reason="fastmcp not installed")
    def test_mcp_resources_empty_trail(self, trail_empty):
        server = create_server()

        # Summary with empty trail
        summary_data = self._read_resource_json(server, "provena://summary")
        assert summary_data["total"] == 0

        # Chain status with empty trail
        chain_data = self._read_resource_json(server, "provena://chain/status")
        assert chain_data["intact"] is True
        assert chain_data["total_records"] == 0
