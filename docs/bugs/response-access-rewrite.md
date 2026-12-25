# Bug: `r["x"]` is rewritten to `r.x` on variables that are not SDK responses

**Where:** `ResponseAttrAccessTransformer` in
`src/patchwright/patch/tier_a_libcst/response_access.py`

**Status:** open in the patch engine. L3 now catches it and fails closed, so no broken PR is
opened, but a migration that could have worked ends as a Guided Issue.

## What goes wrong

`response_vars` is one set of names for the whole file. Once `r = ...create(...)` appears in any
function, every later `r["id"]`, `r["name"]` and so on in the file is rewritten, whatever `r` is
there.

## Steps to reproduce

Migrate this file with the spec `openai-v1-chat-completions`:

```python
import openai
import requests

openai.api_key = "k"


def ask(q):
    r = openai.ChatCompletion.create(model="gpt-4o", messages=q)
    return r["choices"]


def other(u):
    r = requests.get(u).json()
    return r["id"]
```

**Expected:** `other` is not changed.

**Actual:** `other` now ends with `return r.id`. `r` is a plain dict there, so the function raises
`AttributeError` when it runs.

The same happens when `r` is a function parameter, a loop variable or a lambda argument, when `r`
is assigned again after the call, and behind a plain dict (`r["metadata"]["name"]` becomes
`r["metadata"].name`).

## What L3 does now

Each rewrite must be on a variable that, in its own scope, can only hold the result of
`chat.completions.create`, or None until a planned call sets it. Otherwise L3 fails closed and the Guided Issue lists
`rewrite:<file>:<line>`. See `src/patchwright/verify/l3_rewrites.py` and
`tests/test_l3_rewrites.py`.

## Possible fix

Track response variables per function instead of per file, and drop a name when it is assigned
something else. Parameters should not be rewritten unless every caller passes a response.
