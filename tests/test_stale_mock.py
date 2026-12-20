"""Stale-mock diagnosis and repair, driven by realistic `pytest -x -q` output."""

from pathlib import Path

import pytest

from patchwright.schemas.models import (
    AuthorizedSpan,
    ChangeSpec,
    CodemodRule,
    PatchRole,
    RuleKind,
)
from patchwright.verify import stale_mock
from tests.verify_fixtures import RULE, make_migration, make_spec

TARGET = "openai.ChatCompletion.create"
MOCK_LINE = "/usr/local/lib/python3.11/unittest/mock.py:939: AssertionError"


def spec_with(paired: bool = True) -> ChangeSpec:
    rule = RULE.model_copy(
        update={"kwarg_map": {"engine": "model"}, "paired_test_rewrites": paired}
    )
    return make_spec().model_copy(update={"deterministic_codemod_rule": [rule]})


def pytest_output(*failures: tuple[str, str, list[str]]) -> str:
    """Each failure is (test id, section title, traceback lines)."""
    sections = "".join(
        f"{f' {title} ':_^70}\n\n" + "\n\n".join(lines) + "\n" for _, title, lines in failures
    )
    summary = "".join(f"FAILED {test_id} - AssertionError: x\n" for test_id, _, _ in failures)
    return (
        f"F\n{' FAILURES ':=^70}\n{sections}{' short test summary info ':=^70}\n{summary}1 failed\n"
    )


def write_test(tmp_path: Path, code: str) -> None:
    (tmp_path / "test_chat.py").write_text(code, encoding="utf-8")


ASSERTION_TEST = """\
def test_ask(client):
    ask(client)
    client.create.assert_called_once_with(
        engine="gpt-4",
    )
"""


def diagnose_one(tmp_path: Path, code: str, *lines: str, spec: ChangeSpec | None = None):
    write_test(tmp_path, code)
    output = pytest_output(("test_chat.py::test_ask", "test_ask", list(lines)))
    return stale_mock.diagnose(tmp_path, output, spec or spec_with())


def test_obsolete_assertion_is_stale_with_its_exact_span(tmp_path: Path) -> None:
    result = diagnose_one(tmp_path, ASSERTION_TEST, "test_chat.py:3: ", MOCK_LINE)
    assert result.classification == "STALE_MOCK"
    assert result.failing_tests == ["test_chat.py::test_ask"]
    span = result.stale_assertions[0]
    assert (span.file, span.start_line, span.start_col) == ("test_chat.py", 3, 4)
    assert (span.end_line, span.end_col) == (5, 5)
    assert "engine" in result.explanation


@pytest.mark.parametrize(
    ("code", "lines"),
    [
        (f'@patch("{TARGET}")\ndef test_ask(m):\n    ask()\n', [MOCK_LINE]),
        (f'def test_ask():\n    with patch("{TARGET}"):\n        ask()\n', ["test_chat.py:2: "]),
        (
            (
                "import openai as oa\n\n\ndef test_ask():\n"
                '    with mock.patch.object(oa.ChatCompletion, "create"):\n        ask()\n'
            ),
            ["test_chat.py:5: "],
        ),
        (
            (
                f'@pytest.fixture\ndef fake(monkeypatch):\n    monkeypatch.setattr("{TARGET}", f)\n'
                "\n\ndef test_ask(fake):\n    ask()\n"
            ),
            ["test_chat.py:3: "],
        ),
        (
            'def test_ask(m):\n    ask(m)\n    assert m.call_args.kwargs["engine"] == "gpt-4"\n',
            ["test_chat.py:3: KeyError"],
        ),
        (
            (
                '@pytest.fixture\ndef expected():\n    return {"engine": "gpt-4"}\n\n\n'
                "def test_ask(m, expected):\n    ask(m)\n    m.assert_called_with(**expected)\n"
            ),
            ["test_chat.py:8: ", MOCK_LINE],
        ),
    ],
    ids=["decorator", "with", "patch.object", "fixture", "call_args", "fixture-dict"],
)
def test_supported_stale_patterns(tmp_path: Path, code: str, lines: list[str]) -> None:
    assert diagnose_one(tmp_path, code, *lines).classification == "STALE_MOCK"


def test_stale_target_in_conftest(tmp_path: Path) -> None:
    (tmp_path / "conftest.py").write_text(
        f'@pytest.fixture(autouse=True)\ndef fake():\n    with patch("{TARGET}"):\n        yield\n'
    )
    result = diagnose_one(tmp_path, "def test_ask():\n    ask()\n", "conftest.py:3: ")
    assert result.classification == "STALE_MOCK"
    assert result.stale_assertions[0].file == "conftest.py"


def test_application_failure_is_code_broken(tmp_path: Path) -> None:
    code = "def test_ask():\n    assert ask() == 1\n"
    result = diagnose_one(tmp_path, code, "test_chat.py:2: ", "chat.py:9: AttributeError")
    assert result.classification == "CODE_BROKEN"
    assert result.stale_assertions == []


def test_old_looking_name_is_not_evidence(tmp_path: Path) -> None:
    code = 'def test_ask(old_mock):\n    old_mock.assert_called_with(motor="v8")\n'
    result = diagnose_one(tmp_path, code, "test_chat.py:2: ", MOCK_LINE)
    assert result.classification == "CODE_BROKEN"


