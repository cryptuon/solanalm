# Behind a Gateway: LiteLLM and ultrallm

Teams often keep every model behind one OpenAI-compatible proxy and add
providers as config entries. If SolanaLM works as one more upstream, adopting
it is a `model_list` change rather than a client change.

This page shows the config for two gateways that load LiteLLM-style
`model_list` files — [BerriAI/litellm](https://github.com/BerriAI/litellm) and
[goodput-dev/ultrallm](https://github.com/goodput-dev/ultrallm) — and records
what was actually verified, including the gaps that remain open.

## Prerequisites

1. Start the gateway and one inference node (see [Running Nodes](running-nodes.md)).
   In development, payments run in simulation mode; no funded wallet is needed.
2. Read the model ID the node advertises:

   ```bash
   curl -s http://localhost:8001/v1/models
   ```

   Use the `id` field from the response's `data[]` as `<model-id>` (for an
   inference node it is the model it serves, e.g. `microsoft/DialoGPT-small`).
3. The gateway reads the wallet address from `Authorization: Bearer <wallet>`
   (or `Bearer sk-<wallet>`) and does not validate the key itself. Reusing your
   wallet address as `SOLANALM_KEY` keeps the value meaningful.

## LiteLLM

Tested with **litellm 1.114.2** (installed with the `litellm[proxy]` extra).

`config.yaml`:

```yaml
model_list:
  - model_name: solanalm-default
    litellm_params:
      model: openai/<model-id>
      api_base: http://localhost:8001/v1
      api_key: os.environ/SOLANALM_KEY

general_settings:
  master_key: os.environ/LITELLM_MASTER_KEY
```

```bash
export SOLANALM_KEY=<wallet-address>
export LITELLM_MASTER_KEY=sk-your-master-key
litellm --config config.yaml --port 4000
```

`api_key: os.environ/SOLANALM_KEY` is LiteLLM's env substitution and is what
was tested.

## ultrallm

Tested with **ultrallm v0.2.1** (x86_64-unknown-linux-gnu release archive, its
SHA-256 checked against the published `.sha256` file).

The same LiteLLM-style file loads as written, with `${ENV}` substitution:

```yaml
model_list:
  - model_name: solanalm-default
    litellm_params:
      model: openai/<model-id>
      api_base: http://localhost:8001/v1
      api_key: ${SOLANALM_KEY}

general_settings:
  master_key: ${MASTER_KEY}
```

```bash
export SOLANALM_KEY=<wallet-address>
export MASTER_KEY="sk-$(openssl rand -hex 24)"   # must be at least 32 characters
export JWT_SECRET="$(openssl rand -hex 32)"
ultrallm server --config config.yaml           # listens on port 4000 by default
```

`ultrallm doctor --config config.yaml` reports two expected warnings for a
local setup (no TLS, and a loopback `api_base`); both are fine on a laptop.

## Checking the path

Route the same calls through the proxy (`PROXY` is
`http://localhost:4000/v1`; `PROXY_KEY` is `LITELLM_MASTER_KEY` under LiteLLM
and `MASTER_KEY` under ultrallm):

```bash
curl -s "$PROXY/models" -H "Authorization: Bearer $PROXY_KEY"

curl -s "$PROXY/chat/completions" \
  -H "Authorization: Bearer $PROXY_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"solanalm-default","messages":[{"role":"user","content":"Hello"}],"max_tokens":16}'
```

Both gateways returned `solanalm-default` from `/models` and a
`chat.completion` object for the non-streaming call.

## What does not work yet

These were reproduced during the smoke test and are tracked in the repository;
they are SolanaLM-side gaps, not gateway bugs.

| Gap | What happens | Issue |
|---|---|---|
| Routed chat completion on `main` | Before #43 is merged, `POST /v1/chat/completions` through a node returns HTTP 500 `'dict' object has no attribute 'response'`. With #43 applied locally at `668cc61`, the call returns a valid `chat.completion`. | #17, PR #43 |
| Streaming | `stream: true` reaches the gateway, but the gateway answers with one JSON body instead of SSE. LiteLLM wraps it into a `text/event-stream` whose only chunk has an empty `delta`; ultrallm's stream client ends with `openai stream ended before completion (no finish_reason or [DONE])`. | #32 |
| Usage and finish reason | `prompt_tokens` is `len(prompt.split())` over the flattened prompt (role labels included) and `finish_reason` is always `stop`. | #32 |
| Chat structure | Messages are flattened to `System: ...\nUser: ...\nAssistant:`, so model chat templates and system-role handling are not applied. | #32 |
| Agent parameters | `tools`, `tool_choice`, `response_format`, `stop`, `seed` are not accepted; `/v1/embeddings` is not implemented. | #32, [OpenAI Compatibility](../api/openai-compat.md) |

Until #43 merges, a plain chat completion routed through a node fails on
`main`, so both gateways will surface a 500 even though `/v1/models` works.
Plan for non-streaming chat only once #17 is fixed.

## Notes from the smoke test

- The smoke test used a small stub inference node (canned `/inference`
  responses) to exercise the gateway's OpenAI mapping, not real model output.
  Versions above are the ones actually run.
- Both gateways were pointed at the same gateway and the same config shape.
- Paths and keys in this page use placeholder values; set real values in your
  shell, never in a committed file.
