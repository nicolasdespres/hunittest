# -*- encoding: utf-8 -*-
# PYTHON_ARGCOMPLETE_OK
"""Highlighted unittest command line interface.
"""

import sys
import argparse
import os
from textwrap import dedent
import subprocess
from contextlib import nullcontext
import shutil
import hashlib
import multiprocessing
from importlib import import_module
from typing import Any, NoReturn, Sequence

from hunittest.line_printer import LinePrinter
from hunittest.unittestresultlib import HTestResult
from hunittest.unittestresultlib import HTestResultServer
from hunittest.unittestresultlib import StatusDB
from hunittest.unittestresultlib import ResultPrinter
from hunittest.filter_rules import RuleOperator
from hunittest.filter_rules import FilterAction
from hunittest.filter_rules import PatternType
from hunittest.filter_rules import FilterRules
from hunittest.collectlib import collect_all
from hunittest.collectlib import SkippedTestSpec
from hunittest.completionlib import test_spec_completer
from hunittest.collectlib import setup_top_level_directory
from hunittest.utils import AutoEnum
from hunittest.utils import mkdir_p
from hunittest.utils import protect_cwd
from hunittest import envar
from hunittest.runner import run_monoproc_tests
from hunittest.runner import run_parallel_tests
from hunittest.runner import ParallelTestPool
from hunittest.coveragelib import COVERAGE_ENABLED
from hunittest.coveragelib import add_coverage_cmdline_arguments
from hunittest.coveragelib import CoverageInstrument

_argcomplete: Any = None
try:
    _argcomplete = import_module("argcomplete")
except ImportError:
    sys.stderr.write("info: you can get shell completion by installing "
                     "'argcomplete'\n")
ARGCOMPLETE_ENABLED: bool = _argcomplete is not None

def reported_collect(
        printer: LinePrinter, test_specs: Sequence[str], pattern: str,
        filter_rules: Any, top_level_directory: str, progress: bool = True,
        top_level_only: bool = False) -> list[str]:
    if top_level_only:
        previous_errors = None
        test_kind_msg = "top-level "
    else:
        if progress:
            printer.overwrite("Loading previous errors...")
        previous_errors = load_error_test_specs()
        test_kind_msg = ""
    printer.overwrite("Loading {}test spec(s)...".format(test_kind_msg))
    collection = collect_all(test_specs, pattern, top_level_directory,
                             top_level_only=top_level_only)
    test_names: list[str] = []
    n = 0
    for test_name in filter_rules(collection):
        if isinstance(test_name, SkippedTestSpec):
            if progress:
                # TODO(Nicolas Despres): Use unittestlib.ResultPrinter here
                #  because we want to report it in color and to have it
                #  written into the log.
                msg = "SKIP: {}: {}".format(test_name.test_spec,
                                            test_name.reason)
                printer.overwrite_nl(msg)
        else:
            if progress:
                prefix = "collected {:d}: ".format(n+1)
                msg = test_name
                printer.overwrite_message(prefix, msg, ellipse_index=1)
            if previous_errors is not None and test_name in previous_errors:
                test_names.insert(0, test_name)
            else:
                test_names.append(test_name)
            n += 1
    if len(test_names) == 0:
        printer.overwrite("no test collected")
    else:
        printer.overwrite("collected {:d} {}test(s)".format(len(test_names),
                                                            test_kind_msg))
    return test_names

def complete_arg(arg: argparse.Action, completer: Any) -> argparse.Action:
    if ARGCOMPLETE_ENABLED:
        setattr(arg, "completer", completer)
    return arg

DEFAULT_WORKDIR: str = ".hunittest"
DEFAULT_PAGER: str = "less"

def get_workdir() -> str:
    return os.environ.get(envar.WORKDIR, DEFAULT_WORKDIR)

def get_log_filename() -> str:
    return os.path.join(get_workdir(), "log")

def get_error_filename() -> str:
    return os.path.join(get_workdir(), "error")

def get_status_filename(options: argparse.Namespace) -> str:
    """Build status filename based on the options."""
    m = hashlib.md5()
    m.update(" ".join(options.test_specs).encode())
    m.update(os.path.realpath(options.top_level_directory).encode())
    m.update(repr(options.filter_rules).encode())
    m.update(options.pattern.encode())
    return os.path.join(get_workdir(), "status", m.hexdigest(), "status.json")

