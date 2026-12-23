"""Secret scanner for diffs: finds rows containing credentials so they can be hidden from the model."""

from shipyard.policy import SECRET


def rows_with_secrets(rows: list[tuple[str, int | None, str]]) -> set[int]:
    """Return the indexes of diff rows touched by a secret. Rows are (kind, line number, text)."""
    # Scan the whole patch at once because private keys span several lines.
    text = "\n".join(row[2] for row in rows)
    unsafe_rows: set[int] = set()
    for match in SECRET.finditer(text):
        first = text.count("\n", 0, match.start())
        unsafe_rows.update(range(first, first + text.count("\n", match.start(), match.end()) + 1))
    return unsafe_rows
