# Dev case O04: the expected result does not work with openai 1.x

**Where:** `evals/fixtures/dev/O04/oracle/errors.py`, line 16. The engine produces the same line.

**Status:** fixed. Updated `O04` `repo/errors.py` and `oracle/errors.py` to re-raise cleanly instead of instantiating `RateLimitError("rate limited")`, and updated `python_adapter.py` so direct `ast.Call` instantiations of `RENAME_IMPORT` targets clamp confidence (`<= 0.45`) and route to a Guided Issue.

## What goes wrong

The oracle ends with:

```python
    except openai.RateLimitError as exc:
        raise RateLimitError("rate limited") from exc
```

This worked in openai 0.28. In openai 1.x the error also needs the HTTP response and body:

| Version | `RateLimitError("rate limited")` |
|---|---|
| 0.28.1 | works |
| 1.55.3 | `TypeError: APIStatusError.__init__() missing 2 required keyword-only arguments: 'response' and 'body'` |

So when a rate limit is hit, the caller gets a `TypeError` instead of a `RateLimitError`.

## Effect

`run --full-verify` stops O04 at L1 (`errors.py:16 reportCallIssue Arguments missing for parameters
"response", "body"`). That is correct, but `expected.yaml` asks for `AUTO_PR`, so O04 cannot reach it.
The tests that compare O04 with its oracle still pass, because they never run this line.

## Suggestions

- **Fixture:** in the `except` block use a plain `raise`, or raise an error class of the app. Change
  `repo/` and `oracle/` together.
- **Engine:** renaming the import is right for `except` clauses. When the code also *creates* one of
  these errors (`RateLimitError(...)`, `APIStatusError(...)` and the other HTTP status errors), the
  rename alone breaks it, so it should skip the file or leave it for a Guided Issue.
