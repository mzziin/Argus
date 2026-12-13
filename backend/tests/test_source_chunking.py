from pathlib import Path
from uuid import UUID

import pytest
from tokenizers import Tokenizer

from app.integrations.git import SnapshotError
from app.modules.indexing import tokenizer
from app.modules.indexing.chunking import SourceChunk, chunk_source
from app.modules.indexing.languages import SourceLanguage
from app.modules.indexing.parsing import parse_source
from app.modules.indexing.tokenizer import TOKEN_LIMIT, count_source_tokens

BRANCH = UUID("91c653bf-2b2f-4468-9c89-a824f96c66d3")
SHA = "12" * 20


def chunks_for(
    source: bytes, language: SourceLanguage, path: str = "répertoire/source"
) -> list[SourceChunk]:
    parsed = parse_source(language, source)
    chunks = list(chunk_source(BRANCH, SHA, path, source, parsed))
    assert chunks == list(chunk_source(BRANCH, SHA, path, source, parsed))
    previous = 0
    for chunk in chunks:
        assert (chunk.branch_id, chunk.sha, chunk.path, chunk.language) == (
            BRANCH,
            SHA,
            path,
            language,
        )
        assert previous <= chunk.start_byte < chunk.end_byte <= len(source)
        assert not source[previous : chunk.start_byte].decode().strip()
        assert chunk.text.encode() == source[chunk.start_byte : chunk.end_byte]
        assert chunk.start_line == 1 + source[: chunk.start_byte].count(b"\n")
        assert chunk.end_line == 1 + source[: chunk.end_byte - 1].count(b"\n")
        assert count_source_tokens(chunk.text) <= TOKEN_LIMIT
        previous = chunk.end_byte
    assert not source[previous:].decode().strip()
    return chunks


@pytest.mark.parametrize(("word_count", "expected_tokens"), [(510, 512), (511, 513)])
def test_actual_token_limit_includes_special_tokens(
    word_count: int, expected_tokens: int
) -> None:
    text = " ".join(["x"] * word_count)
    upstream = Tokenizer.from_file(str(tokenizer._ASSET))
    assert len(upstream.encode(text, add_special_tokens=False)) == word_count
    assert count_source_tokens(text) == expected_tokens
    path = "directory/" + "long-name-" * 512 + "source.py"
    chunks = chunks_for(text.encode(), SourceLanguage.PYTHON, path)
    if expected_tokens == TOKEN_LIMIT:
        assert len(chunks) == 1
        assert chunks[0].text == text
    else:
        assert len(chunks) == 2


def test_fitting_declaration_preserves_nested_code_and_outside_text() -> None:
    source = (
        b"# module comment\nimport os\n\n"
        b"class Container:\n    def read(self):\n        return os.name\n\n"
        b"# trailing comment\nprint('done')\n"
    )
    chunks = chunks_for(source, SourceLanguage.PYTHON)
    assert [chunk.symbol_name for chunk in chunks] == [None, "Container", None]
    assert chunks[0].text.startswith("# module comment\nimport os")
    assert chunks[1].symbol_kind == "type"
    assert (
        chunks[1].text
        == "class Container:\n    def read(self):\n        return os.name"
    )
    assert chunks[2].text.endswith("# trailing comment\nprint('done')\n")


def test_oversized_class_keeps_child_declarations_and_most_specific_symbols() -> None:
    source = (
        b"class Container:\r\n"
        b"    def read(self):\r\n"
        + b"        value = read_value()\r\n"
        * 250
        + b"        return value\r\n"
        b"    def write(self):\r\n"
        b"        return 1\r\n"
    )
    chunks = chunks_for(source, SourceLanguage.PYTHON)
    outer, *rest = chunks
    assert outer.symbol_name == "Container"
    assert outer.text.startswith("class Container:\r\n")
    *read, write = rest
    assert len(read) > 1
    assert all(
        chunk.symbol_name == "read" and chunk.symbol_kind == "method" for chunk in read
    )
    assert all(chunk.text.endswith("read_value()") for chunk in read[:-1])
    assert write.symbol_name == "write"
    assert write.text == "def write(self):\r\n        return 1"


def test_oversized_single_line_declaration_prefers_statement_ends() -> None:
    source = b"function run() { " + b"record(1); " * 420 + b"}"
    chunks = chunks_for(source, SourceLanguage.JAVASCRIPT)
    assert len(chunks) > 2
    assert all(chunk.symbol_name == "run" for chunk in chunks)
    assert all(chunk.text.endswith("record(1);") for chunk in chunks[:-1])
    assert all(chunk.start_line == chunk.end_line == 1 for chunk in chunks)


def test_fallback_preserves_crlf_and_splits_long_lines_at_utf8_boundaries() -> None:
    long_line = "return ' café 🙂 λ 漢字" * 300
    source = (
        "def valid(): pass\r\nvalue = (\r\n" + long_line + "\r\n# tail\r\n"
    ).encode()
    parsed = parse_source(SourceLanguage.PYTHON, source)
    assert parsed.needs_text_fallback
    chunks = chunks_for(source, SourceLanguage.PYTHON)
    assert all(
        chunk.symbol_name is None and chunk.symbol_kind is None for chunk in chunks
    )
    third_line = [chunk for chunk in chunks if chunk.start_line == chunk.end_line == 3]
    assert len(third_line) >= 2
    assert third_line[0].start_byte < third_line[1].start_byte
    assert b"".join(chunk.text.encode() for chunk in chunks) == source


def test_valid_symbol_free_source_groups_consecutive_lines() -> None:
    source = b"import os\n# comment\n" + b"print(1)\n" * 230
    chunks = chunks_for(source, SourceLanguage.PYTHON)
    assert len(chunks) > 1
    assert all(chunk.symbol_name is None for chunk in chunks)
    assert all(chunk.text.endswith("\n") for chunk in chunks)
    assert chunks[0].text.startswith("import os\n# comment\n")


@pytest.mark.parametrize("source", [b"", b"\r\n \t", "\u2003\n".encode()])
def test_empty_and_whitespace_only_sources_emit_no_chunks(source: bytes) -> None:
    assert chunks_for(source, SourceLanguage.PYTHON) == []


@pytest.mark.parametrize("corrupt", [False, True])
def test_missing_or_changed_tokenizer_fails_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, corrupt: bool
) -> None:
    path = tmp_path / "tokenizer.json"
    if corrupt:
        path.write_text("{}")
    monkeypatch.setattr(tokenizer, "_ASSET", path)
    with pytest.raises(SnapshotError, match=r"^Could not tokenize source file$"):
        count_source_tokens("private source")
