"""Unit tests for offline-tests policy scanning in swegen.tools.policy."""

from __future__ import annotations

import pytest

from swegen.tools.policy import scan_test_script


@pytest.mark.parametrize(
    "line,expected_label",
    [
        ("curl -s http://localhost:9000/", "curl (network fetch)"),
        ("if curl -s http://localhost:9000/ > /dev/null 2>&1; then", "curl (network fetch)"),
        (
            "timeout 60 bash -c 'until curl -s http://localhost:9000 > /dev/null; do sleep 1; done'",
            "curl (network fetch)",
        ),
        ('bash -c "curl -s http://localhost:9000/"', "curl (network fetch)"),
        ("`curl -s http://localhost:9000/`", "curl (network fetch)"),
        (r"\curl -s http://localhost:9000/", "curl (network fetch)"),
        ('"curl" https://example.com', "curl (network fetch)"),
        ("curl>out.txt https://example.com", "curl (network fetch)"),
        ("/usr/local/bin/curl https://example.com", "curl (network fetch)"),
        ("./curl https://example.com", "curl (network fetch)"),
        ("wget -q https://example.com/archive.tar.gz", "wget (network fetch)"),
        ("wget>out.txt https://example.com/a.tgz", "wget (network fetch)"),
        ("/usr/local/bin/wget https://example.com/a.tgz", "wget (network fetch)"),
        ("gradle dependencies", "gradle dependency resolution"),
        ('gradle "dependencies"', "gradle dependency resolution"),
        ("gradle ':core:dependencies'", "gradle dependency resolution"),
        ("bash -c 'gradle dependencies'", "gradle dependency resolution"),
        ("$(gradle dependencies)", "gradle dependency resolution"),
        ("gradle>out.txt dependencies", "gradle dependency resolution"),
        ("../gradlew --refresh-dependencies test", "gradle dependency resolution"),
        ("/usr/bin/gradle :core:dependencies", "gradle dependency resolution"),
    ],
)
def test_flags_real_network_commands(line: str, expected_label: str) -> None:
    violations = scan_test_script(f"#!/bin/bash\n{line}\n")
    assert len(violations) == 1
    assert violations[0].label == expected_label


@pytest.mark.parametrize(
    "line",
    [
        'mkdir -p "okcurl/src/test/java/okhttp3/curl"',
        'cp "/tests/okcurl/src/test/java/okhttp3/curl/RunMain.kt" "okcurl/src/test/java/okhttp3/curl/RunMain.kt"',
        'mkdir -p "subprojects/core/src/test/groovy/org/gradle/api/internal/artifacts/dependencies"',
        "sed -i 's|foo:4.3.1|foo:5.1.2|g' gradle/dependencies.gradle",
        './gradlew :dependency-management:test --tests "org.gradle.api.internal.artifacts.dependencies.Test"',
    ],
)
def test_ignores_file_paths_and_class_names(line: str) -> None:
    assert scan_test_script(f"#!/bin/bash\n{line}\n") == []
