"""
Zero-LLM AST Skeletonizer: Folds implementation bodies into lightweight signatures
for Python, TypeScript, JavaScript, Go, and C-like languages.
Includes mtime-based incremental caching for 0.05ms retrieval of unchanged files.
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import os
import re
import time
import ast
import warnings
import hashlib
import json
from typing import List, Optional, Tuple, Set
from tokensafe.tokenizer import count_tokens
from tokensafe.paths import resolve_data_dir
from tokensafe.repo_layout import split_lines

CONTROL_KEYWORDS = {
    'if', 'else', 'for', 'while', 'do', 'switch', 'case', 'default',
    'try', 'catch', 'finally', 'with', 'select', 'lock', 'using',
    'fixed', 'unsafe', 'synchronized', 'struct', 'enum', 'interface',
    'type', 'namespace', 'class', 'trait', 'impl', 'package', 'module',
    'return', 'throw', 'yield', 'await', 'import', 'export', 'record'
}

# 1. Standard function declarations (JS/TS/PHP/Kotlin)
FN_DECL_REGEX = re.compile(
    r'^(?:export\s+)?(?:default\s+)?(?:(?:public|private|protected|internal|open|override|suspend|final|abstract|static|inline|tailrec|operator|infix|external)\s+)*(?:async\s+)?(?:function\s*\*?|fun)\s+([a-zA-Z0-9_$]+)?\s*(?:<[^>]+>)?\s*\('
)

# 2. Go / Swift func: func Foo(...) or func (r *Recv) Foo(...) or public mutating func Foo(...)
GO_FN_REGEX = re.compile(
    r'^(?:(?:@[a-zA-Z0-9_]+(?:\([^)]*\))?\s+)*(?:public|private|fileprivate|internal|open|override|static|class|mutating|nonmutating|final)\s+)*func\s+(?:\([^)]+\)\s+)?([a-zA-Z0-9_]+)\s*(?:\[[^\]]+\]|<[^>]+>)?\s*\('
)

# 3. Rust fn: fn foo(...) or pub async fn foo(...)
RUST_FN_REGEX = re.compile(
    r'^(?:pub(?:\([^)]+\))?\s+)?(?:async\s+)?(?:const\s+)?(?:unsafe\s+)?fn\s+([a-zA-Z0-9_]+)\s*(?:<[^>]+>)?\s*\('
)

# 4. Arrow function / React component: const Foo = (...) => { or export const Foo: React.FC<Props> = (...) => {
# Supports single-line return types, generics, React.memo, useCallback
ARROW_FN_REGEX = re.compile(
    r'^(?:export\s+)?(?:default\s+)?(?:const|let|var)\s+([a-zA-Z0-9_$]+)'
    r'(?:\s*:\s*[^=]+)?\s*=\s*'
    r'(?:async\s*)?'
    r'(?:React\.(?:memo|forwardRef)\s*\()?'
    r'(?:useCallback\s*\()?'
    r'(?:'
      r'(?:<[^>]+>\s*)?'
      r'(?:\([^)]*\)|[a-zA-Z0-9_$]+)'
      r'(?:\s*:\s*[^=>]+)?'
      r'\s*=>'
      r'|function\b'
    r')'
)

# 4b. Multi-line arrow function start: const Foo: React.FC<Props> = (
ARROW_MULTILINE_START = re.compile(
    r'^(?:export\s+)?(?:default\s+)?(?:const|let|var)\s+([a-zA-Z0-9_$]+)'
    r'(?:\s*:\s*[^=]+)?\s*=\s*'
    r'(?:async\s*)?'
    r'(?:React\.(?:memo|forwardRef)\s*\()?'
    r'(?:useCallback\s*\()?\s*'
    r'(?:<[^>]+>\s*)?'
    r'\('
)

# 5. Method definition (Java, C#, C++, TS, PHP)
METHOD_REGEX = re.compile(
    r'^(?:(?:public|private|protected|internal|open|static|final|native|synchronized|abstract|async|override|virtual|inline|explicit|const|get|set|suspend|mutating)\s+)*'
    r'(?:[a-zA-Z0-9_<>\[\],.?*&:]+\s+)*'
    r'([a-zA-Z0-9_$:~]+)\s*(?:<[^>]+>)?\s*\([^)]*\)\s*'
    r'(?:const\s+|override\s+|final\s+|noexcept\s+|throws\s+[^{]+|->\s*[^{]+|:\s*[^{]+)*\{'
)

# 5b. Multi-line / Allman-style method header (no '{' on first line; requires at least one modifier/type or trailing '(')
METHOD_MULTILINE_REGEX = re.compile(
    r'^(?:(?:public|private|protected|internal|open|static|final|native|synchronized|abstract|async|override|virtual|inline|explicit|const|get|set|suspend|mutating)\s+)*'
    r'(?:[a-zA-Z0-9_<>\[\],.?*&:]+\s+)+'
    r'([a-zA-Z0-9_$:~]+)\s*(?:<[^>]+>)?\s*\([^;]*$'
)

class BraceLexer:
    """Accurate tokenizer tracking multi-line comments and string literals for brace counting."""
    def __init__(self):
        self.in_block_comment = False

    def clean_line(self, line: str) -> str:
        l = line
        if self.in_block_comment:
            if "*/" in l:
                self.in_block_comment = False
                l = l[l.find("*/") + 2:]
            else:
                return ""

        while "/*" in l:
            start = l.find("/*")
            end = l.find("*/", start + 2)
            if end != -1:
                l = l[:start] + " " + l[end + 2:]
            else:
                l = l[:start]
                self.in_block_comment = True
                break

        # Strip string literals / template strings and single-line comments in one left-to-right pass
        # so "https://..." URLs inside strings aren't truncated as // comments.
        l = re.sub(
            r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`(?:\\.|[^`\\])*`|//.*$',
            lambda m: '""' if m.group(0)[0] in ('"', "'", "`") else "",
            l,
        )
        return l

    def count_braces(self, line: str) -> Tuple[int, int]:
        clean = self.clean_line(line)
        return clean.count("{"), clean.count("}")

class Skeletonizer:
    """Generates structural AST skeletons without LLMs with incremental mtime caching."""

    # Below this size a skeleton costs MORE than it saves: the caller asked for the
    # file, gets only signatures, and has to spend a second call to read the body it
    # needed — measured in the OUMV agent matrix (a 155-line Go app: 727-char skeleton
    # + 3,209-char re-read vs 3,200-char raw read in one call). Above it, folding wins.
    MIN_SKELETON_LINES = 200

    # Design-token selectors matched on word boundaries so class names like
    # `.html-widget` or identifiers like `innerHTML` no longer masquerade as tokens.
    TOKEN_SELECTOR_REGEX = re.compile(r'(?<![\w.#-])(?::root|@theme|html|body)(?![\w-])')

    @staticmethod
    def _find_unescaped(s: str, ch: str, start: int) -> int:
        """Index of the next occurrence of ch not preceded by a backslash escape."""
        i = start
        while True:
            i = s.find(ch, i)
            if i == -1:
                return -1
            bs = 0
            j = i - 1
            while j >= 0 and s[j] == "\\":
                bs += 1
                j -= 1
            if bs % 2 == 0:
                return i
            i += 1

    @classmethod
    def blank_template_literals(cls, lines):
        """
        Returns per-line copies with multi-line template-literal content blanked
        (single-line `...` pairs collapse to ``). Stateless over the whole buffer, so
        braces inside template strings can never corrupt the brace-depth tracker —
        unlike per-line state, this composes safely with the lexer being invoked
        more than once per line by the folding state machine.
        """
        out = []
        in_tmpl = False
        for line in lines:
            if in_tmpl:
                end = cls._find_unescaped(line, "`", 0)
                if end == -1:
                    out.append("")
                    continue
                in_tmpl = False
                line = line[end + 1:]
            res = []
            pos = 0
            while True:
                start = cls._find_unescaped(line, "`", pos)
                if start == -1:
                    res.append(line[pos:])
                    break
                end = cls._find_unescaped(line, "`", start + 1)
                if end == -1:
                    res.append(line[pos:start])
                    in_tmpl = True
                    break
                res.append(line[pos:start])
                res.append("``")
                pos = end + 1
            out.append("".join(res))
        return out

    CACHE_DIR = os.path.join(resolve_data_dir(), "skeletons")
    _CODE_VERSION: Optional[str] = None

    @classmethod
    def _code_version(cls) -> str:
        """Fingerprint of the code that produces skeletons.

        The on-disk cache was keyed on the source file's mtime and size only,
        so a parser fix (e.g. tab-indented GDScript) kept serving the broken
        skeleton until each file happened to change.
        """
        if cls._CODE_VERSION is None:
            digest = hashlib.md5()
            here = os.path.dirname(os.path.abspath(__file__))
            for name in ("skeletonizer.py", "graph_engine.py"):
                try:
                    with open(os.path.join(here, name), "rb") as fh:
                        digest.update(fh.read())
                except OSError:
                    digest.update(name.encode("utf-8"))
            cls._CODE_VERSION = digest.hexdigest()[:12]
        return cls._CODE_VERSION

    @classmethod
    def _collapse_import_lines(cls, skeleton: str, ext: str) -> str:
        """Collapses runs of >5 top-level import lines into a 1-line summary for surgical reads."""
        lines = skeleton.splitlines()
        out = []
        import_mods = []
        import_lines_buf = []
        in_import_block = False

        def flush_imports():
            non_blank_count = sum(1 for l in import_lines_buf if l.strip())
            if non_blank_count > 5:
                preview = ", ".join(import_mods[:8])
                if len(import_mods) > 8:
                    preview += f", +{len(import_mods) - 8}"
                comment_prefix = "#" if ext == ".py" else "//"
                out.append(f"{comment_prefix} [Collapsed {non_blank_count} imports: {preview}]")
            else:
                out.extend(import_lines_buf)
            import_mods.clear()
            import_lines_buf.clear()

        for line in lines:
            stripped = line.strip()
            is_imp = False
            mod = ""
            if ext == ".py":
                m1 = re.match(r"^import\s+([A-Za-z0-9_.,\s]+)", stripped)
                m2 = re.match(r"^from\s+([A-Za-z0-9_.]+)\s+import\b", stripped)
                if m1:
                    is_imp = True
                    mod = m1.group(1).split(",")[0].split(" as ")[0].strip()
                elif m2:
                    is_imp = True
                    mod = m2.group(1).strip()
            else:
                m3 = re.match(r"""^import\s+.*?\s+from\s+['"]([^'"]+)['"]""", stripped)
                if m3:
                    is_imp = True
                    mod = m3.group(1).strip()

            if is_imp:
                in_import_block = True
                import_lines_buf.append(line)
                if mod and mod not in import_mods:
                    import_mods.append(mod)
            else:
                if in_import_block:
                    if not stripped:
                        import_lines_buf.append(line)
                        continue
                    flush_imports()
                    in_import_block = False
                out.append(line)

        if import_lines_buf:
            flush_imports()
        return "\n".join(out)

    @classmethod
    def skeletonize_code(
        cls,
        code: str,
        file_ext: str,
        keep_symbols: Optional[Set[str]] = None,
        collapse_imports: bool = False,
    ) -> str:
        """Skeletons source code based on file extension, optionally preserving keep_symbols."""
        code = (code or "").lstrip("\ufeff")
        ext = file_ext.lower().lstrip(".")
        ext = f".{ext}" if ext else ""
        if ext == ".py":
            res = cls._skeletonize_python(code, keep_symbols=keep_symbols)
            return cls._collapse_import_lines(res, ext) if (collapse_imports and keep_symbols) else res
        elif ext == ".gd":
            # GDScript is indentation-scoped like Python, not brace-scoped.
            return cls._skeletonize_gdscript(code, keep_symbols=keep_symbols)
        elif ext in (
            ".ts", ".js", ".tsx", ".jsx", ".mjs", ".cjs",
            ".go", ".java", ".rs", ".cpp", ".cc", ".cxx", ".c", ".h", ".hpp",
            ".cs", ".php", ".kt", ".kts", ".swift",
        ):
            res = None
            try:
                from tokensafe.treesitter_backend import TreeSitterBackend
                res = TreeSitterBackend.skeletonize_braces(code, ext, keep_symbols=keep_symbols)
            except Exception:
                res = None
            if res is None:
                res = cls._skeletonize_braces(code, ext, keep_symbols=keep_symbols)
            return cls._collapse_import_lines(res, ext) if (collapse_imports and keep_symbols) else res
        elif ext in (".css", ".scss", ".sass", ".less"):
            return cls._skeletonize_css(code, ext, keep_symbols=keep_symbols)
        elif ext in (".md", ".mdx"):
            if os.environ.get("TOKENSAFE_MD_SKELETON", "1").strip().lower() not in ("0", "false", "no", "off"):
                return cls._skeletonize_markdown(code)
        return code

    _GD_FUNC_RE = re.compile(r"^(?:@\w+(?:\([^)]*\))?\s+)*(?:static\s+)?func\s+([A-Za-z_]\w*)")
    _GD_CLASS_RE = re.compile(r"^(?:class|inner\s+class)\s+([A-Za-z_]\w*)")
    _GD_DECL_RE = re.compile(
        r"^(?:@?\w+\s*)*(?:class_name|extends|signal|enum|const|var)\b|^@\w+"
    )
    _GD_TAB_WIDTH = 4  # Godot's default; only used to compare mixed tab/space indents

    @classmethod
    def _skeletonize_gdscript(cls, code: str, keep_symbols: Optional[Set[str]] = None) -> str:
        """GDScript skeleton: declarations and signatures, folded function bodies.

        GDScript is indentation-scoped (like Python), so the brace fallback would
        mangle it. Indentation is measured on the leading whitespace with tabs
        expanded (Godot indents with tabs by default), so tab-, space- and
        consistently mixed-indented files fold the same way. Inner classes stay
        open: their members and method signatures are listed, method bodies fold.
        With `keep_symbols` the named functions (or `Class.method`, or a whole
        class) keep their bodies; every other body folds to a single `# ...` line.
        """
        keep = {str(s).strip() for s in (keep_symbols or set())}
        out: List[str] = []
        classes: List[Tuple[int, str]] = []  # open inner classes: (indent width, name)
        block_width: Optional[int] = None    # indent width of the open func (or kept class) header
        keep_block = False
        folded = 0
        marker_ws = ""
        sig_depth = 0  # unbalanced '(' of a signature that spans several lines

        def width(ws: str) -> int:
            return len(ws.expandtabs(cls._GD_TAB_WIDTH))

        def paren_balance(text: str) -> int:
            text = re.sub(r"\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'", "", text.split("#", 1)[0])
            return text.count("(") + text.count("[") - text.count(")") - text.count("]")

        def close_block() -> None:
            if folded and not keep_block:
                out.append(marker_ws + "# ...")

        for raw in split_lines(code):
            if not raw.strip():
                continue
            stripped = raw.strip()
            ws = raw[:len(raw) - len(raw.lstrip(" \t"))]
            w = width(ws)
            if sig_depth > 0:
                out.append(raw.rstrip())
                sig_depth = max(0, sig_depth + paren_balance(stripped))
                continue
            if block_width is not None:
                if w > block_width:
                    if keep_block:
                        out.append(raw.rstrip())
                    else:
                        if not folded:
                            marker_ws = ws
                        folded += 1
                    continue
                close_block()
                folded = 0
                block_width = None
                keep_block = False
            while classes and w <= classes[-1][0]:
                classes.pop()
            qual_prefix = ".".join(name for _, name in classes)
            fm = cls._GD_FUNC_RE.match(stripped)
            cm = None if fm else cls._GD_CLASS_RE.match(stripped)
            if fm or cm:
                name = (fm or cm).group(1)
                qual = f"{qual_prefix}.{name}" if qual_prefix else name
                wanted = bool(keep) and (name in keep or qual in keep)
                out.append(raw.rstrip())
                if cm and not wanted:
                    classes.append((w, name))  # stay open: list members, fold method bodies
                    continue
                block_width = w
                keep_block = wanted
                folded = 0
                marker_ws = ws + "    "  # replaced by the first folded body line's own indent
                if fm:
                    sig_depth = max(0, paren_balance(stripped))
                continue
            if stripped.startswith("#") or cls._GD_DECL_RE.match(stripped):
                out.append(raw.rstrip())
        if block_width is not None:
            close_block()
        return "\n".join(out)

    @classmethod
    def _skeletonize_python(cls, code: str, keep_symbols: Optional[Set[str]] = None) -> str:
        """Uses Python standard library `ast` to fold function bodies cleanly.

        v5.25 enhancements (both fail-safe & env-togglable):
        - Non-target docstring stripping (TOKENSAFE_KEEP_SKELETON_DOCS=1 to keep):
          folds verbose docstrings on non-kept functions/classes so god-files drop
          from ~40-50% to ~80-93% reduction while keeping valid Python syntax.
        - Focused class-member slicing (TOKENSAFE_FOCUSED_CLASS_SLICE=0 to disable):
          when `keep_symbols` targets specific method(s) inside a large class (>8
          methods), keeps the class header, full target method body, `__init__`
          and 1-hop `self.*`/`cls.*` callees, collapsing unrelated methods into
          a single comment line.
        """
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                tree = ast.parse(code)
            keep_docs = os.environ.get("TOKENSAFE_KEEP_SKELETON_DOCS", "0").strip().lower() in ("1", "true", "yes", "on")
            focused_slice = os.environ.get("TOKENSAFE_FOCUSED_CLASS_SLICE", "1").strip().lower() not in ("0", "false", "no", "off")

            # Normalize keep_symbols: match both short names and Class.method
            # (also support `Class::method` from graph keys).
            norm_keep: Optional[Set[str]] = None
            if keep_symbols is not None:
                norm_keep = set()
                for s in keep_symbols:
                    if not s:
                        continue
                    norm_keep.add(s)
                    if "::" in s:
                        norm_keep.add(s.replace("::", "."))

            def _is_docstring_stmt(stmt: ast.stmt) -> bool:
                return (
                    isinstance(stmt, ast.Expr)
                    and isinstance(stmt.value, ast.Constant)
                    and isinstance(stmt.value.value, str)
                )

            def _method_matches(cls_name: Optional[str], fn_name: str) -> bool:
                if norm_keep is None:
                    return False
                qual = f"{cls_name}.{fn_name}" if cls_name else fn_name
                return fn_name in norm_keep or qual in norm_keep

            def _extract_intra_class_calls(fn_node: ast.AST) -> Set[str]:
                callees: Set[str] = set()
                for sub in ast.walk(fn_node):
                    if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute):
                        if isinstance(sub.func.value, ast.Name) and sub.func.value.id in ("self", "cls"):
                            callees.add(sub.func.attr)
                return callees

            # When targeting specific symbols, condense verbose module docstring to 1 line
            if norm_keep and tree.body and _is_docstring_stmt(tree.body[0]):
                doc_val = str(tree.body[0].value.value)
                first_line = doc_val.strip().split("\n")[0].strip()
                tree.body[0].value.value = f"{first_line} ..."

            # Track sentinel comments to replace cleanly after ast.unparse
            sentinel_notes: List[Tuple[str, str]] = []

            def _fold_py_node(node: ast.AST, class_name: Optional[str] = None):
                body = getattr(node, "body", None)
                if isinstance(body, list):
                    for child in body:
                        if isinstance(child, ast.ClassDef):
                            if norm_keep is not None and child.name in norm_keep:
                                continue  # Keep entire requested class intact
                            methods = [st for st in child.body if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef))]
                            matched_methods = [m for m in methods if _method_matches(child.name, m.name)]
                            if focused_slice and norm_keep is not None and matched_methods and len(methods) > 8:
                                # Focused class-member slicing
                                needed_callees: Set[str] = {"__init__", "__new__"}
                                for m in matched_methods:
                                    needed_callees.update(_extract_intra_class_calls(m))
                                new_body: List[ast.stmt] = []
                                collapsed_count = 0
                                for st in child.body:
                                    if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                                        if st in matched_methods:
                                            new_body.append(st)
                                        elif st.name in needed_callees:
                                            st.body = [ast.Expr(value=ast.Constant(value=Ellipsis))]
                                            new_body.append(st)
                                        else:
                                            collapsed_count += 1
                                    elif _is_docstring_stmt(st) and not keep_docs:
                                        continue
                                    elif isinstance(st, ast.ClassDef):
                                        _fold_py_node(st, class_name=f"{child.name}.{st.name}")
                                        new_body.append(st)
                                    else:
                                        new_body.append(st)
                                if collapsed_count > 0:
                                    token = f"__TS_OMIT_{len(sentinel_notes)}__"
                                    sentinel_notes.append((
                                        token,
                                        f"# ... (+{collapsed_count} other methods on {child.name}; pass symbol='{child.name}' to list)",
                                    ))
                                    new_body.append(ast.Expr(value=ast.Constant(value=token)))
                                child.body = new_body or [ast.Expr(value=ast.Constant(value=Ellipsis))]
                                continue
                            # Non-target class: optionally strip class docstring and fold methods
                            if not keep_docs and len(child.body) > 1 and _is_docstring_stmt(child.body[0]):
                                child.body = child.body[1:]
                            _fold_py_node(child, class_name=child.name)
                        elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            if _method_matches(class_name, child.name):
                                _fold_py_node(child, class_name=class_name)
                                continue
                            child.body = [ast.Expr(value=ast.Constant(value=Ellipsis))]
                        else:
                            _fold_py_node(child, class_name=class_name)
                    return

                for child in ast.iter_child_nodes(node):
                    _fold_py_node(child, class_name=class_name)

            _fold_py_node(tree)
            rendered = ast.unparse(tree)
            for token, comment in sentinel_notes:
                rendered = rendered.replace(f"'{token}'", comment).replace(f'"{token}"', comment)
            return rendered
        except Exception:
            return code

    @classmethod
    def _extract_fn(cls, line: str) -> Optional[Tuple[str, str]]:
        line_clean = line.strip()
        if not line_clean or line_clean.startswith("//") or line_clean.startswith("/*") or line_clean.startswith("*"):
            return None

        if line_clean.startswith("}"):
            line_clean = line_clean[1:].strip()

        # Strip export prefix so exported declarations can be inspected
        if line_clean.startswith("export default "):
            check_line = line_clean[15:].strip()
        elif line_clean.startswith("export "):
            check_line = line_clean[7:].strip()
        else:
            check_line = line_clean

        first_word = re.split(r"[\s(]", check_line)[0]
        if first_word in CONTROL_KEYWORDS:
            return None

        m = FN_DECL_REGEX.match(line_clean)
        if m:
            return (m.group(1) or "anonymous", "fn_decl")

        m = GO_FN_REGEX.match(line_clean)
        if m:
            return (m.group(1), "go_func")

        m = RUST_FN_REGEX.match(line_clean)
        if m:
            return (m.group(1), "rust_fn")

        m = ARROW_FN_REGEX.match(line_clean)
        if m:
            return (m.group(1), "arrow_fn")

        m = ARROW_MULTILINE_START.match(line_clean)
        if m and not line_clean.endswith(";"):
            # Multi-line parameter list MUST have unclosed parentheses on this line (unless '=>' is present)
            if line_clean.count("(") > line_clean.count(")") or "=>" in line_clean:
                return (m.group(1), "arrow_multiline")

        m = METHOD_REGEX.match(line_clean)
        if m:
            name = m.group(1)
            clean_name = name.split("::")[-1]
            if clean_name not in CONTROL_KEYWORDS:
                return (clean_name, "method")

        if not line_clean.endswith(";"):
            m = METHOD_MULTILINE_REGEX.match(line_clean)
            if m:
                name = m.group(1)
                clean_name = name.split("::")[-1]
                if clean_name not in CONTROL_KEYWORDS and clean_name not in ("new", "delete", "sizeof"):
                    return (clean_name, "method_multiline")

        return None

    @classmethod
    def _skeletonize_braces(cls, code: str, ext: str, keep_symbols: Optional[Set[str]] = None) -> str:
        """
        Universal brace-depth state machine for TS/JS/Go/Java/Rust/C++/C#/PHP.
        Folds function bodies into '{ /* ... */ }' while strictly preserving:
        1. Target symbols and 1-hop dependencies in full (via keep_symbols).
        2. Container blocks (classes, interfaces, structs, namespaces, impls).
        3. Control flow statements (if, catch, for, while, switch, try).
        4. Arrow functions, React components, and multi-line signatures.
        5. Multi-line comment & string immunity for brace depth tracking.
        """
        lines = split_lines(code)
        # Pre-blank multi-line template literals once per buffer (stateless) so braces
        # inside them cannot skew the folding depth tracker.
        count_src_lines = cls.blank_template_literals(lines)
        out = []

        lexer = BraceLexer()
        in_folding = False
        fold_depth = 0
        current_depth = 0

        pending_header_lines = []
        pending_name = None
        pending_kind = None
        arrow_seen = False

        comment_token = "/* ... */" if ext != ".py" else "..."

        for raw_line, count_src in zip(lines, count_src_lines):
            clean_line = lexer.clean_line(count_src).strip()

            # 1. If currently skipping a folded function body
            if in_folding:
                open_b, close_b = clean_line.count("{"), clean_line.count("}")
                current_depth += open_b - close_b
                if current_depth <= fold_depth:
                    in_folding = False
                    trailing = ""
                    idx = raw_line.rfind("}")
                    if idx != -1 and idx < len(raw_line) - 1:
                        suffix = raw_line[idx + 1:].strip()
                        if suffix.startswith(";") or suffix.startswith(","):
                            trailing = suffix
                    if trailing and out:
                        out[-1] = out[-1] + trailing
                continue

            # 2. If accumulating a multi-line header
            if pending_header_lines:
                pending_header_lines.append(raw_line)

                if pending_kind == "arrow_multiline":
                    if "=>" in clean_line:
                        arrow_seen = True

                    has_body_brace = False
                    body_brace_idx = -1
                    if arrow_seen:
                        if "=>" in clean_line:
                            arrow_idx = clean_line.find("=>")
                            body_brace_idx = clean_line.find("{", arrow_idx + 2)
                            if body_brace_idx != -1:
                                has_body_brace = True
                        elif "{" in clean_line:
                            body_brace_idx = clean_line.find("{")
                            has_body_brace = True

                    if has_body_brace:
                        fn_name = pending_name
                        should_keep = keep_symbols is not None and fn_name in keep_symbols

                        sig_lines = pending_header_lines[:-1] + [raw_line[:body_brace_idx]]
                        temp_lexer = BraceLexer()
                        sig_open = sum(temp_lexer.count_braces(sl)[0] for sl in sig_lines)
                        sig_close = sum(temp_lexer.count_braces(sl)[1] for sl in sig_lines)
                        base_depth = current_depth + (sig_open - sig_close)

                        if should_keep:
                            out.extend(pending_header_lines)
                            for phl in pending_header_lines:
                                op, cl = lexer.count_braces(phl)
                                current_depth += op - cl
                        else:
                            folded_head = raw_line[:body_brace_idx] + f"{{ {comment_token} }}"
                            if raw_line.rstrip().endswith(";"):
                                folded_head += ";"
                            elif raw_line.rstrip().endswith(","):
                                folded_head += ","
                            pending_header_lines[-1] = folded_head
                            out.extend(pending_header_lines)
                            fold_depth = base_depth
                            current_depth = base_depth + 1
                            in_folding = True

                        pending_header_lines = []
                        pending_name = None
                        pending_kind = None
                        arrow_seen = False
                        continue
                    elif ";" in clean_line and not has_body_brace:
                        # Non-function variable assignment or ternary expression (e.g. gramBalanceDeduct)
                        out.extend(pending_header_lines)
                        for phl in pending_header_lines:
                            op, cl = lexer.count_braces(phl)
                            current_depth += op - cl
                        pending_header_lines = []
                        pending_name = None
                        pending_kind = None
                        arrow_seen = False
                        continue
                    elif len(pending_header_lines) > 25:
                        out.extend(pending_header_lines)
                        for phl in pending_header_lines:
                            op, cl = lexer.count_braces(phl)
                            current_depth += op - cl
                        pending_header_lines = []
                        pending_name = None
                        pending_kind = None
                        arrow_seen = False
                        continue
                    else:
                        continue
                else:
                    # Non-arrow multiline (function foo(, method, func)
                    if "{" in clean_line:
                        body_brace_idx = raw_line.rfind("{")
                        fn_name = pending_name
                        should_keep = keep_symbols is not None and fn_name in keep_symbols

                        sig_lines = pending_header_lines[:-1] + [raw_line[:body_brace_idx]]
                        temp_lexer = BraceLexer()
                        sig_open = sum(temp_lexer.count_braces(sl)[0] for sl in sig_lines)
                        sig_close = sum(temp_lexer.count_braces(sl)[1] for sl in sig_lines)
                        base_depth = current_depth + (sig_open - sig_close)

                        if should_keep:
                            out.extend(pending_header_lines)
                            for phl in pending_header_lines:
                                op, cl = lexer.count_braces(phl)
                                current_depth += op - cl
                        else:
                            folded_last_line = re.sub(r'\{.*$', f'{{ {comment_token} }}', raw_line)
                            pending_header_lines[-1] = folded_last_line
                            out.extend(pending_header_lines)
                            fold_depth = base_depth
                            current_depth = base_depth + 1
                            in_folding = True

                        pending_header_lines = []
                        pending_name = None
                        pending_kind = None
                        continue
                    elif ";" in clean_line and "{" not in clean_line:
                        out.extend(pending_header_lines)
                        for phl in pending_header_lines:
                            op, cl = lexer.count_braces(phl)
                            current_depth += op - cl
                        pending_header_lines = []
                        pending_name = None
                        pending_kind = None
                        continue
                    elif len(pending_header_lines) > 25:
                        out.extend(pending_header_lines)
                        for phl in pending_header_lines:
                            op, cl = lexer.count_braces(phl)
                            current_depth += op - cl
                        pending_header_lines = []
                        pending_name = None
                        pending_kind = None
                        continue
                    else:
                        continue

            # 3. Check for function start
            fn_info = cls._extract_fn(raw_line)
            if fn_info:
                name, kind = fn_info

                if kind == 'arrow_multiline':
                    clean = lexer.clean_line(raw_line)
                    if "=>" in clean and clean.find("{") > clean.find("=>"):
                        kind = 'arrow_fn'
                    else:
                        pending_header_lines = [raw_line]
                        pending_name = name
                        pending_kind = 'arrow_multiline'
                        arrow_seen = "=>" in clean
                        continue

                if kind == 'arrow_fn' and "=>" not in raw_line:
                    pending_header_lines = [raw_line]
                    pending_name = name
                    pending_kind = 'arrow_multiline'
                    arrow_seen = False
                    continue

                if "{" in raw_line:
                    should_keep = keep_symbols is not None and name in keep_symbols
                    open_b, close_b = lexer.count_braces(count_src)

                    if should_keep:
                        out.append(raw_line)
                        current_depth += open_b - close_b
                    else:
                        folded_line = re.sub(r'\{.*$', f'{{ {comment_token} }}', raw_line)
                        if raw_line.rstrip().endswith(";"):
                            folded_line += ";"
                        out.append(folded_line)
                        head_src = count_src[:count_src.find("{") + 1] if "{" in count_src else count_src
                        open_b_head, _ = lexer.count_braces(head_src)
                        fold_depth = current_depth + open_b_head - 1
                        current_depth += open_b - close_b
                        if current_depth > fold_depth:
                            in_folding = True
                    continue

                if kind in ('fn_decl', 'go_func', 'rust_fn', 'method_multiline') and not raw_line.rstrip().endswith(";"):
                    pending_header_lines = [raw_line]
                    pending_name = name
                    pending_kind = 'fn_multiline'
                    continue

            # 4. Normal line
            out.append(raw_line)
            open_b, close_b = lexer.count_braces(count_src)
            current_depth += open_b - close_b

        if pending_header_lines:
            out.extend(pending_header_lines)

        return "\n".join(out)

    @classmethod
    def _skeletonize_css(cls, code: str, ext: str, keep_symbols: Optional[Set[str]] = None) -> str:
        """
        Specialized CSS / SCSS / SASS / LESS AST skeletonizer.
        Design tokens (:root, @theme, html, body, $variables, @variables) are ALWAYS preserved in full
        so AI agents always possess the complete project design palette and variables.
        Container at-rules (@media, @supports, @container, @layer) preserve structure and track depth.
        Component selectors and mixins are folded into '{ /* ... */ }' unless matching keep_symbols.
        """
        if ext == ".sass" and "{" not in code:
            return code

        lines = split_lines(code)
        out = []
        lexer = BraceLexer()
        in_folding = False
        fold_depth = 0
        current_depth = 0

        CONTAINER_RULES = ("@media", "@supports", "@container", "@layer", "@document")
        TOKEN_SELECTORS = (":root", "@theme", "html", "body")

        pending_sel = []

        for line in lines:
            raw_line = line
            clean_line = lexer.clean_line(line).strip()

            if in_folding:
                open_b, close_b = lexer.count_braces(raw_line)
                current_depth += open_b - close_b
                if current_depth <= fold_depth:
                    in_folding = False
                    trailing = ""
                    idx = raw_line.rfind("}")
                    if idx != -1 and idx < len(raw_line) - 1:
                        suffix = raw_line[idx + 1:].strip()
                        if suffix.startswith(";") or suffix.startswith(","):
                            trailing = suffix
                    if trailing and out:
                        out[-1] = out[-1] + trailing
                continue

            if pending_sel:
                pending_sel.append(raw_line)
                if "{" in clean_line:
                    full_sel = " ".join(s.strip() for s in pending_sel)
                    brace_idx = raw_line.find("{")
                    is_container = any(full_sel.strip().startswith(c) for c in CONTAINER_RULES)
                    is_token = bool(cls.TOKEN_SELECTOR_REGEX.search(full_sel))

                    matched_symbol = False
                    if keep_symbols:
                        for sym in keep_symbols:
                            clean_sym = sym.lstrip(".#")
                            if clean_sym and (clean_sym in full_sel or sym in full_sel):
                                matched_symbol = True
                                break

                    should_keep = is_container or is_token or matched_symbol
                    if should_keep:
                        out.extend(pending_sel)
                        for pl in pending_sel:
                            op, cl = lexer.count_braces(pl)
                            current_depth += op - cl
                    else:
                        head = raw_line[:brace_idx] + "{ /* ... */ }"
                        if raw_line.rstrip().endswith(";"):
                            head += ";"
                        pending_sel[-1] = head
                        out.extend(pending_sel)
                        open_b_head, _ = lexer.count_braces(raw_line[:brace_idx + 1])
                        fold_depth = current_depth + open_b_head - 1
                        open_b, close_b = lexer.count_braces(raw_line)
                        current_depth += open_b - close_b
                        if current_depth > fold_depth:
                            in_folding = True
                    pending_sel = []
                elif ";" in clean_line and "{" not in clean_line:
                    out.extend(pending_sel)
                    for pl in pending_sel:
                        op, cl = lexer.count_braces(pl)
                        current_depth += op - cl
                    pending_sel = []
                continue

            if "{" in clean_line:
                is_container = any(clean_line.startswith(c) for c in CONTAINER_RULES)
                is_token = bool(cls.TOKEN_SELECTOR_REGEX.search(clean_line))

                matched_symbol = False
                if keep_symbols:
                    for sym in keep_symbols:
                        clean_sym = sym.lstrip(".#")
                        if clean_sym and (clean_sym in clean_line or sym in clean_line):
                            matched_symbol = True
                            break

                should_keep = is_container or is_token or matched_symbol
                open_b, close_b = lexer.count_braces(raw_line)

                if should_keep:
                    out.append(raw_line)
                    current_depth += open_b - close_b
                else:
                    brace_idx = raw_line.find("{")
                    folded = raw_line[:brace_idx] + "{ /* ... */ }"
                    if raw_line.rstrip().endswith(";"):
                        folded += ";"
                    out.append(folded)
                    open_b_head, _ = lexer.count_braces(raw_line[:brace_idx + 1])
                    fold_depth = current_depth + open_b_head - 1
                    current_depth += open_b - close_b
                    if current_depth > fold_depth:
                        in_folding = True
                continue

            # Closing braces or standalone operators
            if clean_line.startswith("}"):
                out.append(raw_line)
                open_b, close_b = lexer.count_braces(raw_line)
                current_depth += open_b - close_b
                continue

            if clean_line and not clean_line.endswith(";") and not clean_line.startswith("//") and not clean_line.startswith("/*") and not clean_line.startswith("*"):
                pending_sel = [raw_line]
                continue

            out.append(raw_line)
            open_b, close_b = lexer.count_braces(raw_line)
            current_depth += open_b - close_b

        if pending_sel:
            out.extend(pending_sel)

        return "\n".join(out)

    @classmethod
    def _skeletonize_markdown(cls, code: str) -> str:
        """Structural outline for long Markdown/SKILL docs preserving headings, rules, tables & line ranges."""
        lines = split_lines(code)
        n = len(lines)
        if n == 0:
            return code

        out: List[str] = []
        i = 0

        # Preserve YAML frontmatter intact
        if lines[0].strip() == "---":
            out.append(lines[0])
            i = 1
            while i < n:
                out.append(lines[i])
                if lines[i].strip() == "---":
                    i += 1
                    break
                i += 1

        heading_indices = [idx for idx in range(i, n) if re.match(r"^#{1,6}\s+\S", lines[idx])]
        heading_end: dict = {}
        for pos, h_idx in enumerate(heading_indices):
            next_h = heading_indices[pos + 1] if pos + 1 < len(heading_indices) else n
            heading_end[h_idx] = next_h

        rule_kw_re = re.compile(r"\b(?:MUST|NEVER|IMPORTANT|WARNING|CAUTION|REQUIRED|DO NOT|ALWAYS)\b")
        bullet_re = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+")

        prose_buf: List[Tuple[int, str]] = []

        def flush_prose():
            if not prose_buf:
                return
            if len(prose_buf) <= 4:
                for _, l in prose_buf:
                    out.append(l)
            else:
                first_ln, first_txt = prose_buf[0]
                last_ln = prose_buf[-1][0]
                out.append(first_txt)
                out.append(f"<!-- ... {len(prose_buf) - 1} prose lines folded [L{first_ln + 1}-L{last_ln}] -->")
            prose_buf.clear()

        while i < n:
            line = lines[i]
            stripped = line.strip()

            fence_m = re.match(r"^(`{3,}|~{3,})(.*)$", stripped)
            if fence_m:
                flush_prose()
                fence_char = fence_m.group(1)[0]
                fence_len = len(fence_m.group(1))
                start_ln = i + 1
                block_lines = [line]
                i += 1
                while i < n:
                    block_lines.append(lines[i])
                    s2 = lines[i].strip()
                    if s2.startswith(fence_char * fence_len) and s2 == fence_char * len(s2):
                        i += 1
                        break
                    i += 1
                if len(block_lines) <= 10:
                    out.extend(block_lines)
                else:
                    end_ln = start_ln + len(block_lines) - 1
                    out.extend(block_lines[:3])
                    out.append(f"<!-- ... {len(block_lines) - 4} code lines folded [L{start_ln + 3}-L{end_ln - 1}] -->")
                    out.append(block_lines[-1])
                continue

            if re.match(r"^#{1,6}\s+\S", line):
                flush_prose()
                end_ln = heading_end.get(i, n)
                out.append(f"{line} <!-- [L{i + 1}-L{end_ln}] -->")
                i += 1
                continue

            if stripped.startswith("|") and "|" in stripped[1:]:
                flush_prose()
                tbl_start = i + 1
                tbl_rows = []
                while i < n and lines[i].strip().startswith("|"):
                    tbl_rows.append(lines[i])
                    i += 1
                if len(tbl_rows) <= 12:
                    out.extend(tbl_rows)
                else:
                    out.extend(tbl_rows[:8])
                    out.append(f"| ... ({len(tbl_rows) - 8} more rows [L{tbl_start + 8}-L{tbl_start + len(tbl_rows) - 1}]) |")
                continue

            if not stripped:
                flush_prose()
                if not out or out[-1] != "":
                    out.append("")
                i += 1
                continue

            if (bullet_re.match(line) and len(line) <= 160) or rule_kw_re.search(line):
                flush_prose()
                out.append(line)
                i += 1
                continue

            prose_buf.append((i + 1, line))
            i += 1

        flush_prose()
        return "\n".join(out)

    _PRUNE_MARKER = ".pruned"

    @classmethod
    def _prune_hourly(cls) -> None:
        """Runs ``prune`` at most once an hour, whichever process gets there."""
        marker = os.path.join(cls.CACHE_DIR, cls._PRUNE_MARKER)
        try:
            # abs(): a clock set back must not postpone pruning for months.
            if abs(time.time() - os.path.getmtime(marker)) < 3600:
                return
        except OSError:
            pass
        try:
            with open(marker, "w", encoding="utf-8") as fh:
                fh.write("")
        except OSError:
            return
        cls.prune()

    @classmethod
    def prune(cls, max_files: int = 5000, max_age_days: float = 30.0) -> int:
        """Bounds the rendered-skeleton cache and returns the removed count.

        The cache had no eviction path at all (6274 files / 35 MB on a working
        machine): every (path, symbol, dep_mode) combination stayed forever.
        Called by ``tokensafe oumv doctor --prune`` and hourly by the writer
        (the manual command alone let a real cache reach 14,000 files).
        """
        try:
            names = os.listdir(cls.CACHE_DIR)
        except OSError:
            return 0
        now = time.time()
        entries = []
        for name in names:
            if name == cls._PRUNE_MARKER:
                continue
            path = os.path.join(cls.CACHE_DIR, name)
            try:
                st = os.stat(path)
            except OSError:
                continue
            entries.append((st.st_mtime, path))
        entries.sort(reverse=True)
        removed = 0
        for idx, (mtime, path) in enumerate(entries):
            too_old = (now - mtime) > max_age_days * 86400
            over_cap = idx >= max_files
            if not (too_old or over_cap):
                continue
            try:
                os.remove(path)
                removed += 1
            except OSError:
                pass
        return removed

    @classmethod
    def get_skeleton_file(
        cls,
        original_path: str,
        target_symbol: Optional[str] = None,
        dep_mode: str = "signature",
        max_target_tokens: int = 2200,
    ) -> Tuple[Optional[str], int, int]:
        """
        Reads original_path, checks mtime cache, generates skeleton if modified or absent.
        If target_symbol is provided, applies Graph-Guided AST skeletonization retaining 1-hop dependencies.
        dep_mode: 'signature' (default; 1-hop external deps collapse to one-line signatures —
        mirrors the smart_read_file contract) or 'full' (legacy: 1-hop bodies kept intact).
        Returns: (skeleton_path_or_none, orig_tokens, skeleton_tokens)
        """
        if not original_path or not os.path.exists(original_path):
            return None, 0, 0

        try:
            current_mtime = os.path.getmtime(original_path)
            file_size = os.path.getsize(original_path)
        except Exception:
            return None, 0, 0

        # Ensure cache directory exists
        os.makedirs(cls.CACHE_DIR, exist_ok=True)
        from tokensafe.win_paths import state_key

        # Windows forbids reserved device names, trailing dots/spaces and
        # punctuation in file names; a repo basename must never abort a read.
        safe_name = re.sub(r"[^A-Za-z0-9_. -]+", "_", os.path.basename(original_path)).strip(" .") or "file"
        path_hash = hashlib.md5(state_key(original_path).encode("utf-8")).hexdigest()[:8]
        base_name = safe_name
        if target_symbol:
            safe_sym = re.sub(r"[^A-Za-z0-9_.-]+", "_", target_symbol).strip("_")[:48] or "sym"
            sym_suffix = f"_{safe_sym}_{dep_mode}"
        else:
            sym_suffix = ""
        skeleton_filename = f"{path_hash}{sym_suffix}_{base_name}"
        skeleton_path = os.path.join(cls.CACHE_DIR, skeleton_filename)
        meta_path = os.path.join(cls.CACHE_DIR, f"{path_hash}{sym_suffix}_{base_name}.meta.json")

        ext = os.path.splitext(original_path)[1].lower()
        norm_parts = [p.lower() for p in os.path.normpath(original_path).split(os.sep)]
        is_skill = os.path.basename(original_path).lower() == "skill.md" or (
            ext in (".md", ".mdx") and "skills" in norm_parts
        )
        if ext in (".md", ".mdx"):
            if os.environ.get("TOKENSAFE_MD_SKELETON", "1").strip().lower() in ("0", "false", "no", "off"):
                return None, 0, 0
            if is_skill and os.environ.get("TOKENSAFE_MD_SKELETON_SKILLS", "0").strip().lower() in ("0", "false", "no", "off"):
                return None, 0, 0

        # 1. Check incremental mtime cache
        if os.path.exists(skeleton_path) and os.path.exists(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8") as mf:
                    meta = json.load(mf)
                    # mtime alone can miss a same-tick rewrite; size guards against it
                    if (meta.get("mtime") == current_mtime and meta.get("size") == file_size
                            and meta.get("code") == cls._code_version()):
                        # Cache hit: refresh its age so eviction drops unused
                        # entries first, never the one about to be read.
                        for used in (skeleton_path, meta_path):
                            os.utime(used)
                        return skeleton_path, meta.get("orig_tokens", 0), meta.get("skel_tokens", 0)
            except Exception as _ts_exc:
                _ts_record_swallowed('skeletonizer', _ts_exc)

        # 2. Cache miss: Read and parse
        try:
            with open(original_path, "r", encoding="utf-8", errors="replace") as f:
                code = f.read()
        except Exception:
            return None, 0, 0

        lines_count = len(split_lines(code))
        if ext in (".md", ".mdx"):
            min_md_lines = 300 if is_skill else 250
            if lines_count < min_md_lines:
                return None, 0, 0
        elif lines_count < cls.MIN_SKELETON_LINES:
            return None, 0, 0

        orig_tokens = count_tokens(code)
        budget_capped = False

        # If target symbol specified, use Graph-Guided skeletonization only if symbol is present
        if target_symbol:
            try:
                from tokensafe.graph_engine import GraphEngine
                graph, _rel_path = GraphEngine.for_file(original_path)
                has_sym = bool(re.search(rf"\b{re.escape(target_symbol)}\b", code))
                if has_sym:
                    graph_content = graph.graph_guided_skeletonize(original_path, target_symbol=target_symbol, dep_mode=dep_mode)
                    skeleton_content = graph_content if graph_content else cls.skeletonize_code(code, ext)
                else:
                    skeleton_content = cls.skeletonize_code(code, ext)
            except Exception:
                skeleton_content = cls.skeletonize_code(code, ext)
            if max_target_tokens > 0 and count_tokens(skeleton_content) > max_target_tokens and count_tokens(skeleton_content) >= orig_tokens * 0.5:
                skeleton_content = cls.skeletonize_code(code, ext)
                budget_capped = True
        else:
            skeleton_content = cls.skeletonize_code(code, ext)

        # Prefetch local dependency signatures
        from tokensafe.dependency_prefetcher import DependencyPrefetcher
        prefetch_block, saved_dep_tokens = DependencyPrefetcher.prefetch_for_file(original_path)

        skel_tokens = count_tokens(skeleton_content)

        if skel_tokens >= orig_tokens * 0.7:
            return None, 0, 0

        if target_symbol and not budget_capped:
            dep_desc = "1-hop deps as signatures" if dep_mode == "signature" else "target & 1-hop dependencies kept full"
            header_comment = (
                f"// [TokenSafe Graph-Guided Skeleton for '{target_symbol}': {dep_desc}]\n\n"
            ) if ext != ".py" else (
                f"# [TokenSafe Graph-Guided Skeleton for '{target_symbol}': {dep_desc}]\n\n"
            )
        elif budget_capped:
            header_comment = (
                f"// [TOCP AST Skeleton: symbol '{target_symbol}' exceeds single-target budget; inspect a specific method or narrow line range]\n\n"
            ) if ext != ".py" else (
                f"# [TOCP AST Skeleton: symbol '{target_symbol}' exceeds single-target budget; inspect a specific method or narrow line range]\n\n"
            )
        elif ext in (".md", ".mdx"):
            header_comment = (
                f"<!-- [TOCP Outline: {lines_count} lines folded to headings] -->\n"
                f"<!-- [For a section call smart_read_file(start_line=, end_line=); for full body pass force_full=true] -->\n\n"
            )
        else:
            header_comment = (
                f"// [TOCP AST Skeleton: {lines_count} lines folded into API signatures]\n"
                f"// [For one symbol's body call smart_read_file(symbol=...); for a range call smart_read_file(start_line=, end_line=)]\n\n"
            ) if ext != ".py" else (
                f"# [TOCP AST Skeleton: {lines_count} lines folded into API signatures]\n"
                f"# [For one symbol's body call smart_read_file(symbol=...); for a range call smart_read_file(start_line=, end_line=)]\n\n"
            )

        full_content = header_comment + (prefetch_block + "\n" if prefetch_block else "") + skeleton_content

        with open(skeleton_path, "w", encoding="utf-8") as f:
            f.write(full_content)

        # Write metadata for mtime incremental caching
        with open(meta_path, "w", encoding="utf-8") as mf:
            json.dump({
                "mtime": current_mtime,
                "size": file_size,
                "code": cls._code_version(),
                "orig_tokens": orig_tokens,
                "skel_tokens": skel_tokens,
                "lines_count": lines_count
            }, mf)
        cls._prune_hourly()

        return skeleton_path, orig_tokens, skel_tokens
