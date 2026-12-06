# -*- encoding: utf-8 -*-
"""Routines to execute test suites.
"""

import unittest
import multiprocessing as mp
import sys
import traceback
from datetime import timedelta
from multiprocessing.connection import Connection, wait
from typing import Any, NamedTuple, Sequence, cast

from hunittest.unittestresultlib import HTestResultClient
from hunittest.unittestresultlib import HTestResult
from hunittest.unittestresultlib import HTestResultServer
from hunittest.unittestresultlib import Status
from hunittest.unittestresultlib import SubtestResult
from hunittest.unittestresultlib import TestResultMsg
from hunittest.coveragelib import CoverageInstrument

class _ErrMsg(NamedTuple):
    """Message representing an uncaught exception raised in the worker process.
    """

    msg: list[str]

_testLoader: unittest.TestLoader = unittest.loader.defaultTestLoader

class _WorkerConfig(NamedTuple):
    worker_kwargs: dict[str, Any] | None
    cov_args: dict[str, Any] | None

def _worker_run_aux(test_name: str, result: HTestResultClient) -> None:
    test = _testLoader.loadTestsFromNames([test_name])
    test(cast(unittest.TestResult, result))

def _worker_run(conn: Connection, worker_id: int) -> None:
    """Executed in the worker process.
    """
    with conn:
        config = conn.recv()
        if config is None:
            return
        if not isinstance(config, _WorkerConfig):
            raise RuntimeError(
                "worker {} received unexpected configuration: {!r}"
                .format(worker_id, config))
        cov_args = config.cov_args or {}
        worker_kwargs = config.worker_kwargs or {}
        cov = CoverageInstrument(**cov_args)
        with cov:
            result = HTestResultClient(worker_id, conn, **worker_kwargs)
            done = False
            while not done:
                try:
                    msg = conn.recv()
                except EOFError:
                    raise RuntimeError("parent process of worker {} probably "
                                       "died unexpectedly.".format(worker_id))
                else:
                    if msg is None:
                        done = True
                    elif isinstance(msg, str):
                        try:
                            _worker_run_aux(msg, result)
                        except (Exception, KeyboardInterrupt, SystemExit):
                            msg_obj = _ErrMsg(traceback.format_exception(
                                *sys.exc_info()))
                            conn.send((worker_id, msg_obj))
                            done = True
                    else:
                        raise RuntimeError(
                            "worker {} received unexpected message: {!r}"
                            .format(worker_id, msg))

class ParallelTestPool:
    """A pool whose processes can be started before tests are collected."""

    def __init__(self, njobs: int = 0) -> None:
        if njobs <= 0:
            njobs = mp.cpu_count()
        self._conns: list[Connection] = []
        self._workers: list[mp.Process] = []
        for i in range(njobs):
            my_conn, worker_conn = mp.Pipe()
            proc = mp.Process(target=_worker_run, args=(worker_conn, i))
            self._conns.append(my_conn)
            self._workers.append(proc)
            proc.start()
            worker_conn.close()
        self._configured = False
        self._closed = False

    @property
    def conns(self) -> list[Connection]:
        return self._conns

    @property
    def workers(self) -> list[mp.Process]:
        return self._workers

    def configure(
            self, worker_kwargs: dict[str, Any] | None = None,
            cov_args: dict[str, Any] | None = None,
            nworkers: int | None = None) -> None:
        if self._configured:
            raise RuntimeError("parallel worker pool is already configured")
        if self._closed:
            raise RuntimeError("parallel worker pool is closed")
        if nworkers is None:
            nworkers = len(self._conns)
        config = _WorkerConfig(worker_kwargs, cov_args)
        for conn in self._conns[:nworkers]:
            conn.send(config)
        for conn in self._conns[nworkers:]:
            conn.send(None)
        self._configured = True

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for conn in self._conns:
            try:
                conn.send(None)
            except OSError:
                pass
            conn.close()
        for proc in self._workers:
            proc.join()

    def __enter__(self) -> "ParallelTestPool":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

