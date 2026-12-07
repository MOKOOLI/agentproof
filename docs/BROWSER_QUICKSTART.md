# Local LinkedIn browser proof of concept

This is a local, user-visible browser bootstrap. It is not a hosted remote browser and does not create a connection from ChatGPT to the user's computer.

## Install

```bash
python -m pip install -e ".[browser]"
playwright install chromium
```

## Open LinkedIn

```bash
agentproof-browser linkedin
```

A visible Chromium window opens with a persistent local profile under `~/.agentproof/browser-profiles/linkedin`. Complete login and any verification directly on LinkedIn. AgentProof does not collect passwords, one-time codes, or session cookies. The profile directory contains sensitive authenticated browser state: keep it private, do not commit it, and delete it from your machine to revoke the local copy of the session.

After login, return to the terminal and press Enter. The tool reports a basic session heuristic. It does not guarantee that LinkedIn will permit automation or that every account page is accessible.

## Measure local navigation

```bash
agentproof-browser benchmark --url https://www.linkedin.com/
```

This launches one local Chromium instance and records five repeated navigations to DOMContentLoaded, reporting browser startup, first navigation, median, and p95. Change the count with `--samples 10` (1–20). It is a diagnostic measurement, not a fair comparison with TinyFish. A meaningful comparison must use the same machine/region, target URL, login state, network, wait condition, cache state, and repeated trials.

## Boundaries

- Only LinkedIn HTTPS URLs are allowed by this first proof of concept.
- Login and MFA are completed manually by the account owner.
- No CAPTCHA or anti-bot bypass is attempted.
- Do not use this proof of concept for unattended posting, bulk actions, or account/security changes.
- A future hosted control plane must use tenant-isolated workers, secret vaulting, egress filtering, action-bound approvals, and durable audit events before public release.
