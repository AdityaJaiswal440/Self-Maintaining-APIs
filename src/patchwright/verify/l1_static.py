"""L1 static verification (ARCHITECTURE.md 6.5). Customer code is parsed, never executed.

Every tool runs with `python -I` so that a `ruff.py` or `mypy/` inside the repo is not imported.
"""

import ast
import importlib.util
import json
import os
import re
import subprocess
import sys
import tomllib
from collections import Counter
from pathlib import Path
from typing import NamedTuple

from patchwright.patch.sync import _is_test_file
from patchwright.schemas.models import CodemodRule, RuleKind, Strict, ToolResult, ToolStatus

SKIP_DIRS = {
    ".git",
    ".patchwright",
    ".venv",
    "venv",
    "node_modules",
    "build",
    "dist",
    "__pycache__",
    "site-packages",
}
CONFIG_FILES = (
    "ruff.toml",
    ".ruff.toml",
    "pyrightconfig.json",
    "mypy.ini",
    ".mypy.ini",
    "setup.cfg",
)
REMOVED_SYMBOL_KINDS = {
    RuleKind.RENAME_ATTR_PATH,
    RuleKind.RENAME_IMPORT,
    RuleKind.GLOBAL_TO_CLIENT,
}
# These say "this may be None" or "this type is not precise enough". The old SDK had no types, so on
# correct migrated code they are noise. Removed names, wrong arguments and `r["x"]` stay errors.
IGNORED_PYRIGHT_RULES = {
    "reportArgumentType",
    "reportOptionalMemberAccess",
    "reportOptionalSubscript",
    "reportOptionalIterable",
    "reportReturnType",
    "reportPrivateImportUsage",  # the name exists, it is only not listed as public: stripe.error
}
# Not noise: the value itself is a response, given to code that needs a dict or text. Lists of
# messages are fine, because the SDK accepts its own message objects in them.
RESPONSE = r"\b(ChatCompletion(Message)?|Choice|CompletionUsage)\b"
RESPONSE_ARGUMENT = re.compile(
    rf'Argument of type "(?!list\[)[^"]*{RESPONSE}(?!.*in function "(append|insert)")'
)
# The same for `return`, but only if the value itself is a response, not a dict or list holding one.
RESPONSE_RETURNED = re.compile(
    rf'Type "([^"]*\| )?{RESPONSE}(?![^"\[]*\])[^"]*" is not assignable to return type'
)
TIMEOUT_SECONDS = 600


class L1Result(Strict):
    ruff: ToolResult
    types: ToolResult
    legacy_symbols: ToolResult

    @property
    def ok(self) -> bool:
        return self.ruff.ok and self.types.ok and self.legacy_symbols.ok

    def failures(self) -> str:
        """What each failed checker reported, as Markdown."""
        failed = [r for r in (self.ruff, self.types, self.legacy_symbols) if not r.ok]
        return "\n\n".join(f"**{r.tool}**\n\n```text\n{r.summary}\n```" for r in failed)


class Finding(NamedTuple):
    file: str  # relative to the repo root
    code: str
    message: str
    line: int


class ToolError(Exception):
    """A checker could not run, which is different from it finding problems."""


