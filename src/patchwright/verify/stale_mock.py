"""Stale-mock diagnosis (ARCHITECTURE.md 6.5): is a failing test outdated, or is the code broken?

Test files are parsed, never imported. Anything that is not clear-cut is AMBIGUOUS.
"""

import ast
import difflib
import posixpath
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, NamedTuple

import libcst as cst

# The engine's own mock rewriter is reused so that both passes follow exactly the same rules.
from patchwright.patch.sync import (
    _MOCK_ASSERTION_METHODS,
    _is_test_file,
    _PairedTestSyncTransformer,
)
from patchwright.schemas.models import (
    ChangeSpec,
    FilePatch,
    PatchPlan,
    PatchRole,
    RuleKind,
    Span,
    StaleMockDiagnosis,
)
from patchwright.verify.l1_static import (
    REMOVED_SYMBOL_KINDS,
    _is_mock_target_call,
    parse,
    used_symbols,
)

Function = ast.FunctionDef | ast.AsyncFunctionDef
Classification = Literal["STALE_MOCK", "CODE_BROKEN", "AMBIGUOUS"]
# For these rules kwarg_map holds literal values (e.g. model ids), not parameter names.
LITERAL_KINDS = {RuleKind.REPLACE_LITERAL, RuleKind.REPLACE_API_VERSION_PIN}
CALL_ARGS = {"call_args", "call_args_list"}
SETUP_METHODS = {"setUp", "asyncSetUp", "setUpClass", "setup_method", "setup_class"}

SUMMARY_LINE = re.compile(r"^(?:FAILED|ERROR) (\S+\.py(?:::.*?)?)(?: - .*)?$", re.MULTILINE)
SECTION_LINE = re.compile(r"^(?:_{3,} (.+?) _{3,}|=+ .+ =+)$", re.MULTILINE)
TRACEBACK_LINE = re.compile(
    r'^(\S+\.py):(\d+): |^(?:E +)? *File "([^"]+\.py)", line (\d+)', re.MULTILINE
)

# What a connection attempt looks like under `--network none`.
BLOCKED_NETWORK = ("Temporary failure in name resolution", "Network is unreachable")


@dataclass
class LegacyNames:
    """Old SDK names from the ChangeSpec, mapped to whether a rule lets tests be rewritten."""

    symbols: dict[str, bool] = field(default_factory=dict)
    params: dict[str, bool] = field(default_factory=dict)


class Failure(NamedTuple):
    test_id: str
    has_traceback: bool
    test_lines: list[tuple[str, int]]  # traceback locations in test files
    app_lines: list[tuple[str, int]]  # traceback locations in the customer's own code
    reached_network: bool  # the base tests passed offline, so some mock stopped intercepting


class Scope(NamedTuple):
    """A piece of test code that runs as part of the failing test."""

    file: str
    node: ast.AST
    resolved: set[tuple[str, int]]  # alias-resolved (symbol, line) pairs of the whole file


class Evidence(NamedTuple):
    span: Span
    rewrite_allowed: bool
    explains_failure: bool
    reason: str


def legacy_names(spec: ChangeSpec) -> LegacyNames:
    names = LegacyNames()
    for rule in spec.deterministic_codemod_rule:
        allowed = rule.paired_test_rewrites
        if rule.kind in REMOVED_SYMBOL_KINDS and rule.match_symbol != rule.new_symbol:
            names.symbols[rule.match_symbol] = names.symbols.get(rule.match_symbol, False) | allowed
        if rule.kind not in LITERAL_KINDS:
            for param in (*rule.kwarg_map, *rule.drop_kwargs):
                names.params[param] = names.params.get(param, False) | allowed
    if delta := spec.contract_schema_delta:
        for param in (*delta.removed_request_params, *delta.renamed_request_params):
            names.params.setdefault(param, False)
    return names


# ---------- Reading pytest output ----------
def repo_path(path: str) -> str | None:
    """Path relative to the repo, or None for the stdlib, the venv and anything outside it."""
    full = posixpath.normpath(posixpath.join("/work", path))
    return full.removeprefix("/work/") if full.startswith("/work/") else None


def is_test_code(file: str) -> bool:
    return _is_test_file(file) or Path(file).name == "conftest.py"


def section_title(test_id: str) -> str:
    """The name pytest prints above a traceback: `TestA.test_b[x]`, or the path for a module."""
    test, bracket, params = test_id.partition("[")
    file, _, name = test.partition("::")
    return name.replace("::", ".") + bracket + params if name else file


