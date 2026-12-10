"""What each adapter actually executes: argv, preflight, and the binary check.

The CLIs disagree about everything — flags, subcommands, where the prompt rides — so\nthe argv each one builds is checked directly rather than through a run.
"""
import json
import os
import stat
from pathlib import Path

import pytest
from medulla.v2 import harness as H
from medulla.v2.errors import EngineCrash
from medulla.v2.model import AgentSpec


@pytest.fixture(autouse=True)
def clean_registry():
    H.reset_registry()
    yield
    H.reset_registry()


def make_bin(dir_: Path, name: str, body: str) -> Path:
    p = dir_ / name
    p.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return p


@pytest.fixture
def on_path(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    return bindir



# ── argv construction (pure) ────────────────────────────────────────────────

def test_claude_argv_and_env(tmp_path):
    a = H.ClaudeAdapter.__new__(H.ClaudeAdapter)   # skip binary check
    inv = a.build(AgentSpec(harness="claude-code", model="sonnet"),
                  tmp_path / "prompt.md", "PROMPT", 600)
    assert inv.argv[0] == "claude"
    assert inv.argv[-1] == "-p"
    assert "--model" in inv.argv and "sonnet" in inv.argv
    assert inv.env["API_TIMEOUT_MS"] == str((600 + 300) * 1000)
    assert "ANTHROPIC_API_KEY" in inv.env_remove


def test_claude_sends_the_task_as_the_USER_message(tmp_path):
    """It used to arrive as an appended SYSTEM prompt while the user message was the
    literal "Execute." — a v1 convention that outlived its reason. The agent still saw
    the task, so nothing looked broken; what could not see it was anything listening to
    the user message. Measured downstream: a hook on UserPromptSubmit retrieved against
    the string "Execute." and returned unrelated memories, while the same store answered
    precisely when asked with the real task. `--resume` made it permanent — every turn
    of a continued conversation repeated the placeholder.

    codex and opencode already deliver the prompt this way; claude was the outlier.
    """
    a = H.ClaudeAdapter.__new__(H.ClaudeAdapter)
    inv = a.build(AgentSpec(harness="claude-code"), tmp_path / "prompt.md", "THE TASK", 600)
    assert inv.stdin == "THE TASK"
    assert "Execute." not in inv.argv
    assert "--append-system-prompt-file" not in inv.argv, "the task is not a system prompt"


def test_claude_carries_the_task_across_a_resume(tmp_path):
    """The second turn of a continued conversation must carry the task too — that is
    where the placeholder did its lasting damage."""
    a = H.ClaudeAdapter.__new__(H.ClaudeAdapter)
    inv = a.build(AgentSpec(harness="claude-code"), tmp_path / "p.md", "SECOND TURN",
                  600, resume="conv-1")
    assert "--resume" in inv.argv and "conv-1" in inv.argv
    assert inv.stdin == "SECOND TURN"


def test_codex_argv_stdin_and_effort(tmp_path):
    a = H.CodexAdapter.__new__(H.CodexAdapter)
    inv = a.build(AgentSpec(harness="codex", model="gpt-5.5", effort="xhigh"),
                  tmp_path / "prompt.md", "BIG PROMPT", 900)
    assert inv.stdin == "BIG PROMPT"               # stdin delivery, not argv/@file
    assert "-c" in inv.argv and 'model="gpt-5.5"' in inv.argv
    assert "model_reasoning_effort=xhigh" in inv.argv
    assert f"stream_idle_timeout_ms={(900 + 300) * 1000}" in inv.argv
    assert "--dangerously-bypass-approvals-and-sandbox" in inv.argv
    assert "--full-auto" not in inv.argv           # deprecated AND sandboxed


def test_codex_user_args_come_last(tmp_path):
    a = H.CodexAdapter.__new__(H.CodexAdapter)
    inv = a.build(AgentSpec(harness="codex", args=["-c", "model_reasoning_effort=low"]),
                  tmp_path / "p.md", "P", 60)
    # codex layering: last -c wins — author overrides must follow the defaults
    assert inv.argv[-2:] == ["-c", "model_reasoning_effort=low"]


def test_agy_flags_and_stdin_prompt(tmp_path):
    a = H.AgyAdapter.__new__(H.AgyAdapter)
    inv = a.build(AgentSpec(harness="agy", model="gemini-3.1-pro",
                            args=["--add-dir", "/x"]),
                  tmp_path / "p.md", "THE PROMPT", 120)
    # The prompt rides stdin now. --print is gone, and with it the trap that it
    # consumed the next token: argv carries only flags, so order no longer decides
    # whether a prompt survives. An argv string also cannot exceed MAX_ARG_STRLEN,
    # which is what killed a 113694-byte prompt before exec.
    import json as _json
    assert "--print" not in inv.argv
    assert "THE PROMPT" not in " ".join(inv.argv)
    assert _json.loads(inv.stdin)["message"]["content"][0]["text"] == "THE PROMPT"
    assert "--add-dir" in inv.argv                 # author flags still travel
    assert "Gemini 3.1 Pro (High)" in inv.argv     # alias resolved
    assert "--print-timeout" in inv.argv and "420s" in inv.argv


def test_agy_unknown_model_passes_verbatim(tmp_path):
    a = H.AgyAdapter.__new__(H.AgyAdapter)
    inv = a.build(AgentSpec(harness="agy", model="Claude Opus 4.6 (Thinking)"),
                  tmp_path / "p.md", "P", 60)
    assert "Claude Opus 4.6 (Thinking)" in inv.argv


def test_opencode_prompt_rides_stdin(tmp_path):
    # The prompt must NOT be a positional argv string: Linux caps one argv string
    # at MAX_ARG_STRLEN (131072B), so a big prompt used to die with E2BIG.
    a = H.OpenCodeAdapter.__new__(H.OpenCodeAdapter)
    inv = a.build(AgentSpec(harness="opencode", model="zai/glm-5.3"),
                  tmp_path / "p.md", "PROMPT TEXT", 60)
    assert inv.argv[:2] == ["opencode", "run"]
    assert "--agent" in inv.argv                    # order is free, presence is not
    assert inv.stdin == "PROMPT TEXT"
    assert "PROMPT TEXT" not in inv.argv
    assert "-m" in inv.argv and "zai/glm-5.3" in inv.argv


def test_opencode_huge_prompt_stays_off_argv(tmp_path):
    # 150KB — over MAX_ARG_STRLEN. Must build cleanly (no tripwire, no E2BIG).
    a = H.OpenCodeAdapter.__new__(H.OpenCodeAdapter)
    big = "x" * 150_000
    inv = a.build(AgentSpec(harness="opencode", model="zai/glm-5.3"),
                  tmp_path / "p.md", big, 60)
    assert inv.stdin == big
    assert max(len(s.encode()) for s in inv.argv) < 1_000


def test_invoke_tripwire_rejects_oversized_argv():
    # Regression guard for the whole adapter family, not just opencode.
    with pytest.raises(EngineCrash) as e:
        H.Invoke(argv=["cli", "x" * 150_000])
    assert "E2BIG" in str(e.value)


# ── prepare() ────────────────────────────────────────────────────────────────

def test_opencode_config_rides_in_env(tmp_path):
    # ported from main@217f751: no on-disk opencode.json — the config layers
    # via OPENCODE_CONFIG_CONTENT, per-invocation (heterogeneous efforts work)
    a = H.OpenCodeAdapter.__new__(H.OpenCodeAdapter)
    spec = AgentSpec(harness="opencode", model="zai/glm-5.3", effort="high")
    inv = a.build(spec, tmp_path / "p.md", "P", 600)
    cfg = json.loads(inv.env["OPENCODE_CONFIG_CONTENT"])
    assert cfg["permission"] == "allow"
    assert cfg["provider"]["zai"]["options"]["timeout"] == (600 + 300) * 1000
    assert cfg["provider"]["zai"]["models"]["glm-5.3"]["options"]["reasoningEffort"] == "high"
    assert not (tmp_path / "opencode.json").exists()


def test_agy_untrusted_workspace_is_e_harness(tmp_path, monkeypatch):
    monkeypatch.delenv("MEDULLA_DOCKER", raising=False)
    monkeypatch.setattr(H, "_agy_trusted", lambda wd: False)
    a = H.AgyAdapter.__new__(H.AgyAdapter)
    with pytest.raises(EngineCrash) as exc:
        a.prepare(AgentSpec(harness="agy"), tmp_path)
    assert exc.value.code == "E_HARNESS" and "trustedWorkspaces" in exc.value.message


def test_agy_trust_skipped_in_docker(tmp_path, monkeypatch):
    monkeypatch.setenv("MEDULLA_DOCKER", "1")
    monkeypatch.setattr(H, "_agy_trusted", lambda wd: False)
    H.AgyAdapter.__new__(H.AgyAdapter).prepare(AgentSpec(harness="agy"), tmp_path)


def test_agy_read_only_needs_no_trust(tmp_path, monkeypatch):
    # A read-only step passes `--mode plan`, never the dangerous flag, so the hang
    # this guard exists for cannot reach it. A critic that runs in a fresh temporary
    # directory can never be trusted in advance, and the guard made the whole lane
    # unreachable. Measured on agy 1.5.12: plan mode in an untrusted empty directory
    # answered, and an explicit order to write a file left the directory empty.
    monkeypatch.delenv("MEDULLA_DOCKER", raising=False)
    monkeypatch.setattr(H, "_agy_trusted", lambda wd: False)
    H.AgyAdapter.__new__(H.AgyAdapter).prepare(
        AgentSpec(harness="agy", sandbox="read-only"), tmp_path)


# ── resolve: binary check = the E_HARNESS razor ─────────────────────────────

def test_missing_binary_is_e_harness(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)   # adapters import their own
    with pytest.raises(EngineCrash) as exc:
        H.resolve(AgentSpec(harness="codex"))
    assert exc.value.code == "E_HARNESS" and "on PATH" in exc.value.message


def test_unknown_harness_is_e_harness():
    with pytest.raises(EngineCrash) as exc:
        H.resolve(AgentSpec(harness="nonsense"))
    assert exc.value.code == "E_HARNESS"


def test_codex_resume_puts_the_sandbox_flag_before_the_subcommand(tmp_path):
    """`codex exec resume` re-declares only a part of its parent's options, and -s is
    not among them. A sandbox flag after `resume <id>` is an unknown option, so codex
    exits 2 before the model runs. The first turn of a read-only lane worked and every
    later turn died — the shape of a broken session, which it was not. Measured on
    codex-cli 0.170.0: `exec resume --help` lists --json, --skip-git-repo-check, -c, -m
    and the bypass flag, and no -s."""
    a = H.CodexAdapter.__new__(H.CodexAdapter)
    inv = a.build(AgentSpec(harness="codex", sandbox="read-only"),
                  tmp_path / "p.md", "P", 60, resume="thread-1")
    assert inv.argv[:5] == ["codex", "exec", "-s", "read-only", "resume"]
    assert inv.argv[5] == "thread-1"
    after = inv.argv[inv.argv.index("resume"):]
    assert "-s" not in after, "an exec-only flag after the subcommand word is rc=2"


def test_codex_danger_default_also_leads_the_subcommand(tmp_path):
    """The bypass flag IS in the resume list, which is why the default path never met
    the fault. It leads the subcommand anyway: one order for both sandboxes, so the
    next option that only exec declares cannot reintroduce the defect."""
    a = H.CodexAdapter.__new__(H.CodexAdapter)
    inv = a.build(AgentSpec(harness="codex"), tmp_path / "p.md", "P", 60, resume="t2")
    assert inv.argv[:4] == ["codex", "exec",
                            "--dangerously-bypass-approvals-and-sandbox", "resume"]


def test_codex_first_turn_argv_is_unchanged(tmp_path):
    """A fix for the second turn must not move the first one."""
    a = H.CodexAdapter.__new__(H.CodexAdapter)
    inv = a.build(AgentSpec(harness="codex", sandbox="read-only"),
                  tmp_path / "p.md", "P", 60)
    assert inv.argv[:6] == ["codex", "exec", "-s", "read-only",
                            "--json", "--skip-git-repo-check"]
