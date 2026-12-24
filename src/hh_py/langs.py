"""Language metadata registry for AST-based analysis and comment stripping."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

_COMMON_BRACE_BRANCH = frozenset(
    {
        "if_statement",
        "if_expression",
        "else_if_clause",
        "for_statement",
        "for_in_statement",
        "for_expression",
        "while_statement",
        "while_expression",
        "do_statement",
        "loop_expression",
        "switch_case",
        "case_clause",
        "match_arm",
        "when_entry",
        "catch_clause",
        "conditional_expression",
        "ternary_expression",
        "binary_expression",  # refined only when op is && / || if needed; kept conservative
    }
)

_COMMON_BRACE_NEST = frozenset(
    {
        "if_statement",
        "if_expression",
        "for_statement",
        "for_in_statement",
        "for_expression",
        "while_statement",
        "while_expression",
        "do_statement",
        "loop_expression",
        "switch_statement",
        "match_expression",
        "when_expression",
        "try_statement",
        "try_expression",
        "catch_clause",
    }
)

_COMMON_PARAMS = frozenset(
    {
        "parameters",
        "formal_parameters",
        "function_value_parameters",
        "parameter_list",
    }
)


@dataclass(frozen=True)
class LangSpec:
    name: str
    exts: tuple[str, ...]
    style: str = "brace"  # "brace" | "indent"
    line_comments: tuple[str, ...] = ("//",)
    block_comments: tuple[str, ...] = ("/*", "*", "*/")
    branch_nodes: frozenset[str] = field(default_factory=lambda: _COMMON_BRACE_BRANCH)
    nest_nodes: frozenset[str] = field(default_factory=lambda: _COMMON_BRACE_NEST)
    param_containers: frozenset[str] = field(default_factory=lambda: _COMMON_PARAMS)
    param_ignore: frozenset[str] = frozenset({"self", "cls", "&self", "&mut self"})
    indent_width: int = 4


LANG_REGISTRY: dict[str, LangSpec] = {}
EXT_TO_LANG: dict[str, LangSpec] = {}


def register_lang(spec: LangSpec) -> LangSpec:
    LANG_REGISTRY[spec.name] = spec
    for ext in spec.exts:
        EXT_TO_LANG[ext.lower()] = spec
    return spec


def get_lang_for_path(path: Path) -> LangSpec | None:
    return EXT_TO_LANG.get(path.suffix.lower())


def all_code_exts() -> set[str]:
    return set(EXT_TO_LANG.keys())


register_lang(
    LangSpec(
        name="python",
        exts=(".py", ".pyi"),
        style="indent",
        line_comments=("#",),
        block_comments=(),
        branch_nodes=frozenset(
            {
                "if_statement",
                "elif_clause",
                "for_statement",
                "while_statement",
                "except_clause",
                "case_clause",
                "conditional_expression",
                "boolean_operator",
                "list_comprehension",
                "set_comprehension",
                "dictionary_comprehension",
                "generator_expression",
            }
        ),
        nest_nodes=frozenset(
            {
                "if_statement",
                "for_statement",
                "while_statement",
                "try_statement",
                "with_statement",
                "match_statement",
            }
        ),
        param_containers=frozenset({"parameters"}),
    )
)

register_lang(
    LangSpec(
        name="rust",
        exts=(".rs",),
        branch_nodes=_COMMON_BRACE_BRANCH - {"binary_expression"}
        | frozenset({"if_let_expression", "while_let_expression"}),
    )
)
register_lang(
    LangSpec(
        name="javascript",
        exts=(".js", ".jsx", ".mjs", ".cjs"),
        branch_nodes=_COMMON_BRACE_BRANCH - {"binary_expression"},
    )
)
register_lang(
    LangSpec(
        name="typescript",
        exts=(".ts", ".tsx"),
        branch_nodes=_COMMON_BRACE_BRANCH - {"binary_expression"},
    )
)
register_lang(
    LangSpec(
        name="go",
        exts=(".go",),
        branch_nodes=_COMMON_BRACE_BRANCH - {"binary_expression"}
        | frozenset({"expression_case", "type_case", "communication_case"}),
        nest_nodes=_COMMON_BRACE_NEST | frozenset({"select_statement"}),
    )
)
register_lang(
    LangSpec(
        name="c",
        exts=(".c", ".h"),
        branch_nodes=_COMMON_BRACE_BRANCH - {"binary_expression"},
    )
)
register_lang(
    LangSpec(
        name="cpp",
        exts=(".cc", ".cpp", ".hpp"),
        branch_nodes=_COMMON_BRACE_BRANCH - {"binary_expression"},
    )
)
register_lang(
    LangSpec(
        name="java",
        exts=(".java",),
        branch_nodes=_COMMON_BRACE_BRANCH - {"binary_expression"},
    )
)
register_lang(
    LangSpec(
        name="kotlin",
        exts=(".kt", ".kts"),
        branch_nodes=_COMMON_BRACE_BRANCH - {"binary_expression"},
    )
)
register_lang(
    LangSpec(
        name="csharp",
        exts=(".cs",),
        branch_nodes=_COMMON_BRACE_BRANCH - {"binary_expression"},
    )
)
register_lang(
    LangSpec(
        name="swift",
        exts=(".swift",),
        branch_nodes=_COMMON_BRACE_BRANCH - {"binary_expression"}
        | frozenset({"guard_statement", "switch_entry"}),
    )
)
register_lang(
    LangSpec(
        name="ruby",
        exts=(".rb",),
        style="indent",
        line_comments=("#",),
        block_comments=(),
        branch_nodes=frozenset(
            {"if", "elsif", "unless", "while", "until", "for", "when", "rescue", "conditional"}
        ),
        nest_nodes=frozenset(
            {"if", "unless", "while", "until", "for", "case", "begin"}
        ),
        param_containers=frozenset({"method_parameters"}),
        indent_width=2,
    )
)
register_lang(
    LangSpec(
        name="php",
        exts=(".php",),
        line_comments=("//", "#"),
        branch_nodes=_COMMON_BRACE_BRANCH - {"binary_expression"},
    )
)
register_lang(
    LangSpec(
        name="bash",
        exts=(".sh", ".bash", ".zsh"),
        line_comments=("#",),
        block_comments=(),
        branch_nodes=frozenset(
            {"if_statement", "elif_clause", "for_statement", "while_statement", "case_item"}
        ),
        nest_nodes=frozenset(
            {"if_statement", "for_statement", "while_statement", "case_statement"}
        ),
        param_containers=frozenset(),
    )
)
register_lang(
    LangSpec(
        name="lua",
        exts=(".lua",),
        style="indent",
        line_comments=("--",),
        block_comments=(),
        branch_nodes=frozenset(
            {"if_statement", "elseif_statement", "for_statement", "while_statement", "repeat_statement"}
        ),
        nest_nodes=frozenset(
            {"if_statement", "for_statement", "while_statement", "repeat_statement"}
        ),
        param_containers=frozenset({"parameters"}),
        indent_width=2,
    )
)
register_lang(
    LangSpec(
        name="zig",
        exts=(".zig",),
        block_comments=(),
        branch_nodes=_COMMON_BRACE_BRANCH - {"binary_expression"},
    )
)
register_lang(
    LangSpec(
        name="nix",
        exts=(".nix",),
        style="indent",
        line_comments=("#",),
        branch_nodes=frozenset({"if_expression"}),
        nest_nodes=frozenset({"if_expression", "let_expression", "with_expression"}),
        param_containers=frozenset({"formals"}),
        indent_width=2,
    )
)
