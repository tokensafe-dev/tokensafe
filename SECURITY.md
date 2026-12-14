# Security Policy

## Supported Versions

| Version | Supported          |
| ------- | ------------------ |
| 5.16.x  | :white_check_mark: |
| < 5.16  | :x:                |

---

## Reporting a Vulnerability

We take the security of TokenSafe and our users' credentials seriously.

If you discover a security vulnerability (such as secret leak risks, proxy bypasses, or license verification flaws), **do not open a public issue**.

### Preferred Channels

1. **GitHub Security Advisory**: Submit a private report via [GitHub Advisory Submission](https://github.com/tokensafe-dev/tokensafe/security/advisories/new).
2. **Email**: Send details directly to `support@tokensafe.dev`.

### What to Include

Please provide:
- Description of the issue and affected components (e.g., `tokensafe/secret_redactor.py`, `tokensafe/proxy.py`, `tokensafe/license_manager.py`).
- Steps to reproduce or a minimal proof of concept (PoC).
- Potential impact.

### Response Timeline

- **Initial Response**: Within 48 hours.
- **Triage & Status Update**: Within 5 business days.
- **Public Disclosure**: Coordinated after a patched release is published.

## Acknowledgements

We credit the people who report issues here, unless they ask us not to.

- Arnaud ASSAD (@arhuman, KwalitAI) for the ACP review-permission and proxy authentication findings, fixed in 5.16.7.

If you report a vulnerability and would like a different name, a link, or no public credit, say so in the report.
