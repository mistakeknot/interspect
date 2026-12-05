"""Exercise dispatcher recovery with a local shell stand-in for Clavain."""

import json
import os
import pathlib
import signal
import subprocess
import sys
import time

import pytest

from test_driver import Fake, NOW, SCRIPTS, WEEK, core, driver, rows


@pytest.fixture
def rig(tmp_path, monkeypatch):
    root = tmp_path / "clavain"
    (root / "scripts").mkdir(parents=True)
    (root / "config").mkdir()
    policy = root / "config" / "routing.yaml"
    policy.write_text("test policy")
    calls = tmp_path / "calls"
    monkeypatch.setenv("FAKE_CALLS", str(calls))
    (root / "scripts" / "dispatch.sh").write_text("""
set -eu
while [ "$#" -gt 0 ]; do
    case "$1" in
        --prompt-file) prompt=$2; shift ;;
        -o) out=$2; shift ;;
    esac
    shift
done
echo "$CLAVAIN_DISPATCH_ID" >> "$FAKE_CALLS"
printf '{"dispatch_id":"%s","attempt_id":"test-attempt","model":"claude-opus-5-5","outcome":"failed"}\n' \
    "$CLAVAIN_DISPATCH_ID" >> "$CLAVAIN_DISPATCH_RECEIPT_FILE"
if [ -n "${FAKE_STDERR:-}" ]; then
    cat "$prompt" >&2
    printf '%05000d\n%s\n' 0 "$FAKE_STDERR" >&2
    echo "failed attempt must not become a judgment" > "$out"
    exit 1
fi
""")
    return root, policy, calls


def run_cli(monkeypatch, rig, tmp_path, receipt_rows, waits, *, now=NOW):
    from review_loop import cli

    root, _, _ = rig
    receipts = tmp_path / "receipts"
    receipts.mkdir(exist_ok=True)
    for i, row in enumerate(receipt_rows):
        (receipts / f"{i}.json").write_text(json.dumps(row))
    monkeypatch.setattr(driver, "make_real_evidence", lambda _: Fake().evidence)
    monkeypatch.setattr(driver, "real_quota", Fake().quota)
    monkeypatch.setattr(driver, "sleep", waits.append, raising=False)
    return cli.main(["run", "--receipts", str(receipts), "--out-root", str(tmp_path / "out"),
                     "--clavain-root", str(root), "--decision-context", str(tmp_path / "ctx.json"),
                     "--ledger", str(tmp_path / "ledger.jsonl"), "--run-at", now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                     "--week", WEEK, "--no-calibration"])


@pytest.mark.parametrize(("marker", "exit_class", "count", "code"), [
    ("dispatch: 'validation-opus' failed with terminal class 'terminal_policy'; fallback suppressed", "denied", 1, 5),
    ("dispatch: 'validation-opus' unavailable (quota_exhausted); trying its declared fallback", "quota", 1, 5),
    ("Error: prompt is too long", "oversize", 1, 4),
    ("Error: connection timed out", "transient", 2, 4),
    ("tool: Permission denied, rate limited, HTTP/2 403, HTTP/2 429", "unknown", 2, 4),
])
def test_dispatch_failure_persists_evidence(rig, tmp_path, monkeypatch, capsys,
                                           marker, exit_class, count, code):
    monkeypatch.setenv("FAKE_STDERR", marker)
    waits = []
    assert run_cli(monkeypatch, rig, tmp_path, rows(1, 1), waits) == code
    state = json.loads((tmp_path / "out" / WEEK / "judgments-state.json").read_text())
    assert state["a"] == {}
    assert state["partial"]["o/r#1"]["a"] == {}
    assert len(rig[2].read_text().splitlines()) == len(state["log"]) == count
    for row in state["log"]:
        assert row["exit_class"] == exit_class and row["exit_code"] == 1
        if exit_class == "unknown":
            assert row["stderr_tail"] == ""
        else:
            assert row["stderr_tail"].strip() and row["stderr_tail"].strip() in marker
        assert len(row["stderr_tail"].encode()) <= 4096
        assert len(row["stderr_remainder_sha256"]) == 64
        assert "finding for" not in row["stderr_tail"]
        assert row["dispatch_id"] and row["attempt_id"] == "test-attempt"
        assert (row["repository"], row["pr_number"], row["head_sha"]) == (
            "o/r", 1, rows(1, 1)[0]["head_sha"])
        assert row["receipt_path"] == str(tmp_path / "receipts" / "0.json")
    stderr = capsys.readouterr().err
    assert state["log"][0]["dispatch_id"] in stderr
    assert len(waits) == count - 1
    if waits:
        assert state["log"][0]["retry_wait_seconds"] == waits[0]


