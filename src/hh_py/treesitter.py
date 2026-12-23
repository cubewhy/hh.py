"""Tree-sitter S-expression parsing, symbol extraction, and ast-grep discovery."""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

from .config import DEFAULT_TIMEOUT, Symbol, TSNode, TS_OPEN_RE
from .runtime import fail, run_cmd, strip_ansi


CONTAINER_KINDS = {
    "class_definition",
    "class_declaration",
    "class_specifier",
    "abstract_class_declaration",
    "struct_item",
    "struct_specifier",
    "union_specifier",
    "enum_item",
    "enum_declaration",
    "enum_class_declaration",
    "enum_specifier",
    "interface_declaration",
    "protocol_declaration",
    "trait_item",
    "trait_definition",
    "object_declaration",
    "companion_object",
    "impl_item",
    "mod_item",
    "namespace_definition",
    "module_definition",
    "record_declaration",
}


CALLABLE_KINDS = {
    "function_definition",
    "function_declaration",
    "function_item",
    "function_signature",
    "function_signature_item",
    "method_definition",
    "method_declaration",
    "constructor_declaration",
    "secondary_constructor",
    "macro_definition",
}


ITEM_KINDS = {
    "type_item",
    "type_alias",
    "type_alias_declaration",
    "type_definition",
    "type_spec",
    "const_item",
    "static_item",
    "preproc_function_def",
    "preproc_def",
}


WRAPPER_KINDS = {
    "decorated_definition",
    "export_statement",
    "export_default_declaration",
}


SHORT_KIND = {
    "class_definition": "class",
    "class_declaration": "class",
    "class_specifier": "class",
    "abstract_class_declaration": "class",
    "struct_item": "struct",
    "struct_specifier": "struct",
    "union_specifier": "union",
    "enum_item": "enum",
    "enum_declaration": "enum",
    "enum_class_declaration": "enum",
    "enum_specifier": "enum",
    "interface_declaration": "interface",
    "protocol_declaration": "protocol",
    "trait_item": "trait",
    "trait_definition": "trait",
    "object_declaration": "object",
    "companion_object": "companion",
    "impl_item": "impl",
    "mod_item": "mod",
    "namespace_definition": "namespace",
    "module_definition": "mod",
    "record_declaration": "record",
    "function_definition": "fn",
    "function_declaration": "fn",
    "function_item": "fn",
    "function_signature": "fn",
    "function_signature_item": "fn",
    "method_definition": "fn",
    "method_declaration": "fn",
    "constructor_declaration": "ctor",
    "secondary_constructor": "ctor",
    "macro_definition": "macro",
    "type_item": "type",
    "type_alias": "type",
    "type_alias_declaration": "type",
    "type_definition": "type",
    "type_spec": "type",
    "const_item": "const",
    "static_item": "static",
    "preproc_function_def": "macro",
    "preproc_def": "const",
}


IDENT_KINDS = {
    "identifier",
    "simple_identifier",
    "type_identifier",
    "field_identifier",
    "property_identifier",
    "namespace_identifier",
    "qualified_identifier",
    "destructor_name",
    "word",
}


BODY_KINDS = {
    "field_declaration_list",
    "declaration_list",
    "class_body",
    "enumerator_list",
    "enum_body",
    "enum_class_body",
    "interface_body",
    "block",
    "compound_statement",
    "function_body",
}


def find_child_field(node: TSNode, field_name: str) -> TSNode | None:
    return next((c for c in node.children if c.field == field_name), None)


def slice_node_text(raw_lines: list[bytes], node: TSNode) -> str:
    if node.sr < 0 or node.sr >= len(raw_lines):
        return ""
    if node.sr == node.er:
        return raw_lines[node.sr][node.sc : node.ec].decode("utf-8", errors="replace")
    parts = [raw_lines[node.sr][node.sc :]]
    for r in range(node.sr + 1, min(node.er, len(raw_lines))):
        parts.append(raw_lines[r])
    if node.er < len(raw_lines):
        parts.append(raw_lines[node.er][: node.ec])
    return b"".join(parts).decode("utf-8", errors="replace").strip()