EPILOGUE: str = \
"""
Exit code:
 0 - test suite was successful
 1 - test suite was not successful
 2 - an internal error happened.

Environment variables:
 PAGER - the pager to use (see --pager) (default: {default_pager})
 {envar_workdir} - directory where hunittest stores its stuff
                     (default: {default_workdir})
 {envar_summary} - when to show detailed summary ; "always" to always show it ;
                     "on_error" to show it only if there is some erroneous test.

Copyright (c) 2015, Nicolas Desprès
All rights reserved.
""".format(
    default_pager=DEFAULT_PAGER,
    envar_workdir=envar.WORKDIR,
    default_workdir=DEFAULT_WORKDIR,
    envar_summary=envar.SUMMARY,
)

def git_describe(cwd: str = ".") -> str:
    """Return the description of this repository.

    This function use git-describe(1) because the features is not available
    in pygit2 version 0.22.0.
    """
    # TODO(Nicolas Despres): Use pygit2 ASAP.
    cmd = ["git", "describe", "--always", "--dirty", "--match", "v*"]
    description = subprocess.check_output(cmd, cwd=cwd)
    return description.decode().strip()

def get_version() -> str:
    return git_describe(cwd=os.path.dirname(os.path.realpath(__file__)))

class PagerMode(AutoEnum):
    auto = ()
    never = ()

def spawn_pager(filename: str) -> NoReturn:
    pager = os.environ.get("PAGER", DEFAULT_PAGER)
    executable = shutil.which(pager)
    if executable is None:
        raise FileNotFoundError("pager executable not found: {}".format(pager))
    os.execvp(executable, [pager, filename])

def maybe_spawn_pager(
        options: argparse.Namespace, log_filename: str,
        isatty: bool = True) -> None:
    if options.quiet:
        return
    if options.pager is PagerMode.auto:
        if isatty:
            assert os.path.exists(log_filename)
            assert os.path.getsize(log_filename) > 0
            spawn_pager(log_filename)
    elif options.pager is PagerMode.never:
        pass
    else:
        raise ValueError("invalid pager option: {}".format(options.pager))

def is_pdb_on(options: argparse.Namespace) -> bool:
    return not options.quiet and options.njobs == 1 and options.pdb

def is_coverage_on(options: argparse.Namespace) -> bool:
    return COVERAGE_ENABLED and options.coverage

def write_error_test_specs(
        result: HTestResult | HTestResultServer) -> None:
    filename = get_error_filename()
    # We load the previous erroneous test specs, we add the new one
    # and remove the one that succeeded.
    error_test_specs = load_error_test_specs_from(filename)
    error_test_specs |= result.error_test_specs
    error_test_specs -= result.succeed_test_specs
    mkdir_p(os.path.dirname(filename))
    with open(filename, "w") as stream:
        for test_spec in sorted(error_test_specs):
            stream.write(test_spec)
            stream.write("\n")

def load_error_test_specs() -> set[str]:
    filename = get_error_filename()
    return load_error_test_specs_from(filename)

def load_error_test_specs_from(filename: str) -> set[str]:
    try:
        s: set[str] = set()
        with open(filename) as stream:
            for line in stream:
                s.add(line.strip())
        return s
    except FileNotFoundError:
        return set()

def get_default_spawn_method() -> str:
    # Collection imports project modules in the parent process. Forking that
    # process can duplicate initialized native runtimes and threads, which can
    # crash workers before they report a test outcome.
    return "spawn"

