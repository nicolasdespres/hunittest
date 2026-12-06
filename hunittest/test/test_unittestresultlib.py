# -*- encoding: utf-8 -*-
"""Test 'hunittest.unittestresultlib' module."""

import io
import unittest
from datetime import timedelta

from hunittest.line_printer import LinePrinter
from hunittest.unittestresultlib import ResultPrinter
from hunittest.unittestresultlib import StatusCounters


class TestSummaryProcessors(unittest.TestCase):

    def print_summary(self, nprocessors: int | None = None) -> str:
        output = io.StringIO()
        line_printer = LinePrinter(
            output, isatty=False, color_mode="never")
        with ResultPrinter(line_printer, ".", "test*.py") as printer:
            counters = StatusCounters()
            printer.print_summary(
                1, 0, None, counters, counters,
                timedelta(seconds=1),
                timedelta(seconds=1),
                timedelta(seconds=1),
                nprocessors)
        return output.getvalue()

    def test_single_processor(self) -> None:
        self.assertIn("procs: single", self.print_summary())

    def test_parallel_processors(self) -> None:
        self.assertIn("procs: 4", self.print_summary(4))
