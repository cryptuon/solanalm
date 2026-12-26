# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

No version has been tagged yet. SolanaLM is experimental: payments are simulated by default and there is no on-chain program yet.

### Added

- Regression coverage for sparsification at both threshold boundaries and for preserving the original weights and biases (#75).
- An OpenAI-compatible gateway (`/v1/chat/completions`, `/v1/completions`) that routes to registered inference nodes and meters each request for payment in SOL.
- Chat completions accept `max_completion_tokens` as well as `max_tokens`, and the inference node token cap is configurable with `MAX_INFERENCE_TOKENS` (default 100) (#86).
- Proxy node model IDs come from a YAML config file (`PROXY_MODELS_FILE`, defaulting to `config/proxy_models.example.yaml`) and unknown providers fail fast (#10).
- Federated-learning aggregation (FedAvg, FedProx, FedAdam, SCAFFOLD), run in-process; the coordinator simulates node updates.
- A web frontend and an operator Terminal UI.
- GitHub Actions CI (flake8 fatal checks and pytest on Python 3.12).

### Changed

- Payments run as an offline simulation by default; airdrops are opt-in (#42).
- The SOLALM token design was withdrawn from the whitepaper and planning notes; the project has no token.
- The docs state what works today and no longer make unbacked claims.

### Fixed

- Exact SOL to lamport conversion (#36).
- Node capability serialization and registration (#44).
- The enhanced inference node's response, and startup without PyTorch (#47).
- Solana address handling with current `solana-py`/`solders`.
- Sample-weighted aggregation rejects negative, non-numeric and non-finite `samples_trained` values and an all-zero total with a `ValueError`, instead of dividing by zero or producing negative weights (#76).

### Security

- The node operator API and WebSocket require authentication (#41).
- Wallet sign-in is protected against replay (#40).
- Encrypted treasury keyfiles use random salts (#39), are created owner-only, and the treasury secret key is no longer logged.

[Unreleased]: https://github.com/cryptuon/solanalm/commits/main
