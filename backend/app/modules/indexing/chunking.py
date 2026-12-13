from array import array
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from re import finditer
from uuid import UUID

from tree_sitter import Node, Tree

from app.integrations.git import SnapshotError
from app.modules.indexing.languages import SourceLanguage
from app.modules.indexing.parsing import Declaration, ParsedSource, SymbolKind
from app.modules.indexing.tokenizer import TOKEN_LIMIT, count_source_tokens

ByteRange = tuple[int, int]
SplitRange = Callable[[bytes, int, int], Iterator[ByteRange]]


@dataclass(frozen=True)
class SourceChunk:
    branch_id: UUID
    sha: str
    path: str
    language: SourceLanguage
    symbol_name: str | None
    symbol_kind: SymbolKind | None
    text: str
    start_byte: int
    end_byte: int
    start_line: int
    end_line: int


def chunk_source(
    branch_id: UUID, sha: str, path: str, source: bytes, parsed: ParsedSource
) -> Iterator[SourceChunk]:
    """Yield exact UTF-8 source slices for one parsed file."""
    if not source or source.decode("utf-8").isspace():
        return
    lines = [0, *(match.end() for match in finditer(rb"\n", source))]
    for (start, end), declaration in _slices(source, parsed):
        text = source[start:end].decode("utf-8")
        if text.isspace():
            continue
        if count_source_tokens(text) > TOKEN_LIMIT:
            raise SnapshotError("Source chunk exceeds the token limit")
        yield SourceChunk(
            branch_id=branch_id,
            sha=sha,
            path=path,
            language=parsed.language,
            symbol_name=declaration.name if declaration else None,
            symbol_kind=declaration.kind if declaration else None,
            text=text,
            start_byte=start,
            end_byte=end,
            start_line=bisect_right(lines, start),
            end_line=bisect_right(lines, end - 1),
        )


def _slices(
    source: bytes, parsed: ParsedSource
) -> Iterator[tuple[ByteRange, Declaration | None]]:
    children = _nested_declarations(parsed.declarations)
    pending: list[tuple[int, int, Declaration | None, Sequence[int] | None]] = [
        (0, len(source), None, None)
    ]
    while pending:
        start, end, symbol, statement_ends = pending.pop()
        if statement_ends is not None:
            for part in _split_text(source, start, end, statement_ends):
                yield part, symbol
            continue
        if symbol is not None and _fits(source, start, end):
            yield (start, end), symbol
            continue

        statement_ends = _statement_ends(parsed.tree, symbol)
        subdivisions = []
        position = start
        for child in children.get(symbol, ()):
            if position < child.start_byte:
                subdivisions.append(
                    (position, child.start_byte, symbol, statement_ends)
                )
            subdivisions.append((child.start_byte, child.end_byte, child, None))
            position = child.end_byte
        if position < end:
            subdivisions.append((position, end, symbol, statement_ends))
        pending.extend(reversed(subdivisions))


def _nested_declarations(
    declarations: tuple[Declaration, ...],
) -> dict[Declaration | None, list[Declaration]]:
    children: dict[Declaration | None, list[Declaration]] = defaultdict(list)
    ancestors: list[Declaration] = []
    for declaration in declarations:
        while ancestors and declaration.start_byte >= ancestors[-1].end_byte:
            ancestors.pop()
        parent = ancestors[-1] if ancestors else None
        children[parent].append(declaration)
        ancestors.append(declaration)
    return children


def _statement_ends(tree: Tree | None, symbol: Declaration | None) -> Sequence[int]:
    if tree is None or symbol is None:
        return ()
    node: Node | None = tree.root_node.descendant_for_byte_range(
        symbol.start_byte, symbol.end_byte
    )
    while node is not None:
        body = node.child_by_field_name("body")
        if body is not None:
            return [child.end_byte for child in body.named_children]
        match node.type:
            case "decorated_definition":
                node = node.child_by_field_name("definition")
            case "export_statement":
                node = node.child_by_field_name("declaration")
            case "template_declaration" | "ambient_declaration":
                node = node.named_child(node.named_child_count - 1)
            case "lexical_declaration" | "variable_declaration":
                node = next(
                    (
                        child
                        for child in node.named_children
                        if child.type == "variable_declarator"
                    ),
                    None,
                )
            case "variable_declarator":
                node = node.child_by_field_name("value")
            case "type_definition" | "type_spec":
                node = node.child_by_field_name("type")
            case _:
                break
    return ()


def _split_text(
    source: bytes, start: int, end: int, statement_ends: Sequence[int]
) -> Iterator[ByteRange]:
    first = bisect_right(statement_ends, start)
    last = bisect_left(statement_ends, end)
    if first == last:
        yield from _split_lines(source, start, end)
        return
    yield from _pack(source, start, [*statement_ends[first:last], end], _split_lines)


def _split_lines(source: bytes, start: int, end: int) -> Iterator[ByteRange]:
    ends = [match.end() for match in finditer(rb"\n", source[start:end])]
    boundaries = [start + offset for offset in ends if start + offset < end]
    boundaries.append(end)
    yield from _pack(source, start, boundaries, _split_characters)


def _split_characters(source: bytes, start: int, end: int) -> Iterator[ByteRange]:
    boundaries = array(
        "I",
        (
            offset
            for offset in range(start + 1, end)
            if source[offset] & 0xC0 != 0x80
            and source[offset - 1 : offset + 1] != b"\r\n"
        ),
    )
    boundaries.append(end)
    yield from _pack(source, start, boundaries)


def _pack(
    source: bytes,
    start: int,
    ends: Sequence[int],
    split_oversized: SplitRange | None = None,
) -> Iterator[ByteRange]:
    first = previous_count = 0
    while first < len(ends):
        # Reuse the previous fragment length when it fills the budget again.
        count = min(previous_count, len(ends) - first)
        if (
            not count
            or _token_count(source, start, ends[first + count - 1]) != TOKEN_LIMIT
        ):
            count = _fitting_prefix(source, start, ends, first)
        if count:
            end = ends[first + count - 1]
            yield start, end
        else:
            end = ends[first]
            if split_oversized is None:
                raise SnapshotError("Source character exceeds the token limit")
            yield from split_oversized(source, start, end)
        start = end
        first += max(count, 1)
        previous_count = count


def _fitting_prefix(source: bytes, start: int, ends: Sequence[int], first: int) -> int:
    # Grow from the current boundary so large files do not repeatedly tokenize their tail.
    low, high = 0, 1
    remaining = len(ends) - first
    while _fits(source, start, ends[first + high - 1]):
        low = high
        if low == remaining:
            return low
        high = min(remaining, high * 2)

    while high - low > 1:
        middle = (low + high) // 2
        if _fits(source, start, ends[first + middle - 1]):
            low = middle
        else:
            high = middle
    return low


def _fits(source: bytes, start: int, end: int) -> bool:
    return _token_count(source, start, end) <= TOKEN_LIMIT


def _token_count(source: bytes, start: int, end: int) -> int:
    return count_source_tokens(source[start:end].decode("utf-8"))
