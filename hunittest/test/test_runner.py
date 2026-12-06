# -*- encoding: utf-8 -*-
"""Test 'hunittest.runner' module."""


import unittest

from hunittest.runner import run_parallel_tests
from hunittest.unittestresultlib import (
    HTestResultServer,
    Status,
    TestResultMsg,
)


class RecordingResult(HTestResultServer):

    def __init__(self) -> None:
        self.started: list[str] = []
        self.processed: list[TestResultMsg] = []
        self._should_stop = False

    def startTest(self, test: unittest.TestCase | str) -> None:
        assert isinstance(test, str)
        self.started.append(test)

    def process_result(self, result_msg: TestResultMsg) -> None:
        self.processed.append(result_msg)


class TestRunParallelTests(unittest.TestCase):

    def test_assertion_failure_is_reported(self) -> None:
        result = RecordingResult()

        nprocessors = run_parallel_tests([
            "hunittest.test.multiproc_fixture.FailureFixture.test_failure",
        ], result, njobs=4)

        self.assertEqual(1, nprocessors)
        self.assertEqual(1, len(result.processed))
        outcome = result.processed[0].results[0]
        self.assertIs(Status.FAIL, outcome.status)

    def test_worker_exit_is_reported(self) -> None:
        result = RecordingResult()

        run_parallel_tests([
            "hunittest.test.multiproc_fixture.ExitFixture.test_exit",
        ], result, njobs=1)

        self.assertEqual(1, len(result.processed))
        outcome = result.processed[0].results[0]
        self.assertIs(Status.ERROR, outcome.status)
        assert outcome.error is not None
        self.assertIn("exit code 23", "".join(outcome.error[2]))
