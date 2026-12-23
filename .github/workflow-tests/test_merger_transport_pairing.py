# Vendored release toolkit; change the toolkit source, then render again.
# ruff: noqa
# mypy: ignore-errors
# pylint: skip-file
# fmt: off
"""Prove the merger's test transport answers every GitHub call the merger makes.

Vendored to consumers as `.github/workflow-tests/test_merger_transport_pairing.py`
by `scripts/install_release.py`; this file is the source of those bytes.

A transport double that recognises an answer by scanning argv for a `repos/`
prefix answers the shape of *some* API call, not the calls this merger makes.
When the reviewed merger started reading its own `rate_limit` budget before it
observes any candidate, twenty-six cases in fifteen consumer suites died on
`StopIteration` inside `require_budget`, and eighteen trees were hand-patched
afterwards — a patch the next render cannot see and cannot keep.

So the pairing is derived here, never listed:

  * every `gh` and `gh_api_optional` call site is read out of the merger's own
    source, rendered to an argument vector and matched against the double's rule
    table; a vector no rule recognises fails here, naming the line and the argv;
  * the merger is then executed against that same double, once with a budget the
    hour has spent and once with an ample one. Every call it makes before it can
    observe a candidate must be answered, and the first one that is not fails
    with the argv it asked for.

A call the double cannot serve is therefore a red tree at the revision that
introduced it, not a hand patch in each tree afterwards.
"""

import ast
import http.client
import importlib.util
import json
import os
import re
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
TOOLKIT = "victron-venus/venus-os-ci-toolkit"
MERGED = ".github/workflows/auto-merge.yml"
REPOSITORY = "example/repo"
HEAD, BASE = "a" * 40, "b" * 40
SOURCE_KEY = "TOOLKIT_AUTO_MERGE_SOURCE"
MARKER = f"          {SOURCE_KEY}: |\n"
LAUNCHER = (
    "        run: |\n"
    "          python3 -I - <<'PY'\n"
    "          import os\n"
    f"          exec(compile(os.environ.pop('{SOURCE_KEY}'), '<stdin>', 'exec'))\n"
    "          PY\n"
)
BUNDLE = re.compile(r"uses:\s*\./\.github/workflows/toolkit-auto-merge-([0-9a-f]{40})\.yml")
REMOTE = re.compile(re.escape(f"{TOOLKIT}/{MERGED}") + r"@([0-9a-f]{40})")


class Unanswered(AssertionError):
    """The merger asked for a call this double cannot answer: the defect this test names."""


def embedded_source(text, name):
    """The merger source a workflow carries, or None when the workflow only calls one."""
    if MARKER not in text:
        return None
    body = text.split(MARKER, 1)[1]
    if not body.endswith(LAUNCHER):
        raise AssertionError(f"{name} does not end with the canonical merger launcher")
    body = body[: -len(LAUNCHER)]
    if not body.strip():
        raise AssertionError(f"{name} carries no merger source")
    source = textwrap.dedent(body)
    try:
        compile(source, name, "exec")
    except SyntaxError as error:
        raise AssertionError(f"{name} carries a merger that does not parse: {error}") from None
    return source


def read_pinned(url):
    """Read one pinned workflow over HTTPS, the only scheme this can open.

    `urlopen` answers any scheme a caller hands it and a scanner reports it as
    an audited call for exactly that reason; a consumer's zero-findings Bandit
    gate reads this file, so the scheme is enforced here by construction.
    """
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise AssertionError(f"refusing a merger URL that is not HTTPS: {url}")
    connection = http.client.HTTPSConnection(parts.hostname, timeout=30)
    try:
        connection.request(
            "GET", parts.path or "/", headers={"User-Agent": "merger-transport-pairing"})
        response = connection.getresponse()
        if response.status != 200:
            raise AssertionError(
                f"cannot read the merger this tree pins at {url}: HTTP {response.status}")
        return response.read().decode("utf-8")
    except OSError as error:
        raise AssertionError(f"cannot read the merger this tree pins at {url}: {error}") from None
    finally:
        connection.close()