def parse_failures(output: str) -> list[Failure]:
    parts = SECTION_LINE.split(output)
    sections = list(zip(parts[1::2], parts[2::2], strict=True))
    failures = []
    for test_id in dict.fromkeys(SUMMARY_LINE.findall(output)):
        title = section_title(test_id)
        bodies = [b for t, b in sections if t and (t == title or t.endswith(f" {title}"))]
        text = "\n".join(bodies)
        test_lines, app_lines = [], []
        for path, line, native_path, native_line in TRACEBACK_LINE.findall(text):
            if file := repo_path(path or native_path):
                lines = test_lines if is_test_code(file) else app_lines
                lines.append((file, int(line or native_line)))
        reached_network = any(message in text for message in BLOCKED_NETWORK)
        failures.append(Failure(test_id, bool(bodies), test_lines, app_lines, reached_network))
    return failures


# ---------- Finding the code that belongs to a failing test ----------
def fixture_scopes(scope_file: str, tree: ast.Module) -> dict[str, tuple[Scope, bool]]:
    """Fixtures defined in a module: name -> (scope, autouse)."""
    resolved = set(used_symbols(tree))
    fixtures = {}
    for node in ast.walk(tree):
        if isinstance(node, Function):
            decorators = [ast.unparse(d) for d in node.decorator_list]
            if any(re.match(r"(\w+\.)?fixture\b", d) for d in decorators):
                autouse = any("autouse=True" in d for d in decorators)
                fixtures[node.name] = (Scope(scope_file, node, resolved), autouse)
    return fixtures


def visible_fixtures(repo: Path, file: str, tree: ast.Module) -> dict[str, tuple[Scope, bool]]:
    """Fixtures a test can use. Closer conftest.py files and the module itself take priority."""
    fixtures = {}
    for folder in reversed(Path(file).parents):
        conftest = (folder / "conftest.py").as_posix()
        if (repo / conftest).is_file() and (conftest_tree := parse(repo / conftest)):
            fixtures.update(fixture_scopes(conftest, conftest_tree))
    fixtures.update(fixture_scopes(file, tree))
    return fixtures


def test_scopes(repo: Path, test_id: str) -> list[Scope] | None:
    """The test function, its class decorators and setup, and its fixtures. None if not found."""
    file, *names = test_id.split("[")[0].split("::")
    if repo_path(file) != file or not (repo / file).is_file():
        return None
    tree = parse(repo / file)
    if tree is None:
        return None
    if not names:  # the module itself failed to import, so no test function ran
        return []

    resolved = set(used_symbols(tree))
    nodes: list[ast.AST] = []
    body = tree.body
    for name in names:
        found = [n for n in body if isinstance(n, Function | ast.ClassDef) and n.name == name]
        node = found[0] if found else None
        if node is None:
            return None
        if isinstance(node, ast.ClassDef):
            nodes += node.decorator_list
            nodes += [n for n in node.body if getattr(n, "name", None) in SETUP_METHODS]
            body = node.body
        else:
            nodes.append(node)

    scopes = [Scope(file, node, resolved) for node in nodes]
    fixtures = visible_fixtures(repo, file, tree)
    wanted = [name for name, (_, autouse) in fixtures.items() if autouse]
    wanted += [arg.arg for node in nodes for arg in argument_nodes(node)]
    used = set()
    while wanted:
        name = wanted.pop()
        if name in fixtures and name not in used:
            used.add(name)
            scopes.append(fixtures[name][0])
            wanted += [arg.arg for arg in argument_nodes(fixtures[name][0].node)]
    return scopes


def argument_nodes(node: ast.AST) -> list[ast.arg]:
    return [*node.args.args, *node.args.kwonlyargs] if isinstance(node, Function) else []


# ---------- Finding stale evidence ----------
def make_span(file: str, node: ast.expr) -> Span:
    return Span(
        file=file,
        start_line=node.lineno,
        start_col=node.col_offset,
        end_line=node.end_lineno or node.lineno,
        end_col=node.end_col_offset or node.col_offset,
    )


