"""Rank matches in a filtered set of records without choosing one for the user."""

from collections.abc import Callable, Iterable
from difflib import get_close_matches
from typing import TypeVar

T = TypeVar("T")


def ranked_search(
    records: Iterable[T], text: str, values: Callable[[T], Iterable[str | None]],
) -> tuple[list[T], bool]:
    """Return matches and whether they are spelling suggestions rather than literal results."""
    query = " ".join(text.casefold().split())
    if not query:
        return list(records), False
    terms = query.split()
    ranked: list[tuple[int, T]] = []
    searchable = []
    for record in records:
        fields = [value.casefold() for value in values(record) if value]
        haystack = " ".join(fields)
        if all(term in haystack for term in terms):
            rank = 0 if query in fields else 1 if any(field.startswith(query) for field in fields) else 2
            ranked.append((rank, record))
        searchable.append((record, haystack))
    if ranked:
        return [record for _, record in sorted(ranked, key=lambda pair: pair[0])], False

    vocabulary = {word for _, haystack in searchable for word in haystack.split()}
    alternatives = {
        term: get_close_matches(term, vocabulary, n=3, cutoff=0.75) if len(term) >= 3 else []
        for term in terms
    }
    for record, haystack in searchable:
        words = set(haystack.split())
        score = 0
        for term in terms:
            if term not in haystack:
                match = next((i for i, word in enumerate(alternatives[term], 1) if word in words), None)
                if match is None:
                    break
                score += match
        else:
            ranked.append((score, record))
    return [record for _, record in sorted(ranked, key=lambda pair: pair[0])], bool(ranked)
