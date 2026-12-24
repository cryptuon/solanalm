# CLAUDE.md

Read [`AGENTS.md`](AGENTS.md) first: it has the exact commands CI runs, the project layout, conventions, and how to pick up work. This file only adds Claude Code specifics.

- Run `python -m pytest -q` and the flake8 command from `AGENTS.md` before declaring a change done.
- Payments are simulated by default (`SOLANALM_ENVIRONMENT=development`). Never use a funded wallet or a real private key while working on this repo; tests use generated keypairs and the `offline_rpc` fixture.
- Current status of each subsystem (what works, what is simulated or a stub) is the "Status" table in `README.md`. Do not describe stubbed features as working in code comments or docs.
- Component quick reference:
  - Gateway: `uvicorn core.gateway.server:app` (the real gateway; `python scripts/run_gateway.py` is only a canned-response mock demo)
  - Nodes: `python scripts/run_node.py --type inference|training|proxy|hybrid --node-id <id> --wallet <addr>`
  - Operator TUI: `python -m core.tui`
