"""The host queue of `loadout-review run` and `loadout-review queue run`.

Every row starts the verb as separate processes against the fake host of the review CLI
tests and a stub engine that logs its start and end and ends when a release file
appears, so order is decided by the rows and never by a clock. The queue directory and
the limit come from the environment."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from tests._review_cli_support import Env, write_profile_config

pytestmark = pytest.mark.usefixtures("processes_ended")

_ROOT = Path(__file__).resolve().parents[1]
_LIMIT = "CLAGENTIC_LOADOUT_REVIEW_MAX_CONCURRENT_RUNS"
_CALL_SECONDS = "CLAGENTIC_LOADOUT_REVIEW_QUEUE_CALL_SECONDS"
_QUEUE_DIR = "CLAGENTIC_LOADOUT_REVIEW_QUEUE_DIR"
_PATIENCE = 60.0

# The verb through its own `main`, with the test suite's fake host behind it.
_RUNNER = textwrap.dedent(
    """
    import json, sys
    from pathlib import Path
    from clagentic_loadout.review import cli
    from tests._review_cli_support import RecordingTokenProvider, github_opener, identity_provider

    spec = json.loads(sys.argv[1])
    sys.exit(cli.main(
        spec["argv"],
        token_provider=RecordingTokenProvider(),
        opener=github_opener(diff=spec["diff"], base_sha=spec["base_sha"], pr_number=spec["pr"]),
        identity_provider=identity_provider("reviewer"),
        config_root=Path(spec["cfg"]),
        run_root=Path(spec["runs"]),
    ))
    """
)

_ENGINE = textwrap.dedent(
    """
    import os, sys, time

    tag, root = sys.argv[1], sys.argv[2]
    sys.stdin.read()

    def log(word):
        with open(os.path.join(root, "engine.log"), "a") as handle:
            handle.write(word + " " + tag + "\\n")

    log("start")
    end = time.monotonic() + 90
    while not os.path.exists(os.path.join(root, "release-" + tag)) and time.monotonic() < end:
        time.sleep(0.02)
    log("end")
    print("[]")
    """
)


def _wait_for(what: str, probe: Callable[[], object]) -> object:
    end = time.monotonic() + _PATIENCE
    while time.monotonic() < end:
        found = probe()
        if found:
            return found
        time.sleep(0.02)
    raise AssertionError(f"never happened: {what}")


class Host:
    """One host: a queue directory, an engine log, and runs from separate checkouts."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.queue = root / "queue"
        self.stubs = root / "engine"
        self.stubs.mkdir(parents=True)
        (root / "engine.py").write_text(_ENGINE, encoding="utf-8")
        (root / "home").mkdir()
        self.env = {
            **os.environ,
            "HOME": str(root / "home"),
            "PYTHONPATH": os.pathsep.join([str(_ROOT / "src"), str(_ROOT)]),
            _LIMIT: "1",
            _QUEUE_DIR: str(self.queue),
        }
        self.env.pop(_CALL_SECONDS, None)
        self.checkouts: dict[str, Env] = {}
        self.started: list[subprocess.Popen[str]] = []

    def checkout(self, tag: str, *, engine_limit: int = 120) -> Env:
        if tag not in self.checkouts:
            (self.root / tag).mkdir()
            env = Env(self.root / tag)
            carrier = [sys.executable, str(self.root / "engine.py"), tag, str(self.stubs)]
            write_profile_config(env.cfg, carrier=carrier, timeout_seconds=engine_limit)
            self.checkouts[tag] = env
        return self.checkouts[tag]

    def review(self, tag: str, *, extra_env: dict | None = None, **checkout) -> subprocess.Popen[str]:
        env = self.checkout(tag, **checkout)
        pr = 40 + len(tag) + ord(tag[0]) - ord("a")
        spec = {
            "argv": [
                "run", "--caller", "reviewer", "--repo", "some-owner/some-repo",
                "--pr", str(pr), "--platform", "github", "--repo-path", str(env.repo),
            ],
            "diff": env.diff, "base_sha": env.base_sha, "pr": pr,
            "cfg": str(env.cfg), "runs": str(env.runs),
        }
        return self._spawn([sys.executable, "-c", _RUNNER, json.dumps(spec)], extra_env)

    def queue_run(self, *args: str, extra_env: dict | None = None, **popen) -> subprocess.Popen[str]:
        return self._spawn(
            [sys.executable, "-m", "clagentic_loadout.review.cli", "queue", "run", *args],
            extra_env, **popen,
        )

    def _spawn(self, argv: list[str], extra_env: dict | None, **popen) -> subprocess.Popen[str]:
        proc = subprocess.Popen(
            argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env={**self.env, **(extra_env or {})}, **popen,
        )
        self.started.append(proc)
        return proc

    def read_queue(self) -> dict:
        done = subprocess.run(
            [sys.executable, "-m", "clagentic_loadout.review.cli", "queue"],
            capture_output=True, text=True, env=self.env, timeout=_PATIENCE,
        )
        return json.loads(done.stdout) if done.returncode == 0 else {"holders": [], "waiters": []}

    def log(self) -> list[str]:
        path = self.stubs / "engine.log"
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def engine_started(self, tag: str) -> None:
        _wait_for(f"engine {tag} started", lambda: f"start {tag}" in self.log())

    def waits(self, tag: str) -> dict:
        """The queue read-out's waiter for the review *tag*; fails if its engine runs."""
        pull_request = str(40 + len(tag) + ord(tag[0]) - ord("a"))

        def probe():
            assert f"start {tag}" not in self.log(), f"engine {tag} started without waiting"
            return next(
                (w for w in self.read_queue()["waiters"] if w.get("pull_request") == pull_request), None
            )

        return _wait_for(f"{tag} is queued", probe)

    def release(self, *tags: str) -> None:
        for tag in tags:
            (self.stubs / f"release-{tag}").write_text("")

    def finish(self, proc: subprocess.Popen[str]) -> tuple[int, str, str]:
        out, err = proc.communicate(timeout=_PATIENCE)
        return proc.returncode, out, err

    def result(self, proc: subprocess.Popen[str], code: int = 0) -> dict:
        returncode, out, err = self.finish(proc)
        assert returncode == code, err
        return json.loads(out.strip().splitlines()[-1])

    def close(self) -> None:
        self.release(*"abc")
        for proc in self.started:
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=_PATIENCE)


