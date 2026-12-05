"""Exercise dispatcher recovery with a local shell stand-in for Clavain."""

import json
import os
import pathlib
import signal

import pytest

from test_driver import Fake, NOW, WEEK, driver, rows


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


def run_cli(monkeypatch, rig, tmp_path, receipt_rows, waits):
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
                     "--ledger", str(tmp_path / "ledger.jsonl"), "--run-at", NOW.strftime("%Y-%m-%dT%H:%M:%SZ"),
                     "--week", WEEK, "--no-calibration"])


@pytest.mark.parametrize(("marker", "exit_class", "count", "code"), [
    ("Error: policy denied", "denied", 1, 5),
    ("Claude AI usage limit reached", "quota", 1, 5),
    ("Error: prompt is too long", "oversize", 1, 4),
    ("Error: connection timed out", "transient", 2, 4),
    ("crashed in startup at line 429", "unknown", 2, 4),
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
        assert row["stderr_tail"].endswith(marker + "\n")
        assert len(row["stderr_tail"].encode()) == 4096
        assert "finding for" not in row["stderr_tail"]
        assert row["dispatch_id"] and row["attempt_id"] == "test-attempt"
        assert (row["repository"], row["pr_number"], row["head_sha"]) == (
            "o/r", 1, rows(1, 1)[0]["head_sha"])
        assert row["receipt_path"] == str(tmp_path / "receipts" / "0.json")
    stderr = capsys.readouterr().err
    assert marker in stderr and state["log"][0]["dispatch_id"] in stderr
    assert len(waits) == count - 1
    if waits:
        assert state["log"][0]["retry_wait_seconds"] == waits[0]


@pytest.mark.parametrize(("changed", "marker", "exit_class"), [
    ("policy", "Error: policy denied", "denied"),
    ("frozen input", "Error: policy denied", "denied"),
    ("policy", "Claude AI usage limit reached", "quota"),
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
    assert result["stderr_tail"] == "partial diagnostic\n"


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
cat "$2" >&2
echo 'ordinary diagnostic' >&2
exit 1
""")
    dispatch = driver.make_real_dispatch(root, tmp_path / "ctx", tmp_path / "ledger")
    result = dispatch("private source text\nsecond line\n", "reviewer", "A")
    assert "private source text" not in result["stderr_tail"]
    assert "second line" not in result["stderr_tail"]
    assert "ordinary diagnostic" in result["stderr_tail"]
    assert result["exit_class"] == "unknown"


def test_batched_judge_retains_each_receipt_anchor(rig, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_STDERR", "Error: policy denied")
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
