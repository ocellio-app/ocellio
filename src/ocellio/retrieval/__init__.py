# src/ocellio/retrieval/__init__.py
"""Public retrieval API.

Usage from MCP layer (S2-D):
    from ocellio.retrieval import search, retrieve, SearchHit, RetrieveResult
"""
from ocellio.retrieval.rrf import SearchHit
from ocellio.retrieval.search import search, retrieve, RetrieveResult

__all__ = ["SearchHit", "search", "retrieve", "RetrieveResult"]