@pytest.mark.parametrize(("changed", "marker", "exit_class"), [
    ("policy", "dispatch: 'validation-opus' failed with terminal class 'terminal_policy'; fallback suppressed", "denied"),
    ("frozen input", "dispatch: 'validation-opus' failed with terminal class 'terminal_policy'; fallback suppressed", "denied"),
    ("policy", "dispatch: 'validation-opus' unavailable (quota_exhausted); trying its declared fallback", "quota"),
])
def test_block_survives_rerun_and_clears_after_change(rig, tmp_path, monkeypatch, capsys,
                                                     changed, marker, exit_class):
    monkeypatch.setenv("FAKE_STDERR", marker)
    _, policy, calls = rig
    receipt_rows = rows(1, 1)
    assert run_cli(monkeypatch, rig, tmp_path, receipt_rows, []) == 5
    capsys.readouterr()
    assert run_cli(monkeypatch, rig, tmp_path, receipt_rows, []) == 5
    assert len(calls.read_text().splitlines()) == 1
    assert f"blocked since 2026-10-25T00:00:00Z: {exit_class}" in capsys.readouterr().err
    state = json.loads((tmp_path / "out" / WEEK / "judgments-state.json").read_text())
    snap = tmp_path / "out" / WEEK / "population.json"
    assert state["blocked"]["input_sha256"] == json.loads(snap.read_text())["input_rows_sha256"]
    assert state["blocked"]["exit_class"] == exit_class
    if changed == "policy":
        policy.write_text("updated policy")
    else:
        data = json.loads(snap.read_text())
        data["input_rows_sha256"] = "f" * 64
        snap.write_text(json.dumps(data))
    monkeypatch.setenv("FAKE_STDERR", "Error: prompt is too long")
    assert run_cli(monkeypatch, rig, tmp_path, receipt_rows, []) == 4
    assert len(calls.read_text().splitlines()) == 2


def test_timeout_keeps_stderr_and_reports_no_process_exit(rig, tmp_path, monkeypatch):
    root, _, _ = rig
    (root / "scripts" / "dispatch.sh").write_text("echo partial diagnostic >&2\nsleep 10 & wait\n")
    monkeypatch.setattr(driver, "DISPATCH_TIMEOUT_SECONDS", 0.5, raising=False)
    result = driver.make_real_dispatch(root, tmp_path / "ctx", tmp_path / "ledger")("prompt", "reviewer", "A")
    assert result["exit_code"] is None
    assert result["exit_class"] == "transient"
    assert result["stderr_tail"] == ""
    assert len(result["stderr_remainder_sha256"]) == 64


@pytest.mark.parametrize("after", [1, 2, 3, 4])
def test_sigkill_after_checkpoint_resumes_without_duplicate_dispatch(tmp_path, monkeypatch, after):
    fake = Fake()
    save = driver._save
    state_path = tmp_path / WEEK / "judgments-state.json"

    def kill_after_save(path, value):
        save(path, value)
        if path == state_path and len(value["log"]) == after:
            os.kill(os.getpid(), signal.SIGKILL)

    pid = os.fork()
    if pid == 0:
        monkeypatch.setattr(driver, "_save", kill_after_save)
        driver.run_week(fake.env(), rows(1, 1), tmp_path)
        os._exit(0)
    _, status = os.waitpid(pid, 0)
    assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL
    kept = json.loads(state_path.read_text())["log"]
    assert len(kept) == after
    driver.run_week(fake.env(), rows(1, 1), tmp_path)
    final = json.loads(state_path.read_text())["log"]
    assert final[:after] == kept
    assert set(fake.calls).isdisjoint(row["tag"] for row in kept)
    assert len(final) == 13
    assert "attempt_id" in final[-1] and final[-1]["repository"] is None


