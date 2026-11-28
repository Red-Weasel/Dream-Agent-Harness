"""CouncilAPI: fixed /api/control answers that other browser tests use as their stand-in for a session
(test_account_pills_ui, test_frontier_switches_ui, test_session_navigation_ui, test_dream_ui_gallery).

The Council dialog's own tests lived in this file; they went with the dialog's files (DREAM-740). Sign-in requests are
answered from a fixed receipt and kept in `login_calls`, so `calls` stays the other operations a test counts.
"""
from __future__ import annotations

import copy

MODEL_IDS = ["main-model", "review-model", "new-main", "review-local", "draft-main", "retained-draft", "reviewer-model", "separate-main-model", "replacement-model", "gpt-6-astra"]



STATUS = {
    "config": {"orchestrator": "openai", "advisors": ["claude"],
               "advisor_models": {"claude": "review-model"}, "max_concurrency": 2,
               "timeout_seconds": 120, "legal_review": False,
               "orchestrator_effort": None, "advisor_efforts": {}},
    "model": "main-model", "busy": False, "main_available": True, "warning": "",
    "choices": [{"key": "openai", "label": "Local HTTP", "available": True, "note": "Existing endpoint", "efforts": [], "effort_note": "Effort levels not reported"},
                {"key": "claude", "label": "Claude", "available": True, "note": "CLI installed", "efforts": ["low", "medium", "high", "xhigh", "max"], "effort_note": "Provider effort"},
                {"key": "codex", "label": "Codex", "available": True, "note": "CLI installed", "efforts": ["low", "medium", "high", "xhigh"], "effort_note": "Provider effort"},
                {"key": "gemini", "label": "Gemini", "available": False, "note": "CLI unavailable", "efforts": [], "effort_note": "Effort unavailable"}],
}

for choice in STATUS["choices"]:
    choice["models"] = [{"id": value, "label": "Astra" if value == "gpt-6-astra" else value} for value in MODEL_IDS]


# What a session outside the desktop window answers to provider_login_status: synthetic, no provider or account data.
LOGIN_STATUS = {"desktop": False, "targets": [], "request": None, "open": None, "sign_in_checked": False}
LOGIN_ACTIONS = ("provider_login", "provider_login_status", "provider_login_ack")


class CouncilAPI:
    def __init__(self):
        self.status = copy.deepcopy(STATUS)
        self.calls = []
        self.login_calls = []     # the dialog's independent sign-in requests; never counted as Council operations
        self.headers = []
        self.fail = {}
        self.pause = {}
        self.disconnect = set()
        self.interrupted = True
        self.results = [{"advisor": "claude", "label": "Claude", "model": "review-model",
                         "answer": '<img src=x onerror="window.pwned=true">\nUse evidence.'},
                        {"advisor": "codex", "label": "Codex", "model": "", "error": "Advisor timed out", "answer": ""}]

    async def route(self, route):
        payload = route.request.post_data_json
        action = payload["action"]
        if action == "permission_mode_status":
            await route.fulfill(json={"ok": True, "result": {"mode": "auto", "modes": ["ask", "accept", "auto", "plan"], "labels": {"auto": "Auto"}}})
            return
        if action in LOGIN_ACTIONS:
            self.login_calls.append(payload)
            if action == "provider_login_status":
                await route.fulfill(json={"ok": True, "result": copy.deepcopy(LOGIN_STATUS)})
            else:                 # these tests never ask for a sign-in window; one that did would be refused, not faked
                await route.fulfill(status=400, json={"error": "Sign-in is not part of this fixture."})
            return
        self.calls.append(payload)
        self.headers.append(route.request.headers)
        if action in self.disconnect:
            await route.abort("failed")
            return
        if action in self.pause:
            await self.pause[action].wait()
        if action in self.fail:
            status, error = self.fail[action]
            await route.fulfill(status=status, json={"ok": False, "error": error})
            return
        if action == "council_configure":
            self.status.update(config=payload["config"], model=payload["model"])
        if action == "interrupt":
            if self.interrupted:
                self.status["busy"] = False
            await route.fulfill(json={"ok": True, "result": {"interrupted": self.interrupted}})
            return
        result = ({"results": self.results} if action == "council_ask" else
                  {"completed": [payload.get("advisor", "claude")], "main_restored": True} if action == "council_work" else self.status)
        await route.fulfill(json={"ok": True, "result": result})


