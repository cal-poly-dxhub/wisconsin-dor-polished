"""Unit tests for NeptuneClient (mocked boto3)."""

from unittest.mock import MagicMock, patch


def test_query_returns_results():
    with patch("graph.neptune_client.boto3") as mock_boto3:
        mock_neptune = MagicMock()
        mock_boto3.client.return_value = mock_neptune
        mock_neptune.execute_query.return_value = {"results": [{"id": "doc-1", "title": "Test"}]}

        from graph.neptune_client import NeptuneClient

        client = NeptuneClient(graph_id="test-graph")
        results = client.query("MATCH (n) RETURN n.id AS id, n.title AS title")

        assert len(results) == 1
        assert results[0]["id"] == "doc-1"
        mock_neptune.execute_query.assert_called_once()


def test_get_document_returns_none_when_not_found():
    with patch("graph.neptune_client.boto3") as mock_boto3:
        mock_neptune = MagicMock()
        mock_boto3.client.return_value = mock_neptune
        mock_neptune.execute_query.return_value = {"results": []}

        from graph.neptune_client import NeptuneClient

        client = NeptuneClient(graph_id="test-graph")
        result = client.get_document("nonexistent")

        assert result is None


def test_vector_search_passes_embedding():
    with patch("graph.neptune_client.boto3") as mock_boto3:
        mock_neptune = MagicMock()
        mock_boto3.client.return_value = mock_neptune
        mock_neptune.execute_query.return_value = {
            "results": [{"chunk_id": "c1", "text": "test", "score": 0.95}]
        }

        from graph.neptune_client import NeptuneClient

        client = NeptuneClient(graph_id="test-graph")
        results = client.vector_search([0.1] * 1024, top_k=5)

        assert len(results) == 1
        assert results[0]["score"] == 0.95


def test_get_neighbors_unfiltered_excludes_extracted_from():
    """When edge_types is None, the Cypher must exclude EXTRACTED_FROM edges
    and include a LIMIT clause."""
    with patch("graph.neptune_client.boto3") as mock_boto3:
        mock_neptune = MagicMock()
        mock_boto3.client.return_value = mock_neptune
        mock_neptune.execute_query.return_value = {"results": []}

        from graph.neptune_client import NeptuneClient

        client = NeptuneClient(graph_id="test-graph")
        client.get_neighbors("doc-1")

        query_arg = mock_neptune.execute_query.call_args.kwargs.get(
            "queryString"
        ) or mock_neptune.execute_query.call_args[1].get("queryString")
        if query_arg is None:
            query_arg = (
                mock_neptune.execute_query.call_args[0][0]
                if mock_neptune.execute_query.call_args[0]
                else ""
            )
        # Check the WHERE clause and LIMIT are present
        assert "EXTRACTED_FROM" in query_arg
        assert "LIMIT" in query_arg


def test_get_neighbors_with_edge_types_no_extracted_from_clause():
    """When edge_types is provided, no EXTRACTED_FROM WHERE clause is needed
    (the type filter already excludes it), but LIMIT should still be present."""
    with patch("graph.neptune_client.boto3") as mock_boto3:
        mock_neptune = MagicMock()
        mock_boto3.client.return_value = mock_neptune
        mock_neptune.execute_query.return_value = {"results": []}

        from graph.neptune_client import NeptuneClient

        client = NeptuneClient(graph_id="test-graph")
        client.get_neighbors("doc-1", edge_types=["CITES", "PART_OF"])

        query_arg = mock_neptune.execute_query.call_args.kwargs.get(
            "queryString"
        ) or mock_neptune.execute_query.call_args[1].get("queryString")
        if query_arg is None:
            query_arg = (
                mock_neptune.execute_query.call_args[0][0]
                if mock_neptune.execute_query.call_args[0]
                else ""
            )
        # type filter should include the specified types
        assert "CITES|PART_OF" in query_arg
        # No WHERE exclusion needed — type filter handles it
        assert "WHERE type(r) <> 'EXTRACTED_FROM'" not in query_arg
        # LIMIT should still be present
        assert "LIMIT" in query_arg


