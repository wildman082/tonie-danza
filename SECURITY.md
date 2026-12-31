# Security policy

## Scope

Tonie DANZA is an early-stage, unofficial monitoring project. Security fixes are intended for the current version on `main`; older revisions may not receive backported fixes.

Report vulnerabilities in Tonie DANZA, including credential or token exposure, authentication or transport errors, unintended access to playback data, and insecure configuration or dependency use. For vulnerabilities in Tonies, Supabase or third-party libraries, please follow the relevant provider's security reporting process instead.

## Reporting a vulnerability

Do not post vulnerability details in public issues, pull requests or discussions.

1. Open the repository's [Security and quality tab](https://github.com/wildman082/tonie-danza/security). If **Report a vulnerability** is available, use it to submit a private report through GitHub.
2. If private vulnerability reporting is not available, open a [public issue](https://github.com/wildman082/tonie-danza/issues/new) asking for a private security contact. Do not include vulnerability details, proof-of-concept code or sensitive information in that issue.

Include the affected commit or version, operating system and Python version, expected and observed behavior, reproducible steps using synthetic data, and the potential impact. Please coordinate disclosure with the maintainer before publishing vulnerability details. This is a personal project, so response times are not guaranteed.

## Protecting your information

- Never share actual Tonies or Supabase credentials, API tokens, refresh tokens, account IDs, device IDs, MAC addresses, contact details, private playback history or unredacted logs and screenshots.
- Keep private configuration in `secrets/` and local recordings in `data/`, outside version control. Restrict file access and keep backups private.
- Use synthetic fixtures or redacted output when reporting an issue. Do not test against someone else's account, devices or database.
- If you suspect a credential has been exposed, revoke or rotate it promptly. Removing it from a commit alone does not make it safe.
