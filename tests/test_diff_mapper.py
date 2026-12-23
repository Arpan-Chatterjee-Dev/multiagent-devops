"""Diff mapper: which new-file lines of a patch can take an inline comment."""

from shipyard.agents.pr_review import split_diff_into_chunks


def test_diff_chunks_map_to_new_file_line_numbers():
    patch = "@@ -3,2 +3,3 @@\n context\n-old\n+new\n+newer"
    chunks, _ = split_diff_into_chunks("a.py", patch)
    assert chunks[0]["added_lines"] == {4, 5}
