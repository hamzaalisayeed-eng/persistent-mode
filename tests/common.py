import json
import os
import random
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "persistent-mode" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import pmlib as pm  # noqa: E402
import supervisor as sup  # noqa: E402

PY = f'"{sys.executable}"'
HAS_DONE = f'{PY} -c "import os,sys; sys.exit(not os.path.exists(\'done.txt\'))"'


class FakeClock:
    """Real time plus every sleep that was asked for, so waits cost nothing."""

    def __init__(self):
        self.offset, self.sleeps, self.on_sleep = 0.0, 0.0, None

    def time(self):
        return time.time() + self.offset

    def sleep(self, seconds):
        self.offset += seconds
        self.sleeps += seconds
        if self.on_sleep:
            self.on_sleep()


class Case(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="pm test é ", ignore_cleanup_errors=True) \
            if sys.version_info >= (3, 10) else tempfile.TemporaryDirectory(prefix="pm test é ")
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name).resolve()
        self.ws, self.fake = root / "work space", root / "fake"
        self.ws.mkdir()
        self.fake.mkdir()
        saved = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))
        for name in ("CLAUDE_CODE_SESSION_ID", "CLAUDE_PROJECT_DIR", pm.SUPERVISED_ENV):
            os.environ.pop(name, None)
        os.environ["PERSISTENT_MODE_HOME"] = str(root / "home")
        os.environ["FAKE_CLAUDE_DIR"] = str(self.fake)
        self.clock = FakeClock()

    def job(self, name="demo", checks=None, items=(), session="", **contract):
        job = pm.Job(self.ws, name)
        contract = {"goal": "create done.txt", "checks": checks or [{"id": "exists", "command": HAS_DONE}],
                    "scope": [], "off_limits": [], "budgets": {}, **contract}
        pm.validate_contract(contract)
        state = pm.new_state()
        state["owner_session"] = session
        for text in items:
            sup.add_item(state, text)
        pm.write_json(job.contract_path, contract)
        pm.write_json(job.state_path, state)
        job.approve(contract)
        return job

    def run_job(self, job, steps, **options):
        (self.fake / "scenario.json").write_text(json.dumps(steps), encoding="utf-8")
        self.lines = []
        runner = sup.Supervisor(job, options, self.clock, random.Random(1), self.lines.append,
                                [sys.executable, str(ROOT / "tests" / "fake_claude.py")])
        code = runner.run()
        path = self.fake / "calls.jsonl"
        self.calls = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []
        return code
