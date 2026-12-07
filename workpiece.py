"""Small paper-library workpiece used by the delivery workflow."""

PAPERS = [
    {"id": "attention", "title": "Attention Is All You Need", "authors": "Vaswani et al."},
    {"id": "flash", "title": "FlashAttention", "authors": "Dao et al."},
    {"id": "mamba", "title": "Mamba", "authors": "Gu and Dao"},
    {"id": "flash2", "title": "FlashAttention-2", "authors": "Dao"},
]


def search(papers, query):
    """Return title/author substring matches, preserving input order."""
    needle = query.strip().casefold()
    return [paper for paper in papers if needle in (paper["title"] + " " + paper["authors"]).casefold()]


def describe(papers):
    """Describe the count of the supplied, already-filtered rows."""
    return f"{len(papers)} paper" + ("" if len(papers) == 1 else "s")