def run_parallel_tests(
        test_names: Sequence[str], result: HTestResultServer, njobs: int = 0,
        cov_args: dict[str, Any] | None = None,
        worker_kwargs: dict[str, Any] | None = None,
        pool: ParallelTestPool | None = None) -> int:
    """Run multiple tests in parallel using multiple process.

    This function is executed in the master process. It distribute tests to
    each worker. The scheduling is trivial: when a worker finished the next
    not-yet-run test spec is sent to it. Workers later send a TestResultMsg back
    to the master process. If an error occurred the worker is stopped and never
    re-spawned. A bidirectional connection pipe
    connects the master process to each of its worker.
    """
    ntest = len(test_names)
    if ntest == 0:
        return 0
    local_pool = pool is None
    if pool is None:
        if njobs <= 0:
            njobs = mp.cpu_count()
        pool = ParallelTestPool(min(len(test_names), njobs))

    def start_test(conn: Connection, test_name: str) -> None:
        conn.send(test_name)
        active_tests[conn] = test_name
        result.startTest(test_name)

    def stop_worker(conn: Connection) -> None:
        """Tell the worker connected to the given *conn* pipe to stop."""
        conn.send(None)

    ### Configure workers
    nproc = min(ntest, len(pool.conns))
    pool.configure(worker_kwargs, cov_args, nworkers=nproc)
    conns: list[Connection] = list(pool.conns[:nproc])
    workers: list[mp.Process] = list(pool.workers[:nproc])
    workers_by_conn: dict[Connection, mp.Process] = {}
    active_tests: dict[Connection, str] = {}
    workers_by_conn.update(zip(conns, workers))

    def process_worker_error(
            test_name: str, detail: str, trace: list[str]) -> None:
        error = RuntimeError(detail)
        result.process_result(TestResultMsg(
            stdout=None,
            stderr=None,
            test_name=test_name,
            total_time=timedelta(0),
            results=[SubtestResult(
                status=Status.ERROR,
                error=(RuntimeError, error, trace),
                reason=None,
                params=None,
            )],
        ))

    ### Distribute work
    try:
        # Bootstrap the pool of workers by sending one test to each of them.
        t = 0
        while t < nproc:
            start_test(conns[t], test_names[t])
            t += 1
        while conns:
            for ready_conn in wait(conns):
                conn = cast(Connection, ready_conn)
                try:
                    msg = conn.recv()
                except EOFError:
                    conns.remove(conn)
                    test_name = active_tests.pop(conn, None)
                    if test_name is not None:
                        proc = workers_by_conn[conn]
                        proc.join()
                        detail = (
                            "worker exited unexpectedly while running '{}'"
                            .format(test_name)
                        )
                        if proc.exitcode is not None:
                            detail += " (exit code {})".format(proc.exitcode)
                        process_worker_error(
                            test_name, detail, [detail + "\n"])
                    conn.close()
                else:
                    # Print results and send new test.
                    worker_id, obj = cast(tuple[int, object], msg)
                    if isinstance(obj, _ErrMsg):
                        test_name = active_tests.pop(conn, None)
                        if test_name is None:
                            raise RuntimeError(
                                "worker {} reported an error without an "
                                "active test".format(worker_id))
                        process_worker_error(
                            test_name,
                            "worker {} raised an uncaught exception while "
                            "running '{}'".format(worker_id, test_name),
                            obj.msg)
                        conns.remove(conn)
                        conn.close()
                    elif isinstance(obj, TestResultMsg):
                        active_tests.pop(conn)
                        result.process_result(obj)
                        # Start next test if there is still some
                        if t < ntest and not result.shouldStop:
                            start_test(conn, test_names[t])
                            t += 1
                        else:
                            stop_worker(conn)
                    else:
                        raise RuntimeError("main process cannot handle "
                                           "message {!r} "
                                           "from worker {}"
                                           .format(obj, worker_id))
        if t < ntest and not result.shouldStop:
            for test_name in test_names[t:]:
                detail = (
                    "test '{}' was not run because no worker process "
                    "remained".format(test_name)
                )
                result.startTest(test_name)
                process_worker_error(test_name, detail, [detail + "\n"])
    finally:
        for conn in list(conns):
            try:
                stop_worker(conn)
            except OSError:
                pass
            conn.close()
        ### Wait for workers to finish.
        # FIXME(Nicolas Despres): Add a timeout on join()
        for p in workers:
            p.join()
        if local_pool:
            pool.close()
    return nproc

def run_monoproc_tests(
        test_names: Sequence[str], result: HTestResult,
        cov: CoverageInstrument) -> None:
    with cov:
        for test_name in test_names:
            # If a test has failed and -f/--failfast is set we must exit now.
            if result.shouldStop:
                break
            test = _testLoader.loadTestsFromNames([test_name])
            test(cast(unittest.TestResult, result))
