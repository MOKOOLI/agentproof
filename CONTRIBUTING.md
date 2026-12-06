# Contributing

Thanks for helping improve AgentProof.

## Development setup
```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
pytest
ruff check .
mypy src
```

## Expectations
- Open an issue before large architectural changes.
- Include tests for security-sensitive behavior.
- Keep the core independent of model providers and agent frameworks.
- Prefer explicit behavior over implicit fallbacks.
- Document threat-model changes with implementation changes.
- Never claim a security guarantee not backed by tests and a clear threat model.

Do not disclose exploitable vulnerabilities in public issues. Follow [SECURITY.md](SECURITY.md).
