# AGENTS.md

Notes for coding agents (and humans) working on SolanaLM, an experimental OpenAI-compatible LLM inference network on Solana with per-request SOL payments and federated learning. Python 3.12, FastAPI, PyTorch.

## Commands

These match `.github/workflows/ci.yml`.

```sh
python3.12 -m venv .venv && . .venv/bin/activate
pip install torch --index-url https://download.pytorch.org/whl/cpu   # CPU wheel, as in CI
pip install -r requirements-ci.txt                                   # pyproject deps minus llama-cpp-python

flake8 . --exclude .venv,frontend,documentation --count --select=E9,F63,F7,F82 --show-source --statistics
python -m pytest -q                                                  # all tests (tests/ only)
python -m pytest tests/test_federation.py -q                         # one file
python -m pytest -q -rxX                                             # show xfail reasons
```

- Run the real gateway with `uvicorn core.gateway.server:app`. `scripts/run_gateway.py` is a canned-response mock demo, not the gateway — do not test against it.
- Poetry (`poetry install`) is the documented dev setup, but it cannot install the root package yet (see #7). CI uses pip and `requirements-ci.txt`; keep that file in sync with `[tool.poetry.dependencies]` in `pyproject.toml`.
- Tests must not need the network, a real Solana RPC, model downloads or GPUs. Use the `offline_rpc` fixture in `tests/conftest.py` for anything that constructs `SolanaPaymentClient` or `WalletManager`.
- `scripts/test_*.py` are manual scripts that need a running gateway; they are not part of the test suite.

## Layout

- `core/gateway/`: FastAPI gateway (`server.py`) and OpenAI-compatible routes (`openai_compat.py`).
- `core/registry/`: node registry, health checks, node scoring.
- `core/nodes/`: node types. `inference/` (Transformers, `enhanced_node.py` adds llama.cpp, Ollama, API backends), `training/`, `proxy/` (OpenAI, Anthropic over HTTP), `api/` (node-side REST + WebSocket), `onion_handler.py` (experimental).
- `core/payments/`: `solana_client.py` (simulated and real SOL payments), `wallet_manager.py`, `key_storage.py` (treasury keys: env, file, encrypted file, memory).
- `core/training/`: federated learning. `model_aggregation.py` (FedAvg, robust and noise-added aggregation, quantization), `advanced_algorithms.py` (FedProx, FedAdam, SCAFFOLD), `federation.py` (round coordinator; currently simulates node updates).
- `core/privacy/`: onion routing and payment obfuscation prototypes (experimental; see RFC discussions/2).
- `core/models/schemas.py`: pydantic models shared across the system.
- `core/config/settings.py`: settings and environment variables.
- `core/security/`, `core/database/`, `core/cache/`, `core/monitoring/`, `core/tui/`: auth, SQLAlchemy models, Redis, metrics, Textual operator TUI.
- `client/python/`: Python SDK and OpenAI-compatible client.
- `tests/`: pytest suite. `docs/`: internal design notes. `documentation/`: the mkdocs site (published at docs.cryptuon.com/solanalm). `frontend/`: Vue dashboard. `docker/`, `deployment/`: Compose files and the Kubernetes manifest generator.

## Conventions

- Solana addresses: parse with `solders.pubkey.Pubkey.from_string(...)`. `Pubkey(...)` takes raw bytes, and `solana.publickey` no longer exists. Valid addresses are 32 to 44 base58 characters.
- Never log or print secret key material. `str(Keypair)` is the base58 secret key; log `keypair.pubkey()` instead.
- Payments default to simulation in development. Do not add code paths that move real SOL without tests against a fake RPC.
- Async code uses `asyncio`; async tests use `@pytest.mark.asyncio`.
- Raise `HTTPException` with a deliberate status in routes; if you wrap a handler in `try/except Exception`, re-raise `HTTPException` first.
- Keep GitHub Actions pinned by commit SHA, as in `.github/workflows/ci.yml`.
- Add tests for behaviour changes. Do not delete failing tests; fix them, or mark only that test `xfail` with a link to an issue.

## Do not touch

- Performance, latency, cost or throughput figures in `README.md`, `ROADMAP.md` or `documentation/`. Do not add numbers without a reproducible benchmark in the repo (see #9).
- `poetry.lock` beyond what your change needs.
- `whitepaper/` build artefacts and `docs/` historical planning notes, unless the issue is about them.
- Real keys, `.env` files, keypair JSON files. Never commit them.

## Picking work

- Look for issues labelled [`agent-ready`](https://github.com/cryptuon/solanalm/issues?q=is%3Aissue+is%3Aopen+label%3Aagent-ready): they name the files involved and list "Done when" criteria.
- All open work is on the roadmap board: https://github.com/orgs/cryptuon/projects/1
- Comment on the issue to claim it, keep the PR to one issue, and link it with `Fixes #N`.
- Design questions (settlement model, privacy layer) are open as RFCs in [Discussions › Ideas](https://github.com/cryptuon/solanalm/discussions/categories/ideas); read them before large changes in those areas.
- See `CONTRIBUTING.md` for the PR flow.
