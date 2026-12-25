# Final review of `feature/l3-hardening`: eight open problems

20 small apps and 58 repos with code that is easy to migrate wrongly were run through
`patchwright run --dry-run --full-verify` with Docker. These eight problems are in the patch engine,
the discovery, the rules and the PR text. They are still open on this branch. Start with 1, 2 and 3.
The numbers come from the full review; the missing ones are already fixed here.

| Nr. | Problem | Today | With the tested fix |
|---|---|---|---|
| 1 | The PR does not say that the SDK must be upgraded | The app crashes after the merge | The PR says it |
| 2 | Only one `openai.error` name is renamed | PR with broken code | PR with correct code |
| 3 | Stripe request options are sent as data | Guided Issue, or PR with broken code | PR with correct code |
| 5 | Two clients get the same name | PR with broken code | No patch |
| 7 | Settings on the SDK module are lost | PR with broken code | Guided Issue |
| 8 | A new API version can break code that reads the response | PR | Draft PR. **Decided: not now** |
| 9 | The request schemas know too few parameters | Correct code is blocked | PR |
| 10 | A function with two callers gets a confidence of 0.40 | Correct code is blocked | PR |

The fixes for 1, 2, 3, 5, 7, 9 and 10 were tested together in a copy of this branch, with openai
3.76.1 and stripe 17.2.0. The whole test suite passes without changes, and the 17 dev cases end as
they do today. After a change in `rules/`, run `patchwright registry build`. The complete patch is
not in this repo; ask for `teammate_fixes.diff`.

## 1. The PR does not say that the SDK must be upgraded

**Where:** `src/patchwright/delivery/templates/pr_body.md.j2:4` and
`rules/stripe/stripe-client-migration.yaml:8`

The PR changes the code for the new SDK, but not the pin in `requirements.txt`, and the text does
not mention it. If `openai==0.28.1` stays, the merged app fails at the first import:

```
ImportError: cannot import name 'OpenAI' from 'openai'
```

The Stripe rule also names a version that is too low. It says `>=10.0.0`, but the new code calls
`client.v1`, which first exists in 12.5.0. With `stripe==10.12.0`:

```
AttributeError: 'StripeClient' object has no attribute 'v1'
```

**Tested fix:** set `target_sdk_range: ">=12.5.0"` in the rule, and add this after line 4 of the
template:

```
**SDK version:** this code needs `{{ spec.sdk_package }}{{ spec.target_sdk_range }}`. This PR does not change your pin, `{{ spec.sdk_package }}=={{ detected_version }}`.
```

The PR then says: "this code needs `stripe>=12.5.0`. This PR does not change your pin,
`stripe==10.12.0`."

This does not cover one more effect of the upgrade: the default Stripe API version also changes,
from `2024-06-20` (stripe 10.12.0) to `2026-12-16.endive` (17.2.0).

## 2. Only one `openai.error` name is renamed

**Where:** `rules/openai/openai-v1-chat-completions.yaml:39-46` (rule `oa-003`)

`oa-003` renames `openai.error.RateLimitError`. All other error names stay, but openai 1.x has no
`openai.error`. The code only breaks when an error happens:

```python
    try:
        response = client.chat.completions.create(...)
    except openai.error.OpenAIError as exc:  # AttributeError: module 'openai' has no attribute 'error'
        return f"Sorry, something went wrong: {exc}"
```

L1 does not stop it, because `pyright` reports the same line for the old SDK too, and L1 only counts
new findings.

**Tested fix:** eight more rules like `oa-003`. Only `rule_id`, `match_symbol` and `new_symbol`
differ:

| `openai.error.…` | `openai.…` |
|---|---|
| `OpenAIError` | `OpenAIError` |
| `APIError` | `APIError` |
| `APIConnectionError` | `APIConnectionError` |
| `AuthenticationError` | `AuthenticationError` |
| `PermissionError` | `PermissionDeniedError` |
| `InvalidRequestError` | `BadRequestError` |
| `Timeout` | `APITimeoutError` |
| `ServiceUnavailableError` | `InternalServerError` |

