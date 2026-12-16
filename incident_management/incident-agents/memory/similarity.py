"""Lexical relevance used by the in-memory store and the context ranker.

Stand-in for pgvector cosine distance in the POC. It is a retrieval signal only.
"""

import re

_TOKEN = re.compile(r"[a-z0-9_]{3,}")


def tokens(text: str) -> frozenset[str]:
    return frozenset(_TOKEN.findall(text.lower()))


def relevance_to(query_tokens: frozenset[str], text: str) -> float:
    """Fraction of pre-tokenized query tokens present in text, in [0, 1]."""
    if not query_tokens:
        return 0.0
    return len(query_tokens & tokens(text)) / len(query_tokens)


def relevance(query: str, text: str) -> float:
    """Fraction of query tokens present in text, in [0, 1]."""
    return relevance_to(tokens(query), text)
