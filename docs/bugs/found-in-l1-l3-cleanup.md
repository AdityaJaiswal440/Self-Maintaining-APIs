# Found while fixing L1 and cleaning up L3

Three small problems. None of them is fixed.

## 1. L1 blocks correct code that passes `stream` in a variable

```python
def ask(q: str, stream: bool = False):
    messages = [{"role": "user", "content": q}]
    return openai.ChatCompletion.create(model="gpt-4o", messages=messages, stream=stream)
```

The migrated call is correct, but `pyright` reports `reportCallIssue No overloads for "create" match
the provided arguments`: openai 1.x only has overloads for a fixed `True` or `False`, and `messages`
has a loose type. The same rule finds real mistakes (unknown or missing arguments), so it cannot
simply be ignored.

**Effect:** a good migration is blocked. Nothing bad gets through.

## 2. L3 does not notice an argument that is passed twice

```python
client.chat.completions.create(model="gpt-4-0613", messages=q, **{"model": "gpt-4o"})
```

Python raises `TypeError: got multiple values for keyword argument 'model'`. L3 reads the two values
as one, keeps the last one, and does not report the retired model. If another call in the repo is
migrated, the verdict is `PASS`.

**Effect:** small. The original code already crashes on this line, so the migration does not break
it. It was like this before the cleanup.

## 3. The `mypy` fallback is stricter than `pyright`

L1 uses `mypy` only when `pyright` cannot run. The ignored rules are `pyright` names, so with `mypy`
code such as `content.strip()` can still be blocked (`union-attr`).

**Effect:** a good migration may be blocked when `pyright` is not available. Nothing bad gets through.