def _three_runs_go_one_after_the_other(host: Host) -> None:
    first = host.review("a")
    host.engine_started("a")
    second = host.review("b")
    host.waits("b")
    third = host.review("c")
    host.waits("c")

    host.release("a", "b", "c")

    for proc in (first, second, third):
        assert host.result(proc)["result"] == "complete"
    assert host.log() == ["start a", "end a", "start b", "end b", "start c", "end c"]


def _read_out_and_waiting_notice(host: Host) -> None:
    first = host.review("a")
    host.engine_started("a")
    second = host.review("b")
    host.waits("b")
    third = host.review("c")
    host.waits("c")
    before = sorted((path, path.stat().st_mtime_ns) for path in host.queue.rglob("*"))

    shown = host.read_queue()

    assert sorted((path, path.stat().st_mtime_ns) for path in host.queue.rglob("*")) == before
    assert (shown["limit"], shown["limit_source"]) == (1, "environment")
    [holder] = shown["holders"]
    assert holder["repo"] == "some-owner/some-repo" and holder["pull_request"] == "41"
    assert holder["run_id"] and holder["started_at"]
    assert [(w["position"], w["pull_request"]) for w in shown["waiters"]] == [(1, "42"), (2, "43")]
    assert all(w["seconds_waited"] >= 0 for w in shown["waiters"])

    said = [third.stderr.readline()]
    while "status=queued" not in said[-1]:
        said.append(third.stderr.readline())
        assert said[-1], said
    assert f"status=queued position=2 holders={holder['run_id']}" in said[-1]
    host.release("a")
    # Held until the second run's engine is released, so the third must say it moved up.
    while "status=queued position=1" not in said[-1]:
        said.append(third.stderr.readline())
        assert said[-1], said

    host.release("b", "c")
    for proc in (first, second, third):
        host.result(proc)