def parse_ts_sexp(text: str) -> list[TSNode]:
    roots: list[TSNode] = []
    stack: list[TSNode | None] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == '"':
            i += 1
            while i < n:
                if text[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if text[i] == '"':
                    i += 1
                    break
                i += 1
            continue
        if ch == ")":
            if stack:
                node = stack.pop()
                if node is not None and not stack:
                    roots.append(node)
            i += 1
            continue
        if ch == "(" or (ch.isalpha() or ch == "_"):
            m = TS_OPEN_RE.match(text, i)
            if m:
                node = TSNode(
                    field=m.group(1),
                    kind=m.group(2),
                    sr=int(m.group(3)),
                    sc=int(m.group(4)),
                    er=int(m.group(5)),
                    ec=int(m.group(6)),
                    children=[],
                )
                if stack:
                    parent = next((p for p in reversed(stack) if p is not None), None)
                    if parent is not None:
                        parent.children.append(node)
                stack.append(node)
                i = m.end()
                continue
            if ch == "(":
                stack.append(None)
                i += 1
                continue
            while i < n and (text[i].isalnum() or text[i] == "_"):
                i += 1
            continue
        i += 1
    return roots


def unwrap_declarator_name(node: TSNode, raw_lines: list[bytes]) -> str | None:
    if node.kind in IDENT_KINDS or node.kind == "operator_name":
        return slice_node_text(raw_lines, node).splitlines()[0].strip()
    decl = find_child_field(node, "declarator")
    if decl is not None:
        return unwrap_declarator_name(decl, raw_lines)
    for c in node.children:
        if c.kind in (
            "function_declarator",
            "pointer_declarator",
            "reference_declarator",
            "parenthesized_declarator",
            "array_declarator",
            *IDENT_KINDS,
        ):
            name = unwrap_declarator_name(c, raw_lines)
            if name:
                return name
    return None


def base_type_name(text: str) -> str:
    return re.split(r"[<(\s]", text.strip(), maxsplit=1)[0]


def extract_symbol_name(
    node: TSNode, raw_lines: list[bytes]
) -> tuple[str | None, str | None]:
    """Return (display_name, qual_prefix_name)."""
    if node.kind == "companion_object":
        name_node = next((c for c in node.children if c.kind in IDENT_KINDS), None)
        if name_node:
            nm = slice_node_text(raw_lines, name_node)
            return nm, nm
        return "companion", "companion"

    if node.kind == "impl_item":
        trait_node = find_child_field(node, "trait")
        type_node = find_child_field(node, "type")
        if type_node is not None:
            t_txt = slice_node_text(raw_lines, type_node)
            t_base = base_type_name(t_txt)
            if trait_node is not None:
                tr_txt = slice_node_text(raw_lines, trait_node)
                return f"{tr_txt} for {t_txt}", t_base
            return t_txt, t_base
        return None, None

    if node.kind == "binding":
        attr = find_child_field(node, "attrpath")
        if attr is not None:
            txt = slice_node_text(raw_lines, attr)
            return txt, txt
        return None, None

    if node.kind == "constructor_declaration":
        name_node = find_child_field(node, "name")
        if name_node:
            nm = slice_node_text(raw_lines, name_node)
            return nm, nm
        return "constructor", None

    if node.kind == "secondary_constructor":
        return "constructor", None

    name_node = find_child_field(node, "name")
    if name_node is not None:
        nm = slice_node_text(raw_lines, name_node).splitlines()[0].strip()
        if nm:
            return nm, nm

    decl_node = find_child_field(node, "declarator")
    if decl_node is not None:
        nm = unwrap_declarator_name(decl_node, raw_lines)
        if nm:
            return nm, nm

    for c in node.children:
        if c.kind in IDENT_KINDS:
            nm = slice_node_text(raw_lines, c).splitlines()[0].strip()
            if nm:
                return nm, nm
    return None, None


def has_body_child(node: TSNode) -> bool:
    return any(c.kind in BODY_KINDS for c in node.children)


def ts_line_span(node: TSNode, outer_start_1: int | None = None) -> tuple[int, int]:
    start_1 = outer_start_1 if outer_start_1 is not None else node.sr + 1
    end_1 = node.er if (node.ec == 0 and node.er > node.sr) else node.er + 1
    return start_1, max(start_1, end_1)


def collect_symbols(
    nodes: list[TSNode],
    raw_lines: list[bytes],
    src_lines: list[str],
    out: list[Symbol],
    *,
    depth: int = 0,
    max_depth: int = 3,
    parent_qual: str = "",
    outer_start_1: int | None = None,
) -> None:
    if depth > max_depth:
        return

    for node in nodes:
        if node.kind in WRAPPER_KINDS:
            wrap_start = outer_start_1 if outer_start_1 is not None else node.sr + 1
            collect_symbols(
                node.children,
                raw_lines,
                src_lines,
                out,
                depth=depth,
                max_depth=max_depth,
                parent_qual=parent_qual,
                outer_start_1=wrap_start,
            )
            continue

        if node.kind in ("lexical_declaration", "variable_declaration"):
            decl_start = outer_start_1 if outer_start_1 is not None else node.sr + 1
            for c in node.children:
                if c.kind == "variable_declarator":
                    val = find_child_field(c, "value")
                    if val is not None and val.kind in (
                        "arrow_function",
                        "function_expression",
                        "function",
                    ):
                        nm_node = find_child_field(c, "name")
                        if nm_node is not None:
                            nm = slice_node_text(raw_lines, nm_node).splitlines()[0]
                            s1, e1 = ts_line_span(node, decl_start)
                            qual = f"{parent_qual}.{nm}" if parent_qual else nm
                            sig = (
                                src_lines[node.sr].strip()[:100]
                                if node.sr < len(src_lines)
                                else ""
                            )
                            out.append(Symbol("fn", nm, qual, s1, e1, depth, sig))
                            collect_symbols(
                                val.children,
                                raw_lines,
                                src_lines,
                                out,
                                depth=depth + 1,
                                max_depth=max_depth,
                                parent_qual=qual,
                            )
            continue

        if node.kind == "binding":
            expr = find_child_field(node, "expression")
            if expr is not None and expr.kind == "function_expression":
                nm, qnm = extract_symbol_name(node, raw_lines)
                if nm:
                    s1, e1 = ts_line_span(node, outer_start_1)
                    qual = (
                        f"{parent_qual}.{qnm}"
                        if (parent_qual and qnm)
                        else (qnm or nm)
                    )
                    sig = (
                        src_lines[node.sr].strip()[:100]
                        if node.sr < len(src_lines)
                        else ""
                    )
                    out.append(Symbol("fn", nm, qual, s1, e1, depth, sig))
                    continue

        if node.kind in CONTAINER_KINDS:
            if node.kind in (
                "struct_specifier",
                "class_specifier",
                "union_specifier",
                "enum_specifier",
                "mod_item",
            ) and not has_body_child(node):
                continue
            nm, qnm = extract_symbol_name(node, raw_lines)
            if nm:
                s1, e1 = ts_line_span(node, outer_start_1)
                qual = (
                    f"{parent_qual}.{qnm}"
                    if (parent_qual and qnm)
                    else (qnm or nm)
                )
                sig = (
                    src_lines[node.sr].strip()[:100]
                    if node.sr < len(src_lines)
                    else ""
                )
                out.append(
                    Symbol(
                        SHORT_KIND.get(node.kind, node.kind),
                        nm,
                        qual,
                        s1,
                        e1,
                        depth,
                        sig,
                    )
                )
                collect_symbols(
                    node.children,
                    raw_lines,
                    src_lines,
                    out,
                    depth=depth + 1,
                    max_depth=max_depth,
                    parent_qual=qual,
                )
                continue

        if node.kind in CALLABLE_KINDS or node.kind in ITEM_KINDS:
            nm, qnm = extract_symbol_name(node, raw_lines)
            if nm:
                s1, e1 = ts_line_span(node, outer_start_1)
                qual = (
                    f"{parent_qual}.{qnm}"
                    if (parent_qual and qnm)
                    else (qnm or nm)
                )
                sig = (
                    src_lines[node.sr].strip()[:100]
                    if node.sr < len(src_lines)
                    else ""
                )
                out.append(
                    Symbol(
                        SHORT_KIND.get(node.kind, node.kind),
                        nm,
                        qual,
                        s1,
                        e1,
                        depth,
                        sig,
                    )
                )
                if node.kind in CALLABLE_KINDS and depth + 1 <= max_depth:
                    collect_symbols(
                        node.children,
                        raw_lines,
                        src_lines,
                        out,
                        depth=depth + 1,
                        max_depth=max_depth,
                        parent_qual=qual,
                    )
                continue

        collect_symbols(
            node.children,
            raw_lines,
            src_lines,
            out,
            depth=depth,
            max_depth=max_depth,
            parent_qual=parent_qual,
            outer_start_1=outer_start_1,
        )


def parse_file_symbols(
    path: Path,
    *,
    scope: str | None = None,
    timeout: float | None = DEFAULT_TIMEOUT,
    max_depth: int = 3,
) -> tuple[list[Symbol], list[str], bool, str | None]:
    ts_exe = shutil.which("tree-sitter")
    if not ts_exe:
        return [], [], False, "ERROR: 'tree-sitter' CLI binary not found in PATH."
    if not path.is_file():
        return [], [], False, f"ERROR: '{path}' is not a readable file."

    cmd = [ts_exe, "parse"]
    if scope:
        eff_scope = scope if "." in scope else f"source.{scope}"
        cmd.extend(["--scope", eff_scope])
    cmd.append(str(path))

    rc, stdout, stderr, timed_out = run_cmd(cmd, timeout=timeout)
    if timed_out:
        return [], [], False, f"ERROR: tree-sitter timed out parsing '{path}'."
    if not stdout.strip():
        msg = strip_ansi(stderr).strip() or f"tree-sitter exited with code {rc}"
        return [], [], False, f"ERROR: {msg}"

    raw_bytes = path.read_bytes()
    raw_lines = raw_bytes.splitlines(keepends=True)
    src_lines = raw_bytes.decode("utf-8", errors="replace").splitlines(keepends=True)
    roots = parse_ts_sexp(stdout)
    symbols: list[Symbol] = []
    collect_symbols(roots, raw_lines, src_lines, symbols, max_depth=max_depth)
    return symbols, src_lines, (rc != 0), None


def find_ast_grep() -> str | None:
    exe = shutil.which("ast-grep")
    if exe:
        return exe
    sg = shutil.which("sg")
    if sg:
        rc, out, err, _ = run_cmd([sg, "--version"], timeout=3)
        if rc == 0 and "ast-grep" in (out + err).lower():
            return sg
    return None


def symbol_matches(sym: Symbol, query: str) -> bool:
    norm_q = query.replace("::", ".")
    norm_qual = sym.qual_name.replace("::", ".")
    if sym.name == query or norm_qual == norm_q:
        return True
    if "." in norm_q and norm_qual.endswith("." + norm_q):
        return True
    if "::" in sym.name and sym.name.split("::")[-1] == query:
        return True
    return False
