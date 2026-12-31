<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset=".github/assets/banner-dark.svg">
    <img src=".github/assets/banner-light.svg" alt="SolanaLM: OpenAI-compatible LLM inference, paid per request on Solana" width="100%">
  </picture>
</p>

<p align="center">
  <a href="https://github.com/cryptuon/solanalm/actions/workflows/ci.yml"><img src="https://github.com/cryptuon/solanalm/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="License: MIT"></a>
  <a href="#status"><img src="https://img.shields.io/badge/status-experimental-orange" alt="Status: experimental"></a>
  <img src="https://img.shields.io/badge/token-none-lightgrey" alt="Token: none">
  <img src="https://img.shields.io/badge/python-3.12+-blue?logo=python&logoColor=white" alt="Python 3.12+">
  <a href="https://github.com/cryptuon/solanalm/issues?q=is%3Aopen+label%3A%22good+first+issue%22"><img src="https://img.shields.io/github/issues/cryptuon/solanalm/good%20first%20issue?label=good%20first%20issues" alt="Good first issues"></a>
  <a href="https://github.com/cryptuon/solanalm/discussions"><img src="https://img.shields.io/github/discussions/cryptuon/solanalm" alt="Discussions"></a>
</p>

<p align="center">
  <a href="https://docs.cryptuon.com/solanalm/">Docs</a> ·
  <a href="https://solanalm.cryptuon.com/">Website</a> ·
  <a href="https://github.com/orgs/cryptuon/projects/1">Roadmap board</a> ·
  <a href="https://github.com/cryptuon/solanalm/discussions">Discussions</a> ·
  <a href="CONTRIBUTING.md">Contributing</a> ·
  <a href="https://github.com/cryptuon/talent">Talent hub</a>
</p>

**Experimental OpenAI-compatible LLM inference network on Solana with per-request SOL payments and federated learning.**

SolanaLM routes OpenAI-style requests from a FastAPI gateway, through a node registry, to inference nodes (local
Transformers / llama.cpp, or proxied OpenAI / Anthropic), and meters each request for payment in SOL. The design goal
is that GPU operators earn SOL for serving inference and contributing to federated training, while developers point an
existing OpenAI client at the gateway with a base-URL change. It targets the overlap of **DePIN GPU compute** and
**machine-payable AI inference** for agents. Today it is a reference implementation, not a running network:
**payments are simulated by default**, federated rounds are simulated in-process, and there is no on-chain program.

<p align="center"><img src=".github/assets/terminal.svg" alt="Terminal session: the offline CI test suite passing, then the real gateway started in development mode and queried with curl" width="860"></p>

## Status

> **Experimental (v0.1.x).** APIs and schemas may change between releases. Issues and PRs welcome.

