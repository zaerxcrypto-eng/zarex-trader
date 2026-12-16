# Security policy

## Current capability boundary

- This release is a local, paper-trading application only. It does not authenticate to an exchange or broker and does not submit real orders.
- No API keys, passwords, withdrawal permissions, or account tokens are required or stored by this build.
- The local Streamlit service is bound to `127.0.0.1`; do not change this to `0.0.0.0` unless a separately reviewed authentication and network-security design is added.
- The gold price is an indicative data reference, not a broker execution price or contract specification.

## Reporting a vulnerability

Do not publish secrets, API keys, account identifiers, or exploit details in a public issue. Contact the repository owner privately through GitHub's security reporting feature. If a credential was ever committed by mistake, revoke it at the provider immediately; deleting the file or commit alone is not sufficient.

## Before any live-trading integration

A separate security review is required. API keys must be stored outside source control, use read/trade-only permissions as needed, and have withdrawals disabled. Live trading must include exchange-side order validation, idempotency, reconciliation, hard exposure limits, emergency stop controls, and monitored stop execution. This repository does not implement these capabilities.
