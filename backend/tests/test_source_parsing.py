import asyncio
from pathlib import Path

import pytest

from app.integrations.git import SnapshotError
from app.integrations.github import RepositoryName
from app.modules.indexing import parsing
from app.modules.indexing.languages import SourceLanguage, detect_language
from app.modules.indexing.parsing import Declaration, parse_source
from app.modules.indexing.scan import ManifestFile, scan_snapshot
from tests.test_git_snapshots import LocalGit, git_command

SAMPLES = [
    (".py .pyi", SourceLanguage.PYTHON, b"def sample(): pass\n"),
    (
        ".js .jsx .mjs .cjs",
        SourceLanguage.JAVASCRIPT,
        b"function sample() { return <div />; }\n",
    ),
    (
        ".ts .mts .cts",
        SourceLanguage.TYPESCRIPT,
        b"function sample(): number { return 1; }\n",
    ),
    (
        ".tsx",
        SourceLanguage.TSX,
        b"function sample(): JSX.Element { return <div />; }\n",
    ),
    (".java", SourceLanguage.JAVA, b"class sample {}\n"),
    (".cs", SourceLanguage.C_SHARP, b"class sample {}\n"),
    (".c .h", SourceLanguage.C, b"int sample(void) { return 1; }\n"),
    (
        ".cc .cpp .cxx .hh .hpp .hxx",
        SourceLanguage.CPP,
        b"template<class T> T sample(T x) { return x; }\n",
    ),
    (".go", SourceLanguage.GO, b"package example\nfunc sample() {}\n"),
]


@pytest.mark.parametrize(
    ("suffix", "language", "source"),
    [
        (suffix, language, source)
        for suffixes, language, source in SAMPLES
        for suffix in suffixes.split()
    ],
)
def test_supported_suffix_uses_the_expected_grammar(
    suffix: str, language: SourceLanguage, source: bytes
) -> None:
    assert detect_language(f"nested/file{suffix}") == language
    assert detect_language(f"nested/File{suffix.upper()}") == language
    if suffix == ".h":
        assert parse_source(
            language, b"template<class T> T sample(T x) { return x; }"
        ).needs_text_fallback
    parsed = parse_source(language, source)
    assert not parsed.needs_text_fallback
    assert [declaration.name for declaration in parsed.declarations] == ["sample"]


@pytest.mark.parametrize(
    ("language", "source", "expected"),
    [
        (
            SourceLanguage.PYTHON,
            "# café\nimport os\n\n@decorate\nclass Box:\n    @staticmethod\n    def read():\n        def nested(): pass\n        return nested\n".encode(),
            [
                ("Box", "type", "@decorate", "return nested"),
                ("read", "method", "@staticmethod", "return nested"),
                ("nested", "function", "def nested", "pass"),
            ],
        ),
        (
            SourceLanguage.JAVASCRIPT,
            b"// module\nexport const render = () => <main/>;\nclass Box { read() { return render(); } }\n",
            [
                ("render", "function", "export const", ";"),
                ("Box", "type", "class Box", "}"),
                ("read", "method", "read()", "}"),
            ],
        ),
        (
            SourceLanguage.TYPESCRIPT,
            b"export interface Box { read(): number; }\ntype Size = number;\n",
            [
                ("Box", "type", "export interface", "}"),
                ("read", "method", "read()", "number"),
                ("Size", "type", "type Size", ";"),
            ],
        ),
        (
            SourceLanguage.JAVA,
            b"public class Box { Box() {} int read() { return 1; } }\n",
            [
                ("Box", "type", "public class", "}"),
                ("Box", "method", "Box()", "}"),
                ("read", "method", "int read", "}"),
            ],
        ),
        (
            SourceLanguage.C_SHARP,
            b"namespace Example; public class Box { public void Read() { void Local() {} } }",
            [
                ("Box", "type", "public class", "}"),
                ("Read", "method", "public void", "}"),
                ("Local", "function", "void Local", "}"),
            ],
        ),
        (
            SourceLanguage.C,
            b"typedef struct { int value; } Box;\nint *read(void) { return 0; }\nint (*pointer)(void);\n",
            [
                ("Box", "type", "typedef struct", ";"),
                ("read", "function", "int *read", "}"),
            ],
        ),
        (
            SourceLanguage.CPP,
            b"template<class T> class Box { public: void read() {} };\n",
            [
                ("Box", "type", "template<class", "};"),
                ("read", "method", "void read", "}"),
            ],
        ),
        (
            SourceLanguage.GO,
            b"package x\ntype Box struct {}\nfunc (b Box) Read() {}\n",
            [("Box", "type", "type Box", "}"), ("Read", "method", "func (b Box)", "}")],
        ),
    ],
)
def test_declarations_preserve_original_ranges_and_nested_symbols(
    language: SourceLanguage, source: bytes, expected: list[tuple[str, str, str, str]]
) -> None:
    result = parse_source(language, source)
    assert not result.needs_text_fallback
    assert [declaration.start_byte for declaration in result.declarations] == sorted(
        declaration.start_byte for declaration in result.declarations
    )
    assert len(result.declarations) == len(expected)
    for declaration, (name, kind, starts, ends) in zip(
        result.declarations, expected, strict=True
    ):
        assert (declaration.name, declaration.kind) == (name, kind)
        assert declaration.start_byte == source.index(starts.encode())
        text = source[declaration.start_byte : declaration.end_byte].decode()
        assert text.endswith(ends)
    if language == SourceLanguage.PYTHON:
        assert result.declarations[0] == Declaration(
            len("# café\nimport os\n\n".encode()),
            len(source.rstrip()),
            "Box",
            "type",
        )


