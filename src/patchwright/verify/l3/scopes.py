"""Scope-aware name resolution for one Python file (Section 6.5, L3).

L3 may only treat `client.x.y()` as an SDK call if `client` is provably the SDK client at that
point. Names are looked up the way Python does it (parameters, locals, enclosing functions,
module), every binding of the name must agree, and the client must certainly have been assigned.
Anything else resolves to None, which callers treat as "unknown", never as a match.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from dataclasses import dataclass, field

FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


@dataclass(eq=False)
class Binding:
    """One place that gives a name (or `self.x`) a value."""

    kind: str  # "import" | "value" | "param" | "def" | "other"
    node: ast.AST
    dotted: str = ""  # import: what the name stands for
    value: ast.expr | None = None
    annotation: ast.expr | None = None


@dataclass(eq=False)
class Scope:
    node: ast.AST
    kind: str  # "module" | "function" | "class" | "comprehension"
    parent: Scope | None
    bindings: dict[str, list[Binding]] = field(default_factory=dict)
    global_names: set[str] = field(default_factory=set)
    nonlocal_names: set[str] = field(default_factory=set)
    star_imports: list[ast.ImportFrom] = field(default_factory=list)


@dataclass(frozen=True)
class Resolved:
    """`openai.OpenAI` is the class; with `is_instance` it is an object made from it."""

    dotted: str
    is_instance: bool = False


class FileScopes:
    """Name lookup for every expression in one parsed file."""

    def __init__(self, tree: ast.Module, client_classes: frozenset[str]) -> None:
        self.tree = tree
        self.client_classes = client_classes
        self.module = Scope(tree, "module", None)
        self.parents: dict[ast.AST, ast.AST] = {}
        self.scope_of: dict[ast.AST, Scope] = {}
        self.attribute_stores: list[tuple[ast.Attribute, Binding]] = []
        self._direct: dict[ast.AST, Binding] = {}  # target node -> binding with a known value
        self._nonlocal: list[tuple[Scope, str, Binding]] = []
        self._visit_all(tree.body, self.module, tree)
        for scope, name, binding in self._nonlocal:  # the outer function is only complete now
            home = self._home(name, scope) or scope
            home.bindings.setdefault(name, []).append(binding)

    # ---------- building ----------
    def _visit_all(self, nodes: list, scope: Scope, parent: ast.AST) -> None:
        for node in nodes:
            if node is not None:
                self._visit(node, scope, parent)

    def _bind(self, scope: Scope, name: str, binding: Binding) -> None:
        while scope.kind == "comprehension" and isinstance(binding.node, ast.NamedExpr):
            scope = scope.parent or scope  # := inside a comprehension binds outside it
        if name in scope.global_names:
            scope = self.module
        elif name in scope.nonlocal_names:
            self._nonlocal.append((scope, name, binding))
            return
        scope.bindings.setdefault(name, []).append(binding)

    def _visit(self, node: ast.AST, scope: Scope, parent: ast.AST) -> None:
        self.parents[node], self.scope_of[node] = parent, scope
        if isinstance(node, FunctionNode | ast.Lambda):
            self._visit_function(node, scope)
            return
        if isinstance(node, ast.ClassDef):
            self._bind(scope, node.name, Binding("def", node))
            outer = [*node.decorator_list, *node.bases, *node.keywords]
            self._visit_all(outer, scope, node)
            self._visit_all(node.body, Scope(node, "class", scope), node)
            return
        if isinstance(node, _COMPREHENSIONS):
            inner = Scope(node, "comprehension", scope)
            for index, generator in enumerate(node.generators):
                self.parents[generator], self.scope_of[generator] = node, inner
                self._visit(generator.iter, inner if index else scope, generator)
                self._visit_all([generator.target, *generator.ifs], inner, generator)
            values = [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]
            self._visit_all(values, inner, node)
            return
        self._note_values(node)
        self._bind_statement(node, scope)
        self._visit_all(list(ast.iter_child_nodes(node)), scope, node)

    def _visit_function(self, node: FunctionNode | ast.Lambda, scope: Scope) -> None:
        inner = Scope(node, "function", scope)
        args = node.args
        self.parents[args], self.scope_of[args] = node, scope
        self._visit_all([*args.defaults, *args.kw_defaults], scope, args)
        for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
            inner.bindings[arg.arg] = [Binding("param", arg, annotation=arg.annotation)]
            self._visit(arg, scope, args)
        for arg in filter(None, [args.vararg, args.kwarg]):  # *args / **kwargs hold containers
            inner.bindings[arg.arg] = [Binding("other", arg)]
            self._visit(arg, scope, args)
        if isinstance(node, ast.Lambda):
            self._visit(node.body, inner, node)
            return
        self._bind(scope, node.name, Binding("def", node))
        self._visit_all([*node.decorator_list, node.returns], scope, node)
        self._visit_all(node.body, inner, node)

    def _note_values(self, node: ast.AST) -> None:
        """Remember the value of simple `target = value` forms before their targets are visited."""
        if isinstance(node, ast.Assign):
            for target in node.targets:
                self._direct[target] = Binding("value", node, value=node.value)
        elif isinstance(node, ast.AnnAssign | ast.NamedExpr):
            annotation = node.annotation if isinstance(node, ast.AnnAssign) else None
            self._direct[node.target] = Binding(
                "value", node, value=node.value, annotation=annotation
            )
        elif isinstance(node, ast.With | ast.AsyncWith):
            for item in node.items:
                if item.optional_vars is not None:
                    self._direct[item.optional_vars] = Binding(
                        "value", node, value=item.context_expr
                    )

    def _bind_statement(self, node: ast.AST, scope: Scope) -> None:
        if isinstance(node, ast.Global):
            scope.global_names.update(node.names)
        elif isinstance(node, ast.Nonlocal):
            scope.nonlocal_names.update(node.names)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                full = alias.name if alias.asname else alias.name.split(".")[0]
                self._bind(scope, alias.asname or full, Binding("import", node, dotted=full))
        elif isinstance(node, ast.ImportFrom):
            module = "." * node.level + (node.module or "")
            for alias in node.names:
                if alias.name == "*":
                    scope.star_imports.append(node)
                    continue
                full = f"{module}.{alias.name}"
                self._bind(scope, alias.asname or alias.name, Binding("import", node, dotted=full))
        elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            self._bind(scope, node.id, self._direct.get(node) or Binding("other", node))
        elif isinstance(node, ast.Attribute) and not isinstance(node.ctx, ast.Load):
            store = self._direct.get(node) or Binding("other", node)
            self.attribute_stores.append((node, store))
        elif isinstance(node, ast.ExceptHandler | ast.MatchAs | ast.MatchStar) and node.name:
            self._bind(scope, node.name, Binding("other", node))
        elif isinstance(node, ast.MatchMapping) and node.rest:
            self._bind(scope, node.rest, Binding("other", node))

    # ---------- looking names up ----------
    def _home(self, name: str, scope: Scope) -> Scope | None:
        """The scope whose binding a use of `name` inside `scope` refers to."""
        current: Scope | None = scope
        while current is not None:
            if name in current.global_names:
                return self.module if name in self.module.bindings else None
            visible = current.kind != "class" or current is scope
            if visible and name in current.bindings and name not in current.nonlocal_names:
                return current
            current = current.parent
        return None

    def bindings_of(self, node: ast.Name) -> tuple[Scope, list[Binding]] | None:
        home = self._home(node.id, self.scope_of[node])
        return (home, home.bindings[node.id]) if home else None

    def origins(self, node: ast.expr) -> list[Binding]:
        """Every binding a name or `self.x` may take its value from."""
        if isinstance(node, ast.Name):
            found = self.bindings_of(node)
            return found[1] if found else []
        if isinstance(node, ast.Attribute) and (owner := self.self_class(node.value)):
            return self._class_attribute(owner, node.attr)
        return []

    def resolve(self, node: ast.expr) -> Resolved | None:
        """What an expression provably refers to, or None if that cannot be proven."""
        return self._resolve(node, frozenset())

    def _resolve(self, node: ast.expr, seen: frozenset[ast.AST]) -> Resolved | None:
        if isinstance(node, ast.Name):
            return self._resolve_name(node, seen)
        if isinstance(node, ast.Attribute):
            owner = self.self_class(node.value)
            if owner is not None:
                return self._agree(self._class_attribute(owner, node.attr), seen)
            base = self._resolve(node.value, seen)
            return Resolved(f"{base.dotted}.{node.attr}", base.is_instance) if base else None
        if isinstance(node, ast.Call):
            callee = self._resolve(node.func, seen)
            if callee and not callee.is_instance and callee.dotted in self.client_classes:
                return Resolved(callee.dotted, is_instance=True)
        if isinstance(node, ast.NamedExpr):
            return self._resolve(node.value, seen)
        return None

    def _resolve_name(self, node: ast.Name, seen: frozenset[ast.AST]) -> Resolved | None:
        found = self.bindings_of(node)
        if found is None:
            return None
        home, bindings = found
        last_line = max(getattr(b.node, "lineno", 0) for b in bindings)
        if any(star.lineno > last_line for star in home.star_imports):
            return None  # `from x import *` may have replaced the name
        imports = [b for b in bindings if b.kind == "import"]
        if imports:  # `except ImportError: stripe = None` does not make it another module
            bindings = [b for b in bindings if not _is_none(b.value)]
        resolved = self._agree(bindings, seen)
        if resolved is not None and (
            not resolved.is_instance
            or bindings[0].kind == "param"
            or self._surely_assigned(node, home)
        ):
            return resolved
        return self._late_module_client(node, home, bindings, seen)

    def _late_module_client(
        self, use: ast.Name, home: Scope, bindings: list[Binding], seen: frozenset[ast.AST]
    ) -> Resolved | None:
        """A module-level client that is only created when the program runs.

        Either a function does it (`global client; client = OpenAI()`, with `client = None`
        before), or the `if __name__ == "__main__":` block. Every assignment must be None or the
        same kind of client, and only code inside functions may rely on it.
        """
        if home is not self.module or not self._in_function(use):
            return None
        real = [
            b
            for b in bindings
            if not _is_none(b.value) and not (isinstance(b.node, ast.AnnAssign) and not b.value)
        ]
        if not any(self._in_function(b.node) or self._in_main_block(b, use.id) for b in real):
            return None
        resolved = self._agree(real, seen)
        return resolved if resolved is not None and resolved.is_instance else None

    def _in_function(self, node: ast.AST | None) -> bool:
        while node is not None and not isinstance(node, FunctionNode | ast.Lambda):
            node = self.parents.get(node)
        return node is not None

    @staticmethod
    def is_main_block(stmt: ast.stmt) -> bool:
        return isinstance(stmt, ast.If) and _is_main_check(stmt.test)

    def _in_main_block(self, binding: Binding, name: str) -> bool:
        """Always assigned by `if __name__ == "__main__":` at the top level of the file."""
        return any(
            self.is_main_block(stmt)
            and isinstance(stmt, ast.If)
            and _block_binds(stmt.body, name)
            and any(binding.node is inner for inner in ast.walk(stmt))
            for stmt in self.tree.body
        )

    def _agree(self, bindings: list[Binding], seen: frozenset[ast.AST]) -> Resolved | None:
        """The single thing all bindings stand for; None if any is unknown or they differ."""
        results = set()
        for binding in bindings:
            if binding.node in seen:
                return None
            results.add(self._resolve_binding(binding, seen | {binding.node}))
        return results.pop() if len(results) == 1 else None

    def _resolve_binding(self, binding: Binding, seen: frozenset[ast.AST]) -> Resolved | None:
        if binding.kind == "import":
            return Resolved(binding.dotted)
        if binding.value is not None:
            resolved = self._resolve(binding.value, seen)
            if resolved is not None or _is_none(binding.value):
                return resolved
        elif binding.kind != "param":
            return None
        if binding.annotation is not None:
            annotated = self._resolve(_unquoted(binding.annotation, self), seen)
            if annotated and annotated.dotted in self.client_classes:
                return Resolved(annotated.dotted, is_instance=True)
        return None

    # ---------- self.x ----------
    def self_class(self, node: ast.expr) -> ast.ClassDef | None:
        """The class, if `node` is the `self` (or `cls`) of one of its methods."""
        if not isinstance(node, ast.Name) or (found := self.bindings_of(node)) is None:
            return None
        home, bindings = found
        method = home.node
        if len(bindings) != 1 or not isinstance(method, FunctionNode):
            return None
        owner = self.parents[method]
        params = [*method.args.posonlyargs, *method.args.args]
        is_static = any(_last_name(d) == "staticmethod" for d in method.decorator_list)
        if not params or is_static or bindings[0].node is not params[0]:
            return None
        return owner if isinstance(owner, ast.ClassDef) else None

    def _class_attribute(
        self, owner: ast.ClassDef, name: str, seen: tuple[ast.ClassDef, ...] = ()
    ) -> list[Binding]:
        """Everything assigned to `self.<name>` in a class and its base classes in this file."""
        found = [
            binding
            for target, binding in self.attribute_stores
            if target.attr == name and self.self_class(target.value) is owner
        ]
        body_scope = next((self.scope_of[stmt] for stmt in owner.body), None)
        if body_scope is not None:
            defaults = body_scope.bindings.get(name, [])
            if any(self._always_set_by_init(owner, b) for b in found):  # `client = None` is gone
                defaults = [b for b in defaults if not _is_none(b.value)]
            found += defaults
        for base in owner.bases:
            if isinstance(base, ast.Name) and (known := self.bindings_of(base)):
                for binding in known[1]:
                    if isinstance(binding.node, ast.ClassDef) and binding.node not in seen:
                        found += self._class_attribute(binding.node, name, (*seen, owner))
        return found

    def _always_set_by_init(self, owner: ast.ClassDef, binding: Binding) -> bool:
        """`self.x = ...` directly in the body of `__init__`, so every instance has it."""
        method = self.parents.get(binding.node)
        return (
            isinstance(method, ast.FunctionDef)
            and method.name == "__init__"
            and self.parents[method] is owner
        )

    # ---------- certainly assigned before use ----------
    def _surely_assigned(self, use: ast.Name, home: Scope) -> bool:
        deferred = False
        node: ast.AST = use
        while node is not home.node:
            parent = self.parents[node]
            in_with = isinstance(parent, ast.With | ast.AsyncWith) and node in parent.body
            if in_with and use.id in _targets(parent):
                return True
            if any(always_binds(stmt, use.id) for stmt in preceding(parent, node)):
                return True
            deferred = deferred or isinstance(parent, FunctionNode | ast.Lambda)
            node = parent
            if parent is home.node:
                break
        # A nested function runs later, when the enclosing body has already been executed.
        runs_later = deferred and self.scope_of[use] is not home
        return runs_later and _block_binds(getattr(home.node, "body", []), use.id)


def preceding(parent: ast.AST, node: ast.AST) -> list[ast.stmt]:
    """Statements before `node` in the same block, nearest first."""
    for _, value in ast.iter_fields(parent):
        if isinstance(value, list) and any(item is node for item in value):
            index = next(i for i, item in enumerate(value) if item is node)
            return [item for item in reversed(value[:index]) if isinstance(item, ast.stmt)]
    return []


def owner_numbers(scopes: FileScopes) -> dict[ast.AST, int]:
    """Functions, lambdas and classes, numbered in an order that patches do not change."""
    owners = (FunctionNode, ast.Lambda, ast.ClassDef)
    nodes = (node for node in ast.walk(scopes.tree) if isinstance(node, owners))
    return {node: number for number, node in enumerate(nodes, start=1)}


def same_layout(one: FileScopes, other: FileScopes) -> bool:
    """Whether both files have the same functions and classes, so their numbers can be compared."""

    def names(scopes: FileScopes) -> list[tuple[str, str]]:
        return [(type(n).__name__, getattr(n, "name", "")) for n in owner_numbers(scopes)]

    return names(one) == names(other)


def _is_none(value: ast.expr | None) -> bool:
    return isinstance(value, ast.Constant) and value.value is None


def _is_main_check(test: ast.expr) -> bool:
    if not (isinstance(test, ast.Compare) and isinstance(test.ops[0], ast.Eq)):
        return False
    sides = [test.left, *test.comparators]
    return len(sides) == 2 and {
        getattr(side, "id", None) or getattr(side, "value", None) for side in sides
    } == {"__name__", "__main__"}


def _last_name(node: ast.expr) -> str:
    return node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")


def _unquoted(annotation: ast.expr, scopes: FileScopes) -> ast.expr:
    """`client: "OpenAI"` means the same as `client: OpenAI`."""
    if not (isinstance(annotation, ast.Constant) and isinstance(annotation.value, str)):
        return annotation
    try:
        parsed = ast.parse(annotation.value, mode="eval").body
    except SyntaxError:
        return annotation
    for node in ast.walk(parsed):
        scopes.scope_of[node] = scopes.scope_of[annotation]
    return parsed


def _targets(stmt: ast.AST) -> Iterator[str]:
    """Names a simple statement (or the header of a `with`) assigns."""
    if isinstance(stmt, ast.Assign):
        targets = stmt.targets
    elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
        targets = [stmt.target]
    elif isinstance(stmt, ast.With | ast.AsyncWith):
        targets = [item.optional_vars for item in stmt.items if item.optional_vars]
    else:
        return
    yield from (target.id for target in targets if isinstance(target, ast.Name))


def _block_binds(block: list[ast.stmt], name: str) -> bool:
    return any(always_binds(stmt, name) for stmt in block)


def _binds_or_leaves(block: list[ast.stmt], name: str) -> bool:
    leaves = ast.Return | ast.Raise | ast.Continue | ast.Break
    return _block_binds(block, name) or (bool(block) and isinstance(block[-1], leaves))


def always_binds(stmt: ast.stmt, name: str) -> bool:
    """True if running past `stmt` means `name` was certainly assigned."""
    if name in _targets(stmt):
        return True
    if isinstance(stmt, ast.With | ast.AsyncWith):
        return _block_binds(stmt.body, name)
    if isinstance(stmt, ast.If):
        return _binds_or_leaves(stmt.body, name) and _binds_or_leaves(stmt.orelse, name)
    if isinstance(stmt, ast.Try):
        tried = _block_binds([*stmt.body, *stmt.orelse], name)
        handled = all(_binds_or_leaves(handler.body, name) for handler in stmt.handlers)
        return (tried and handled) or _block_binds(stmt.finalbody, name)
    return False
