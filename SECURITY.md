# Security Policy

The Dexel Base team takes the security of our software and users seriously. This document outlines our security practices, supported versions, and how to responsibly disclose security vulnerabilities.

---

## Supported Versions

Only the latest commit on the `main` branch receives active security updates and patches.

| Branch / Version | Supported          |
| ---------------- | ------------------ |
| `main`           | :white_check_mark: |
| Older releases   | :x:                |

Self-hosters are strongly encouraged to pull updates from `main` regularly to ensure all security patches are applied.

---

## Reporting a Vulnerability

If you discover a security vulnerability in Dexel Base, please report it responsibly. **Do not create public issues or discuss vulnerabilities in public forums.**

### Preferred Reporting Methods

1. **GitHub Private Vulnerability Reporting (Recommended):**
   - Navigate to the [Security Advisories](https://github.com/theadityasinghal/dexel-base/security/advisories) tab of this repository.
   - Click **"Report a vulnerability"** to open a private advisory draft.

2. **Direct Email:**
   - If you cannot use GitHub Security Advisories, send an email to **[adityaweb101@gmail.com](mailto:adityaweb101@gmail.com)** with the subject line:  
     `[SECURITY] Dexel Base Vulnerability Report - <Brief Summary>`.

### Information to Include in Your Report

To help us investigate and triage the issue efficiently, please include:

- A clear description of the vulnerability and its potential impact.
- Affected component(s) (e.g. AI tool execution, BYOK key store, permission checks, database query, authentication).
- Step-by-step instructions to reproduce the issue (including proof-of-concept scripts, payloads, or screenshots if applicable).
- Any proposed remediation or patch if you have developed one.

---

## Response & Disclosure Process

1. **Acknowledgment:** We aim to acknowledge receipt of your report within 48 hours.
2. **Assessment & Confirmation:** We will validate the vulnerability and determine its severity.
3. **Patch & Coordinated Disclosure:** We will develop and test a fix. Once resolved, we will publish a patch on `main` and credit the reporter in the release notes / advisory (unless anonymity is requested).

---

## Security Best Practices for Self-Hosters

When hosting an instance of Dexel Base, follow these essential operational security guidelines:

- **Protect Your `.env` File:** Never commit your `.env` file to version control. Keep `DISCORD_TOKEN`, `DATABASE_URL`, `LAVALINK_PASSWORD`, and API keys confidential.
- **BYOK Encryption:** Dexel Base utilizes AES-GCM encryption (`utils/crypto.py`) for user-provided BYOK API keys. Ensure `ENCRYPTION_KEY` in `.env` is a secure, 32-byte hex-encoded string generated via `openssl rand -hex 32` or `secrets.token_hex(32)`.
- **Database Access:** Restrict PostgreSQL access to `localhost` or your private internal network. Never expose your PostgreSQL port directly to the public internet.
- **Bot Permissions:** Grant the bot only the Discord permissions strictly required for your server's configured modules.
- **Untrusted Content:** Prompt injection defenses wrap untrusted inputs in `<untrusted_*>` tags. Avoid removing these boundaries when writing custom AI tools.
