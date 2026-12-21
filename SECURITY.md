# Security Policy

## Reporting a vulnerability

SolanaLM is pre-launch. Security findings are tracked in **public issues** on purpose, so that fixes and discussion stay visible.

1. **Default:** open an issue with the `security` label: https://github.com/cryptuon/solanalm/issues/new
2. **If a finding must stay private** (for example, it affects a deployment someone else runs), use **[Report a vulnerability](https://github.com/cryptuon/solanalm/security/advisories/new)** instead, or email **contact@cryptuon.com** with the subject line `SECURITY: solanalm`.

Expect an initial acknowledgement within 48 hours.

When reporting, please include:

- A description of the vulnerability and its potential impact
- Steps to reproduce, or a proof-of-concept where possible
- The affected version (or commit) of the project
- Any mitigations or workarounds you've identified

## Areas of particular interest

- Treasury key handling (`core/payments/key_storage.py`, `core/payments/wallet_manager.py`)
- Payment and payer authentication (`core/payments/`, `core/gateway/`)
- Authentication, API keys and wallet-signature checks (`core/security/`)

Known design gaps that are already public and tracked (no need to report them again): payer authentication before real-SOL mode (#4) and the fixed PBKDF2 salt for encrypted keyfiles (#12).

## Coordinated disclosure

We'll work with you to understand the issue, assess severity, and prepare a fix. We ask that you:

- If you reported privately, give a reasonable window for a fix to land before disclosing it publicly
- Avoid testing against shared infrastructure, third-party services, or other users' data, and never against mainnet funds
- Don't use the vulnerability beyond what's needed to demonstrate it

Once a fix is shipped, we're happy to credit the reporter in release notes unless they prefer to remain anonymous.

## Scope

This policy covers the source code in this repository. It does not cover:

- Third-party dependencies (please report those upstream first)
- Issues in user infrastructure caused by misconfiguration
- Vulnerabilities that require physical access to the system

## Supported versions

SolanaLM is experimental (v0.1.x) and not deployed as a public network. Security fixes are applied to `main`. Older versions do not receive backports.

## Bounty

We don't operate a bug bounty program. Reports are appreciated and credited, but we don't offer monetary rewards at this time.