def test_get_neighbors_rejects_cypher_injection_in_edge_types():
    """edge_types values that are not in the fixed allowlist must be dropped
    so attacker-controlled Cypher fragments never reach the relationship
    pattern. This covers the finding's exact payload."""
    with patch("graph.neptune_client.boto3") as mock_boto3:
        mock_neptune = MagicMock()
        mock_boto3.client.return_value = mock_neptune
        mock_neptune.execute_query.return_value = {"results": []}

        from graph.neptune_client import NeptuneClient

        client = NeptuneClient(graph_id="test-graph")
        malicious = (
            "CITES]-(n) MATCH (a),(b),(x) "
            "WITH DISTINCT d, r, n MATCH (d)-[r:CITES"
        )
        client.get_neighbors("doc-1", edge_types=[malicious])

        query_arg = mock_neptune.execute_query.call_args.kwargs.get("queryString", "")
        # Injected clauses must not appear in the composed Cypher.
        assert "MATCH (a),(b),(x)" not in query_arg
        assert "]-(n)" not in query_arg.replace("(d {id: $id})-[r]-(n)", "").replace(
            "(d {id: $id})<-[r]-(n)", ""
        ).replace("(d {id: $id})-[r]->(n)", "")
        # With no allowlisted type left, the query falls back to the
        # unfiltered path, which excludes EXTRACTED_FROM.
        assert "EXTRACTED_FROM" in query_arg


def test_get_neighbors_filters_unknown_types_but_keeps_allowed():
    """A mixed list keeps allowlisted types and drops unknown ones."""
    with patch("graph.neptune_client.boto3") as mock_boto3:
        mock_neptune = MagicMock()
        mock_boto3.client.return_value = mock_neptune
        mock_neptune.execute_query.return_value = {"results": []}

        from graph.neptune_client import NeptuneClient

        client = NeptuneClient(graph_id="test-graph")
        client.get_neighbors(
            "doc-1",
            edge_types=["CITES", "NOT_A_TYPE", "PART_OF"],
        )

        query_arg = mock_neptune.execute_query.call_args.kwargs.get("queryString", "")
        # Allowlisted types still appear as before (same pipe-joined pattern).
        assert "CITES|PART_OF" in query_arg
        assert "NOT_A_TYPE" not in query_arg


def test_resolve_case_citations():
    """resolve_case_citations passes citations list as parameter."""
    with patch("graph.neptune_client.boto3") as mock_boto3:
        mock_neptune = MagicMock()
        mock_boto3.client.return_value = mock_neptune
        mock_neptune.execute_query.return_value = {
            "results": [
                {"id": "case-law-45-wis-2d-683", "title": "Markarian", "citation": "45 Wis. 2d 683"}
            ]
        }

        from graph.neptune_client import NeptuneClient

        client = NeptuneClient(graph_id="test-graph")
        results = client.resolve_case_citations(["45 Wis. 2d 683", "173 N.W.2d 627"])

        assert len(results) == 1
        assert results[0]["id"] == "case-law-45-wis-2d-683"
        call_kwargs = mock_neptune.execute_query.call_args.kwargs or {}
        params = call_kwargs.get("parameters", {})
        assert params.get("citations") == ["45 Wis. 2d 683", "173 N.W.2d 627"]


_CASE_INDEX_ROWS = [
    {
        "id": "case-law-45-wis-2d-683",
        "title": "State ex rel Markarian v. City of Cudahy, 45 Wis. 2d 683",
        "citation": "45 Wis. 2d 683",
        "labels": ["CaseLaw"],
    },
    {
        "id": "case-law-2018-wi-4",
        "title": "2018 WI 4",
        "citation": "2018 WI 4",
        "labels": ["CaseLaw"],
    },
]


