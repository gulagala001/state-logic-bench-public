"""Partial A2 counts must come from identifiable selectors, not a failure total."""
import time

from slb.track_a import a2_grader as a2


def test_truncated_native_output_does_not_certify_selectors(tmp_path):
    # The entire list of tests fits in the tail even though the stream is truncated.
    (tmp_path / "go.mod").write_text("module example.org/sample\n\ngo 1.21\n")
    (tmp_path / "sample_test.go").write_text('''package sample
import ("fmt"; "os"; "strings"; "testing")
func TestMain(m *testing.M) {
    fmt.Println(strings.Repeat("x", 70000))
    os.Exit(m.Run())
}
func TestA(t *testing.T) {}
func TestB(t *testing.T) { t.Error("wrong output") }
''')
    tests = ("sample_test.go::TestA", "sample_test.go::TestB")
    evidence = {}
    status, _, tail, _, _ = a2._run_test_suite_bounded(
        tmp_path, ("go", "test"), tests, test_deadline_seconds=60,
        checker_deadline=time.monotonic() + 90, selector_outcomes=evidence,
    )
    assert status == "FAIL" and "--- PASS: TestA" in tail and "--- FAIL: TestB" in tail
    assert evidence == dict.fromkeys(tests, "UNKNOWN")


def test_native_counts_reject_ambiguous_or_contradictory_evidence():
    tests = ("proof.rs::left", "proof.rs::right")
    output = """running 2 tests
test left ... ok
test right ... FAILED

failures:
    right

test result: FAILED. 1 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s
"""
    assert a2._native_failure_evidence(output, tests, go=False) == {tests[0]: "PASS", tests[1]: "FAIL"}
    for invalid in (output.replace("1 passed", "0 passed"), output.replace("left", "right"),
                    output.replace("test left ... ok", ""), output.replace("running 2", "running 5")):
        assert a2._native_failure_evidence(invalid, tests, go=False) == {}


def test_unobserved_junit_selector_is_not_a_failure(tmp_path):
    (tmp_path / "test_case.py").write_text(
        "import pytest\ndef test_a(): pass\ndef test_b(): pytest.skip('not run')\n"
    )
    tests = ("test_case.py::test_a", "test_case.py::test_b")
    evidence = {}
    status, *_ = a2._run_test_suite_bounded(
        tmp_path, ("pytest", "-q"), tests, test_deadline_seconds=15,
        checker_deadline=time.monotonic() + 20, selector_outcomes=evidence,
    )
    assert status == "RUNNER_INCOMPLETE"
    assert evidence == dict.fromkeys(tests, "UNKNOWN")