def stale_target(call: ast.Call, scope: Scope, symbols: dict[str, bool]) -> str | None:
    """The removed symbol named by patch("a.b"), patch.object(a, "b") or monkeypatch.setattr."""
    if not call.args or not _is_mock_target_call(call.func):
        return None
    target = call.args[0]
    attribute = call.args[1] if len(call.args) > 1 else None
    for symbol in symbols:
        if isinstance(target, ast.Constant) and isinstance(target.value, str):
            # "chat.openai.ChatCompletion.create" patches the SDK through an application module.
            if target.value == symbol or target.value.endswith(f".{symbol}"):
                return symbol
        elif isinstance(attribute, ast.Constant):
            owner, _, name = symbol.rpartition(".")
            if attribute.value == name and (owner, target.lineno) in scope.resolved:
                return symbol
    return None


def stale_kwarg(call: ast.Call, params: dict[str, bool]) -> str | None:
    """An old parameter expected by assert_called_with(old=...) or assert_has_calls([call(...)])."""
    if not isinstance(call.func, ast.Attribute):
        return None
    keywords = []
    if call.func.attr in _MOCK_ASSERTION_METHODS:
        keywords = call.keywords
    elif call.func.attr == "assert_has_calls":
        inner = [n for n in ast.walk(call) if isinstance(n, ast.Call) and n is not call]
        expected = [n for n in inner if ast.unparse(n.func).split(".")[-1] == "call"]
        keywords = [keyword for n in expected for keyword in n.keywords]
    return next((k.arg for k in keywords if k.arg in params), None)


def mock_evidence(scope: Scope, failure: Failure, names: LegacyNames) -> Iterator[Evidence]:
    """Stale mock targets and assertions. They explain the failure only if it happened there."""
    for call in [n for n in ast.walk(scope.node) if isinstance(n, ast.Call)]:
        span = make_span(scope.file, call)
        failed_here = any(
            file == scope.file and span.start_line <= line <= span.end_line
            for file, line in failure.test_lines
        )
        if symbol := stale_target(call, scope, names.symbols):
            # A @patch decorator fails before the test starts, leaving no repo line at all.
            failed_before_test = not failure.test_lines and not failure.app_lines
            # Newer SDKs keep the old name as a stub: patching it succeeds but intercepts nothing.
            explains = failed_here or failed_before_test or failure.reached_network
            yield Evidence(span, names.symbols[symbol], explains, f"mock targets removed {symbol}")
        elif param := stale_kwarg(call, names.params):
            reason = f"assertion expects old parameter `{param}`"
            yield Evidence(span, names.params[param], failed_here, reason)


def failing_statement(scope: Scope, failure: Failure) -> ast.stmt | None:
    """The smallest statement of this scope that the traceback points at."""
    lines = {line for file, line in failure.test_lines if file == scope.file}
    covering = [
        node
        for node in ast.walk(scope.node)
        if isinstance(node, ast.stmt)
        and node is not scope.node
        and any(node.lineno <= line <= (node.end_lineno or node.lineno) for line in lines)
    ]
    return min(covering, key=lambda n: (n.end_lineno or n.lineno) - n.lineno, default=None)


def data_evidence(
    scopes: list[Scope], failure: Failure, params: dict[str, bool]
) -> Iterator[Evidence]:
    """Old parameters in the failing statement's `call_args` checks or in dicts that it uses."""
    for scope in scopes:
        statement = failing_statement(scope, failure)
        if statement is None:
            continue
        nodes = list(ast.walk(statement))
        if any(isinstance(n, ast.Attribute) and n.attr in CALL_ARGS for n in nodes):
            for node in nodes:
                if isinstance(node, ast.Constant) and node.value in params:
                    reason = f"call_args check reads old parameter `{node.value}`"
                    yield Evidence(make_span(scope.file, node), params[node.value], True, reason)
        used_names = {n.id for n in nodes if isinstance(n, ast.Name)}
        for source, node in dict_sources(scopes, scope, statement, used_names):
            for item in [n for n in ast.walk(node) if isinstance(n, ast.Dict)]:
                for key in item.keys:
                    if isinstance(key, ast.Constant) and key.value in params:
                        reason = f"fixture data contains old key `{key.value}`"
                        yield Evidence(make_span(source, item), params[key.value], True, reason)


def dict_sources(
    scopes: list[Scope], current: Scope, statement: ast.stmt, used_names: set[str]
) -> Iterator[tuple[str, ast.AST]]:
    """The statement itself, plus the fixtures and local variables whose names it mentions."""
    yield current.file, statement
    for scope in scopes:
        if isinstance(scope.node, Function) and scope.node.name in used_names:
            yield scope.file, scope.node
    for node in ast.walk(current.node):
        if not isinstance(node, ast.Assign) or node is statement:
            continue
        if any(isinstance(t, ast.Name) and t.id in used_names for t in node.targets):
            yield current.file, node.value