def _killed_holder_and_killed_waiter(host: Host) -> None:
    first = host.review("a")
    host.engine_started("a")
    second = host.review("b")
    host.waits("b")
    third = host.review("c")
    host.waits("c")

    second.send_signal(signal.SIGKILL)
    second.wait(timeout=_PATIENCE)
    assert host.waits("c")["position"] == 1
    first.send_signal(signal.SIGKILL)
    first.wait(timeout=_PATIENCE)

    host.engine_started("c")
    host.release("a", "c")
    assert host.result(third)["result"] == "complete"


def _waiting_is_outside_the_engine_limit(host: Host) -> None:
    first = host.review("a")
    host.engine_started("a")
    second = host.review("b", engine_limit=2)
    _wait_for("b waited past its engine limit", lambda: host.waits("b")["seconds_waited"] > 3)

    host.release("a", "b")

    host.result(first)
    payload = host.result(second)
    assert payload["result"] == "complete"
    findings = json.loads(Path(payload["findings_file"]).read_text(encoding="utf-8"))
    assert [chunk["attempts"] for chunk in findings["chunks"]] == [1]


def _call_limit_keeps_the_place(host: Host) -> None:
    first = host.review("a")
    host.engine_started("a")
    short = {_CALL_SECONDS: "0.3"}
    payload = host.result(host.review("b", extra_env=short), 10)
    assert payload["result"] == "resume" and payload["position"] == 1
    assert "identical command" in payload["detail"] and payload["holders"]
    third = host.review("c")
    assert host.waits("c")["position"] == 2
    kept = host.waits("b")
    assert kept["kept"] is True

    again = host.review("b")
    _wait_for("b is waiting again", lambda: host.waits("b")["kept"] is False)
    resumed = host.waits("b")
    assert resumed["position"] == 1 and resumed["run_id"] == kept["run_id"]
    assert resumed["seconds_waited"] >= payload["waited_seconds"]

    host.release("a", "b", "c")
    for proc in (first, again, third):
        host.result(proc)
    assert [line for line in host.log() if line.startswith("start")] == ["start a", "start b", "start c"]


def _a_place_past_its_keep_time_is_given_up(host: Host) -> None:
    first = host.review("a")
    host.engine_started("a")
    host.result(host.review("b", extra_env={_CALL_SECONDS: "0.3"}), 10)
    third = host.review("c")
    assert host.waits("c")["position"] == 2

    # The keep time is a fixed period of two minutes: state its end as past instead.
    for ticket in (host.queue / "queue").glob("ticket-*.json"):
        record = json.loads(ticket.read_text(encoding="utf-8"))
        if "keep_until" in record:
            ticket.write_text(json.dumps({**record, "keep_until": time.time() - 1}), encoding="utf-8")

    _wait_for("c moved up", lambda: host.waits("c")["position"] == 1)
    host.release("a", "c")
    host.result(first)
    host.result(third)


def _off_takes_no_place(host: Host) -> None:
    for value in ("", "0"):
        host.env[_LIMIT] = value
        proc = host.review("a")
        host.release("a")
        returncode, out, err = host.finish(proc)
        assert returncode == 0, err
        assert "queue" not in err and json.loads(out)["result"] == "complete"
        assert not host.queue.exists()


def _an_unusable_directory_is_no_refusal(host: Host) -> None:
    host.queue.write_text("a file where the directory should be")
    host.release("a")

    returncode, out, err = host.finish(host.review("a"))

    assert returncode == 0, err
    assert json.loads(out)["result"] == "complete"
    assert str(host.queue) in err and "without a place" in err
    command = host.queue_run("--", sys.executable, "-c", "raise SystemExit(7)")
    returncode, _, err = host.finish(command)
    assert returncode == 7 and "without a place" in err


def _a_full_test_slot_is_another_queue(host: Host) -> None:
    from clagentic_loadout.repo_test import locks

    held = locks.Held()
    locks.acquire_host_slot(held, host.root / "reports", 1, None)
    try:
        host.release("a")
        assert host.result(host.review("a"))["result"] == "complete"
    finally:
        held.release()


_COMMAND = (
    "import sys, time, os\n"
    "print('out:' + sys.stdin.read())\n"
    "print('err', file=sys.stderr)\n"
    "open(sys.argv[1], 'w').write('started')\n"
    "while not os.path.exists(sys.argv[2]):\n"
    "    time.sleep(0.02)\n"
    "raise SystemExit(5)\n"
)


