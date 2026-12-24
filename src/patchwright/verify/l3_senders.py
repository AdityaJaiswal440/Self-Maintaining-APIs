"""Finds calls that might have sent a recorded request although no plan covers them (Section 6.5).

A recording may only vouch for a planned call if nothing else in the repository, tests included,
could have sent it. This errs on the side of finding too much.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator

from patchwright.verify.l3_arguments import DictContents, dict_contents
from patchwright.verify.l3_scopes import FileScopes

_CREATE = frozenset({"create", "acreate", "create_async", "parse", "stream"})
_WRAPPERS = frozenset({"with_raw_response", "with_streaming_response"})
_RAW_HTTP = frozenset({"post", "request", "send", "urlopen", "raw_request", "api_request"})
_BODY_ARGUMENTS = frozenset({"json", "data", "params", "content", "body"})


def possible_senders(
    scopes: FileScopes, sdk: str, path: str
) -> Iterator[tuple[ast.AST, DictContents | None]]:
    """(node, raw request body) of everything that may reach POST `path`.

    The second item is None for an SDK call: its arguments are the body. A node that is not a
    call passes the SDK method on, so its arguments are unknown.
    """
    resource = _plain([part for part in path.split("/") if part and "{" not in part][-1])
    for node in ast.walk(scopes.tree):
        if isinstance(node, ast.Attribute) and node.attr in _CREATE:
            parent = scopes.parents.get(node)
            is_call = isinstance(parent, ast.Call) and parent.func is node
            passed_on = isinstance(node.ctx, ast.Load) and not isinstance(parent, ast.Attribute)
            if passed_on and not is_call and _is_resource(scopes, node, resource, certain=True):
                yield node, None
        if not isinstance(node, ast.Call):
            continue
        name = node.func.attr if isinstance(node.func, ast.Attribute) else ""
        resolved = scopes.resolve(node.func)
        method = resolved.dotted.rsplit(".", 1)[-1] if resolved else name
        if method in _CREATE and _is_resource(scopes, node.func, resource, certain=False):
            yield node, None
        elif _is_dynamic_getattr(scopes, node, sdk):
            yield scopes.parents[node], None
        elif (method or getattr(node.func, "id", "")) in _RAW_HTTP:
            body = _raw_body(scopes, node, method or node.func.id, path.split("{")[0].rstrip("/"))
            if body is not None:
                yield node, body


def _plain(name: str) -> str:
    return name.replace("_", "").lower().removesuffix("s")


def _is_resource(scopes: FileScopes, func: ast.expr, resource: str, *, certain: bool) -> bool:
    """Whether `<...>.create` belongs to the resource; if its owner is unknown, `not certain`."""
    resolved = scopes.resolve(func)
    if resolved is None and not certain:
        return True
    dotted = resolved.dotted if resolved else ast.unparse(func)
    parts = [part for part in dotted.split(".")[:-1] if part not in _WRAPPERS]
    return bool(parts) and _plain(parts[-1]).endswith(resource)


def _is_dynamic_getattr(scopes: FileScopes, call: ast.Call, sdk: str) -> bool:
    """`getattr(stripe.Invoice, "create")` or `getattr(stripe.Invoice, method)`."""
    if not (isinstance(call.func, ast.Name) and call.func.id == "getattr" and len(call.args) > 1):
        return False
    owner, name = call.args[:2]
    if isinstance(name, ast.Constant):
        return name.value in _CREATE
    resolved = scopes.resolve(owner)
    return resolved is not None and resolved.dotted.split(".")[0] == sdk


def _raw_body(scopes: FileScopes, call: ast.Call, method: str, path: str) -> DictContents | None:
    """The body of a raw HTTP call; None if it certainly goes elsewhere or sends no body."""
    addresses = [*call.args[:2], *(kw.value for kw in call.keywords if kw.arg == "url")]
    texts = [arg.value for arg in addresses if isinstance(arg, ast.Constant)]
    if any(str(text).upper() in {"GET", "HEAD", "DELETE", "OPTIONS"} for text in texts):
        return None
    urls = [text for text in texts if isinstance(text, str) and "/" in text]
    if urls and not any(path in url for url in urls):
        return None
    bodies = [kw.value for kw in call.keywords if kw.arg is None or kw.arg in _BODY_ARGUMENTS]
    bodies += [arg for arg in call.args[1:] if not isinstance(arg, ast.Constant)]
    if not bodies:  # `send(request)` hides its body; `post(url)` has none
        return DictContents(complete=False) if method in {"send", "urlopen"} else None
    out = DictContents()
    for body in bodies:
        contents = dict_contents(scopes, body)
        out.complete = out.complete and contents.complete
        for key, value in contents.items.items():
            out.add(key.split("[")[0], value, certain="[" not in key and key not in contents.maybe)
    return out
