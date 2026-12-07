# Clobe read-only discovery and reconciliation setup

This integration is intentionally offline until an authorized non-production
Clobe connection advertises its real MCP contract. Price does not contain a
guessed Clobe tool name, request field, response field, pagination token, or
VAT classification.

## Current gate

- Official endpoint: `https://api.clobe.ai/mcp`.
- Public Clobe documentation confirms company-scoped reads for bank accounts,
  balances, transactions, and purchase/sales tax invoices.
- Public documentation does not publish the MCP `tools/list` names or JSON
  schemas needed to build a provider adapter.
- No provider-authorized sandbox credential was available for this change.
- API E2E was therefore not run. A `live_` key must never be used. If a future
  provider-issued sandbox credential becomes available, retain only its
  non-secret environment classification in evidence. The research inventory
  confirms OAuth documentation and leaves the sandbox key format unknown.

Official pages used for the discovery gate:

- <https://docs.clobe.ai/ai-agent/clobe-mcp-guide/>
- <https://docs.clobe.ai/data-connect/supported-institutions/>
- <https://docs.clobe.ai/data-connect/data-collection-policy-guide/>
- <https://docs.clobe.ai/team-management/roles>

## First authorized discovery

Use a provider-authorized non-production tenant containing only synthetic
company, account, transaction, and invoice data.

1. Record the environment label without recording tokens or OAuth material.
2. Fetch the exact advertised `tools/list`.
3. Retain every tool name, description, and input JSON schema exactly as
   advertised.
4. Review an allowlist containing only the five semantic read areas used by
   Price:
   - accessible companies;
   - accounts;
   - balances;
   - bank transactions;
   - purchase and sales invoices.
5. Exclude every mutation-capable tool, including refresh, invoice issue,
   transfer, approval, certificate, point, notification, and callback actions.
6. Record the selected stable company identifier. A display name is not a
   unique scope.
7. Record exact date, account, pagination, terminal, completeness, and
   provider-freshness semantics from the advertised contract.
8. Canonicalize and hash the complete retained discovery document with
   SHA-256. Do not hash a hand-written summary.

If any item is absent, stop. Do not supply conventional names such as
`company_id`, `cursor`, `page`, `limit`, or `updated_at` unless the provider
actually advertises them.

## Price boundary

`price.integrations.clobe_config` defines the fail-closed boundary:

- `ClobeReadOnlyConfig` is the expected Price company, date interval, selected
  account IDs, accepted discovery digest, and maximum freshness age.
- `ContractSnapshot` is the evidence from one authorized read.
- `Coverage` records whether each required semantic area covers the exact
  company, interval, accounts, and advertised terminal condition.
- `require_usable_snapshot(...)` rejects missing or changed schemas, company
  drift, missing provider freshness, stale data, partial account/date coverage,
  unknown completeness, and incomplete pagination.

The module stores no secret and performs no network request. A future adapter
must normalize only fields proven by the retained schema, then pass typed
observations to `price.integrations.clobe_reconcile`.

## Reconciliation inputs and outcomes

The reconciliation layer accepts:

- one balance for every configured account;
- bank transactions with an explicit purpose supplied by trusted upstream
  facts, never inferred from a deposit description;
- purchase or sale invoices with signed integer KRW gross values;
- an issue date when the provider actually supplies one;
- opaque company, account, record, counterparty, and duplicate keys.

It reports:

- exact, split, batch, and refund matches;
- partial settlement;
- sale receivables and purchase payables;
- cash with no invoice candidate, without claiming an invoice is issuable;
- missing invoice issue dates separately from receivables/payables;
- duplicate candidates and allocations that remain ambiguous, including cash
  linked to undated or duplicate invoice observations and mixed-sign groups;
- explicit exclusions for owner, interest, loan, card, PG, internal-transfer,
  and unknown cash purposes.

No output assigns a VAT category. Missing tax data remains missing.

## Synthetic verification only

Tests use synthetic IDs and integer KRW values. They do not contain customer
names, registration numbers, account numbers, credentials, emails, or live
provider responses. A later API E2E is valid only when all of the following are
retained:

- provider-authorized non-production tenant proof;
- sandbox credential classification without secret material;
- exact discovery schemas and SHA-256;
- synthetic stable company and account IDs;
- fixed scoped counts and totals;
- every continuation value and terminal condition;
- provider freshness and local fetch timestamps;
- redacted response hashes;
- proof that no write-capable tool was invoked.
