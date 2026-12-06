# -*- encoding: utf-8 -*-
"""Fixtures for the parallel test runner."""


import os
import unittest


class FailureFixture(unittest.TestCase):

    def test_failure(self) -> None:
        self.assertEqual(1, 2)


class ExitFixture(unittest.TestCase):

    def test_exit(self) -> None:
        os._exit(23)