def _a_command_queues_like_a_review(host: Host) -> None:
    first = host.review("a")
    host.engine_started("a")
    marker, done = host.root / "started", host.root / "done"
    command = host.queue_run(
        "--label", "scan", "--", sys.executable, "-c", _COMMAND, str(marker), str(done),
        stdin=subprocess.PIPE,
    )
    waiter = _wait_for("the command is queued", lambda: host.read_queue()["waiters"])
    assert [w["label"] for w in waiter] == ["scan"] and not marker.exists()
    third = host.review("c")
    host.waits("c")

    host.release("a", "c")
    command.stdin.write("in")
    command.stdin.close()
    command.stdin = None
    _wait_for("the command started", marker.exists)
    assert [h["label"] for h in host.read_queue()["holders"]] == ["scan"]
    assert "start c" not in host.log()
    done.write_text("")

    returncode, out, err = host.finish(command)
    assert (returncode, out) == (5, "out:in\n") and "err\n" in err
    host.result(first)
    host.result(third)


def _a_queued_command_is_not_started_and_keeps_its_place(host: Host) -> None:
    first = host.review("a")
    host.engine_started("a")
    marker = host.root / "started"
    write = ("--key", "k", "--", sys.executable, "-c", "import sys; open(sys.argv[1], 'w')", str(marker))

    returncode, out, err = host.finish(host.queue_run(*write, extra_env={_CALL_SECONDS: "0.3"}))

    assert (returncode, out) == (120, "") and not marker.exists(), err
    [kept] = host.read_queue()["waiters"]
    again = host.queue_run(*write)
    _wait_for("the command waits again", lambda: not host.read_queue()["waiters"][0]["kept"])
    assert host.read_queue()["waiters"][0]["run_id"] == kept["run_id"]
    host.release("a")
    assert host.finish(again)[0] == 0 and marker.exists()
    host.result(first)


def _command_exit_codes(host: Host) -> None:
    for command, expected, said in (
        ([sys.executable, "-c", "raise SystemExit(120)"], 121, "exited 120"),
        ([sys.executable, "-c", "import os; os.kill(os.getpid(), 9)"], 137, ""),
        ([str(host.root / "absent")], 122, "could not be started"),
    ):
        returncode, _, err = host.finish(host.queue_run("--", *command))
        assert returncode == expected and said in err, err


def _signals_end_the_command_tree_before_the_place(host: Host) -> None:
    child = (
        "import subprocess, sys, time\n"
        "grandchild = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(90)'])\n"
        "open(sys.argv[1], 'w').write(str(grandchild.pid))\n"
        "time.sleep(90)\n"
    )
    for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        marker = host.root / f"pid-{int(number)}"
        proc = host.queue_run("--", sys.executable, "-c", child, str(marker))
        pid = int(_wait_for("the command started", lambda: marker.exists() and marker.read_text()))

        proc.send_signal(number)

        assert host.finish(proc)[0] == 128 + number
        stat = Path(f"/proc/{pid}/stat")
        assert not stat.exists() or stat.read_text().rsplit(")", 1)[1].split()[0] in "ZX"
        assert host.read_queue()["holders"] == []


@pytest.mark.parametrize(
    "row",
    [
        _three_runs_go_one_after_the_other,
        _read_out_and_waiting_notice,
        _killed_holder_and_killed_waiter,
        _waiting_is_outside_the_engine_limit,
        _call_limit_keeps_the_place,
        _a_place_past_its_keep_time_is_given_up,
        _off_takes_no_place,
        _an_unusable_directory_is_no_refusal,
        _a_full_test_slot_is_another_queue,
        _a_command_queues_like_a_review,
        _a_queued_command_is_not_started_and_keeps_its_place,
        _command_exit_codes,
        _signals_end_the_command_tree_before_the_place,
    ],
    ids=lambda row: row.__name__.lstrip("_"),
)
def test_host_queue(row, tmp_path: Path) -> None:
    host = Host(tmp_path / "host")
    try:
        row(host)
    finally:
        host.close()
