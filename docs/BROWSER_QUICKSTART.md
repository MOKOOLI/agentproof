# Local LinkedIn browser and relay quickstart

AgentProof's first LinkedIn integration runs on the account owner's computer. It does not ask for or store passwords, MFA codes, or cookies.

## Install

```powershell
python -m pip install -e ".[browser,relay,dev]"
python -m playwright install chromium
```

## Option A: open the local LinkedIn browser

```powershell
agentproof-browser linkedin
```

A visible Chromium window opens with a persistent profile under `~/.agentproof/browser-profiles/linkedin`. Complete login and any verification directly on LinkedIn. The profile contains sensitive authenticated browser state: keep it private, do not commit it, and delete the profile directory to remove the local session copy.

## Option B: start the authenticated local relay

```powershell
agentproof-relay
```

The relay opens the same persistent LinkedIn browser and listens only on `127.0.0.1:8765`. It prints a random one-session bearer token in the terminal. Keep the token private; do not paste it into public issues, source code, or chat. Complete sign-in directly in the browser.

In a second PowerShell window, set the token printed by the relay:

```powershell
$env:AGENTPROOF_TOKEN = "PASTE_LOCAL_TOKEN_HERE"
```

Check the session:

```powershell
Invoke-RestMethod http://127.0.0.1:8765/v1/status -Headers @{ Authorization = "Bearer $env:AGENTPROOF_TOKEN" }
```

Read visible page text (maximum 12,000 characters):

```powershell
Invoke-RestMethod http://127.0.0.1:8765/v1/read-page -Headers @{ Authorization = "Bearer $env:AGENTPROOF_TOKEN" }
```

Navigate only to LinkedIn HTTPS URLs:

```powershell
$body = @{ url = "https://www.linkedin.com/feed/" } | ConvertTo-Json
Invoke-RestMethod http://127.0.0.1:8765/v1/navigate -Method Post -ContentType "application/json" -Headers @{ Authorization = "Bearer $env:AGENTPROOF_TOKEN" } -Body $body
```

Stop the relay with Ctrl+C. The token is regenerated on every launch.

## API boundaries

- `GET /health`: local liveness check; no account data.
- `GET /v1/status`: authenticated current URL, title, and a best-effort session hint.
- `GET /v1/read-page`: authenticated visible page text only.
- `POST /v1/navigate`: authenticated navigation restricted to `linkedin.com` HTTPS.
- No arbitrary JavaScript, cookie export, credential collection, message sending, post publishing, bulk actions, or account changes.
- Requests are loopback-only, require a random bearer token, reject non-local origins, and send no-store response headers.
- The CLI supplies a narrow AgentProof policy allowing only LinkedIn navigation and visible-page reads; programmatic `create_app()` defaults to deny unless an explicit policy engine is injected. Each operation is separately authorized and appended to the in-memory audit log.
- Off-domain top-level/document navigations and redirects are blocked before navigation; normal external subresources may still load as part of LinkedIn itself.\n- CAPTCHA, MFA, and anti-bot controls are not bypassed.

## Latency benchmark

```powershell
agentproof-browser benchmark --url https://www.linkedin.com/ --samples 10
```

The benchmark reports browser startup, first navigation, median, and p95 for repeated local Chromium navigations to DOMContentLoaded. It is not a vendor comparison. A fair TinyFish comparison must use the same machine/region, URL, authentication state, network, wait condition, cache state, and repeated trials.

## ChatGPT connection status

The local relay is currently reachable only from programs running on the same computer. It does **not** make this chat able to reach localhost. A future remote bridge must use an authenticated outbound connection, short-lived pairing, tenant isolation, explicit action approvals, and durable audit logging before remote browser control is enabled.