# ---------- Classification ----------
def diagnose_test(
    repo: Path, failure: Failure, names: LegacyNames
) -> tuple[Classification, list[Span], str]:
    """Classify one failing test as (classification, stale spans, explanation)."""
    scopes = test_scopes(repo, failure.test_id)
    if scopes is None or not failure.has_traceback:
        return "AMBIGUOUS", [], "the test or its traceback could not be located"
    evidence = [item for scope in scopes for item in mock_evidence(scope, failure, names)]
    evidence += data_evidence(scopes, failure, names.params)
    if not evidence:
        where = "application code" if failure.app_lines else "the test"
        return "CODE_BROKEN", [], f"fails in {where} with no stale mock evidence"

    explaining = [item for item in evidence if item.explains_failure]
    spans = [item.span for item in explaining or evidence]
    reasons = "; ".join(dict.fromkeys(item.reason for item in explaining or evidence))
    if failure.app_lines and not (failure.reached_network and explaining):
        return "AMBIGUOUS", spans, f"{reasons}, but the traceback goes through application code"
    if not explaining:
        return "AMBIGUOUS", spans, f"{reasons}, but the test failed somewhere else"
    if not all(item.rewrite_allowed for item in explaining):
        return "AMBIGUOUS", spans, f"{reasons}, but no rule allows rewriting the test"
    return "STALE_MOCK", spans, reasons


def diagnose(repo: Path, output: str, spec: ChangeSpec) -> StaleMockDiagnosis:
    """Diagnose a failed patched run. Only call this when the base tests passed."""
    failures = parse_failures(output)
    if not failures:
        return StaleMockDiagnosis(
            classification="AMBIGUOUS", explanation="pytest failed without naming a failing test"
        )
    names = legacy_names(spec)
    results = [diagnose_test(repo, failure, names) for failure in failures]
    found = {classification for classification, _, _ in results}
    return StaleMockDiagnosis(
        classification=results[0][0] if len(found) == 1 else "AMBIGUOUS",
        failing_tests=[failure.test_id for failure in failures],
        stale_assertions=list(dict.fromkeys(span for _, spans, _ in results for span in spans)),
        explanation="\n".join(
            f"{failure.test_id}: {text}"
            for failure, (_, _, text) in zip(failures, results, strict=True)
        ),
    )


# ---------- Authorized repair ----------
def authorized_rewrites(
    repo: Path, diagnosis: StaleMockDiagnosis, spec: ChangeSpec, plan: PatchPlan
) -> dict[str, str]:
    """New text of each test file, or {} unless every edit is inside a TEST_MOCK span."""
    if diagnosis.classification != "STALE_MOCK":
        return {}

    def authorized(file: str, start: int, end: int) -> bool:
        return any(
            span.role == PatchRole.TEST_MOCK
            and span.file == file
            and span.start_line <= start
            and end <= span.end_line
            for span in plan.authorized_spans
        )

    if not all(authorized(s.file, s.start_line, s.end_line) for s in diagnosis.stale_assertions):
        return {}
    rewrites = {}
    for file in sorted({span.file for span in diagnosis.stale_assertions}):
        old = (repo / file).read_bytes().decode()
        rewriter = _PairedTestSyncTransformer(spec.deterministic_codemod_rule)
        new = cst.parse_module(old).visit(rewriter).code
        old_lines, new_lines = old.splitlines(), new.splitlines()
        if old == new or len(old_lines) != len(new_lines):
            return {}
        changed = [n for n, pair in enumerate(zip(old_lines, new_lines), 1) if pair[0] != pair[1]]
        if not all(authorized(file, line, line) for line in changed):
            return {}
        rewrites[file] = new
    return rewrites


def make_test_patch(repo: Path, file: str, new: str) -> FilePatch:
    old = (repo / file).read_bytes().decode()
    diff = difflib.unified_diff(
        old.splitlines(keepends=True), new.splitlines(keepends=True), f"a/{file}", f"b/{file}"
    )
    return FilePatch(
        file=file,
        kind="libcst_transform",
        hunks=["".join(diff)],
        role=PatchRole.TEST_MOCK,
        tier="A_deterministic",
    )