def build_cli() -> argparse.ArgumentParser:
    class RawDescriptionWithArgumentDefaultsHelpFormatter(
            argparse.ArgumentDefaultsHelpFormatter,
            argparse.RawDescriptionHelpFormatter,
    ):
        """Mix both formatter."""
    # TODO(Nicolas Despres): Generalize this for any enum class.
    class PagerModeAction(argparse.Action):
        def __init__(
                self, option_strings: Sequence[str], dest: str,
                nargs: int | str | None = None, **kwargs: Any) -> None:
            if nargs is not None:
                raise ValueError("'nargs' is not allowed.")
            if "choices" in kwargs:
                raise ValueError("'choices' is not allowed")
            kwargs["choices"] = [pm.name for pm in PagerMode]
            super(PagerModeAction, self).__init__(option_strings, dest,
                                                  **kwargs)
        def __call__(
                self, parser: argparse.ArgumentParser,
                namespace: argparse.Namespace, values: Any,
                option_string: str | None = None) -> None:
            assert isinstance(values, str)
            # Cannot raise AttributeError because we set 'choices' in the
            # first place.
            v = getattr(PagerMode, values)
            setattr(namespace, self.dest, v)
    def top_level_directory_param(param_str: str) -> str:
        top_level_directory = param_str
        for preproc in (os.path.expanduser,
                        os.path.expandvars,
                        os.path.abspath,
                        os.path.realpath):
            top_level_directory = preproc(top_level_directory)
        if not os.path.isdir(top_level_directory):
            raise argparse.ArgumentTypeError("must be a directory: '{}'"
                                             .format(param_str))
        assert os.path.isabs(top_level_directory)
        return top_level_directory
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=dedent(EPILOGUE),
        formatter_class=RawDescriptionWithArgumentDefaultsHelpFormatter)
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="Disable smart terminal output.")
    parser.add_argument(
        "--tty",
        action="store_true",
        help="Always consider output stream as a tty.")
    parser.add_argument(
        "-p", "--pattern",
        action="store",
        default=r"test*.py",
        help="Only module name matching this pattern gets collected")
    parser.add_argument(
        "-e", "--exclude",
        metavar="GLOB_PATTERN",
        action=FilterAction,
        filter_rule_operator=RuleOperator.exclude,
        pattern_type=PatternType.glob,
        help="Add an exclude glob pattern filter rule.")
    parser.add_argument(
        "-i", "--include",
        metavar="GLOB_PATTERN",
        action=FilterAction,
        filter_rule_operator=RuleOperator.include,
        pattern_type=PatternType.glob,
        help="Add an include glob pattern filter rule.")
    parser.add_argument(
        "--re",
        metavar="REGEX_PATTERN",
        action=FilterAction,
        filter_rule_operator=RuleOperator.exclude,
        pattern_type=PatternType.regex,
        help="Add an exclude regex pattern filter rule.")
    parser.add_argument(
        "--ri",
        metavar="REGEX_PATTERN",
        action=FilterAction,
        filter_rule_operator=RuleOperator.include,
        pattern_type=PatternType.regex,
        help="Add an include regex pattern filter rule.")
    parser.add_argument(
        "-c", "--collect-only",
        action="store_true",
        help="Only collect test (do not run anything).")
    parser.add_argument(
        "-f", "--failfast",
        action="store_true",
        help="Stop on first failure")
    parser.add_argument(
        "-q", "--quiet",
        action="store_true",
        help="Print nothing. Exit status is the outcome. (disable --pdb)")
    parser.add_argument(
        "-t", "--top-level-directory",
        type=top_level_directory_param,
        action="store",
        default=os.getcwd(),
        help="Top level directory of project")
    parser.add_argument(
        "-j", "--jobs",
        type=int,
        dest="njobs",
        action="store",
        default=0,
        help="Maximum number of tests run concurrently. "
        "(1: means mono-threaded, 0 means guess from CPU count ({cpu_count} on this machine)"
         .format(cpu_count=multiprocessing.cpu_count()))
    parser.add_argument(
        "--spawn-method",
        action="store",
        choices=("fork", "spawn"),
        default=get_default_spawn_method(),
        help="Method to spawn new processes. "
        "fork is faster but spawn is more robust."
    )
    # TODO(Nicolas Despres): Introduce a ColorMode enumeration
    parser.add_argument(
        "-C", "--color",
        action="store",
        choices=("auto", "always", "never"),
        default="auto",
        help="Whether to use color.")
    # TODO(Nicolas Despres): Find a better name for this option.
    parser.add_argument(
        "--strip-unittest-traceback",
        action="store_true",
        default=False,
        help="Strip unittest part of exception traceback.")
    parser.add_argument(
        "--no-progress",
        action="store_true",
        default=False,
        help="Do not show progress while running test.")
    add_coverage_cmdline_arguments(parser)
    parser.add_argument(
        "--pager",
        action=PagerModeAction,
        default=PagerMode.auto,
        help="Whether to spawn a pager showing the errors/failures log.")
    parser.add_argument(
        "--raise-exception",
        action="store_true",
        default=False,
        help="Raise the exception so that debugger can catch it "
        "(implies --failfast and --jobs 1)")
    parser.add_argument(
        "--pdb",
        action="store_true",
        default=False,
        help="Popup pdb when error/failure happens "
        "(implies --failfast and --jobs 1)")
    parser.add_argument(
        "--no-returncode",
        action="store_true",
        default=False,
        help="Always returns 0 to prevent raising SystemExit caught by debuggers")
    parser.add_argument(
        "--version",
        action="store_true",
        help="Print version information and exit")
    arg = parser.add_argument(
        "test_specs",
        action="store",
        nargs='*',
        default=None,
        help="Test package/module/TestCase/test_method.")
    complete_arg(arg, test_spec_completer)
    return parser