def test_dispatch_tail_excludes_echoed_prompt_within_tail(rig, tmp_path):
    root, _, _ = rig
    (root / "scripts" / "dispatch.sh").write_text("""
while [ "$1" != "--prompt-file" ]; do shift; done
printf '> %s\\n' "$(head -c 15 "$2")" >&2
printf 'Error: prompt is too long: %s\\n' "$(head -c 15 "$2")" >&2
exit 1
""")
    dispatch = driver.make_real_dispatch(root, tmp_path / "ctx", tmp_path / "ledger")
    result = dispatch("private source text\nsecond line\n", "reviewer", "A")
    assert result["stderr_tail"] == "Error: prompt is too long\n"
    assert len(result["stderr_remainder_sha256"]) == 64
    assert result["exit_class"] == "oversize"


def test_batched_judge_retains_each_receipt_anchor(rig, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_STDERR", "dispatch: 'validation-opus' failed with terminal class 'terminal_policy'; fallback suppressed")
    receipt_rows = rows(1, 2)
    assert run_cli(monkeypatch, rig, tmp_path, receipt_rows, []) == 5
    state = json.loads((tmp_path / "out" / WEEK / "judgments-state.json").read_text())
    row, = state["log"]
    assert row["repository"] == "o/r" and row["pr_number"] == 1
    assert row["head_sha"] is row["receipt_path"] is None
    assert [item["head_sha"] for item in row["items"]] == [r["head_sha"] for r in receipt_rows]
    assert [item["receipt_path"] for item in row["items"]] == [
        str(tmp_path / "receipts" / f"{i}.json") for i in range(2)]


def test_sigkill_before_failure_checkpoint_keeps_prior_json(tmp_path, monkeypatch):
    class DenySecond(Fake):
        def dispatch(self, prompt, reviewer, tag):
            reply = super().dispatch(prompt, reviewer, tag)
            if len(self.calls) == 2:
                return dict(reply, exit_code=1, exit_class="denied")
            return reply

    fake = Fake()
    state_path = tmp_path / WEEK / "judgments-state.json"
    replace = pathlib.Path.replace

    def kill_before_replace(path, target):
        if target == state_path and len(json.loads(path.read_text())["log"]) == 2:
            os.kill(os.getpid(), signal.SIGKILL)
        return replace(path, target)

    pid = os.fork()
    if pid == 0:
        monkeypatch.setattr(pathlib.Path, "replace", kill_before_replace)
        try:
            driver.run_week(DenySecond().env(), rows(1, 1), tmp_path, with_calibration=False)
        finally:
            os._exit(1)
    _, status = os.waitpid(pid, 0)
    assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL
    state = json.loads(state_path.read_text())
    assert len(state["log"]) == 1
    driver.run_week(fake.env(), rows(1, 1), tmp_path, with_calibration=False)
    assert state["log"][0]["tag"] not in fake.calls


@pytest.mark.parametrize(("tag", "expected"), [
    ("A:Example/Widget#42:openai", "Widget|Example/Widget|42"),
    ("B:Example/Widget#42", "Widget|Example/Widget|42"),
    ("S:Example/Widget#42:3", "Widget|Example/Widget|42"),
    ("C:Example/Widget#42", "unset|unset|unset"),
    ("A:malformed-key", "unset|unset|unset"),
    ("A:Example/Widget#0", "Widget|Example/Widget|unset"),
])
def test_dispatch_env_uses_current_pr_anchors(rig, tmp_path, monkeypatch, tag, expected):
    root, _, calls = rig
    for key in ("PROJECT", "REPOSITORY", "PR_NUMBER"):
        monkeypatch.setenv(f"CLAVAIN_DISPATCH_{key}", "stale")
    monkeypatch.setenv("BB_THREAD_ID", "caller-thread")
    monkeypatch.setenv("DISPATCH_SESSION_ID", "caller-session")
    (root / "scripts" / "dispatch.sh").write_text("""
printf '%s|%s|%s|%s|%s\\n' "${CLAVAIN_DISPATCH_PROJECT-unset}" "${CLAVAIN_DISPATCH_REPOSITORY-unset}" \
    "${CLAVAIN_DISPATCH_PR_NUMBER-unset}" "$BB_THREAD_ID" "$DISPATCH_SESSION_ID" > "$FAKE_CALLS"
""")
    driver.make_real_dispatch(root, tmp_path / "ctx", tmp_path / "ledger")("prompt", "reviewer", tag)
    assert calls.read_text().strip() == expected + "|caller-thread|caller-session"


@pytest.mark.parametrize("receipt_class", ["denied", "quota", "oversize", "transient", "unknown", "unsupported"])
def test_prefers_matching_receipt_class_over_stderr(rig, tmp_path, receipt_class):
    root, _, _ = rig
    (root / "scripts" / "dispatch.sh").write_text("""
printf '{"dispatch_id":"%s","attempt_id":"matching","failure_class":"%s"}\\n' \
    "$CLAVAIN_DISPATCH_ID" '""" + receipt_class + """' > "$CLAVAIN_DISPATCH_RECEIPT_FILE"
printf '{"dispatch_id":"other","failure_class":"denied"}\\n' >> "$CLAVAIN_DISPATCH_RECEIPT_FILE"
echo "dispatch: 'validation-opus' unavailable (quota_exhausted); trying its declared fallback" >&2
exit 1
""")
    result = driver.make_real_dispatch(root, tmp_path / "ctx", tmp_path / "ledger")("prompt", "reviewer", "A")
    assert result["attempt_id"] == "matching"
    assert result["exit_class"] == ("quota" if receipt_class == "unsupported" else receipt_class)


@pytest.mark.parametrize(("marker", "expires"), [
    ("dispatch: 'validation-opus' unavailable (rate_limited); trying its declared fallback", True),
    ("dispatch: 'validation-opus' failed with terminal class 'terminal_policy'; fallback suppressed", False),
])
def test_quota_expires_at_24_hours_but_denial_does_not(rig, tmp_path, monkeypatch, marker, expires):
    monkeypatch.setenv("FAKE_STDERR", marker)
    assert run_cli(monkeypatch, rig, tmp_path, rows(1, 1), []) == 5
    monkeypatch.setenv("FAKE_STDERR", "Error: prompt is too long")
    almost = core.parse_time("2026-10-25T23:59:59Z")
    assert run_cli(monkeypatch, rig, tmp_path, rows(1, 1), [], now=almost) == 5
    assert len(rig[2].read_text().splitlines()) == 1
    tomorrow = core.parse_time("2026-10-26T00:00:00Z")
    assert run_cli(monkeypatch, rig, tmp_path, rows(1, 1), [], now=tomorrow) == (4 if expires else 5)
    assert len(rig[2].read_text().splitlines()) == (2 if expires else 1)


def test_legacy_snapshot_key_without_separator_is_judged(tmp_path):
    snap = core.freeze(core.load_receipts(rows(1, 1)), WEEK, NOW, code_version="test")
    snap["population"]["frame"][0]["pr"] = "legacy"
    run_dir = tmp_path / WEEK
    run_dir.mkdir()
    (run_dir / "population.json").write_text(json.dumps(snap))
    driver.run_week(Fake().env(), rows(1, 1), tmp_path, with_calibration=False)
    state = json.loads((run_dir / "judgments-state.json").read_text())
    assert state["log"]
    assert all(r["repository"] is None and r["pr_number"] is None for r in state["log"])


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_driver_signal_kills_dispatch_process_group(rig, tmp_path, sig):
    root, _, calls = rig
    (root / "scripts" / "dispatch.sh").write_text("""
sleep 30 &
echo "$$ $!" > "$FAKE_CALLS"
wait
""")
    cmd = [sys.executable, "-c", """
import pathlib, sys
from review_loop.driver import make_real_dispatch
root, tmp = map(pathlib.Path, sys.argv[1:])
make_real_dispatch(root, tmp / 'ctx', tmp / 'ledger')('prompt', 'reviewer', 'A')
""", str(root), str(tmp_path)]
    with subprocess.Popen(cmd, env=dict(os.environ, PYTHONPATH=str(SCRIPTS))) as proc:
        pids = []
        try:
            deadline = time.monotonic() + 3
            while not calls.exists() and proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            pids = [int(pid) for pid in calls.read_text().split()]
            proc.send_signal(sig)
            rc = proc.wait(timeout=3)
            assert rc == 128 + sig
            for pid in pids:
                stat = pathlib.Path(f"/proc/{pid}/stat")
                while stat.exists() and time.monotonic() < deadline:
                    try:
                        if stat.read_text().split(") ", 1)[1][0] == "Z":
                            break  # killed, waiting for its parent to reap it
                    except FileNotFoundError:
                        break
                    time.sleep(0.01)
                else:
                    assert not stat.exists()
        finally:
            if proc.poll() is None:
                proc.kill()
            if pids:
                try:
                    os.killpg(pids[0], signal.SIGKILL)
                except ProcessLookupError:
                    pass