def run_tool(arguments: list[str], repo: Path) -> subprocess.CompletedProcess[str]:
    """Run a checker from Patchwright's own environment. Exit codes 0 and 1 mean it completed."""
    # `python -m <missing>` exits 1, which would look like a checker that ran and found nothing.
    if importlib.util.find_spec(arguments[0]) is None:
        raise ToolError(f"{arguments[0]} is not installed")
    command = [sys.executable, "-I", "-m", *arguments]
    try:
        result = subprocess.run(
            command, check=False, cwd=repo, capture_output=True, text=True, timeout=TIMEOUT_SECONDS
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ToolError(f"{arguments[0]} could not run: {error}") from error
    if result.returncode not in (0, 1):
        raise ToolError(
            f"{arguments[0]} exited {result.returncode}: {(result.stderr or result.stdout)[-1000:]}"
        )
    return result


def make_finding(
    repo: Path, python: Path | None, file: str, code: str, message: str, line: int
) -> Finding:
    """Strip worktree and venv locations so identical problems compare as equal."""
    path = Path(file)
    path = path.resolve().relative_to(repo.resolve()) if path.is_absolute() else path
    if python:
        message = message.replace(str(python.parent.parent), "<venv>")
    message = message.replace(str(repo.resolve()), "<repo>").replace(str(repo), "<repo>")
    return Finding(path.as_posix(), code, message, line)


def ruff_findings(repo: Path, files: list[str]) -> list[Finding]:
    if not files:
        return []
    result = run_tool(
        [
            "ruff",
            "check",
            "--no-fix",
            "--no-cache",
            "--no-force-exclude",
            "--output-format",
            "json",
            "--",
            *files,
        ],
        repo,
    )
    return [
        make_finding(
            repo,
            None,
            item["filename"],
            item["code"] or "syntax",
            item["message"],
            item["location"]["row"],
        )
        for item in json.loads(result.stdout)
        if item["code"] != "I001"  # import order: the patch engine does not sort its new import
    ]


def pyright_findings(repo: Path, files: list[str], python: Path) -> list[Finding]:
    if not files:
        return []
    result = run_tool(["pyright", "--outputjson", "--pythonpath", str(python), *files], repo)
    try:
        report = json.loads(result.stdout)
        diagnostics, analyzed = report["generalDiagnostics"], report["summary"]["filesAnalyzed"]
    except (json.JSONDecodeError, KeyError) as error:
        raise ToolError(f"pyright returned unreadable output: {result.stdout[:500]}") from error
    # The repo's `exclude` setting applies even to files we name, and would look like a clean pass.
    if analyzed < len(files):
        raise ToolError(f"pyright analyzed only {analyzed} of {len(files)} files (check `exclude`)")
    return [
        make_finding(
            repo,
            python,
            item["file"],
            item.get("rule", ""),
            item["message"],
            item["range"]["start"]["line"] + 1,
        )
        for item in diagnostics
        if item["severity"] == "error"
        and (
            item.get("rule") not in IGNORED_PYRIGHT_RULES
            or RESPONSE_ARGUMENT.match(item["message"])
            or RESPONSE_RETURNED.match(item["message"])
        )
    ]


def mypy_findings(repo: Path, files: list[str], python: Path) -> list[Finding]:
    if not files:
        return []
    # The repo's mypy config is ignored on both sides: its `plugins` setting would execute repo code.
    arguments = [
        "mypy",
        "--config-file",
        os.devnull,
        "--no-incremental",
        "--cache-dir",
        os.devnull,
        "--no-error-summary",
        "--python-executable",
        str(python),
        *files,
    ]
    result = run_tool(arguments, repo)
    matches = (
        re.match(r"(.+?):(\d+): error: (.*?)(?:  \[([\w-]+)\])?$", line)
        for line in result.stdout.splitlines()
    )
    findings = [make_finding(repo, python, m[1], m[4] or "", m[3], int(m[2])) for m in matches if m]
    if result.returncode == 1 and not findings:
        raise ToolError(f"mypy failed without readable errors: {result.stderr or result.stdout}")
    return findings


def finding_key(finding: Finding) -> tuple[str, str, str]:
    """Identity without line numbers, because patches shift them (some messages contain them too)."""
    message = re.sub(r"\bline \d+", "line <n>", finding.message)
    return finding.file, finding.code, message


def new_findings(base: list[Finding], patched: list[Finding]) -> list[Finding]:
    """Findings the patch introduced."""
    remaining = Counter(finding_key(finding) for finding in base)
    new = []
    for finding in patched:
        key = finding_key(finding)
        if remaining[key] > 0:
            remaining[key] -= 1
        else:
            new.append(finding)
    return new


def make_result(tool: str, problems: list[Finding]) -> ToolResult:
    summary = "\n".join(f"{f.file}:{f.line} {f.code} {f.message}" for f in problems[:20])
    status = ToolStatus.FAIL if problems else ToolStatus.PASS
    return ToolResult(
        tool=tool, status=status, ok=not problems, new_errors=len(problems), summary=summary
    )


def error_result(tool: str, message: str) -> ToolResult:
    return ToolResult(tool=tool, status=ToolStatus.FAIL, ok=False, summary=message)


def repo_files(repo: Path) -> list[str]:
    """Regular files in the repo, skipping vendored directories and dangling symlinks."""
    files = []
    for folder, subfolders, names in os.walk(repo):
        subfolders[:] = [name for name in subfolders if name not in SKIP_DIRS]
        paths = (Path(folder, name) for name in names)
        files += [path.relative_to(repo).as_posix() for path in paths if path.is_file()]
    return sorted(files)


def python_files(repo: Path) -> list[str]:
    return [file for file in repo_files(repo) if file.endswith(".py")]


def is_test_code(file: str) -> bool:
    return _is_test_file(file) or Path(file).name == "conftest.py"


def parse(path: Path) -> ast.Module | None:
    try:
        return ast.parse(path.read_bytes())
    except (SyntaxError, ValueError):
        return None


def module_name(file: str) -> str:
    parts = list(Path(file).with_suffix("").parts)
    if parts and parts[0] == "src":
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def imported_modules(tree: ast.Module, file: str) -> set[str]:
    package = module_name(file).split(".")
    if Path(file).name != "__init__.py":
        package = package[:-1]
    modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            prefix = package[: max(0, len(package) - node.level + 1)] if node.level else []
            source = ".".join([*prefix, *([node.module] if node.module else [])])
            if source:
                modules.add(source)
                modules.update(f"{source}.{alias.name}" for alias in node.names)
    return modules


def direct_importers(repo: Path, changed_files: list[str]) -> set[str]:
    targets = {module_name(file) for file in changed_files} - {""}
    importers = set()
    for file in python_files(repo):
        tree = parse(repo / file)
        if tree and targets & imported_modules(tree, file):
            importers.add(file)
    return importers


def sdk_importers(repo: Path, rules: list[CodemodRule]) -> set[str]:
    """Files that import the SDK. They get the new version even if the patch does not touch them."""
    sdks = {rule.match_symbol.split(".")[0] for rule in rules}
    trees = ((file, parse(repo / file)) for file in python_files(repo))
    return {
        file
        for file, tree in trees
        if tree and any(name.split(".")[0] in sdks for name in imported_modules(tree, file))
    }


def dotted_name(node: ast.expr, aliases: dict[str, str]) -> str | None:
    if isinstance(node, ast.Name):
        return aliases.get(node.id)
    if isinstance(node, ast.Attribute) and (parent := dotted_name(node.value, aliases)):
        return f"{parent}.{node.attr}"
    return None


def _is_mock_target_call(func: ast.expr) -> bool:
    """Return True if call targets mock.patch / mocker.patch / monkeypatch.setattr / import_module."""
    if isinstance(func, ast.Name):
        return func.id in {"patch", "setattr", "import_module"}
    if isinstance(func, ast.Attribute):
        if func.attr in {"patch", "setattr", "import_module"}:
            return True
        if (
            func.attr == "object"
            and isinstance(func.value, ast.Attribute | ast.Name)
            and getattr(func.value, "id", getattr(func.value, "attr", None)) == "patch"
        ):
            return True
    return False


def used_symbols(tree: ast.Module) -> list[tuple[str, int]]:
    """Alias-resolved AST symbols plus mock-patch string targets (excluding docstrings/logs)."""
    aliases: dict[str, str] = {}
    symbols: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                aliases[alias.asname or alias.name.split(".")[0]] = (
                    alias.name if alias.asname else alias.name.split(".")[0]
                )
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for alias in node.names:
                aliases[alias.asname or alias.name] = f"{node.module}.{alias.name}"
                symbols.append((f"{node.module}.{alias.name}", node.lineno))
    for node in ast.walk(tree):
        if isinstance(node, (ast.Name, ast.Attribute)) and (name := dotted_name(node, aliases)):
            symbols.append((name, node.lineno))
        elif isinstance(node, ast.Call) and _is_mock_target_call(node.func):
            for arg in node.args[:1]:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    symbols.append((arg.value, arg.lineno))
            for kw in node.keywords:
                if (
                    kw.arg in {"target", "name"}
                    and isinstance(kw.value, ast.Constant)
                    and isinstance(kw.value.value, str)
                ):
                    symbols.append((kw.value.value, kw.value.lineno))
    return symbols


def legacy_symbol_findings(
    repo: Path, rules: list[CodemodRule], changed_files: list[str]
) -> list[Finding]:
    """Scan the whole patched repo: any leftover removed symbol breaks under the new SDK."""
    legacy = {
        rule.match_symbol
        for rule in rules
        if rule.kind in REMOVED_SYMBOL_KINDS and rule.match_symbol != rule.new_symbol
    }
    findings = set()
    for file in python_files(repo):
        tree = parse(repo / file)
        if tree is None:
            if file in changed_files:
                findings.add(Finding(file, "unparseable", "changed file cannot be parsed", 1))
            continue
        for name, line in used_symbols(tree):
            for symbol in legacy:
                if name == symbol or name.startswith(f"{symbol}."):
                    findings.add(Finding(file, "legacy-symbol", f"{symbol} is still used", line))
    return sorted(findings)


def pyproject_tools(path: Path) -> object:
    """Checker settings only, so that e.g. a dependency bump does not count as a config change."""
    text = path.read_text(errors="replace")
    try:
        tools = tomllib.loads(text).get("tool", {})
    except tomllib.TOMLDecodeError:
        return text
    return {name: tools[name] for name in ("ruff", "pyright", "mypy") if name in tools}


def tool_config(repo: Path) -> dict[str, object]:
    """Checker configuration anywhere in the repo (ruff also reads nested config files)."""
    config: dict[str, object] = {}
    for file in repo_files(repo):
        name = Path(file).name
        if name in CONFIG_FILES:
            config[file] = (repo / file).read_bytes()
        elif name == "pyproject.toml" and (tools := pyproject_tools(repo / file)):
            config[file] = tools
    return config


def check_ruff(base_repo: Path, patched_repo: Path, files: list[str]) -> ToolResult:
    try:
        base = ruff_findings(base_repo, [f for f in files if (base_repo / f).is_file()])
        patched = ruff_findings(patched_repo, [f for f in files if (patched_repo / f).is_file()])
    except (ToolError, ValueError) as error:
        return error_result("ruff", str(error))
    return make_result("ruff", new_findings(base, patched))


def check_types(
    base_repo: Path, patched_repo: Path, files: list[str], base_python: Path, target_python: Path
) -> ToolResult:
    """Base code is checked against the base SDK, patched code against the target SDK."""
    base_files = [f for f in files if (base_repo / f).is_file()]
    patched_files = [f for f in files if (patched_repo / f).is_file()]
    failures = []
    # Both sides always use the same checker. mypy is tried only if pyright cannot run.
    for tool, checker in (("pyright", pyright_findings), ("mypy", mypy_findings)):
        try:
            base = checker(base_repo, base_files, base_python)
            patched = checker(patched_repo, patched_files, target_python)
        except (ToolError, ValueError) as error:
            failures.append(str(error))
            continue
        return make_result(tool, new_findings(base, patched))
    return error_result("pyright", "\n".join(failures))


def run_l1(
    base_repo: Path,
    patched_repo: Path,
    changed_files: list[str],
    rules: list[CodemodRule],
    base_python: Path,
    target_python: Path,
) -> L1Result:
    changed = [file for file in changed_files if file.endswith((".py", ".pyi"))]
    legacy = make_result("legacy_symbols", legacy_symbol_findings(patched_repo, rules, changed))
    if tool_config(base_repo) != tool_config(patched_repo):
        message = "Lint/type-check configuration differs between base and patched, so results are not comparable"
        return L1Result(
            ruff=error_result("ruff", message),
            types=error_result("pyright", message),
            legacy_symbols=legacy,
        )
    affected = {
        *changed,
        *direct_importers(base_repo, changed),
        *direct_importers(patched_repo, changed),
        *sdk_importers(patched_repo, rules),
    }
    # Tests are not type-checked: L2 runs them, and mocks are rarely typed like the real SDK.
    typed_files = sorted(file for file in affected if not is_test_code(file))
    types = check_types(base_repo, patched_repo, typed_files, base_python, target_python)
    return L1Result(
        ruff=check_ruff(base_repo, patched_repo, changed), types=types, legacy_symbols=legacy
    )
