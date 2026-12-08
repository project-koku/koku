#!/usr/bin/env python3
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
"""Run focused Azure source-status retry tests and manual mutation checks."""
import hashlib
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
KOKU_ROOT = REPO_ROOT / "koku"
SOURCE_PATH = KOKU_ROOT / "providers" / "azure" / "provider.py"
TEST_NAMES = (
    "test_cost_usage_source_retries_transient_cost_management_error",
    "test_cost_usage_source_exhausted_retry_raises_validation_error",
    "test_cost_usage_source_does_not_retry_non_retryable_error",
    "test_cost_usage_source_reachable_without_cost_export",
    "test_cost_usage_source_reachable_no_auth_cost_export",
)
MUTANTS = (
    (
        "retry limit removed",
        "_AZURE_STATUS_MAX_RETRIES = 3",
        "_AZURE_STATUS_MAX_RETRIES = 0",
        TEST_NAMES[0],
    ),
    (
        "jitter removed",
        "random.uniform(0, 1)",
        "0",
        TEST_NAMES[0],
    ),
    (
        "backoff sleep removed",
        "time.sleep(delay)",
        "pass  # mutation control",
        TEST_NAMES[0],
    ),
    (
        "retry catches unrelated exceptions",
        "except ReportDownloaderRetryableError:",
        "except Exception:",
        TEST_NAMES[2],
    ),
    (
        "export response discarded",
        "return azure_service.describe_cost_management_exports()",
        "return []",
        TEST_NAMES[0],
    ),
)


def _source_digest() -> str:
    return hashlib.sha256(SOURCE_PATH.read_bytes()).hexdigest()


def _clear_bytecode() -> None:
    cache_dir = SOURCE_PATH.parent / "__pycache__"
    if cache_dir.exists():
        for bytecode in cache_dir.glob("provider.*.pyc"):
            bytecode.unlink()


def _run_focused_tests() -> int:
    sys.path.insert(0, str(KOKU_ROOT))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "koku.settings")

    with tempfile.TemporaryDirectory(prefix="azure-status-retry-metrics-") as metrics_dir:
        os.environ["PROMETHEUS_MULTIPROC_DIR"] = metrics_dir

        import django

        django.setup()

        from providers.test.azure.test_provider import AzureProviderTestCase

        print("FOCUSED_TESTS_STARTED", flush=True)
        print(f"SOURCE_SHA256={_source_digest()}", flush=True)

        for name in TEST_NAMES:
            case = AzureProviderTestCase(name)
            case.setUp()
            try:
                getattr(case, name)()
            except Exception as error:
                print(f"TEST_FAILURE={name}: {type(error).__name__}: {error}", flush=True)
                return 1
            finally:
                case.tearDown()
            print(f"TEST_PASS={name}", flush=True)

        print("FOCUSED_TESTS_PASSED", flush=True)
        return 0


def _run_child(expected_digest: str, expected_failure: str | None = None) -> None:
    _clear_bytecode()
    environment = os.environ.copy()
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    command = [sys.executable, str(Path(__file__).resolve()), "--run-focused-tests"]
    result = subprocess.run(
        command,
        cwd=REPO_ROOT,
        env=environment,
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    print(result.stdout, end="")

    if "FOCUSED_TESTS_STARTED" not in result.stdout:
        raise RuntimeError("Focused test subprocess failed before starting the tests")
    if f"SOURCE_SHA256={expected_digest}" not in result.stdout:
        raise RuntimeError("Focused test subprocess did not load the expected source state")

    if expected_failure is None:
        if result.returncode != 0 or "FOCUSED_TESTS_PASSED" not in result.stdout:
            raise RuntimeError("Focused tests did not pass against the unmodified source")
        return

    failure_marker = f"TEST_FAILURE={expected_failure}:"
    if result.returncode == 0 or failure_marker not in result.stdout:
        raise RuntimeError(f"Mutation survived or failed outside its expected test: {expected_failure}")
    print(f"MUTANT_KILLED={expected_failure}")


def _run_mutations() -> int:
    original = SOURCE_PATH.read_text()
    try:
        original_digest = _source_digest()
        _run_child(original_digest)

        for name, needle, replacement, expected_failure in MUTANTS:
            if original.count(needle) != 1:
                raise RuntimeError(f"Expected exactly one occurrence for mutant '{name}'")

            mutated = original.replace(needle, replacement, 1)
            SOURCE_PATH.write_text(mutated)
            os.utime(SOURCE_PATH, None)
            print(f"MUTANT={name}")
            _run_child(hashlib.sha256(mutated.encode()).hexdigest(), expected_failure)

        print(f"MANUAL_MUTATION={len(MUTANTS)}/{len(MUTANTS)} killed")
    finally:
        SOURCE_PATH.write_text(original)
        os.utime(SOURCE_PATH, None)
        _clear_bytecode()

    _run_child(_source_digest())
    print("SOURCE_RESTORED_AND_TESTS_PASS")
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--run-focused-tests"]:
        sys.exit(_run_focused_tests())
    if sys.argv[1:]:
        raise SystemExit(f"Usage: {Path(sys.argv[0]).name} [--run-focused-tests]")
    sys.exit(_run_mutations())
