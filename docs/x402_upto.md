# SVM `upto` for metered token billing

Design proposal for [#96](https://github.com/cryptuon/solanalm/issues/96), part of
[#48](https://github.com/cryptuon/solanalm/issues/48). Reviewed 2026-12-23 against
SolanaLM `4ef9586`. No payment behavior is implemented by this document.

## Current behavior and scope

On the reviewed main branch, [PricingConfig](../core/models/schemas.py) uses
float SOL rates; `InferenceRequest.max_tokens` is a limit and
`InferenceResponse.tokens_generated` reports output usage.
[The native gateway](../core/gateway/server.py) pays only `per_request` before
dispatch. [OpenAI-compatible routes](../core/gateway/openai_compat.py) dispatch
without calling the payment client. [SolanaPaymentClient](../core/payments/solana_client.py)
simulates SOL payments in development; its real path transfers treasury SOL.
A bearer wallet string is not proof of payer ownership. Existing wallet-auth
helpers do not make these gateway routes authenticated budget principals.

[#25](https://github.com/cryptuon/solanalm/issues/25) and open
[PR #73](https://github.com/cryptuon/solanalm/pull/73) propose shared Decimal pricing
and an upfront `per_request + per_token * max_tokens` ceiling. Open
[PR #84](https://github.com/cryptuon/solanalm/pull/84) proposes one serving path
for native and OpenAI routes. Neither PR is merged at this review. They are
integration dependencies, not current behavior or security guarantees.
[#94](https://github.com/cryptuon/solanalm/issues/94) covers exact challenges;
[#95](https://github.com/cryptuon/solanalm/issues/95) covers exact verification,
settlement and replay rejection.

The maintainer's [#48 clarification](https://github.com/cryptuon/solanalm/issues/48#issuecomment-7960736168)
calls for stablecoin x402 pricing, preserved SOL simulation, currency-independent
charging, per-request/API-key limits and the concurrency scenario below.
[RFC #1](https://github.com/cryptuon/solanalm/discussions/1) and
[discussion #56](https://github.com/cryptuon/solanalm/discussions/56) could not be
retrieved during this review; their requirements here come from that accessible
maintainer summary, not an independent reading of those threads.

## Exact payment versus an escrowed ceiling

[SVM exact][exact] transfers a fixed amount. A signed transfer cannot be reduced
after generation without invalidating its signature. Charging for `max_tokens`
therefore cannot represent actual usage when generation stops early.

[SVM upto][upto] instead uses one payment channel per authorization/request:

1. The server advertises the ceiling, SPL mint, CAIP-2 network, recipient,
   sponsor `feePayer`, `receiverAuthorizer`, token program and withdrawal delay.
   Current v2 transport uses `PAYMENT-REQUIRED`, `PAYMENT-SIGNATURE` and
   `PAYMENT-RESPONSE`, not interchangeable legacy `X-PAYMENT` headers.
2. The caller signs the channel `open` transaction, committing its deposit
   ceiling and payout distribution. The facilitator checks the transaction and
   client signature, co-signs as fee/rent sponsor, and performs deposit settle.
   Confirmed `Open` state with `deposit == maxAmount` is required before inference;
   a read-only `/verify` success is insufficient.
3. After metering, the receiver authorizer signs a cumulative voucher for the
   actual charge. Claim settle uses `settle_and_seal`, then `distribute`.
   Verification uses the maximum `amount`; claim requirements use actual
   `amount`, while the authorization's `maxAmount` stays unchanged.

Zero-charge claims still require receiver-authorizer authentication; they are
not unauthenticated refund requests.

Admission must bind mint/network/recipient/ceiling and channel identity, validate
the transaction's allowed instructions and signers, and check validity windows
and withdrawal delay. Voucher expiry is not a client-signed `open` term; allow
enough time for inference and confirmed claim, with expiry recovery planned.

The [payment-channels program][channels] supports broader channel lifecycles,
but this x402 profile settles at most once per authorization. In this profile,
the facilitator is a zero-share payee; settlement goes to `payTo`. The server
controls voucher authorization unless it explicitly delegates that authority to
an authenticated facilitator. The client trusts that authorizer's metering
within the ceiling. Sponsorship, payout and voucher-signing roles are distinct.
Facilitator liveness remains necessary: an early seal can prevent payment for
completed work. Delegating the authorizer adds trust in its amount selection.

After sealing, `distribute` pays actual usage and returns `deposit - actual` to
the payer. Later `reclaim`, if needed, recovers channel-account SOL rent for the
recorded rent payer; token refunds do not wait for rent reclamation. If normal
closure stalls, the payer can `request_close`, wait the configured grace period,
then use the permitted seal/withdrawal path. These are protocol operations,
not effects of releasing an application budget entry.

## Pricing, units and metering

For an accepted model-price snapshot, propose:

```text
ceiling = per_request + per_token * max_tokens
actual  = per_request + per_token * trusted_generated_tokens
0 <= actual <= ceiling
```

Failed or aborted inference has actual charge zero under the upto failure
policy, including the base fee. `minimum_payment` is currently advertised but
not enforced on main; applying a floor changes the approved ceiling formula.
Its future semantics need an explicit decision before changing either formula.

Both calculations must use the same immutable snapshot: request/model/node
identity, rates, asset/network/decimals, recipient, token limit and quote ID.
Updates affect newly accepted quotes, never an in-flight request. Across remote
nodes, protect the snapshot with an authenticated gateway-node contract or
node-issued authenticated quote; a client-supplied price or version alone is
not authoritative. Snapshot authenticity remains an integration decision.

Use Decimal rates and integer atomic amounts, serializing monetary decimals as
strings. Convert at the payment boundary with an explicit, agreed rounding
rule; reject non-finite/negative rates, excessive counts, overflow and actual
amounts above the authorized atomic ceiling. Existing [SOL helpers](../core/payments/units.py)
use nine-decimal lamports and ties-to-even rounding; preserve simulation's
behavior. An SPL mint has its own validated decimals and token program, with
SOL still needed for sponsored fees/rent. Do not reuse lamport scaling for an
SPL asset, silently convert SOL prices, or infer a chosen stablecoin from an
SDK default. A credit is an application accounting unit whose asset mapping
must be explicit.

A proposed currency-independent boundary separates `quote(rates, token_limit)`,
`metered_amount(snapshot, usage)`, budget admission and payment
`authorize/settle/status` operations. Carry asset identity and atomic amounts
explicitly; keep SOL simulation and an eventual SPL adapter separate.

The gateway must validate usage from a trusted backend/tokenizer, bound it to
the request and preserve it durably before settlement. Local inference counts
generated token IDs, but the enhanced backend currently estimates with
`len(response_text.split())`; OpenAI prompt usage is also approximate. Whitespace
counts, client totals and untrusted node `cost_sol` cannot authorize payment.
Define tokenizer/version, provider usage trust, and delivered-output policy.
Cryptographic payment verification proves neither truthful metering nor delivery.

## Application budgets and request lifecycle

Before dispatch, authenticate the API key to a budget principal and atomically
reserve the full ceiling, checking both per-request maximum and available
session/key budget. Requests sharing a principal share the same ledger, across
workers and restarts. Reuse existing SQL/Redis facilities only after assessing
their durability and transaction semantics; process-local checks are insufficient.
Persist a conditional state transition, not a read followed by an independent
decrement. Reservation is a ledger hold, not an SPL transfer or channel deposit.

```mermaid
flowchart LR
    A[Authenticate and snapshot quote] --> B[Atomically reserve ceiling]
    B --> C[Validate authorization and confirm escrow open]
    C --> D[Dispatch and meter inference]
    D --> E[Persist actual amount and settlement identity]
    E --> F[Claim, seal and distribute]
    F --> G[Confirm receipt and finalize budget]
    D -->|Failure or abort| H[Zero-charge close and release app hold]
    C -->|Unknown outcome| I[Hold pending amount and reconcile chain state]
    F -->|Unknown outcome| I
    I -->|Deposit confirmed, execution not started| D
    I -->|Claim confirmed| G
    I -->|Safe to resume claim| F
```

For non-streaming requests, deliver the response after claim settlement.
Once settlement confirms, record the actual debit and release unused budget.
Admission/deposit failures with a definite no-payment outcome release the hold.
A definite inference failure releases the full application hold and schedules
the authenticated zero-charge close; actual on-chain refund remains pending
until distribution confirms. Track that exposure separately and do not advertise
escrow as spendable wallet funds. An uncertain execution/settlement outcome stays
pending instead of becoming a premature release.

Client disconnect or timeout is not proof of zero usage or failed settlement.
Persist state before cancellation and let a recovery worker determine the
terminal outcome. For aborted/undelivered work the spec calls for zero-charge
closure. Streaming sends output before final settlement, so partial-delivery
billing and receipt delivery need a separately agreed policy; do not claim it
is covered by a non-streaming handler or reuse one upto authorization for
multiple incremental settlements.

## Acceptance scenario and exactly-once effects

These are proposed ledger balances in credits, not existing gateway behavior:

| Event | Available | Reserved | Spent |
| --- | ---: | ---: | ---: |
| Start | 100 | 0 | 0 |
| A atomically reserves 60 | 40 | 60 | 0 |
| B concurrently requests 60; denied before dispatch | 40 | 60 | 0 |
| A succeeds for 25 and settlement confirms | 75 | 0 | 25 |

The final transition releases 35. If inference fails, release all 60: available
returns to 100, spent stays zero, and any opened channel needs zero-charge closure.
Retrying confirmed settlement leaves balances unchanged and never pays twice.

Use a durable unique mapping from network/channel authorization to gateway
request, reservation and final voucher/amount. Acquire execution ownership
atomically before dispatch; replaying a payment or client request ID must not
start another inference. Deposit and claim need distinct phase identities.
The spec's short-term facilitator cache does not provide cross-worker/restart
application idempotency. Persist transaction signatures and receipts, reuse a
known result, and query channel/transaction state after ambiguous RPC outcomes
before any retry. A timeout must not create a fresh payment or second node payout.
On-chain channel sealing enforces one terminal claim; application bookkeeping
must also commit/release only once. On-chain discovery can recover channels,
but cannot reconstruct lost metering or request records.

Whether `payTo` is the inference node or gateway treasury, and how a gateway
would pay nodes separately, remains unresolved. This scenario requires exactly
one economic payout for the request; it does not silently add treasury transfers.

## Dependencies and decisions before implementation

Sources inspected on upstream main on the review date:

- The [program repository][channels] reports a mainnet deployment and audit;
  neither verifies a SolanaLM integration or the intended devnet/local deployment.
- [TypeScript upto][ts-upto] documents client/server/facilitator support. Its
  [facilitator source][ts-facilitator] implements deposit/claim paths; its
  default in-memory stores/cache are not a durable multi-replica application
  ledger. No end-to-end execution was performed for this note.
- The [official Python SVM directory][python-svm] and its README expose exact,
  with no SVM upto module at this review. Payment-channel clients are currently
  [Rust and TypeScript][channel-clients]. Python upto support or an explicitly
  approved integration boundary is a blocker; do not hand-roll the protocol.
- Current [Python SDK metadata][python-meta] also requires newer FastAPI through
  its framework extra and `solders>=0.29` through SVM. SolanaLM's
  [dependency constraints](../pyproject.toml) use FastAPI `^0.116.1` and
  solana-py `^0.36.9`; compatible pinned versions need resolution. No SDK version
  is selected or installed here.

Before implementing: resolve shared pricing and serving PR integration; select
mint, decimals, network, supported deployed program, facilitator and confirmation
policy; choose receiver-authorizer custody/delegation and payout ownership;
agree minimums, rounding, trusted metering and streaming failure policy; design
durable budget/replay/settlement recovery and snapshot authentication. Keep
simulated SOL as the default. Prefer a later opt-in local/devnet integration
test with disposable assets; a published spec or mocked success is insufficient.

Gateway lifecycle changes belong in `server.py`/`openai_compat.py`, or the shared
serving module if PR #84 lands. Schemas and pricing need asset-aware quotes and
trusted usage; `node_registry.py` needs authenticated request/snapshot/usage
binding; payment processing needs a separate escrow adapter and durable receipts.
Budget/auth configuration must identify a real principal. None of these runtime,
test or dependency changes are part of #96.

[exact]: https://github.com/x402-foundation/x402/blob/dcd6d4f6ad32c9bcb4d917426acb773334ed003f/specs/schemes/exact/scheme_exact_svm.md
[upto]: https://github.com/x402-foundation/x402/blob/dcd6d4f6ad32c9bcb4d917426acb773334ed003f/specs/schemes/upto/scheme_upto_svm.md
[channels]: https://github.com/solana-foundation/payment-channels/blob/ab36e9b4d07b7ccdc49f93986fa774fe9e4c5eba/README.md
[ts-upto]: https://github.com/x402-foundation/x402/blob/dcd6d4f6ad32c9bcb4d917426acb773334ed003f/typescript/packages/mechanisms/svm/src/upto/README.md
[ts-facilitator]: https://github.com/x402-foundation/x402/blob/dcd6d4f6ad32c9bcb4d917426acb773334ed003f/typescript/packages/mechanisms/svm/src/upto/facilitator/scheme.ts
[python-svm]: https://github.com/x402-foundation/x402/tree/dcd6d4f6ad32c9bcb4d917426acb773334ed003f/python/x402/mechanisms/svm
[python-meta]: https://github.com/x402-foundation/x402/blob/dcd6d4f6ad32c9bcb4d917426acb773334ed003f/python/x402/pyproject.toml
[channel-clients]: https://github.com/solana-foundation/payment-channels/tree/ab36e9b4d07b7ccdc49f93986fa774fe9e4c5eba/clients