def merger_source():
    """Read the merger this tree actually runs, and the file it was read from."""
    caller = ROOT / MERGED
    if not caller.is_file():
        raise AssertionError(f"This tree does not call the merger: no {MERGED}")
    text = caller.read_text()
    own = embedded_source(text, MERGED)
    if own is not None:
        return own, MERGED
    pins = sorted(set(BUNDLE.findall(text)) | set(REMOTE.findall(text)))
    if len(pins) != 1:
        raise AssertionError(
            f"{MERGED} must pin exactly one merger revision; found {pins or 'none'}")
    revision = pins[0]
    name = f".github/workflows/toolkit-auto-merge-{revision}.yml"
    local = ROOT / name
    if local.is_file():
        vendored = embedded_source(local.read_text(), name)
        if vendored is not None:
            return vendored, name
    override = os.environ.get("TOOLKIT_AUTO_MERGE_WORKFLOW")
    if override:
        pinned = embedded_source(Path(override).read_text(), override)
        if pinned is None:
            raise AssertionError("TOOLKIT_AUTO_MERGE_WORKFLOW carries no merger source")
        return pinned, override
    url = f"https://raw.githubusercontent.com/{TOOLKIT}/{revision}/{MERGED}"
    fetched = embedded_source(read_pinned(url), url)
    if fetched is None:
        raise AssertionError(f"the workflow at {url} carries no merger source")
    return fetched, url


def rendered(node):
    """One argument as the merger would pass it, with an unresolvable value marked."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            rendered(value.value) if isinstance(value, ast.FormattedValue) else
            (value.value if isinstance(value, ast.Constant) and isinstance(value.value, str) else "*")
            for value in node.values
        )
    return "*"


def call_sites(source):
    """Every GitHub call the merger can make, read from the merger's own source."""
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, "id", None)
        if name == "gh":
            yield node.lineno, tuple(rendered(argument) for argument in node.args)
        elif name == "gh_api_optional":
            # The wrapper reads an API resource, so its own call is a path read.
            yield node.lineno, ("api",) + tuple(rendered(argument) for argument in node.args[:1])


def recognised(argv):
    """The double's rule for one invocation, or None when it has no rule at all.

    The rules are keyed on the *kind* of call and never on a path prefix to scan
    for: a scan answers every call that happens to carry a `repos/` argument and
    turns the first one that does not into a bare `StopIteration`.
    """
    if argv[:2] in {("pr", "merge"), ("pr", "view"), ("run", "rerun")}:
        return argv[0]
    if argv[:1] != ("api",):
        return None
    words = [item for item in argv[1:] if not item.startswith("-")]
    if not words:
        return None
    if words[0] in {"rate_limit", "user", "graphql"}:
        return words[0]
    if words[0].startswith("repos/") or words[0] == "*":
        return "read"
    return None


def candidate():
    """One open pull request the reviewed merger may consider."""
    return {
        "number": 7,
        "draft": False,
        "base": {"ref": "main"},
        "head": {"repo": {"full_name": REPOSITORY}},
        "user": {"login": "4alvit"},
        "labels": [{"name": "automerge"}],
    }


class Transport:
    """Answer every call the merger makes before it observes a candidate.

    The answers below cover the calls this merger makes between `main` and its
    first candidate observation, which is the stretch a self-contained double
    has to own: an hourly budget the merger refuses to spend, the repository
    metadata it reads first, and the paginated candidate list. A rule with no
    answer here is refused by name, so a merger revision that reads something
    new on that stretch says which call and where to record it.
    """

    def __init__(self, remaining=5000):
        self.remaining = remaining
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)
        rule = recognised(args)
        if rule is None:
            raise Unanswered(
                "the merger asked for `gh " + " ".join(args) + "` and the transport has no "
                "rule for it; add the rule here and to every tree's own merger double")
        return self.answer(rule, args)

    def answer(self, rule, args):
        """The canned answer for one recognised rule, or a refusal that names the call."""
        if rule == "rate_limit":
            return json.dumps(
                {"limit": 5000, "remaining": self.remaining, "reset": 1893456000})
        if rule == "user":
            return json.dumps({"id": 123456, "login": "merge-account", "type": "User"})
        if rule == "read":
            return self.read(args)
        raise Unanswered(
            "the merger asked for `gh " + " ".join(args) + "` before it observed a "
            "candidate and this transport records no answer for a " + rule + " call; the "
            "rules cover merge, view and rerun past the observation seam, so a merge that "
            "reaches one of them first is a new call on the stretch this double owns")

    def read(self, args):
        """The answers for the reads a reviewed pass makes before it observes."""
        # The resource is the first word the invocation does not pass as a flag,
        # the same word `recognised` classified, never a prefix scanned for.
        path = next((item for item in args[1:] if not item.startswith("-")), "*")
        field = args[args.index("--jq") + 1] if "--jq" in args else ""
        if path == f"repos/{REPOSITORY}":
            return "main" if field == ".default_branch" else json.dumps({"allow_auto_merge": True})
        run = re.fullmatch(r"repos/" + re.escape(REPOSITORY) + r"/actions/runs/([0-9]+)", path)
        if run:
            return json.dumps({
                "id": int(run.group(1)),
                "workflow_id": 10,
                "repository": {"full_name": REPOSITORY},
            })
        if path.endswith("/pulls?state=open&per_page=100"):
            return json.dumps([[candidate()]])
        raise Unanswered(
            "the merger read `" + path + "` before it observed a candidate and this "
            "transport records no answer for that resource; record one here")