An old name in a file that the plan does not change now ends in a Guided Issue instead of a PR.
`TryAgain`, `InvalidAPIType` and `SignatureVerificationError` do not exist in the new SDK and have
no rule.

One difference stays: in 1.x `APIError` is the parent of most other errors. `except APIError` alone
now catches more than before. If it stands above `except RateLimitError`, the second block never
runs, and L1 stops the patch (`reportUnusedExcept`).

## 3. Stripe request options are sent as data

**Where:** `src/patchwright/patch/tier_a_libcst/client_and_attr.py:249-267`

The engine puts every argument into `params`:

```python
# before
stripe.Customer.create(email=email, idempotency_key=f"signup-{user_id}")
# after
client.v1.customers.create(params={"email": email, "idempotency_key": f"signup-{user_id}"})
```

The `Idempotency-Key` header is gone and the key is sent as a customer field, so a second try
creates a second customer. `stripe_account` and `api_key` get lost in the same way, and the customer
is created in the wrong account.

L3 now stops these three, and `stripe_version`, with a Guided Issue. Other options, such as
`stripe_context` and `max_network_retries`, still get a PR.

**Tested fix:** put the options into their own argument, as in Stripe's
[migration guide](https://github.com/stripe/stripe-python/wiki/Migration-guide-for-v8-%28StripeClient%29).

```python
# at the top of the file
_REQUEST_OPTIONS = frozenset({
    "api_key", "content_type", "headers", "idempotency_key", "max_network_retries",
    "stripe_account", "stripe_context", "stripe_version",
})  # fmt: skip

# instead of lines 249-267
                if wrap_params:
                    groups: dict[str, list[cst.DictElement]] = {"params": [], "options": []}
                    for a in new_args:
                        if a.keyword is not None:
                            group = "options" if a.keyword.value in _REQUEST_OPTIONS else "params"
                            key = cst.SimpleString(f'"{a.keyword.value}"')
                            groups[group].append(cst.DictElement(key=key, value=a.value))
                    final_args = tuple(
                        cst.Arg(
                            keyword=cst.Name(group),
                            value=cst.Dict(elements=elements),
                            equal=cst.AssignEqual(
                                whitespace_before=cst.SimpleWhitespace(""),
                                whitespace_after=cst.SimpleWhitespace(""),
                            ),
                        )
                        for group, elements in groups.items()
                        if elements or group == "params"
                    )
```

The call becomes `create(params={"email": email}, options={"idempotency_key": ...})`. I compared the
requests for `idempotency_key`, `stripe_account`, `api_key` and `stripe_version`: the option is in
its header again, and the data is the same as before.

## 5. Two clients get the same name

**Where:** `src/patchwright/patch/tier_a_libcst/client_and_attr.py:376-377`

If the file already has a client, the engine uses its name for the new client too:

```python
# before
stripe.api_key = os.environ["STRIPE_SECRET_KEY"]
client = StripeClient(os.environ["STRIPE_REPORTING_KEY"])


def create_customer(email):
    return stripe.Customer.create(email=email)


# after
client = StripeClient(api_key=os.environ["STRIPE_SECRET_KEY"])
client = StripeClient(os.environ["STRIPE_REPORTING_KEY"])


def create_customer(email):
    return client.v1.customers.create(params={"email": email})
```

The second client wins, so customers are created with the reporting key.

**Tested fix:** skip a file that has a client and also sets the key. After line 376:

```python
    if existing_client and global_rules:
        return module, False
```

In this example the run then stops with "No deterministic patches produced".

## 7. Settings on the SDK module are lost

**Where:** `src/patchwright/patch/tier_a_libcst/client_and_attr.py:160-197`

Only the key moves to the new client. The other settings stay on the module, and the client does not
read them:

```python
stripe.api_key = os.environ["STRIPE_SECRET_KEY"]  # becomes client = StripeClient(api_key=...)
stripe.api_version = "2023-10-16"  # no effect any more
stripe.max_network_retries = 3  # no effect any more
```

With stripe 17.2.0 the requests now use API version `2026-12-16.endive`, and a request that fails
with a 503 is sent once instead of four times. With OpenAI, `openai.organization = ...` is lost in
the same way: the `OpenAI-Organization` header is missing.

**Tested fix:** a check in L3, not in the engine. If the patch adds a client and the code sets
anything else on the SDK module, the run ends in a Guided Issue. New in
`src/patchwright/verify/l3/global_key.py`, and called from `_missing_client_checks()` in
`repo_checks.py`:

```python
def lost_settings(scopes: FileScopes, sdk: str) -> list[ast.Attribute]:
    """`openai.organization = ...` or `stripe.api_version = ...`: a new client ignores them."""
    return [
        target
        for target, _ in scopes.attribute_stores
        if target.attr not in {*_KEY_SETTINGS, "log"} and _is_sdk_module(scopes, target.value, sdk)
    ]
```

Moving the settings to the client in the engine would be better, because the migration could then
get a PR. The clients take them: `StripeClient(stripe_version=..., max_network_retries=...)` sends
the same version and tries as often as the old code, and `OpenAI()` has `organization`. The engine
change itself is not written or tested.

## 8. A new API version can break code that reads the response

**Decided: not now.** This is only written down so that it is not forgotten.

**Where:** `rules/stripe/stripe-api-version-pin.yaml:41`

```python
stripe.api_version = "2020-08-27"  # the patch writes "2024-06-20"

intent = stripe.PaymentIntent.retrieve(payment_intent_id)
return intent.charges.data[0].receipt_url
```

Stripe [removed `charges` in version 2022-11-15](https://docs.stripe.com/changelog/2022-11-15/removes-charges-attribute-paymentintent),
so the last line breaks. No layer looks at this, and the run ends with a normal PR. This was not run
against the real Stripe API.

**Tested fix:** `nondeterministic_behavior: true` in line 41 turns these PRs into drafts. All tests
pass, but it contradicts `expected_pr_draft: false` in `evals/fixtures/dev/S04/expected.yaml:5`.

## 9. The request schemas know too few parameters

**Where:** `rules/_specs/openai_chat_v1.yaml:29` and `rules/_specs/stripe_v2024.yaml:42`, `:62` and
`:84` (`additionalProperties: false`)

A correct migration is blocked if the call uses a parameter that our schema does not list:

```python
openai.ChatCompletion.create(model="gpt-4o-mini", messages=messages, max_tokens=300)
```

```
OpenAPI request schema violation: Additional properties are not allowed ('max_tokens' was unexpected)
```

The same happens with `auto_advance` on an invoice and `phone` on a customer.

**Tested fix:** add the missing names to `properties` as `name: {}`:

- **Chat completion (31):** `audio`, `frequency_penalty`, `function_call`, `functions`, `logit_bias`,
  `logprobs`, `max_tokens`, `metadata`, `modalities`, `moderation`, `n`, `parallel_tool_calls`,
  `prediction`, `presence_penalty`, `prompt_cache_key`, `prompt_cache_options`,
  `prompt_cache_retention`, `reasoning_effort`, `safety_identifier`, `seed`, `service_tier`, `stop`,
  `store`, `stream_options`, `tool_choice`, `tools`, `top_logprobs`, `top_p`, `user`, `verbosity`,
  `web_search_options`
- **PaymentIntent (30):** `allowed_payment_method_types`, `amount_details`, `application_fee_amount`,
  `automatic_payment_methods`, `capture_method`, `confirmation_method`, `confirmation_token`,
  `customer_account`, `error_on_requires_action`, `excluded_payment_method_types`, `expand`, `hooks`,
  `mandate`, `mandate_data`, `off_session`, `on_behalf_of`, `payment_details`,
  `payment_method_configuration`, `payment_method_data`, `payment_method_options`, `radar_options`,
  `receipt_email`, `return_url`, `setup_future_usage`, `shipping`, `statement_descriptor`,
  `statement_descriptor_suffix`, `transfer_data`, `transfer_group`, `use_stripe_sdk`
- **Invoice (25):** `account_tax_ids`, `application_fee_amount`, `auto_advance`, `automatic_tax`,
  `automatically_finalizes_at`, `custom_fields`, `customer_account`, `default_tax_rates`,
  `discounts`, `due_date`, `effective_at`, `expand`, `footer`, `from_invoice`, `issuer`, `number`,
  `on_behalf_of`, `payment_settings`, `pending_invoice_items_behavior`, `rendering`,
  `shipping_cost`, `shipping_details`, `statement_descriptor`, `subscription`, `transfer_data`
- **Customer (19):** `address`, `balance`, `business_name`, `cash_balance`, `expand`,
  `individual_name`, `invoice_prefix`, `invoice_settings`, `next_invoice_sequence`,
  `payment_method`, `phone`, `preferred_locales`, `shipping`, `source`, `tax`, `tax_exempt`,
  `tax_id_data`, `test_clock`, `validate`

Do not remove `additionalProperties: false` instead. When I tried that, a recorded request with the
old `billing` parameter passed.

One small loss: `openai-max-completion-tokens` uses the same schema. L3 still finds an old
`max_tokens` in the code, but no longer in a recorded request.

## 10. A function with two callers gets a confidence of 0.40

**Where:** `src/patchwright/discovery/python_adapter.py:351` (the flag is set in line 646)

```python
def complete(prompt):
    response = openai.ChatCompletion.create(...)
    return response["choices"][0]["message"]["content"]


def summarize(text):
    return complete(f"Summarize this text:\n{text}")


def translate(text, language):
    return complete(f"Translate to {language}:\n{text}")
```

The gate needs 0.80, so this ends in a Guided Issue. With one caller the confidence is 0.80 and the
same code gets a PR. Tests count as callers too: a function with two tests that take a mock as a
parameter is also blocked.

`ARCHITECTURE.md:1090` asks for the lower confidence when a wrapper has several possible *targets*.
The code counts *callers*. Here there is only one SDK call, so nothing is unclear.

**Tested fix:** remove `or ambiguous_wrapper` in line 351. Two blocked apps then get a correct PR.
Two others are still stopped, but later and for a real reason. In one, the patch makes `client` a
local variable of `__init__` (L1). In the other, the tests still return an old-style `dict`, so they
fail (L2).

## Can wait

**Wrong code that still gets a PR**

- L1 and L3 skip files with a name like a test. An old `openai.ChatCompletion.acreate` in
  `ab_test.py` stays.
- An OpenAI message object that is stored in the Flask `session` gives a 500, because it cannot be
  saved as JSON.
- L3 does not check how Stripe responses are used. `jsonify(customer)` gives a 500 with the new SDK,
  because a customer is no longer a `dict`.
- L3 does not compare the values of the arguments with the original code. Six patches that I wrote by
  hand got a PR, for example with another model, another customer or a lost argument. The engine does
  not write such patches. This matters once an LLM does.

**Missing information**

- The recorder patches `httpx` (`src/patchwright/recorder_plugin/patchwright_recorder.py:169`), but
  the current OpenAI SDK uses `httpx2`. Nothing is recorded, and there is no warning.
- If the setup, L1 or L2 fails, the command often prints nothing (`src/patchwright/cli.py:320-363`).
  After an L2 failure, `report.md` does not give the reason either.
- Every repo without pytest gets the warning "the recorder plugin never started".
- If the patched tests need `OPENAI_API_KEY`, L2 runs them once more with a dummy key. The recorder
  does not get that key, so for these repos it prints a warning and records nothing. With the current
  SDK the dummy key is enough to create a client, but not to send a request. A test that sends one to
  a fake server therefore still fails, and the patch is blocked.
- The PR text names `patchwright verify --run`, which is only a stub
  (`src/patchwright/delivery/templates/pr_body.md.j2:33`).

**Docs**

- `ARCHITECTURE.md:761-766` does not describe the newer L3 checks.
- `docs/bugs/client-without-key.md:116` and `docs/bugs/response-access-rewrite.md:49` name modules
  that are now in `src/patchwright/verify/l3/`.