@pytest.mark.parametrize(
    ("language", "source"),
    [
        (SourceLanguage.PYTHON, b"def valid(): pass\nvalue =\n"),
        (SourceLanguage.JAVA, b"class Box { void valid() {}"),
    ],
)
def test_one_syntax_error_discards_symbols_for_the_whole_file(
    language: SourceLanguage, source: bytes
) -> None:
    result = parse_source(language, source)
    assert result.language == language
    assert result.needs_text_fallback
    assert result.declarations == ()


@pytest.mark.parametrize("source", [b"", b"   \r\n", b"# comment\nimport os\nx = 1\n"])
def test_valid_symbol_free_source_needs_no_fallback(source: bytes) -> None:
    result = parse_source(SourceLanguage.PYTHON, source)
    assert not result.needs_text_fallback
    assert result.declarations == ()


def test_unexpected_parser_error_is_sanitized(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing_grammar(_language: SourceLanguage) -> None:
        raise ImportError("unexpected grammar output")

    monkeypatch.setattr(parsing, "_grammar", missing_grammar)
    with pytest.raises(SnapshotError, match=r"^Could not parse source file$"):
        parse_source(SourceLanguage.C, b"int source;\n")


def test_mixed_snapshot_uses_only_validated_blobs(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    git_command(source, "init", "-b", "main")
    expected = {}
    for suffixes, language, content in SAMPLES:
        filename = f"source{suffixes.split()[0]}"
        (source / filename).write_bytes(content)
        expected[filename] = language, content
    (source / "broken.py").write_bytes(b"def valid(): pass\nvalue =\n")
    expected["broken.py"] = SourceLanguage.PYTHON, b"def valid(): pass\nvalue =\n"
    (source / "empty.py").touch()
    expected["empty.py"] = SourceLanguage.PYTHON, b""
    (source / "binary.py").write_bytes(b"\x00")
    (source / "generated.py").write_bytes(b"# Code generated. Do not edit.\n")
    (source / "invalid_utf8.py").write_bytes(b"\xff")
    (source / "notes.txt").write_text("not source")
    git_command(source, "add", ".")
    git_command(source, "commit", "-m", "Mixed snapshot")
    sha = git_command(source, "rev-parse", "HEAD")

    async def check() -> None:
        clone = tmp_path / "clone"
        git = LocalGit(source)
        await git.acquire(RepositoryName("Owner", "Example"), "main", clone)
        seen = []

        async def visit(file: ManifestFile, blob: bytes) -> None:
            language = detect_language(file.path)
            assert (language, blob) == expected[file.path]
            assert language is not None
            result = await asyncio.to_thread(parse_source, language, blob)
            assert result.needs_text_fallback == (file.path == "broken.py")
            assert bool(result.declarations) == (
                file.path not in {"broken.py", "empty.py"}
            )
            seen.append(file.path)

        manifest = await scan_snapshot(git, clone, sha, visit_source=visit)
        assert manifest.tracked_count == len(expected) + 4
        assert seen == [file.path for file in manifest.files] == sorted(expected)
        assert {entry.name for entry in clone.iterdir()} == {".git"}

    asyncio.run(check())