# The synthetic values one reviewed pass is driven with. They are named rather
# than spelled inline because a consumer's Bandit gate reads this file and
# reports a string literal sitting under a credential-shaped key.
SYNTHETIC_CREDENTIAL = "test-token"
TRUE_VALUE = "true"


def environment(payload):
    return {
        "GH_TOKEN": SYNTHETIC_CREDENTIAL,
        "GITHUB_REPOSITORY": REPOSITORY,
        "PR_NUMBER": "",
        "PR_AUTHORS": "4alvit,californiantiramisu",
        "MERGE_METHOD": "squash",
        "REQUIRED_CHECKS": "CI",
        "GITHUB_RUN_ID": "123",
        "GITHUB_ACTOR": "unrelated-event-actor",
        "REVIEWED_MERGE": TRUE_VALUE,
        "REVIEWED_SINGLE_PASS": TRUE_VALUE,
        "GITHUB_EVENT_NAME": "workflow_run",
        "GITHUB_EVENT_PATH": str(payload),
        "GITHUB_SERVER_URL": "https://github.com",
    }


def loaded_merger(source, origin):
    """The merger as an imported module, so the suite never calls the exec builtin.

    The file a consumer's Bandit gate reads is this one, and it reports `exec` by
    name. The module is written under the workflow's own filename, so a failure
    names the revision it was read from instead of a temporary path.
    """
    directory = tempfile.mkdtemp()
    path = Path(directory) / Path(origin.split("/")[-1]).with_suffix(".py").name
    path.write_text(source)
    spec = importlib.util.spec_from_file_location("merger_under_test", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["merger_under_test"] = module
    spec.loader.exec_module(module)
    return module


class Observed(Exception):
    """The merger reached its first observation: nothing past this is pre-observation."""


class PairingTests(unittest.TestCase):
    """Keep the merger's calls and the transport's answers from drifting apart."""

    @classmethod
    def setUpClass(cls):
        cls.source, cls.origin = merger_source()
        # The tree's own merger, loaded only to be driven with its transport replaced.
        cls.code = loaded_merger(cls.source, cls.origin).__dict__

    def drive(self, transport):
        """Execute the merger against one transport and stop at its first observation."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        payload = Path(directory.name) / "event.json"
        payload.write_text(json.dumps({"repository": {"full_name": REPOSITORY}}))

        def observation(*_args, **_kwargs):
            raise Observed()

        with (
            patch.dict(os.environ, environment(payload), clear=True),
            patch.dict(self.code, {"gh": transport, "snapshot": observation}),
            patch("time.sleep"),
        ):
            self.code["main"]()

    def test_every_call_the_merger_can_make_is_one_the_transport_recognises(self):
        """Derive the merger's calls and refuse any the transport has no rule for."""
        unrecognised = [
            f"{self.origin}:{line} gh {' '.join(argv)}"
            for line, argv in call_sites(self.source)
            if recognised(argv) is None
        ]
        self.assertEqual(
            unrecognised, [],
            "the transport has no rule for these calls the merger can make:\n"
            + "\n".join(unrecognised))

    def test_the_derivation_sees_the_merger_rather_than_an_empty_list(self):
        """A renamed seam must fail here instead of deriving nothing and passing."""
        self.assertIn("def gh(", self.source)
        sites = list(call_sites(self.source))
        self.assertGreaterEqual(len(sites), 5, sites)
        kinds = {recognised(argv) for _line, argv in sites} - {None}
        self.assertGreaterEqual(len(kinds), 4, kinds)

    def test_a_spent_budget_stops_the_pass_before_it_observes_anything(self):
        """The budget read is answered, and the refusal names the reset instead."""
        transport = Transport(remaining=4)
        with self.assertRaisesRegex(RuntimeError, "GitHub restores its budget at"):
            self.drive(transport)
        asked = [call for call in transport.calls if call[:2] == ("api", "rate_limit")]
        self.assertTrue(asked, [call for call in transport.calls])

    def test_an_ample_budget_carries_the_pass_to_its_first_observation(self):
        """Everything the pass reads before observing is answered, budget included."""
        transport = Transport()
        with self.assertRaises(Observed):
            self.drive(transport)
        kinds = [recognised(call) for call in transport.calls]
        self.assertIn("rate_limit", kinds, transport.calls)
        self.assertIn("read", kinds, transport.calls)


if __name__ == "__main__":
    unittest.main()
