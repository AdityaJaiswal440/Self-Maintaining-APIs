# Bug: the patch engine adds a client without the key the code sets

**Where:** `_ClientAttrRewriter` and `apply_client_and_attr_rules()` in
`src/patchwright/patch/tier_a_libcst/client_and_attr.py`

**Status:** open in the patch engine. L3 now catches it and fails closed, so no broken PR is
opened, but a migration that could have worked ends as a Guided Issue.

## What goes wrong

If a call such as `openai.ChatCompletion.create(...)` comes before the line that sets
`openai.api_key`, the engine adds its own client at the top of the file:

- OpenAI: `client = OpenAI()`, which reads `OPENAI_API_KEY`.
- Stripe: `client = StripeClient(api_key=os.environ.get("STRIPE_API_KEY", ""))`.

The key from the code is not used there. It only goes into a second client, at the place where the
key was set. If the environment variable is not set, the OpenAI file crashes as soon as it is
loaded. The Stripe file loads, but its client has an empty key until the second client replaces it.

## Steps to reproduce

Run from the Patchwright folder. Docker is not needed.

```bash
T=$(mktemp -d); mkdir "$T/repo"
cat > "$T/repo/app.py" <<'PY'
import openai


def ask(q):
    return openai.ChatCompletion.create(model="gpt-4o", messages=q)


if __name__ == "__main__":
    openai.api_key = "sk-example"
    ask([{"role": "user", "content": "hi"}])
PY
echo "openai==0.28.1" > "$T/repo/requirements.txt"
git -C "$T/repo" init -q -b main
git -C "$T/repo" config user.name t
git -C "$T/repo" config user.email t@example.com
git -C "$T/repo" add .
git -C "$T/repo" commit -qm base

.venv/bin/patchwright apply --repo "$T/repo" --spec openai-v1-chat-completions --runs-dir "$T/runs"
git -C "$T/repo" show self-maintain/openai/openai-v1-chat-completions:app.py > "$T/patched.py"
cat "$T/patched.py"
env -u OPENAI_API_KEY uv run --no-project --with openai==1.55.3 python "$T/patched.py"
```

**Expected:** every client uses the key from the code, or the engine skips the file. The file does
not need `OPENAI_API_KEY`, because it did not need it before.

**Actual:** the patched file is

```python
from openai import OpenAI

client = OpenAI()


def ask(q):
    return client.chat.completions.create(model="gpt-4o", messages=q)


if __name__ == "__main__":
    client = OpenAI(api_key="sk-example")
    ask([{"role": "user", "content": "hi"}])
```

and it stops at line 3, before it reaches the line with the key:

```text
openai.OpenAIError: The api_key client option must be set either by passing api_key to the client
or by setting the OPENAI_API_KEY environment variable
```

The same client is added when the key is set below the function at the top level of the file, or in
a function such as `setup()` below it. In the `setup()` case the second client is only a local
variable, so the key is lost completely.

## Likely cause

The decision depends on the order of the lines in the file:

- `client_and_attr.py:230`: when a call is rewritten, a module client is requested if
  `inserted_client_from_global` is still false.
- `client_and_attr.py:174`: that flag is only set when the `api_key` line is reached. If the call
  comes first, it is too late, and nothing takes the request back.
- `client_and_attr.py:392-398`: the client is then added after the imports, without looking at the
  key the file sets.

## What L3 does now

If the patch adds a client without the key, and the original non-test code sets that SDK's key
anywhere, L3 fails closed. The added client is listed as `client:<file>:<line>`. Checked with
`--full-verify`, for OpenAI and Stripe, with the call above the key each time:

| Where the key is set | L1 | L2 | L3 before | L3 now |
|---|---|---|---|---|
| At the top level, below the function | Passes | OpenAI: fails only if a test imports the file. Stripe: passes | PASS | Fails closed |
| In `setup()`, below the function | Fails, but only because the second client is an unused variable | Not reached | PASS | Fails closed |

These layouts were checked with L3 alone:

| Where the key is set | L3 before | L3 now |
|---|---|---|
| In the `__main__` block | Fails closed | Fails closed |
| In another file, as `openai.api_key = ...` | Fails closed, the engine skips the call | Same |
| In another file, in a form the engine does not see, such as `setattr(openai, "api_key", ...)` | PASS | Fails closed |

If L1 fails, the client is still listed in the Guided Issue. If L2 fails, the run stops without a
Guided Issue, as it does for every L2 failure.

See `clients_without_the_key()` in `src/patchwright/verify/l3_late_clients.py` and
`tests/test_l3_client_key.py`.

## Possible fix

Find all `api_key` assignments before rewriting any call. If one is always run at the top level,
create the client there from that key, above its first use. Otherwise, skip the file so that it
becomes a Guided Issue. Only add a client that reads the environment if the file never sets a key.
