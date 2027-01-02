# Upstream OpenAPI Specifications

All compiled ChangeSpec bundles in `registry/` derive from genuine upstream OpenAPI specifications cached in this directory:

- `openai_openapi_1.3.0.yaml`
  - Source: `https://raw.githubusercontent.com/openai/openai-openapi/1.3.0/openapi.yaml`
  - Contents: Unmodified official OpenAI OpenAPI 3.0.0 specification (tag `1.3.0`).
- `openai_openapi_2.0.0.yaml`
  - Source: `https://raw.githubusercontent.com/openai/openai-openapi/2.0.0/openapi.yaml`
  - Contents: Unmodified official OpenAI OpenAPI 3.0.0 specification (tag `2.0.0`), backing `openai-v1-chat-completions`.
- `openai_openapi_main_chat.yaml`
  - Source: `https://raw.githubusercontent.com/openai/openai-openapi/main/openapi.yaml`
  - Contents: Unmodified `/chat/completions` operation (`POST`, `createChatCompletion`) and its 76 transitive `#/components/schemas/*` definitions (including `allOf` inheritance on `CreateChatCompletionRequest`), extracted from upstream `openai/openai-openapi@main` to keep the repository lightweight.
- `stripe_openapi_v2608.json`
  - Source: `https://raw.githubusercontent.com/stripe/openapi/v2608/openapi/spec3.json`
  - Contents: Unmodified `POST /v1/invoices` (`PostInvoices`), `POST /v1/customers` (`PostCustomers`), and `POST /v1/payment_intents` (`PostPaymentIntents`) requestBody schemas (exact upstream properties, validation constraints, `additionalProperties: false`, enums) extracted from upstream `stripe/openapi@v2608`.
- `stripe_v2019.yaml`
  - Historical pre-`2019-05-16` baseline spec retaining removed parameters (`billing`, `source`, `/v1/charges`) for `oasdiff` delta verification against `stripe_openapi_v2608.json`.
