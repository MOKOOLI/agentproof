from agentproof.cli import main


def write(path, content):
    path.write_text(content, encoding="utf-8")
    return str(path)


def test_validate_policy_cli(tmp_path, capsys):
    policy = write(tmp_path / "policy.yaml", "rules:\n  - id: read\n    effect: allow\n    action: customer.read\n")
    assert main(["validate", policy]) == 0
    assert '"valid": true' in capsys.readouterr().out


def test_simulate_cli_reports_new_allow_and_can_fail(tmp_path, capsys):
    current = write(tmp_path / "current.yaml", "rules: []\n")
    proposed = write(tmp_path / "proposed.yaml", "rules:\n  - id: allow-read\n    effect: allow\n    action: customer.read\n")
    actions = write(tmp_path / "actions.yaml", "- agent: support-agent\n  principal:\n    id: user-1\n    roles: [support]\n  action: customer.read\n  resource: customer:42\n")
    assert main(["simulate", "--current", current, "--proposed", proposed, "--actions", actions, "--fail-on-new-allow"]) == 2
    output = capsys.readouterr().out
    assert '"actions_evaluated": 1' in output
    assert '"newly_allowed"' in output


def test_simulate_cli_passes_when_no_changes(tmp_path, capsys):
    policy = write(tmp_path / "policy.yaml", "rules:\n  - id: allow-read\n    effect: allow\n    action: customer.read\n")
    actions = write(tmp_path / "actions.yaml", "- agent: support-agent\n  principal: {id: user-1, roles: [support]}\n  action: customer.read\n  resource: customer:42\n")
    assert main(["simulate", "--current", policy, "--proposed", policy, "--actions", actions, "--fail-on-any-change"]) == 0
    assert '"status_changes": []' in capsys.readouterr().out


def test_invalid_action_corpus_returns_error(tmp_path, capsys):
    policy = write(tmp_path / "policy.yaml", "rules: []\n")
    actions = write(tmp_path / "actions.yaml", "not-a-list\n")
    assert main(["simulate", "--current", policy, "--proposed", policy, "--actions", actions]) == 1
    assert "action corpus must be a YAML list" in capsys.readouterr().err