def main(argv: Sequence[str]) -> int:
    cli = build_cli()
    if ARGCOMPLETE_ENABLED:
        # It is tempting to set a validator that always return True so that
        # we could return the list of sub-modules without their full path
        # but unfortunately it does not work.
        _argcomplete.autocomplete(cli)
    options = cli.parse_args(argv[1:])
    rc = _do_main(options)
    return 0 if options.no_returncode else rc

def _do_main(options: argparse.Namespace) -> int:
    if options.version:
        print(get_version())
        return 0
    if options.pdb or options.raise_exception:
        options.njobs = 1
    top_level_directory = setup_top_level_directory(options.top_level_directory)
    filter_rules = options.filter_rules
    if filter_rules is None:
        filter_rules = FilterRules()
    failfast = options.failfast or options.pdb or options.raise_exception
    log_filename = get_log_filename()
    status_db = StatusDB(get_status_filename(options))
    result = None
    if options.njobs == 1 or options.collect_only:
        worker_pool_context = nullcontext()
    else:
        multiprocessing.set_start_method(options.spawn_method)
        worker_pool_context = ParallelTestPool(options.njobs)
    with LinePrinter(quiet=options.quiet,
                     color_mode=options.color,
                     isatty=True if options.tty else None,
                     verbose=options.verbose) as printer, \
         ResultPrinter(
             printer,
             top_level_directory,
             options.pattern,
             log_filename=log_filename,
             strip_unittest_traceback=options.strip_unittest_traceback,
             show_progress=not options.no_progress) as result_printer, \
         worker_pool_context as worker_pool:
        # Collect only top level test specs (i.e. packages and modules, not test
        # classes and methods), because we have to tell the coverage package to
        # omit them. The omition could be done only when the reporting is
        # performed but the coveralls utility (who does its own reporting) won't
        # take it into account.
        if is_coverage_on(options):
            top_level_test_specs = reported_collect(
                printer,
                options.test_specs,
                options.pattern,
                filter_rules,
                top_level_directory,
                progress=not options.no_progress,
                top_level_only=True)
        else:
            top_level_test_specs = options.test_specs
        cov_args: dict[str, Any] = dict(
            top_level_dir=top_level_directory,
            reporters=options.coverage,
            top_level_test_specs=top_level_test_specs,
        )
        cov = CoverageInstrument(**cov_args)
        cov.erase()
        test_names: list[str] = []
        try:
            with cov:
                test_names = reported_collect(printer, options.test_specs,
                                              options.pattern, filter_rules,
                                              top_level_directory,
                                              progress=not options.no_progress)
            if options.collect_only or len(test_names) == 0:
                printer.new_line()
                return 0
            result_options: dict[str, Any] = dict(
                result_printer=result_printer,
                total_tests=len(test_names),
                failfast=failfast,
                raise_exception=options.raise_exception,
                status_db=status_db,
            )
            with protect_cwd():
                if options.njobs == 1:
                    result = HTestResult(**result_options)
                    run_monoproc_tests(test_names, result, cov)
                    nprocessors = None
                else:
                    worker_kwargs = dict(
                        failfast=failfast
                    )
                    result = HTestResultServer(**result_options)
                    nprocessors = run_parallel_tests(
                        test_names, result,
                        njobs=options.njobs,
                        cov_args=cov_args,
                        worker_kwargs=worker_kwargs,
                        pool=worker_pool)
            result.print_summary(nprocessors)
            printer.new_line()
        except Exception as e:
            if options.raise_exception:
                # If we raise the exception, it will be caught by the debugger.
                # We do not want to print the traceback here.
                raise e
            else:
                printer.write_exception()
                return 2
        finally:
            cov.combine()
            if not options.collect_only:
                cov.report()
            if result is not None:
                write_error_test_specs(result)
    assert result is not None
    if result.wasSuccessful():
        return 0
    else:
        if is_pdb_on(options):
            if result.last_traceback is not None:
                printer.write_nl(">>> Entering pdb")
                # TODO(Nicolas Despres): Do not know how to properly skip
                #  the test runner traceback levels and to go up to the
                #  unit test case frame.
                #  See: http://pydoc.net/Python/django-pdb/0.4.1/django_pdb.testrunners/
                import pdb
                pdb.post_mortem(result.last_traceback)
        else:
            maybe_spawn_pager(options, log_filename,
                              False if options.tty else printer.isatty)
            # maybe_spawn_pager may never return if the pager has been
            # spawned. Otherwise we return 1.
        return 1

def sys_main() -> None:
    rc = main(sys.argv)
    if rc != 0:
        sys.exit(rc)

if __name__ == "__main__":
    sys_main()