def _route_case_queries(scoped_ids: list[str]):
    """execute_query side_effect: serve the index scan and the statute-scope query."""

    def _side_effect(**kwargs):
        q = kwargs.get("queryString", "")
        if "MATCH (n:CaseLaw) RETURN" in q:
            return {"results": _CASE_INDEX_ROWS}
        if "-[:CITES]-(n:CaseLaw)" in q:
            return {"results": [{"id": i} for i in scoped_ids]}
        return {"results": []}

    return _side_effect


def test_find_case_law_matches_in_lambda_against_cached_index():
    """find_case_law fetches the CaseLaw index once per container and matches locally."""
    import case_law

    case_law.reset_case_law_index_cache()
    with patch("graph.neptune_client.boto3") as mock_boto3:
        mock_neptune = MagicMock()
        mock_boto3.client.return_value = mock_neptune
        mock_neptune.execute_query.side_effect = _route_case_queries([])

        from graph.neptune_client import NeptuneClient

        client = NeptuneClient(graph_id="test-graph")
        hits = client.find_case_law("Markarian v City of Cudahy")
        assert [h["id"] for h in hits] == ["case-law-45-wis-2d-683"]
        assert hits[0]["match_kind"] == "name"

        # Neutral cite with a strict boundary: no prefix hit on 2018-wi-4.
        assert client.find_case_law("2018 WI 45") == []
        assert [h["id"] for h in client.find_case_law("2018 WI 4")] == ["case-law-2018-wi-4"]

        # Only ONE index scan for all three lookups.
        scans = [
            c
            for c in mock_neptune.execute_query.call_args_list
            if "MATCH (n:CaseLaw) RETURN" in c.kwargs.get("queryString", "")
        ]
        assert len(scans) == 1
        assert "parameters" not in scans[0].kwargs
    case_law.reset_case_law_index_cache()


def test_find_case_law_with_statute_scope():
    """statute_id restricts hits to cases the statute CITES, falling back to unscoped."""
    import case_law

    case_law.reset_case_law_index_cache()
    with patch("graph.neptune_client.boto3") as mock_boto3:
        mock_neptune = MagicMock()
        mock_boto3.client.return_value = mock_neptune
        mock_neptune.execute_query.side_effect = _route_case_queries(["case-law-2018-wi-4"])

        from graph.neptune_client import NeptuneClient

        client = NeptuneClient(graph_id="test-graph")
        # Markarian is not in the statute's CITES set -> unscoped fallback still finds it.
        hits = client.find_case_law("Markarian", statute_id="WIS-STAT-70.32")
        assert [h["id"] for h in hits] == ["case-law-45-wis-2d-683"]

        scope_calls = [
            c
            for c in mock_neptune.execute_query.call_args_list
            if "-[:CITES]-(n:CaseLaw)" in c.kwargs.get("queryString", "")
        ]
        assert len(scope_calls) == 1
        assert scope_calls[0].kwargs["parameters"] == {"ids": ["WIS-STAT-70.32"]}
    case_law.reset_case_law_index_cache()


def test_case_chunks_for_statutes_uses_one_incoming_cites_batch():
    with patch("graph.neptune_client.boto3") as mock_boto3:
        mock_neptune = MagicMock()
        mock_boto3.client.return_value = mock_neptune
        mock_neptune.execute_query.return_value = {"results": []}

        from graph.neptune_client import NeptuneClient

        client = NeptuneClient(graph_id="test-graph")
        client.get_case_chunks_for_statutes_with_embeddings(
            ["WIS-STAT-70.47", "WIS-STAT-70.32", "WIS-STAT-70.32"], limit=200
        )

        kwargs = mock_neptune.execute_query.call_args.kwargs
        query = kwargs["queryString"]
        parameters = kwargs["parameters"]
        assert "UNWIND $statute_ids AS sid" in query
        assert "<-[:CITES]-(c:Chunk)" in query
        assert "LIMIT 200" in query
        assert query.count("neptune.algo.vectors.get") == 1
        assert parameters["statute_ids"] == ["WIS-STAT-70.32", "WIS-STAT-70.47"]