@pytest.mark.parametrize(
    "lines",
    [["test_chat.py:2: ", "chat.py:9: AttributeError"], ["test_chat.py:2: AssertionError"]],
    ids=["application-frame", "failed-elsewhere"],
)
def test_conflicting_evidence_is_ambiguous(tmp_path: Path, lines: list[str]) -> None:
    assert diagnose_one(tmp_path, ASSERTION_TEST, *lines).classification == "AMBIGUOUS"


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        ("E   httpx.ConnectError: [Errno -3] Temporary failure in name resolution", "STALE_MOCK"),
        ("E   TypeError: create() got an unexpected keyword argument 'engine'", "AMBIGUOUS"),
    ],
    ids=["mock-bypassed", "sdk-rejects-the-call"],
)
def test_mock_that_no_longer_intercepts(tmp_path: Path, error: str, expected: str) -> None:
    """openai 1.x+ keeps `openai.ChatCompletion` as a stub, so patching it does not fail."""
    code = f'@patch("{TARGET}")\ndef test_ask(m):\n    ask()\n'
    sdk = "/venv/lib/python3.11/site-packages/openai/_base_client.py:1301: APIConnectionError"
    result = diagnose_one(tmp_path, code, error, "test_chat.py:3: ", "chat.py:7: in ask", sdk)
    assert result.classification == expected


def test_network_failure_without_a_stale_mock_is_code_broken(tmp_path: Path) -> None:
    error = "E   OSError: [Errno 101] Network is unreachable"
    code = "def test_ask():\n    ask()\n"
    result = diagnose_one(tmp_path, code, error, "test_chat.py:2: ", "chat.py:7: in ask")
    assert result.classification == "CODE_BROKEN"


def test_stale_mock_without_a_pairing_rule_is_ambiguous(tmp_path: Path) -> None:
    result = diagnose_one(
        tmp_path, ASSERTION_TEST, "test_chat.py:3: ", MOCK_LINE, spec=spec_with(paired=False)
    )
    assert result.classification == "AMBIGUOUS"
    assert result.stale_assertions  # the evidence is still reported


def test_mixed_failures_are_ambiguous(tmp_path: Path) -> None:
    write_test(tmp_path, ASSERTION_TEST + "\n\ndef test_other():\n    assert total() == 1\n")
    output = pytest_output(
        ("test_chat.py::test_ask", "test_ask", ["test_chat.py:3: ", MOCK_LINE]),
        ("test_chat.py::test_other", "test_other", ["test_chat.py:9: AssertionError"]),
    )
    result = stale_mock.diagnose(tmp_path, output, spec_with())
    assert result.classification == "AMBIGUOUS"
    assert len(result.failing_tests) == 2


@pytest.mark.parametrize(
    "output",
    ["Killed\n", "FAILED gone.py::test_x - E\n", "FAILED ../../etc/test_x.py::test_x - E\n"],
)
def test_unreadable_output_is_ambiguous(tmp_path: Path, output: str) -> None:
    assert stale_mock.diagnose(tmp_path, output, spec_with()).classification == "AMBIGUOUS"


def test_parametrized_class_tests_are_matched_to_their_section(tmp_path: Path) -> None:
    output = pytest_output(
        ("tests/test_a.py::TestA::test_b[x::y]", "TestA.test_b[x::y]", ["tests/test_a.py:7: "])
    )
    failure = stale_mock.parse_failures(output)[0]
    assert failure.has_traceback
    assert failure.test_lines == [("tests/test_a.py", 7)]


def test_literal_rules_do_not_count_as_parameters() -> None:
    rule = CodemodRule(
        rule_id="r",
        kind=RuleKind.REPLACE_LITERAL,
        match_symbol="openai.x",
        kwarg_map={"gpt-4-0613": "gpt-4o"},
    )
    spec = make_spec().model_copy(update={"deterministic_codemod_rule": [rule]})
    assert stale_mock.legacy_names(spec) == stale_mock.LegacyNames()


# ---------- Authorized repair ----------
def rewrites_for(tmp_path: Path, spans: list[AuthorizedSpan], code: str = ASSERTION_TEST):
    plan = make_migration(tmp_path).plan.model_copy(update={"authorized_spans": spans})
    diagnosis = diagnose_one(tmp_path, code, "test_chat.py:3: ", MOCK_LINE)
    assert diagnosis.classification == "STALE_MOCK"
    return stale_mock.authorized_rewrites(tmp_path, diagnosis, spec_with(), plan)


def span(start: int, end: int, role: PatchRole = PatchRole.TEST_MOCK) -> AuthorizedSpan:
    return AuthorizedSpan(
        file="test_chat.py", start_line=start, end_line=end, role=role, source_reason="t"
    )


def test_authorized_repair_changes_only_the_old_parameter(tmp_path: Path) -> None:
    rewrites = rewrites_for(tmp_path, [span(3, 5)])
    assert rewrites == {"test_chat.py": ASSERTION_TEST.replace("engine=", "model=")}
    assert (tmp_path / "test_chat.py").read_text() == ASSERTION_TEST
    patch = stale_mock.make_test_patch(tmp_path, "test_chat.py", rewrites["test_chat.py"])
    assert patch.role == PatchRole.TEST_MOCK
    assert '+        model="gpt-4",' in patch.hunks[0]


@pytest.mark.parametrize(
    "spans", [[], [span(1, 2)], [span(3, 5, PatchRole.CALL_SITE)]], ids=["none", "other", "role"]
)
def test_no_repair_without_authorization(tmp_path: Path, spans: list[AuthorizedSpan]) -> None:
    assert rewrites_for(tmp_path, spans) == {}


def test_no_repair_if_it_would_also_edit_unauthorized_lines(tmp_path: Path) -> None:
    code = ASSERTION_TEST + "\n\ndef test_b(m):\n    m.assert_called_with(engine=1)\n"
    assert rewrites_for(tmp_path, [span(3, 5)], code) == {}
