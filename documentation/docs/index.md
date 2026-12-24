# SolanaLM Documentation

**Decentralized AI Network on Solana**

!!! warning "Experimental (v0.1.x)"

    SolanaLM is a reference implementation, not a running network. Payments are
    simulated by default, no on-chain program is deployed, federated rounds are
    simulated in-process, and the privacy features are prototypes. See the
    [status table in the README](https://github.com/cryptuon/solanalm#status).
    Issues + PRs welcome — see the [GitHub repo](https://github.com/cryptuon/solanalm).

SolanaLM is an experimental OpenAI-compatible LLM inference network on Solana with per-request SOL payments and federated learning. The design goal is that nodes earn SOL for serving inference requests and for participating in training rounds.

---

## Key Features

<div class="grid cards" markdown>

-   :robot:{ .lg .middle } **Multi-Backend AI Inference**

    ---

    Run local models with PyTorch/Transformers or proxy OpenAI and Anthropic (Ollama via the enhanced node) through a unified interface. Cohere is planned.

    [:octicons-arrow-right-24: Learn more](guides/python-sdk.md)

-   :brain:{ .lg .middle } **Federated Learning**

    ---

    FedAvg, FedProx, FedAdam and SCAFFOLD aggregation with Byzantine filtering, run in-process today; network rounds are in progress.

    [:octicons-arrow-right-24: Federated Learning Guide](guides/federated-learning.md)

-   :lock:{ .lg .middle } **Privacy-Preserving**

    ---

    Experimental prototypes of onion routing and payment obfuscation. Not private yet; do not rely on them.

    [:octicons-arrow-right-24: Privacy Features](guides/privacy.md)

-   :coin:{ .lg .middle } **Earn SOL**

    ---

    Designed for two revenue streams (inference and training) with per-node pricing. Payments are simulated today.

    [:octicons-arrow-right-24: Payment System](architecture/payments.md)

</div>

---

## Quick Start

Get up and running in minutes:

```bash
# Clone and setup
git clone https://github.com/cryptuon/solanalm.git
cd solanalm && poetry install && poetry shell

# Start development environment
python scripts/quick_start.py

# Test the system
python scripts/test_end_to_end.py
```

[:octicons-arrow-right-24: Full Installation Guide](getting-started/installation.md)

---

## Basic Usage

### Python SDK

```python
import asyncio
from solanalm_client import SolanaLMClient

async def main():
    async with SolanaLMClient("http://localhost:8001") as client:
        response = await client.inference(
            model="microsoft/DialoGPT-small",
            prompt="Explain quantum computing",
            wallet_address="your-wallet-address"
        )
        print(f"Response: {response.response}")
        print(f"Cost: {response.cost_sol} SOL")

asyncio.run(main())
```

### OpenAI-Compatible API

```python
from openai import OpenAI

# There is no dedicated SDK class: point the official OpenAI SDK at the gateway.
client = OpenAI(
    base_url="http://localhost:8001/v1",
    api_key="your-solana-wallet-address",  # sent as the bearer token; an "sk-" prefix is stripped
)

response = client.chat.completions.create(
    model="microsoft/DialoGPT-small",
    messages=[{"role": "user", "content": "Hello!"}],
)
print(response.choices[0].message.content)
```

[:octicons-arrow-right-24: SDK Documentation](guides/python-sdk.md)

---

## Architecture Overview

```
┌─────────────────────────────────────────────────────────────────┐
│                      User Interfaces                             │
│  ┌───────────┐  ┌───────────┐  ┌───────────┐  ┌─────────────┐   │
│  │Python SDK │  │ OpenAI API│  │Web Dashboard│ │Terminal TUI│   │
│  └─────┬─────┘  └─────┬─────┘  └─────┬─────┘  └──────┬──────┘   │
└────────┼──────────────┼──────────────┼───────────────┼──────────┘
         └──────────────┴──────────────┴───────────────┘
                               │
                    ┌──────────▼──────────┐
                    │    Gateway API      │
                    │   Load Balancer     │
                    └──────────┬──────────┘
                               │
                    ┌──────────▼──────────┐
                    │   Node Registry     │
                    └──────────┬──────────┘
                               │
       ┌───────────────────────┼───────────────────────┐
       │                       │                       │
┌──────▼───────┐    ┌──────────▼─────────┐    ┌───────▼───────┐
│ Inference    │    │ Training Nodes     │    │ Proxy Nodes   │
│ Nodes        │    │ • Federated FL     │    │ • OpenAI API  │
│ • PyTorch    │    │ • Privacy FL       │    │ • Anthropic   │
│ • llama.cpp  │    │ • Model Training   │    │ • Cohere      │
└──────────────┘    └────────────────────┘    └───────────────┘
```

[:octicons-arrow-right-24: Architecture Details](architecture/overview.md)

---

## Deployment Options

| Environment | Description | Use Case |
|-------------|-------------|----------|
| **Local** | Single-command setup | Development, testing |
| **Docker** | Full containerized stack | Staging, small deployments |
| **Kubernetes** | Production-grade orchestration | Enterprise, high availability |

[:octicons-arrow-right-24: Deployment Guide](deployment/docker.md)

---

## Community & Support

- **GitHub Issues**: [Report bugs and request features](https://github.com/cryptuon/solanalm/issues)
- **GitHub Discussions**: [Ask questions and share ideas](https://github.com/cryptuon/solanalm/discussions)
- **Marketing site**: [solanalm.cryptuon.com](https://solanalm.cryptuon.com/)

---

## License

SolanaLM is open-source software licensed under the [MIT License](https://opensource.org/licenses/MIT).
