"""Offline native diagnostic fixtures; never invokes a provider or account."""

import pytest

from dream.core.backends import antigravity_adapter as native


@pytest.mark.parametrize("diagnostic,category", [
    ("Invalid model selection: --effort is not supported for this model", "unsupported_effort"),
    ("error: unknown option '--effort'", "unsupported_effort"),
    ("Invalid model selection: unknown-model", "unsupported_model"),
    ("Model not found: private-model", "unsupported_model"),
    ("Authentication required; please sign in", "auth_required"),
    ("You are not logged in", "auth_required"),
    ("RESOURCE_EXHAUSTED: quota exceeded", "quota_or_access"),
    ("You do not have access to this model", "quota_or_access"),
    ("Tool execution blocked: approval required", "native_permission"),
    ("Operation not permitted", "native_permission"),
])
def test_known_diagnostics_have_fixed_actionable_categories(diagnostic, category):
    result = native.classify_diagnostic(diagnostic)
    assert result["error_category"] == category
    assert result["error"].startswith("Antigravity ")
    assert len(result["error"]) < 300


def test_terminal_configuration_error_supersedes_earlier_auth_warning():
    result = native.classify_diagnostic(
        b"error getting token source: You are not logged into Antigravity.\n"
        b"FetchConfig: 403 insufficient authentication scopes; using fallback\n"
        b'Print mode: invalid model selection (--model "gemini-3.1-pro-high" --effort "high"): '
        b'--effort is not supported for model "gemini-3.1-pro-high".\n')
    assert result["error_category"] == "unsupported_effort"
    assert "sign in" not in result["error"].lower()


def test_latest_known_failure_wins_over_earlier_diagnostic():
    result = native.classify_diagnostic(
        "Invalid model selection\nRetrying with another model\nAuthentication required")
    assert result["error_category"] == "auth_required"


@pytest.mark.parametrize("sensitive", ["synthetic@example.invalid", "Bearer SYNTHETIC_TOKEN", "/private/example/account.json"])
def test_classifier_never_copies_native_diagnostic_values(sensitive):
    plain = native.classify_diagnostic("Authentication required")
    decorated = native.classify_diagnostic("Authentication required: " + sensitive)
    assert decorated == plain
    assert sensitive not in str(decorated)


@pytest.mark.parametrize("value", [None, 123, {}, [], b"", "An unknown native problem", "Authentication refreshed successfully"])
def test_unknown_or_malformed_input_has_no_diagnosis(value):
    assert native.classify_diagnostic(value) is None


def test_input_tail_is_bounded_and_invalid_utf8_is_safe():
    assert native.classify_diagnostic(b"Authentication required\n" + b"x" * 100_000) is None
    result = native.classify_diagnostic(b"x" * 100_000 + b"\n\xffInvalid model selection")
    assert result["error_category"] == "unsupported_model"


def test_native_result_error_is_classified_without_private_response_leak():
    events = native.AntigravityAdapter().translate({"event": "result", "result": {
        "status": "ERROR", "response": "Bearer SYNTHETIC_TOKEN /private/example/account.json",
        "error": {"code": "INVALID_ARGUMENT", "message": "--effort is not supported for this model"},
    }}, {})
    assert [event.kind for event in events] == ["result"]
    assert events[-1].data["is_error"] is True
    assert events[-1].data["error_category"] == "unsupported_effort"
    assert "SYNTHETIC_TOKEN" not in str(events[-1].data)
    assert "/private/" not in str(events[-1].data)


def test_success_response_is_not_interpreted_as_error_evidence():
    payload = {"status": "SUCCESS", "response": "Explain authentication required errors"}
    assert native.classify_diagnostic(payload=payload) is None
    events = native.AntigravityAdapter().translate({"event": "result", "result": payload}, {})
    assert events[-1].data["is_error"] is False
    assert events[0].data == payload["response"]


def test_denied_actions_remain_authoritative_even_with_other_error():
    events = native.AntigravityAdapter().translate({"event": "result", "result": {
        "status": "SUCCESS", "denied_actions": [{"tool": "write_file"}],
        "error": "Authentication required",
    }}, {})
    assert events[-1].data["is_error"] is True
    assert events[-1].data["error_category"] == "native_permission"


def test_unknown_result_error_remains_failed_and_generic():
    events = native.AntigravityAdapter().translate({"event": "result", "result": {
        "status": "ERROR", "error": {"message": "synthetic@example.invalid unknown problem"},
    }}, {})
    assert events[-1].data["is_error"] is True
    assert "error_category" not in events[-1].data
    assert "synthetic@example.invalid" not in events[-1].data["error"]


def test_malformed_and_cyclic_payload_do_not_crash_classifier():
    payload = {"status": "ERROR"}
    payload["error"] = payload
    assert native.classify_diagnostic(payload=payload) is None
    assert native.classify_diagnostic(payload=["Authentication required"]) is None


def test_terminal_error_precedes_transient_stderr_auth_warning():
    result = native.classify_diagnostic("Authentication required", payload={
        "status": "ERROR", "error": {"message": "Invalid model selection"}})
    assert result["error_category"] == "unsupported_model"


def test_latest_line_in_native_result_error_precedes_earlier_warning():
    result = native.classify_diagnostic(payload={"status": "ERROR", "error":
        "Authentication required\n--effort is not supported for this model"})
    assert result["error_category"] == "unsupported_effort"


@pytest.mark.parametrize("code,category", [
    ("MODEL_NOT_FOUND", "unsupported_model"),
    ("UNSUPPORTED_EFFORT", "unsupported_effort"),
    ("AUTHENTICATION_REQUIRED", "auth_required"),
    ("RESOURCE_EXHAUSTED", "quota_or_access"),
    ("PERMISSION_DENIED", "native_permission"),
])
def test_native_error_codes_are_bounded_diagnostic_evidence(code, category):
    result = native.classify_diagnostic(payload={"status": "ERROR", "error": {"code": code}})
    assert result["error_category"] == category


def test_only_error_fields_are_inspected_and_response_only_failure_is_safe():
    assert native.classify_diagnostic(payload={"status": "ERROR", "usage": {
        "message": "Authentication required"}}) is None
    events = native.AntigravityAdapter().translate({"event": "result", "result": {
        "status": "ERROR", "response": "Authentication required: synthetic@example.invalid"}}, {})
    assert [event.kind for event in events] == ["result"]
    assert events[-1].data["error_category"] == "auth_required"
    assert "synthetic@example.invalid" not in str(events[-1].data)