| Area | State today |
|---|---|
| Gateway + OpenAI-compatible `/v1/chat/completions`, `/v1/completions`, `/v1/models` | The gateway validates JSON node replies. An offline gateway-plus-node test is [#20](https://github.com/cryptuon/solanalm/issues/20) |
| Inference nodes: Transformers, llama.cpp; proxy to OpenAI / Anthropic | Implemented (llama.cpp optional install) |
| Node registry, health checks, reputation scoring | Works, in-memory; registration is unauthenticated ([#23](https://github.com/cryptuon/solanalm/issues/23)) |
| SOL payments | **Simulated** by default. The real-transfer path now uses the current solders transaction API ([#83](https://github.com/cryptuon/solanalm/pull/83), closes [#3](https://github.com/cryptuon/solanalm/issues/3)); it still needs payer authentication ([#4](https://github.com/cryptuon/solanalm/issues/4)) before it is safe to enable |
| x402 payments at the gateway | **Planned** ([#48](https://github.com/cryptuon/solanalm/issues/48)) |
| On-chain program (escrow, audit trail) | **Planned**; nothing is deployed |
| Federated learning | Aggregation algorithms (FedAvg, FedProx, FedAdam, SCAFFOLD) run in-process; the coordinator **simulates** node updates ([#8](https://github.com/cryptuon/solanalm/issues/8)) |
| Private inference (onion routing, payment mixing) | **Experimental stub** ([#5](https://github.com/cryptuon/solanalm/issues/5), [RFC](https://github.com/cryptuon/solanalm/discussions/2)) |
| Packaging (`poetry install`, `solanalm_client` import) | Needs work ([#7](https://github.com/cryptuon/solanalm/issues/7)) |

**Token:** none exists, and this repo contains no token code. Whether SolanaLM ever has a token is for the community to decide by consensus; any token would be earned, never sold.

## How it works

Solid boxes exist in the repo; dashed boxes are simulated or planned.

```mermaid
flowchart LR
    CL["Client: OpenAI SDK or client/python"] --> GW["Gateway (core/gateway/server.py, openai_compat.py)"]
    GW --> REG["Node registry (core/registry/node_registry.py)"]
    REG --> INF["Inference nodes (core/nodes/inference): Transformers, llama.cpp, Ollama"]
    REG --> PRX["Proxy nodes (core/nodes/proxy): OpenAI, Anthropic"]
    REG --> TRN["Training nodes (core/nodes/training)"]
    GW --> PAY["SOL payments (core/payments/solana_client.py), simulated by default"]
    PAY -.-> SOL["Real SOL transfers (needs payer auth, #4)"]
    GW -.-> X402["x402 payments (planned, #48)"]
    PAY -.-> PROG["On-chain escrow and audit trail (planned)"]
    TRN --> FL["Federated learning (core/training): aggregation real, node updates simulated"]
```

For `/inference`, supply a Solana address in `wallet_address`. For `/v1/chat/completions` and `/v1/completions`,
pass it as the bearer token. All three routes select a node by score from the registry, charge once before
forwarding the request, and record node success or failure. The charge is the ceiling
`per_request + per_token * max_tokens` in SOL, and the node reports that same ceiling as `cost_sol`, even if
generation ends early. Unused tokens are not refunded ([#48](https://github.com/cryptuon/solanalm/issues/48)).
Payments are simulated by default. If no node is available, the gateway returns HTTP 503 without charging. If the
node fails after charging, the gateway returns HTTP 502. Direct node calls report the cost of actual completion tokens.

Operators can set `PRICE_PER_REQUEST` and `PRICE_PER_TOKEN` or override them with `--price-per-request` and
`--price-per-token`. Authenticated updates at `POST /api/v1/node/control/update-pricing` apply to subsequent
requests until restart. Proxies use the same advertised fees. Setting `SOL_USD_RATE` enables separate reporting
of provider costs in SOL with `PROXY_MARKUP` applied.

## Features

| Feature | Status | Link |
|---|---|---|
| OpenAI-compatible gateway (`/v1/chat/completions`, `/v1/completions`, `/v1/models`) | ✅ works (gateway side) | [`core/gateway/`](core/gateway/) |
| End-to-end request through a real node | 🚧 in progress | [#17](https://github.com/cryptuon/solanalm/issues/17) |
| Inference backends: Transformers, llama.cpp, Ollama; OpenAI and Anthropic proxies | ✅ implemented | [`core/nodes/`](core/nodes/) |
| Node registry with health checks and score-based selection | ✅ works (in-memory) | [`node_registry.py`](core/registry/node_registry.py) |
| Simulated per-request SOL payments | ✅ works | [`solana_client.py`](core/payments/solana_client.py) |
| Treasury key storage (env, file, encrypted file, memory) | ✅ works | [`key_storage.py`](core/payments/key_storage.py) |
| Federated aggregation: FedAvg, FedProx, FedAdam, SCAFFOLD | ✅ works in-process | [`core/training/`](core/training/) |
| Federated rounds with real node updates | 🚧 in progress | [#8](https://github.com/cryptuon/solanalm/issues/8) |
| Real-SOL transfer path on the current solders API | ✅ updated, covered by offline tests | [#83](https://github.com/cryptuon/solanalm/pull/83) |
| Payer authentication before real-SOL mode | 🚧 in progress | [#4](https://github.com/cryptuon/solanalm/issues/4) |
| Streaming, tools and accurate usage (OpenAI parity) | 📋 planned | [#32](https://github.com/cryptuon/solanalm/issues/32) |
| x402 payments at the gateway | 📋 planned | [#48](https://github.com/cryptuon/solanalm/issues/48) |
| Signed inference attestations | 📋 planned | [#34](https://github.com/cryptuon/solanalm/issues/34) |
| Gateway as an MCP server for agents | 📋 planned | [#31](https://github.com/cryptuon/solanalm/issues/31) |

## Quick start

Prerequisites: **Python 3.12**. Poetry (`poetry install`) is the documented dev setup but cannot install the root
package yet ([#7](https://github.com/cryptuon/solanalm/issues/7)), so these steps use pip, exactly as
[`.github/workflows/ci.yml`](.github/workflows/ci.yml) does. Tests need no network, real Solana RPC, model downloads or
GPU.

```bash
git clone https://github.com/cryptuon/solanalm.git
cd solanalm
python3.12 -m venv .venv && . .venv/bin/activate
pip install torch --index-url https://download.pytorch.org/whl/cpu   # CPU wheel, as in CI
pip install -r requirements-ci.txt                                   # pyproject deps minus llama-cpp-python

# Lint and test (what CI runs)
flake8 . --exclude .venv,frontend,documentation --count --select=E9,F63,F7,F82 --show-source --statistics
python -m pytest -q
```

With [simllm v0.2.1](https://github.com/goodput-dev/simllm/releases/tag/v0.2.1) on `PATH`, run
`python -m pytest tests -q -k simllm` to exercise both proxy providers on loopback. These tests skip
when the binary is absent. The gateway's inference routes fall back to a registered proxy when no
inference node can serve the model. Payment is still requested before the request is forwarded, so a
failed upstream call is charged; changing that is open in
[discussions/1](https://github.com/cryptuon/solanalm/discussions/1). A `ProxyNode` accepts
`openai_endpoint` and `anthropic_endpoint` URLs that override the endpoints in the proxy model config. With `stream_upstream=True`, it collects
provider events into the usual JSON reply before returning it to the gateway.

Start the gateway (development mode, payments simulated) and query it:

```bash
uvicorn core.gateway.server:app --port 8001      # or: python -m core.gateway.server
curl -s localhost:8001/v1/health
curl -s localhost:8001/v1/models
```

`scripts/run_gateway.py` and `scripts/quick_start.py` start a **minimal mock gateway** with canned responses, not
`core/gateway/server.py`; use the commands above for the real one. There is no `.env.example` yet
([#11](https://github.com/cryptuon/solanalm/issues/11)); see the [environment variables](#environment-variables) below.

## Project layout

```text
core/
  gateway/        FastAPI gateway (server.py) and OpenAI-compatible routes (openai_compat.py)
  registry/       node registry, health checks, node scoring
  nodes/          inference/, proxy/, training/, api/ (node REST + WebSocket), onion_handler.py (experimental)
  payments/       simulated and real SOL payments, wallet manager, treasury key storage
  training/       federated learning: aggregation, FedProx/FedAdam/SCAFFOLD, round coordinator
  privacy/        onion routing and payment obfuscation prototypes (experimental)
  config/, models/, security/, database/, cache/, monitoring/, tui/
client/python/    Python SDK (not yet importable as solanalm_client after install, #7)
tests/            pytest suite (offline)
scripts/          manual scripts; run_gateway.py is a minimal mock gateway
examples/         usage examples
frontend/         Vue node dashboard
docker/, deployment/  Compose files and the Kubernetes manifest generator
whitepaper/       SolanaLM whitepaper (LaTeX and PDF)
docs/             internal design notes; documentation/ is the MkDocs site
```

## Why this matters in 2026

The question is no longer "can inference be decentralized" but "who pays for it, and can they trust the result":

- **The agent economy needs machine-payable inference.** Autonomous agents make more inference calls than humans, at
  thinner margins, and increasingly hold their own wallets. Monthly invoices and seat licenses don't fit;
  **per-request micropayments** do, and Solana's low fees make settling per call plausible. Today the wallet is passed
  as the API key and payment is simulated; how callers should really pay is open in
  [this RFC](https://github.com/cryptuon/solanalm/discussions/1).
- **DePIN GPU compute needs a serving layer, not just a marketplace.** SolanaLM nodes are containers that phone home to
  a registry, so they could run on DePIN networks (io.net, Akash, Render, Nosana) or marketplace/spot GPUs (Vast.ai,
  RunPod).
- **Payable first, verifiable next.** Settlement and an on-chain audit trail are the first milestone (not built yet).
  The [roadmap](ROADMAP.md) then moves toward **verifiable inference**: signed attestation of which model produced a
  result, sampled re-execution, and, as research matures, cryptographic proofs.

The work needed to make this a network strangers pay to use is tracked in the
**[production-viability checklist](ROADMAP.md#production-viability-checklist)**, alongside the
**[cheapest path to production](ROADMAP.md#cheapest-path-to-production)**.

## Reference

### Key features

- **Multi-backend inference**: PyTorch / Transformers and llama.cpp locally; OpenAI and Anthropic via proxy nodes;
  Ollama via the enhanced node backend (Cohere is configured but not implemented). Score-based node selection.
- **Federated learning**: FedAvg, FedProx, FedAdam, SCAFFOLD; Gaussian noise on aggregated weights (no formal
  differential-privacy accounting yet); handles non-IID data; outlier updates excluded before aggregation. Rounds are
  coordinated in-process with simulated node updates ([#8](https://github.com/cryptuon/solanalm/issues/8)).
- **Security**: JWT, API keys and Solana wallet signatures; configurable rate limits; input sanitization; audit logging.
- **Node dashboard**: the node API serves a Vue dashboard and a Textual TUI (`core/nodes/api/`, `frontend/`, `core/tui/`).
- **Deployment**: Docker Compose (coordinator, inference nodes, PostgreSQL, Redis, a local Solana test validator) and Kubernetes manifests generated by
  `deployment/orchestrator.py` (no Helm chart yet).

### Manual setup

```bash
python scripts/verify_setup.py

# Gateway (real) and nodes, each in its own terminal
uvicorn core.gateway.server:app --port 8001
python scripts/run_node.py --type inference      # reads NODE_ID, WALLET_ADDRESS, NODE_PORT (default 8100)
python scripts/run_node.py --type training
```

### Docker and Kubernetes

```bash
# Compose (docker/docker-compose.yml; its coordinator service runs the minimal mock scripts/run_gateway.py)
docker-compose -f docker/docker-compose.yml up -d
docker-compose -f docker/docker-compose.yml up -d --scale inference-node=3
docker-compose -f docker/docker-compose.yml logs -f coordinator

# Kubernetes: generate Dockerfiles, Compose, manifests (deployment/k8s/) and monitoring config
python deployment/orchestrator.py generate
kubectl apply -f deployment/k8s/
kubectl get pods -n solanalm
```

### Python SDK

The SDK lives in `client/python/` and is not yet importable as `solanalm_client` after install
([#7](https://github.com/cryptuon/solanalm/issues/7)). Run examples from the repo root with `client/python` on
`PYTHONPATH` for now. The SDK's `join_training_round` posts to `/training/join`, which the gateway does not serve
yet.

```python
import asyncio
from solanalm_client import SolanaLMClient

async def main():
    async with SolanaLMClient("http://localhost:8001") as client:
        # Standard inference
        response = await client.inference(
            model="microsoft/DialoGPT-small",
            prompt="Explain quantum computing",
            wallet_address="your-wallet-address",
        )
        print(f"Response: {response.response}")
        print(f"Cost: {response.cost_sol} SOL")

        # Private inference with onion routing (experimental stub, #5)
        private_response = await client.private_inference(
            model="microsoft/DialoGPT-small",
            prompt="Sensitive business query",
            wallet_address="your-wallet-address",
            privacy_level="standard",
        )


asyncio.run(main())
```

### OpenAI API compatibility

Point the official OpenAI SDK at the gateway; the wallet address goes in the API key:

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://localhost:8001/v1",
    api_key="your-solana-wallet-address",
)

response = client.chat.completions.create(
    model="microsoft/DialoGPT-small",
    messages=[{"role": "user", "content": "Hello!"}],
    temperature=0.7,
)
print(response.choices[0].message.content)
```

`client/python/openai_compat.py` also has a small `SolanaLMOpenAI` wrapper.

### Advanced federated learning

```python
from core.training.advanced_algorithms import (
    AdvancedFederatedLearningManager, FLAlgorithm,
)

fl_manager = AdvancedFederatedLearningManager(FLAlgorithm.SCAFFOLD)

client_configs = {
    "client-1": {"local_epochs": 3, "learning_rate": 0.01, "data_size": 1000},
    "client-2": {"local_epochs": 2, "learning_rate": 0.005, "data_size": 500},
}

result = fl_manager.run_federated_round(
    participating_clients=["client-1", "client-2", "client-3"],
    client_configs=client_configs,
)
print(f"Round completed: Loss={result.global_loss:.4f}")
```

### Environment variables

Read by `core/config/settings.py`:

```bash
# Network
SOLANA_NETWORK=devnet|testnet|mainnet-beta
SOLANA_RPC_URL=https://api.devnet.solana.com
GATEWAY_HOST=localhost
GATEWAY_PORT=8001

# Security
JWT_SECRET=your-secret-key
API_KEY_SECRET=your-api-secret
RATE_LIMIT_PER_MINUTE=100

# Database (production)
DATABASE_URL=postgresql://user:pass@host:5432/solanalm
REDIS_URL=redis://localhost:6379

# External APIs (optional)
OPENAI_API_KEY=your-openai-key
ANTHROPIC_API_KEY=your-anthropic-key
COHERE_API_KEY=your-cohere-key

# Node endpoint advertised to the gateway (optional)
PUBLIC_URL=https://node.example.com   # full URL, used verbatim
ADVERTISE_HOST=node.internal          # host only; defaults to 127.0.0.1 for 0.0.0.0 binds
```

The gateway checks `<endpoint_url>/health` before registering a node, so a node
advertises a reachable address instead of its `0.0.0.0` bind address.

### Node configuration

```python
from core.nodes.inference.enhanced_node import EnhancedInferenceNode, ModelBackend

node = EnhancedInferenceNode(
    node_id="my-node",
    wallet_address="wallet-address",
    gateway_url="http://localhost:8001",
    backend=ModelBackend.LLAMA_CPP,  # or TRANSFORMERS, OPENAI_API, etc.
    model_name="llama-2-7b-chat",
    port=8100,
)
```

### OpenAI-compatible inference nodes

The `openai_compatible` backend connects to a running chat server. Include
`/v1` in `--base-url` and use an exact model ID from its `GET /v1/models`
response. Add `--api-key` if the upstream requires bearer authentication.
The node checks the model before registering with the gateway. Set
`PUBLIC_URL` to the node's reachable URL for a remote gateway. The node
forwards chat roles, sampling options and stop sequences, and uses the
upstream token counts for usage and the completion charge. A response
without valid usage fails the request.

These commands were tested with the development gateway and simulated
payments. Run each long-lived command in a separate terminal.

```sh
SOLANALM_ENVIRONMENT=development uvicorn core.gateway.server:app --port 8001
```

**llama.cpp llama-server** (CPU, Qwen2.5 0.5B). Set `GGUF` to your local
model file and put `llama-server` on your path.

```sh
llama-server -m "$GGUF" --alias local-qwen --port 8000 -ngl 0
python scripts/run_enhanced_node.py --backend openai_compatible --base-url http://localhost:8000/v1 \
  --model local-qwen --node-id node1 --wallet demo-wallet --port 8100
```

**Ollama /v1** with an already running local Ollama service and the model
`qwen2.5-0.5b:latest` installed.

```sh
python scripts/run_enhanced_node.py --backend openai_compatible --base-url http://localhost:11434/v1 \
  --model qwen2.5-0.5b:latest --node-id node2 --wallet demo-wallet --port 8101
```

Verify both routes through the gateway with the same prompt.

```sh
for model in local-qwen qwen2.5-0.5b:latest; do
  curl -fsS http://localhost:8001/v1/chat/completions -H 'Content-Type: application/json' \
    -d "{\"model\":\"$model\",\"messages\":[{\"role\":\"user\",\"content\":\"Say hello\"}],\"temperature\":0,\"max_tokens\":16,\"stop\":[\"END\"]}"
done
```

### Health and monitoring

```bash
curl http://localhost:8001/health            # gateway
curl http://localhost:8001/v1/health         # OpenAI-compatible API
curl http://localhost:8100/health            # node
curl http://localhost:8001/training/status   # federated training
```

`core/monitoring/metrics_collector.py` can export metrics in Prometheus format; the gateway does not expose a metrics
route yet. OpenTelemetry traces are planned ([#38](https://github.com/cryptuon/solanalm/issues/38)).

### Testing

```bash
python -m pytest -q                                   # what CI runs
python -m pytest tests/test_federation.py -v          # federated learning
python -m pytest tests/test_integration.py -v         # registry, payments (simulated), config
python -m pytest tests/test_openai_compat.py -v       # OpenAI-compatible API
python -m pytest tests/test_key_storage.py -v         # treasury key storage
python -m pytest -q -rxX                              # show xfail reasons

# End-to-end (manual; needs a running gateway)
python scripts/test_end_to_end.py
```

### Economic model (design)

Designed for the agent economy: pay per request, settle on-chain, meter in aggregate. Callers (increasingly
autonomous agents with their own wallets) fund a session and pay as work completes; operators would earn SOL for
inference requests and for participating in federated rounds. Each node declares per-request and per-token prices
(static per-node configuration today); reputation-weighted and demand-based pricing are planned. Pricing is currently
defined in several places that disagree ([#25](https://github.com/cryptuon/solanalm/issues/25)). See the
[cheapest path to production](ROADMAP.md#cheapest-path-to-production) and the
[payment settlement and metering](ROADMAP.md#payment-settlement-and-metering) checklist.

### Privacy (experimental; do not rely on it)

- **Onion routing**: multi-hop encrypted circuit prototype; the exit node currently returns a canned response ([#5](https://github.com/cryptuon/solanalm/issues/5))
- **FL noise**: Gaussian noise on aggregated weights, without formal privacy accounting
- **Payment obfuscation**: in-memory prototype only; nothing is mixed on-chain
- Whether to keep this layer is open: [RFC](https://github.com/cryptuon/solanalm/discussions/2)

### Documentation

The canonical documentation lives at <https://docs.cryptuon.com/solanalm/> (sources under
[`documentation/docs/`](documentation/docs/)):

- [Getting Started](https://docs.cryptuon.com/solanalm/getting-started/installation/)
- [Python SDK](https://docs.cryptuon.com/solanalm/guides/python-sdk/)
- [Running Nodes](https://docs.cryptuon.com/solanalm/guides/running-nodes/)
- [Federated Learning](https://docs.cryptuon.com/solanalm/guides/federated-learning/)
- [Privacy Features](https://docs.cryptuon.com/solanalm/guides/privacy/)
- [Gateway API](https://docs.cryptuon.com/solanalm/api/gateway/)
- [Architecture Overview](https://docs.cryptuon.com/solanalm/architecture/overview/)
- [Deployment](https://docs.cryptuon.com/solanalm/deployment/docker/)

Direction and milestones: [ROADMAP.md](ROADMAP.md).

### Acknowledgments

Solana Foundation (blockchain infrastructure), Hugging Face (model hosting and Transformers), PyTorch (federated
learning primitives), FastAPI (API framework).

## Research

The SolanaLM design is written up in the whitepaper in [`whitepaper/`](whitepaper/)
([PDF](whitepaper/solanalm-whitepaper.pdf), LaTeX source alongside).

## Contributing

SolanaLM is plain Python with an offline test suite, so it is easy to get started.

- Start with an issue labelled [`good first issue`](https://github.com/cryptuon/solanalm/issues?q=is%3Aopen+label%3A%22good+first+issue%22)
  or [`agent-ready`](https://github.com/cryptuon/solanalm/issues?q=is%3Aissue+is%3Aopen+label%3Aagent-ready)
  (each names the files involved and has "Done when" criteria).
- See everything that is planned on the [roadmap board](https://github.com/orgs/cryptuon/projects/1).
- Design questions (settlement model, privacy layer) are open as RFCs in
  [Discussions](https://github.com/cryptuon/solanalm/discussions); read them before large changes in those areas.
- Read [CONTRIBUTING.md](CONTRIBUTING.md) for the PR flow and [AGENTS.md](AGENTS.md) for commands, layout and
  conventions (for coding agents and humans alike). Please open an [issue](https://github.com/cryptuon/solanalm/issues)
  to discuss larger changes before sending a pull request.
- Looking for a longer-term role? See the [Cryptuon talent hub](https://github.com/cryptuon/talent).

Cryptuon Research is community-driven, with no company behind it; mainnet launches and tokens happen only by community
consensus (see the [charter](https://github.com/cryptuon/.github/blob/main/CHARTER.md)).

## Contributors

Thanks to everyone who has contributed. Pick an issue labelled [`good first issue`](https://github.com/cryptuon/solanalm/issues?q=is%3Aopen+label%3A%22good+first+issue%22)
or browse the [roadmap board](https://github.com/orgs/cryptuon/projects/1) to join them.

[![Contributors](https://contrib.rocks/image?repo=cryptuon/solanalm)](https://github.com/cryptuon/solanalm/graphs/contributors)

See the [org-wide contributors wall](https://github.com/cryptuon/.github/blob/main/CONTRIBUTORS.md).

## License

Licensed under the MIT License; see [LICENSE](LICENSE) for details.

---

## Part of Cryptuon Research

`solanalm` is one of [20 open-source blockchain-infrastructure projects](https://www.cryptuon.com/projects) from **[Cryptuon Research](https://www.cryptuon.com)**: blockchain theory, shipped as protocols.

**Related projects:** [Mentat](https://mentat.cryptuon.com/) · [DFPN](https://dfpn.cryptuon.com/) · [SolanaVault](https://solanavault.cryptuon.com/)

Docs: [docs.cryptuon.com/solanalm](https://docs.cryptuon.com/solanalm/) · Contact: [contact@cryptuon.com](mailto:contact@cryptuon.com)
