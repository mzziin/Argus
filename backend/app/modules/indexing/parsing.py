from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import cache
from importlib import import_module
from typing import Literal

from tree_sitter import Language, Node, Parser, Tree

from app.integrations.git import SnapshotError
from app.modules.indexing.languages import SourceLanguage

SymbolKind = Literal["function", "method", "type"]

_GRAMMARS = {
    SourceLanguage.PYTHON: ("tree_sitter_python", "language"),
    SourceLanguage.JAVASCRIPT: ("tree_sitter_javascript", "language"),
    SourceLanguage.TYPESCRIPT: ("tree_sitter_typescript", "language_typescript"),
    SourceLanguage.TSX: ("tree_sitter_typescript", "language_tsx"),
    SourceLanguage.JAVA: ("tree_sitter_java", "language"),
    SourceLanguage.C_SHARP: ("tree_sitter_c_sharp", "language"),
    SourceLanguage.C: ("tree_sitter_c", "language"),
    SourceLanguage.CPP: ("tree_sitter_cpp", "language"),
    SourceLanguage.GO: ("tree_sitter_go", "language"),
}

_CLASS_TYPES = {
    "class_declaration",
    "enum_declaration",
    "interface_declaration",
    "record_declaration",
    "struct_declaration",
}

_C_TYPES = {"class_specifier", "enum_specifier", "struct_specifier", "union_specifier"}


@dataclass(frozen=True)
class Declaration:
    start_byte: int
    end_byte: int
    name: str
    kind: SymbolKind


@dataclass(frozen=True)
class ParsedSource:
    language: SourceLanguage
    declarations: tuple[Declaration, ...]
    needs_text_fallback: bool
    tree: Tree | None = field(default=None, repr=False, compare=False)


@cache
def _grammar(language: SourceLanguage) -> Language:
    module, factory = _GRAMMARS[language]
    return Language(getattr(import_module(module), factory)())


def parse_source(language: SourceLanguage, source: bytes) -> ParsedSource:
    """Parse an eligible UTF-8 blob and keep declaration spans in source order."""
    try:
        tree: Tree = Parser(_grammar(language)).parse(source)
        if tree.root_node.has_error:
            return ParsedSource(language, (), needs_text_fallback=True)
        declarations = []
        for node in _named_nodes(tree.root_node):
            symbol = _identify(language, node)
            if symbol is not None:
                span, name, kind = symbol
                declarations.append(
                    Declaration(
                        span.start_byte,
                        span.end_byte,
                        source[name.start_byte : name.end_byte].decode("utf-8"),
                        kind,
                    )
                )
        return ParsedSource(language, tuple(declarations), False, tree)
    except Exception:  # noqa: BLE001 - keep native parser and grammar errors private
        raise SnapshotError("Could not parse source file") from None


def _named_nodes(root: Node) -> Iterator[Node]:
    cursor = root.walk()
    while True:
        node = cursor.node
        if node.is_named:
            yield node
        if cursor.goto_first_child():
            continue
        while not cursor.goto_next_sibling():
            if not cursor.goto_parent():
                return


def _identify(
    language: SourceLanguage, node: Node
) -> tuple[Node, Node, SymbolKind] | None:
    if language in {SourceLanguage.C, SourceLanguage.CPP}:
        return _c_declaration(node)
    name = node.child_by_field_name("name")
    if name is None:
        return None
    match language:
        case SourceLanguage.PYTHON:
            return _python_declaration(node, name)
        case SourceLanguage.JAVASCRIPT | SourceLanguage.TYPESCRIPT | SourceLanguage.TSX:
            return _javascript_declaration(node, name)
        case SourceLanguage.JAVA | SourceLanguage.C_SHARP:
            if node.type in _CLASS_TYPES | {
                "annotation_type_declaration",
                "delegate_declaration",
            }:
                return node, name, "type"
            if node.type in {
                "method_declaration",
                "constructor_declaration",
                "compact_constructor_declaration",
                "destructor_declaration",
            }:
                return node, name, "method"
            if node.type == "local_function_statement":
                return node, name, "function"
        case SourceLanguage.GO:
            if node.type in {"type_spec", "type_alias"}:
                parent = node.parent
                if parent is not None and parent.named_child_count == 1:
                    return parent, name, "type"
                return node, name, "type"
            if node.type == "method_declaration":
                return node, name, "method"
            if node.type == "function_declaration":
                return node, name, "function"
    return None


def _python_declaration(node: Node, name: Node) -> tuple[Node, Node, SymbolKind] | None:
    span = _include_parent(node, "decorated_definition")
    if node.type == "class_definition":
        return span, name, "type"
    if node.type == "function_definition":
        block = span.parent
        enclosing = block.parent if block is not None else None
        kind = (
            "method"
            if enclosing is not None and enclosing.type == "class_definition"
            else "function"
        )
        return span, name, kind
    return None


def _javascript_declaration(
    node: Node, name: Node
) -> tuple[Node, Node, SymbolKind] | None:
    span = _include_parent(node, "ambient_declaration")
    span = _include_parent(span, "export_statement")
    if node.type in _CLASS_TYPES | {
        "abstract_class_declaration",
        "type_alias_declaration",
    }:
        return span, name, "type"
    if node.type in {
        "method_definition",
        "method_signature",
        "abstract_method_signature",
    } and name.type in {
        "property_identifier",
        "private_property_identifier",
        "string",
        "number",
    }:
        return span, name, "method"
    if node.type in {
        "function_declaration",
        "generator_function_declaration",
        "function_signature",
    }:
        return span, name, "function"
    if node.type == "variable_declarator" and name.type == "identifier":
        value = node.child_by_field_name("value")
        if value is not None and value.type in {
            "arrow_function",
            "function_expression",
            "generator_function",
        }:
            parent = node.parent
            if parent is not None and parent.named_child_count == 1:
                span = _include_parent(parent, "export_statement")
            return span, name, "function"
    return None


def _c_declaration(node: Node) -> tuple[Node, Node, SymbolKind] | None:
    span = _include_parent(node, "template_declaration")
    if node.type in _C_TYPES:
        name = node.child_by_field_name("name")
        if name is not None and node.child_by_field_name("body") is not None:
            return span, name, "type"
    if node.type == "alias_declaration":
        name = node.child_by_field_name("name")
        if name is not None:
            return span, name, "type"
    if node.type == "type_definition":
        declarator = node.child_by_field_name("declarator")
        while declarator is not None:
            if declarator.type == "type_identifier":
                return span, declarator, "type"
            declarator = declarator.child_by_field_name("declarator")
    if node.type in {"function_definition", "declaration", "field_declaration"}:
        declarator = node.child_by_field_name("declarator")
        while declarator is not None and declarator.type in {
            "pointer_declarator",
            "reference_declarator",
        }:
            declarator = declarator.child_by_field_name("declarator")
        if declarator is not None and declarator.type == "function_declarator":
            name = declarator.child_by_field_name("declarator")
            if name is not None and name.type in {
                "identifier",
                "field_identifier",
                "qualified_identifier",
                "destructor_name",
                "operator_name",
            }:
                parent = span.parent
                kind = (
                    "method"
                    if parent is not None and parent.type == "field_declaration_list"
                    else "function"
                )
                return span, name, kind
    return None


def _include_parent(node: Node, node_type: str) -> Node:
    parent = node.parent
    return parent if parent is not None and parent.type == node_type else node
