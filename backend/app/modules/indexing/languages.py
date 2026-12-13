from enum import StrEnum
from pathlib import PurePosixPath


class SourceLanguage(StrEnum):
    PYTHON = "python"
    JAVASCRIPT = "javascript"
    TYPESCRIPT = "typescript"
    TSX = "tsx"
    JAVA = "java"
    C_SHARP = "csharp"
    C = "c"
    CPP = "cpp"
    GO = "go"


SOURCE_LANGUAGES = {
    ".py": SourceLanguage.PYTHON,
    ".pyi": SourceLanguage.PYTHON,
    ".js": SourceLanguage.JAVASCRIPT,
    ".jsx": SourceLanguage.JAVASCRIPT,
    ".mjs": SourceLanguage.JAVASCRIPT,
    ".cjs": SourceLanguage.JAVASCRIPT,
    ".ts": SourceLanguage.TYPESCRIPT,
    ".mts": SourceLanguage.TYPESCRIPT,
    ".cts": SourceLanguage.TYPESCRIPT,
    ".tsx": SourceLanguage.TSX,
    ".java": SourceLanguage.JAVA,
    ".cs": SourceLanguage.C_SHARP,
    ".c": SourceLanguage.C,
    ".h": SourceLanguage.C,
    ".cc": SourceLanguage.CPP,
    ".cpp": SourceLanguage.CPP,
    ".cxx": SourceLanguage.CPP,
    ".hh": SourceLanguage.CPP,
    ".hpp": SourceLanguage.CPP,
    ".hxx": SourceLanguage.CPP,
    ".go": SourceLanguage.GO,
}


def detect_language(path: str) -> SourceLanguage | None:
    return SOURCE_LANGUAGES.get(PurePosixPath(path).suffix.casefold())