def test_normalize_heading_folds_typography_and_whitespace():
    """_normalize_heading maps curly quotes/dashes to ASCII and collapses
    tabs, thin spaces, and repeats to single spaces."""
    from graph.neptune_client import _normalize_heading

    stored = "70.27 Assessor’s plat.  (1) WHO MAY ORDER.  Whenever"
    typed = "70.27 Assessor's plat. (1) WHO MAY ORDER. Whenever"
    assert _normalize_heading(stored) == _normalize_heading(typed)

    # en dash, curly double quotes, tab, and thin space all fold to ASCII/space.
    assert _normalize_heading("opening_holding ¶1–¶2") == "opening_holding ¶1-¶2"
    assert _normalize_heading("73.10 (1) “department”") == '73.10 (1) "department"'
    assert _normalize_heading("D.\t The meander line") == "D. The meander line"
    assert _normalize_heading("II. Tech /Appraiser") == "II. Tech /Appraiser"
    assert _normalize_heading("") == ""


def _mock_client_returning(*result_batches):
    """Build a NeptuneClient whose execute_query returns each batch in turn."""
    from graph.neptune_client import NeptuneClient

    client = NeptuneClient(graph_id="test-graph")
    client.client = MagicMock()
    client.client.execute_query.side_effect = [{"results": batch} for batch in result_batches]
    return client


def test_get_section_chunks_falls_back_on_curly_apostrophe():
    """A straight-apostrophe heading misses exact match, then resolves to the
    stored curly-apostrophe heading via list_sections and re-queries."""
    with patch("graph.neptune_client.boto3"):
        stored = "70.27 Assessor’s plat.  (1) WHO MAY ORDER.  Whenever"
        client = _mock_client_returning(
            [],  # exact match on the straight-apostrophe input misses
            [{"heading": stored, "chunk_count": 6}],  # list_document_sections
            [{"chunk_id": "statutes-70_c1", "heading": stored}],  # re-query on resolved
        )

        results = client.get_section_chunks(
            "statutes-70", "70.27 Assessor's plat. (1) WHO MAY ORDER. Whenever"
        )

        assert len(results) == 1
        assert results[0]["chunk_id"] == "statutes-70_c1"
        # Third call re-queried with the exact stored heading.
        third_params = client.client.execute_query.call_args_list[2].kwargs["parameters"]
        assert third_params["heading"] == stored


def test_get_section_chunks_no_fallback_query_on_exact_hit():
    """When the exact heading matches, no list_sections/resolve query fires."""
    with patch("graph.neptune_client.boto3"):
        client = _mock_client_returning(
            [{"chunk_id": "statutes-70_c1", "heading": "70.11 Property exempted"}],
        )

        results = client.get_section_chunks("statutes-70", "70.11 Property exempted")

        assert len(results) == 1
        assert client.client.execute_query.call_count == 1  # no fallback


def test_get_section_chunks_returns_empty_when_unresolvable():
    """A heading that matches nothing (even normalized) yields empty, not a loop."""
    with patch("graph.neptune_client.boto3"):
        client = _mock_client_returning(
            [],  # exact miss
            [{"heading": "70.11 Property exempted", "chunk_count": 28}],  # list_sections, no match
        )

        results = client.get_section_chunks("statutes-70", "99.99 Nonexistent section")

        assert results == []
        assert client.client.execute_query.call_count == 2  # exact + list, no re-query


def test_neighbor_case_summaries_filters_multi_chunk_cases_to_summary():
    with patch("graph.neptune_client.boto3") as mock_boto3:
        mock_neptune = MagicMock()
        mock_boto3.client.return_value = mock_neptune
        mock_neptune.execute_query.return_value = {"results": []}

        from graph.neptune_client import NeptuneClient

        client = NeptuneClient(graph_id="test-graph")
        client.get_neighbor_case_summaries_with_embeddings("WIS-STAT-70.32")

        query = mock_neptune.execute_query.call_args.kwargs["queryString"]
        assert "c.content_role = 'summary_holding'" in query
        assert "c.heading IN ['Holding', 'Holding summary']" in query
