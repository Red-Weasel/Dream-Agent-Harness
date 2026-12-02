"""Editable Settings projection and shared validated setting writers.

DREAM-340 keeps Settings to controls the owner can change here. Role assignment,
provider access, runtime profile controls and Lucid response style have their own
views. Hidden values remain in core/settings and existing save APIs; this module
never deletes a setting merely because its row moved. ``relocated`` carries the
Nested agent-limit row for its existing editor, including an environment lock.
Engine inspection helpers remain for callers, but Settings does not read that
service. Secrets remain masked before values leave this module.
"""
from __future__ import annotations

import importlib
import json
import math
import os
import re
import time
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from ..core import profiles, settings
from ..core.profiles import (MAX_OVERRIDE_NUMBER, PROFILE_ENVS, _FLOAT_OVERRIDES, settings_path,
                             shown_path)
from ..core.providers import PROVIDERS
from ..environment import NUMERIC_SETTINGS

# A name part (e.g. "api_key", "client_secret", "token") whose value is never shown; "max_tokens" is not one.
_SECRET = re.compile(r"(?:^|[_-])(?:api[_-]?key|key|token|secret|password|passwd|credentials?|auth|authorization|"
                     r"bearer|cookie)$", re.I)
_ASCII_NUMBER = re.compile(r"[0-9][0-9_,]*\Z")
_FILE_ENTRY = re.compile(r"\b(?:roles|output|behaviour|nested|overrides|models|profile|blender|studio|version)"
                         r"(?:\.[A-Za-z0-9_-]+)*")
_HIDDEN = "hidden"

# (id, title, intro). Rows land in the first section whose rule claims them; the rest go to "Other numbers".
SECTIONS = (
    ("output", "Output & reasoning", "How long one answer may be and how many steps a turn may take."),
    ("profile", "Profile & limits",
     "Limits for tools, request duration and background work. New chat defaults are below."),
    ("context", "Context management",
     "What the main agent and its sub-agents do when their context window fills, and when. The warning comes a few "
     "points before the trigger so the agent can finish its step and save what it learned."),
    ("vitals", "Vitals", "What the local engine reports about itself while it works."),
    ("memory", "Memory", "How Dream checks its work and files what it learns."),
    ("privacy", "Privacy", "What may leave this machine, and how Studio is reached."),
    ("other", "Other numbers",
     "Tuning values Dream reads when it starts: saved here, or set by their DREAM_* variable (a set variable "
     "wins)."),
)

# key -> (label, one-line explanation[, text for an empty value])
_CATALOG: dict[str, tuple[str, ...]] = {
    "roles.main": ("Main model", "The model this session talks to. Every job below set to \"same as main\" uses "
                   "it. /model changes it in the running session."),
    "roles.subagents.default": ("Sub-agents (default)", "The model for delegated work (researcher, coder, "
                                "explorer, ...) unless a sub-agent type has its own row."),
    "roles.verifier": ("Verifier", "The model that checks finished work before Dream reports it done."),
    "roles.filer": ("Filer", "The model that files what a session learned into memory."),
    "roles.critic": ("Critic", "The program /critique asks to judge a render against its reference: Claude, "
                     "Codex, Gemini or Grok, with an optional model. Unset, the first one installed is asked."),
    "roles.evaluator": ("Loop evaluator", "The provider and model that grade an autonomous run's result and draft "
                        "optimized prompts. For the run's grade, DREAM_EVALUATOR_PROVIDER and DREAM_EVALUATOR_MODEL "
                        "come first; the prompt optimizer reads this row only. Goal grading requires an enforced "
                        "tool-free HTTP or Anthropic adapter; native subscription CLI adapters are not supported."),
    "roles.reviewer": ("Code reviewer (/review)", "The provider and model /review hands a diff to. Unset, the "
                       "session's own model reviews it."),
    "behaviour.single_slot_verifier": ("Verifier on a one-conversation engine", "On an engine that caches one "
                                       "conversation, skip the separate check or run it inside the main "
                                       "conversation (continue)."),
    "permissions.mode": ("Permission mode (this session)", "ask, accept-edits, auto or plan. Change it with "
                         "Shift+Tab in the terminal or the mode control in Studio; start with --mode to choose "
                         "another."),
    "blender.binary": ("Blender program", "The Blender executable Dream runs for 3D work. Read when Dream loads "
                       "its Blender support."),
    "output.max_tokens": ("Max output tokens", "The most tokens one answer may use. The context window still "
                          "bounds it."),
    "output.ceiling": ("Output a turn may use now", "What the next answer in this running Dream may use: the "
                       "smallest of the limit it started with (or /maxtokens), the profile's output reserve, a "
                       "model preset and the performance mode."),
    "numeric.tool_budget": ("Tool calls per prompt", "How many tool calls one prompt may make, with every "
                            "provider except the Claude SDK. /toolcalls changes it for a session.", "Unlimited"),
    "numeric.subagent_rounds": ("Sub-agent steps", "How many tool rounds a delegated sub-agent may run before it "
                                "must wrap up."),
    "numeric.max_tool_rounds": ("Model rounds per turn", "Optional round limit, separate from tool calls. "
                                "One model request may call several tools; local read-only rounds count half. "
                                "Unlimited by default; "
                                "0 or an empty field removes the limit.", "Unlimited"),
    "numeric.frequency_penalty": ("Frequency penalty", "Sent with requests to API providers (OpenAI, xAI) to "
                                  "discourage the model from repeating the same tokens. 0 turns it off. Local models "
                                  "(MachX) use the value on their load screen instead."),
    "numeric.presence_penalty": ("Presence penalty", "Sent with requests to API providers to discourage the model "
                                 "from reusing any token it has used. 0 turns it off. Local models use their load "
                                 "screen's value."),
    "numeric.repetition_penalty": ("Repetition penalty", "Sent with requests to API providers to discourage loops "
                                   "in the model's output. 1.0 turns it off. Local models use their load screen's "
                                   "repeat penalty."),
    "behaviour.response_style": ("Response style", "How Dream words its replies. Default is Dream's own voice; "
                                 "the others add one short style block to the start of each session."),
    "behaviour.context_overflow": ("Main agent: when the context fills", "compact = cut old history into working "
                                   "notes; handoff = rewrite as one Handoff and keep going. Old Stop settings now "
                                   "compact and continue."),
    "behaviour.context_self_edit": ("Ctx Rewrite: on for new conversations", "Rewrite working context with local "
                                    "or shared-sign-in agents. The start screen's Ctx Rewrite box starts from this "
                                    "switch; what you choose there, or beside Chat’s context count, decides that "
                                    "conversation. Bots have a separate preference. Reviews use model requests."),
    "behaviour.context_manager": ("Ctx Rewrite: manager", "Main model reviews its own context; Companion uses "
                                  "a separate request without changing your chat agent or authentication."),
    "behaviour.context_schedule": ("Ctx Rewrite: schedule", "Manual waits for Review now. Every turn reviews "
                                   "after a completed user turn; Every model step reviews between model requests. At threshold uses the token count below. Auto uses "
                                   "context growth and window pressure. Off is controlled by the enable switch."),
    "behaviour.context_rewrite_tokens": ("Ctx Rewrite: token threshold", "Estimated tokens that trigger an "
                                         "At threshold review; 64,000 by default. This is not the model window."),
    "behaviour.context_rewrite_at": ("Ctx Rewrite: Auto pressure point (%)", "Auto considers window pressure at this percentage, "
                                     "and can review earlier after enough context growth. Overflow handling is separate."),
    "behaviour.context_target": ("Ctx Rewrite: target (%)", "Desired window percentage after a rewrite; "
                                 "protected instructions remain. Must be below the Auto review percentage."),
    "behaviour.context_companion_model": ("Ctx Rewrite: companion model", "Optional model from this same "
                                          "provider and account. Same as conversation model uses the chat model. "
                                          "No model is loaded or provider changed by this setting."),
    "behaviour.subagent_overflow": ("Sub-agents: when the context fills", "compact = cut old history; handoff = "
                                    "continue in a fresh context from a progress report; return = stop and report what "
                                    "it has to the main agent."),
    "behaviour.context_trigger": ("Context trigger (%)", "How full the context window gets (percent) before the "
                                  "choice above happens, for the main agent and sub-agents."),
    "behaviour.context_warning": ("Warning before the trigger (points)", "How many percentage points before the "
                                  "trigger the agent is told to finish its step and save what it learned. 0 = no "
                                  "warning."),
    "behaviour.vitals": ("Engine vital signs", "Ask the local engine (MachX) for vital signs such as speed and "
                         "memory with every answer."),
    "behaviour.auto_verify": ("Check work automatically", "After a task, run the verifier before reporting it "
                              "done."),
    "overrides.auto_filer": ("File memories automatically", "At the end of a session, file what was learned into "
                             "memory (DREAM_AUTO_FILE can override it)."),
    "numeric.memory_file_max": ("Memory file size note", "Characters after which a memory file carries a note "
                                "to consolidate it."),
    "numeric.rerank_candidates": ("Reranked memory candidates", "How many memory search hits the optional "
                                  "reranker re-orders."),
    "numeric.salience_halflife": ("Memory fade (days)", "Days after which an unused memory counts half as much "
                                  "when Dream wakes up."),
    "numeric.ann_threshold": ("Fast search above", "Number of stored vectors above which memory search switches "
                              "to approximate search."),
    "numeric.chunk_threshold": ("Split memories longer than", "Characters above which a memory is split so a "
                                "passage can be found."),
    "numeric.chunk_size": ("Memory piece size", "Characters per piece when a long memory is split."),
    "numeric.merge_threshold": ("Merge duplicates above", "Similarity above which consolidation merges two "
                                "memories."),
    "numeric.reconcile_threshold": ("Ask about near-duplicates above", "Similarity above which consolidation asks "
                                    "the model whether two memories should be merged."),
    "numeric.reconcile_max_clusters": ("Near-duplicate groups per pass", "How many groups of similar memories one "
                                       "consolidation pass asks about."),
    "numeric.reconcile_excerpt": ("Excerpt shown per memory", "Characters of each memory shown when the model is "
                                  "asked about near-duplicates."),
    "numeric.link_reserve": ("Linked memories kept in results", "Result slots reserved for memories linked to "
                             "a hit."),
    "numeric.autolink_threshold": ("Link memories above", "Similarity above which a new memory is linked to an "
                                   "existing one."),
    "numeric.autolink_k": ("Links per new memory", "How many existing memories a new one may link to."),
    "overrides.vision": ("Image input", "Whether the model is sent images. Automatic uses the provider's default.",
                         "Automatic"),
    "overrides.vision_helper": ("Image describer", "A cloud provider that describes images for a model that "
                                "cannot see them. When set, images leave this machine.", "Off"),
    "numeric.gui_port": ("Studio port", "The port Studio listens on (0 picks a free one). Studio always listens "
                         "on this machine only (loopback); that is not configurable.", "Any free port"),
    "profile": ("Runtime profile", "Lean, Balanced or Frontier chooses instruction detail and output allowance. Automatic picks one for the "
                "provider."),
    "overrides.context_limit": ("Context limit", "The most tokens of conversation Dream keeps in view.",
                                "Model's own window"),
    "overrides.output_tokens": ("Output reserve", "Tokens kept free for the answer inside the context window."),
    "overrides.idle_timeout_s": ("Idle timeout (seconds)", "How long a request may go without any output before "
                                 "it is abandoned. Frontier defaults to no generation deadline; clear an override to restore that default.", "No frontier generation deadline"),
    "overrides.subagent_timeout_s": ("Sub-agent timeout (seconds)", "An explicit wall limit for one delegated sub-agent. Frontier defaults to unlimited.", "No frontier worker deadline"),
    "overrides.max_run_tokens": ("Tokens per turn", "The most tokens one user turn may spend.", "Unlimited"),
    "overrides.max_run_tools": ("Total tool calls per run", "Budget checked before Dream tools execute during a run. A lower "
                                 "per-prompt tool limit can stop the lead agent earlier.", "Unlimited"),
    "overrides.max_run_seconds": ("Active time per turn (seconds)", "An optional limit on working time, "
                                  "approval waits excluded.", "Unlimited"),
    "overrides.max_wall_seconds": ("Total time per turn (seconds)", "An optional limit on elapsed time, "
                                   "approval waits included.", "Unlimited"),
    "overrides.schema_fraction": ("Tool description share", "The part of the context window tool descriptions "
                                  "may take."),
    "overrides.wake_tokens": ("Wake-up memory size", "Tokens of memory Dream reads in at the start of a "
                              "session."),
    "numeric.ctx_window": ("Assumed Claude context", "The context window the per-turn stats line assumes for "
                           "the Claude SDK when it reports none."),
    "numeric.searxng_port": ("Search service port", "The port of the local SearXNG search service."),
    "numeric.browser_timeout_ms": ("Browser page timeout (ms)", "How long the browser waits for a page."),
    "numeric.browser_idle_s": ("Browser idle shutdown (seconds)", "Idle time after which the browser closes to "
                               "save memory."),
    "numeric.tool_stale_days": ("Self-built tool goes stale after (days)", "Days unused after which a tool Dream "
                                "built is tagged as stale."),
    "numeric.http_timeout_s": ("Search request timeout (seconds)", "How long a request to the local SearXNG "
                               "search service may take."),
    "numeric.llm_read_timeout_s": ("Local answer timeout (seconds)", "How long Dream waits for a local model's "
                                   "answer. Empty means it waits as long as it takes.", "No limit"),
    "nested.max_agents": ("Max agents", "At most this many run at once, with any provider; on the local engine its "
                          "lanes too. Empty = no limit.", "No limit"),
}

_PLACEMENT = {
    "models": ("roles.main",),
    "roles": ("roles.", "behaviour.single_slot_verifier"),
    "agents": ("nested.",),
    "engine": ("engine.",),
    "permissions": ("permissions.",),
    "media": ("blender.",),
    "output": ("output.", "behaviour.response_style", "overrides.max_run_tools", "overrides.max_run_tokens", "numeric.tool_budget", "numeric.subagent_rounds", "numeric.max_tool_rounds",
               "numeric.frequency_penalty", "numeric.presence_penalty", "numeric.repetition_penalty"),
    "context": ("behaviour.context_", "behaviour.subagent_overflow"),
    "vitals": ("behaviour.vitals",),
    "memory": ("behaviour.auto_verify", "overrides.auto_filer", "numeric.memory_file_max",
               "numeric.rerank_candidates", "numeric.salience_halflife", "numeric.ann_threshold",
               "numeric.chunk_", "numeric.merge_", "numeric.reconcile_", "numeric.link_", "numeric.autolink_"),
    "privacy": ("overrides.vision", "numeric.gui_port"),
    "profile": ("profile", "overrides.", "numeric.ctx_window"),
}

_ENV_NAMES = {"profile": "DREAM_PROFILE", "output.max_tokens": "DREAM_MAX_TOKENS",
              "behaviour.auto_verify": "DREAM_AUTO_VERIFY", "behaviour.context_trigger": "DREAM_COMPACT_AT", "behaviour.single_slot_verifier": "DREAM_SINGLE_SLOT_VERIFIER",
              "overrides.vision": "DREAM_VISION", "overrides.vision_helper": "DREAM_VISION_HELPER",
              "blender.binary": "DREAM_BLENDER",
              **{f"overrides.{field}": env for field, (env, _) in PROFILE_ENVS.items() if field != "output_tokens"}}


def _section_of(key: str) -> str:
    for section, rules in _PLACEMENT.items():
        if any(key == rule or (rule.endswith((".", "_")) and key.startswith(rule)) for rule in rules):
            return section
    return "other"


def _env_name(key: str) -> str | None:
    if key.startswith("numeric."):
        return "DREAM_" + key.removeprefix("numeric.").upper()
    return _ENV_NAMES.get(key)


def _governing_env(key: str) -> str | None:
    """The environment variable(s) set right now that decide `key`, else None (the row is then editable)."""
    if key == "roles.evaluator":
        return ", ".join(name for name in settings.EVALUATOR_ENVS if name in os.environ) or None
    env = _env_name(key)
    return env if env and env in os.environ else None


def _clean_url(url: str | None) -> str | None:
    """A URL as scheme://host[:port]/path: user, password, query and fragment dropped. Other text is unchanged."""
    if not url:
        return url
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return url
    if not parts.scheme or not parts.netloc:
        return url
    host = parts.hostname or ""
    return urlunsplit((parts.scheme, host + (f":{port}" if port else ""), parts.path, "", ""))


def _secret_name(name: object) -> bool:
    return any(_SECRET.search(part) for part in re.split(r"[.\s]+", str(name)) if part)


def _mask(value: Any, name: object = "") -> Any:
    """`value` as the page may see it: hidden entirely when its name (a row key or a field) is a secret's."""
    if _secret_name(name):
        return _HIDDEN
    if isinstance(value, dict):
        return {k: _mask(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask(v) for v in value]
    if isinstance(value, str):
        return _clean_url(value)
    return value


def _origin(source: str) -> str:
    if source.startswith("env "):
        return "env"
    if source.startswith(settings.NOT_APPLIED):
        return "not-applied"
    if source.startswith(settings.LOAD_SCREEN):      # the loaded model's launch: a fact of this session
        return "session"
    head = source.split(" ", 1)[0]
    return head if head in ("session", "project", "global", "default") else "default"


def _display(value: Any, empty: str) -> str:
    if value is None:
        return empty
    if isinstance(value, bool):
        return "On" if value else "Off"
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float):
        return f"{value:g}"
    if isinstance(value, dict):
        if value and set(value) <= {"provider", "model"}:
            model = value.get("model") or "the provider's default model"
            return f"{model} on {value['provider']}" if value.get("provider") else str(model)
        return ", ".join(f"{k}: {_display(v, 'none')}" for k, v in value.items()) or empty
    return str(value) or empty


def _label(key: str) -> tuple[str, str, str]:
    if key in _CATALOG:
        label, help_text, *rest = _CATALOG[key]
        return label, help_text, rest[0] if rest else "Not set"
    if key.startswith("roles.subagents."):
        agent = key.removeprefix("roles.subagents.")
        return (f"Sub-agent: {agent}", f"The model for the {agent} sub-agent; it replaces the sub-agents default "
                "for this type.", "Not set")
    if key.startswith("roles."):
        name = key.removeprefix("roles.").removesuffix(" (in file)")
        return (f"Role in file: {name}", "A role this version does not apply yet. It is kept in the file and "
                "ignored.", "Not set")
    return key, "No description yet.", "Not set"


# Owner 2026-10-13: the profile's limits are edited in this tab too (they pointed at Runtime -> Next session, which
# has only three of them). The global "overrides" section, what that form saves; image input stays in that form.
_OVERRIDE_EDITS = ("context_limit", "output_tokens", "idle_timeout_s", "max_run_seconds", "max_run_tokens",
                   "max_run_tools", "max_wall_seconds", "schema_fraction", "subagent_timeout_s", "wake_tokens",
                   "auto_filer", "vision_helper")


def _editable(key: str) -> bool:
    return key in ("output.max_tokens", "behaviour.vitals", settings.SEMANTIC_SETTING, settings.STYLE_SETTING,
                   *settings.CONTEXT_SETTINGS,
                   settings.NESTED_SETTING) or key in settings.NUMERIC_KEYS or key.removeprefix("overrides.") in (
        _OVERRIDE_EDITS if key.startswith("overrides.") else ()) or (
        key.startswith("roles.") and key != "roles.main" and not key.endswith(" (in file)")
        and (key.startswith("roles.subagents.") or key.removeprefix("roles.") in settings.ROLES))


def _applies(key: str) -> tuple[str, bool]:
    """(when a change takes effect, whether that needs a new session or a restart)."""
    if key == "output.max_tokens":
        return ("When Dream starts (restart Dream to use a saved value). This session keeps its limit; "
                "/maxtokens changes it now."), True
    if key == settings.STYLE_SETTING:
        return "New sessions (/new starts one).", True
    if key in {'behaviour.context_self_edit', 'behaviour.context_manager', 'behaviour.context_schedule',
               'behaviour.context_rewrite_at', 'behaviour.context_rewrite_tokens',
               'behaviour.context_target', 'behaviour.context_companion_model'}:
        return ('When using saved defaults. Launch and live Chat choices take precedence; '
                'change this session beside ctx in Chat. Bots are separate.'), False
    if key == settings.SEMANTIC_SETTING:
        return "When Dream starts (restart Dream). A first install runs in the background first.", True
    if key == "behaviour.vitals" or key in settings.CONTEXT_SETTINGS:
        return "Now, and in new sessions.", False
    if key == settings.NESTED_SETTING:
        return ("Now: from the main agent's next reply, and in new sessions. A Claude-led session takes it when it "
                "starts."), False
    if key == "roles.main":
        return "Now, with /model in the terminal (the provider is chosen when Dream starts).", False
    if key.startswith("roles."):
        return "The next run of that job.", False
    if key == "output.ceiling":
        return "Follows the limits it is made of.", False
    if key == "permissions.mode":
        return "Now, in this session only.", False
    if key == "profile" or key.startswith("overrides."):
        return "New sessions.", True
    return "When Dream starts.", True


def _source_text(source: str, key: str) -> str:
    origin = _origin(source)
    if source.startswith(settings.LOAD_SCREEN):
        return source[0].upper() + source[1:]
    if origin == "env":
        return f"Set by the environment variable {source.removeprefix('env ')}"
    if origin == "global":
        extra = source.removeprefix("global").strip()
        return f"Saved in {settings_path().name}" + (f" {extra}" if extra else "")
    if origin == "project":
        return f"Saved in this workspace's project file ({settings.project_path()})"
    if origin == "session":
        extra = source.removeprefix("session").strip()
        return "Set in this session" + (f" {extra}" if extra else "")
    if origin == "not-applied":
        return "Not used in this session: " + _not_applied_reason(source)
    return "Built-in default" + (f" {source.removeprefix('default').strip()}" if source != "default" else "")


def _not_applied_reason(source: str) -> str:
    """core/settings' "not applied" source, in plain words."""
    if "not a role this version applies" in source:
        return "this version of Dream keeps it in the file but does not use it"
    if "without a provider" in source:
        return "a role without a provider is only used with the local MachX engine"
    if "Claude SDK maps" in source:
        return "the Claude SDK uses a sub-agent role only when it names anthropic"
    named = re.search(r"it names (\S+?),", source)
    if named:
        return f"it names {named.group(1)} but this session runs on another provider, so that job stops with an error"
    return "this provider does not use a separate model per job"


def _file_error(exc: Exception) -> str:
    """An unusable file -- the global one, or the workspace's project file when the error names it (DREAM-146) --
    named by the entry that failed and never by the value in it."""
    project = settings.project_path()
    named = shown_path(project if project is not None and shown_path(project) in str(exc) else settings_path())
    text = str(exc).split(f"{named}:", 1)[-1].strip()
    # The offending key comes from the wording of core/settings' refusals, in this order (DREAM-147): a linked
    # folder; a section or key a project file may not set ("may not set <keys>;"); a cloud role's missing global
    # provider ("<key> needs <key> in the global file"); a folder the writer could not use; else the first entry
    # name in the sentence. Values in the file are never repeated here.
    # The key list ends where the refusal's explanation begins (a shown key may itself contain ";").
    forbidden = re.search(r"may not set (.+?); (?:it holds|a project file names)", text)
    needs = re.match(r"(\S+) needs (\S+) in the global file", text)
    if forbidden:
        where = f"a project file may not set {forbidden.group(1)}"
    elif needs:
        where = f"the {needs.group(1)} entry needs {needs.group(2)} in the global file"
    elif "could not be written" in text:          # before the folder-link case: ELOOP's own words name links too
        where = text.removesuffix("; nothing was written") + "; nothing was written"
    elif "symbolic link" in text:
        where = "its folder .dream is a symbolic link or not a real directory of the workspace"
    elif "workspace" in text and "not a directory" in text:
        return "The workspace folder cannot be opened. Choose an existing, accessible workspace, then retry the save."
    elif "regular file" in text:
        where = "the path must name a regular file"
    elif isinstance(exc.__cause__, (json.JSONDecodeError, UnicodeError)) or "Expecting " in text:
        where = "the file does not contain valid JSON"
    else:
        entry = _FILE_ENTRY.search(text)
        where = f"the {entry.group(0)} entry is not valid" if entry else "an entry in it is not valid"
    tail = ("Nothing can be saved to this workspace until then; saves to this computer still work."
            if named != shown_path(settings_path()) else "Nothing can be saved until then.")
    return f"The settings file {named} cannot be used: {where}. Dream never rewrites it; repair it by hand, then refresh. {tail}"


def _operation_error(exc: Exception) -> str | None:
    """Safe operational guidance; never repeat a setting's supplied value."""
    text = str(exc)
    if text.startswith("Runtime settings are busy:"):
        return "Settings are busy with another save; retry the save when it finishes. Nothing was saved."
    if text == "runtime settings lock must be a regular file":
        return "The settings lock path must be a regular file. Repair the lock path, then retry; nothing was saved."
    if text.startswith("DREAM_"):
        name = text.split()[0].rstrip(":")
        if re.fullmatch(r"DREAM_[A-Z0-9_]+", name):
            return f"The environment variable {name} is invalid. Change or unset it where Dream starts, then restart."
    if text.startswith("Unknown provider "):
        return "The selected provider is not supported. Choose a configured provider; the settings file was not changed."
    return None


def _row(key: str, value: Any, source: str, saved: dict, provider: str | None = None) -> dict:
    label, help_text, empty = _label(key)
    applies, restart = _applies(key)
    value = _mask(value, key)
    origin = _origin(source)
    row = {"key": key, "label": label, "help": help_text, "value": value, "display": _display(value, empty),
           "source": source, "source_text": _source_text(source, key), "origin": origin,
           "applies": applies, "restart": restart,
           "restart_label": ("Restart Dream" if applies.startswith("When Dream starts") else "New session")
           if restart else None, "edit": None, "locked": None}
    env, governing = _env_name(key), _governing_env(key)
    # a profile limit that an exact model setting or this model's launch decides is not the saved override's to change
    # (a limit the saved frontier section decides stays editable: save() writes it back there, DREAM-779)
    decided_elsewhere = key.startswith("overrides.") and origin not in ("default", "global") or "models[" in source
    if _editable(key) and not governing and not decided_elsewhere:
        if key == "output.max_tokens":
            row["edit"] = {"kind": "number", "min": settings.MIN_MAX_TOKENS, "max": MAX_OVERRIDE_NUMBER,
                           "value": value if isinstance(value, int) else None}
        elif key in {"behaviour.vitals", "behaviour.context_self_edit"}:
            row["edit"] = {"kind": "switch"}
        elif key in {'behaviour.context_manager', 'behaviour.context_schedule'}:
            choices = ({'self': 'Main model', 'companion': 'Companion'} if key.endswith('context_manager') else
                       {'auto': 'Auto', 'manual': 'Manual', 'turn': 'Every turn', 'step': 'Every model step', 'threshold': 'At threshold'})
            row['edit'] = {'kind': 'choice', 'value': value, 'choices': list(choices), 'labels': choices}
        elif key == 'behaviour.context_companion_model':
            row['edit'] = _companion_model_editor(value, provider)
        elif key in {'behaviour.context_rewrite_at', 'behaviour.context_target', 'behaviour.context_rewrite_tokens'}:
            low, high = {'behaviour.context_rewrite_at': (10, 90), 'behaviour.context_target': (5, 80),
                         'behaviour.context_rewrite_tokens': (4096, 2000000)}[key]
            row['edit'] = {'kind': 'number', 'min': low, 'max': high, 'value': value}
        elif key == settings.STYLE_SETTING:
            from ..core import response_styles
            row["edit"] = {"kind": "choice", "value": value, "choices": list(response_styles.STYLES),
                           "labels": dict(response_styles.LABELS),
                           "texts": {key: response_styles.SUMMARIES[key] + (
                               "\n" + response_styles.shown_text(key) if response_styles.shown_text(key) else "")
                               for key in response_styles.STYLES}}
            row["display"] = response_styles.label(value) if isinstance(value, str) else row["display"]
        elif key in ("behaviour.context_overflow", "behaviour.subagent_overflow"):
            row["edit"] = {"kind": "choice", "value": value, "choices": list(
                settings.CONTEXT_OVERFLOW if key == "behaviour.context_overflow" else settings.SUBAGENT_OVERFLOW)}
        elif key in settings.CONTEXT_SETTINGS:
            low, high = (10, 95) if key == "behaviour.context_trigger" else (0, 50)
            row["edit"] = {"kind": "number", "min": low, "max": high, "value": value if type(value) is int else None}
        elif key == settings.NESTED_SETTING:
            # Max agents: a number; empty (None) is no limit. The Nested view's top-bar field reads and saves this row.
            row["edit"] = {"kind": "number", "min": 1, "max": settings.MAX_AGENTS,
                           "value": value if type(value) is int else None}
        elif key in settings.NUMERIC_KEYS:
            spec = NUMERIC_SETTINGS[settings.NUMERIC_KEYS[key]]
            row["edit"] = {"kind": "number", "step": 1 if spec.kind is int else "any",
                           "min": 0 if "0" in spec.unlimited else spec.minimum if spec.minimum is not None
                           else 0 if spec.kind is int else None,
                           "max": spec.maximum,
                           "value": value if type(value) in (int, float) else None,
                           "placeholder": "0 = no limit" if spec.unlimited else None}
        elif key == "overrides.auto_filer":
            row["edit"] = {"kind": "switch"}
        elif key == "overrides.vision_helper":   # off, or a multimodal API provider (core/vision_helper.helper_keys)
            from ..core.vision_helper import helper_keys
            row["edit"] = {"kind": "choice", "value": value or "off", "choices": ["off", *helper_keys()],
                           "labels": {"off": "Off · images stay on this machine",
                                      **{k: PROVIDERS[k].label for k in helper_keys() if k in PROVIDERS}}}
        elif key.startswith("overrides."):
            field = key.removeprefix("overrides.")
            row["edit"] = {"kind": "number", "step": "any" if field in _FLOAT_OVERRIDES else 1,
                           "min": 2048 if field == "context_limit" else 0, "max": 0.25 if field == "schema_fraction"
                           else MAX_OVERRIDE_NUMBER, "value": value if type(value) in (int, float) else None,
                           "placeholder": "empty = the profile's own value"}
        else:
            path = key.removeprefix("roles.").split(".")
            entry = saved.get("roles", {})
            for part in path:
                entry = entry.get(part, {}) if isinstance(entry, dict) else {}
            row["edit"] = {"kind": "role", "model": entry.get("model", ""), "provider": entry.get("provider", ""),
                           "removable": bool(entry), **_role_editor(path[0], key)}
    elif origin == "env" and (governing or env):
        row["locked"] = f"Read-only here: change or unset {governing or env} where Dream is started, then restart Dream."
    elif key == "roles.main":
        row["locked"] = ("Change it with /model in the terminal; the provider is chosen when you start Dream "
                         "(--provider or the picker).")
    elif key == "permissions.mode":
        row["locked"] = "Shift+Tab in the terminal, or the mode control in Studio."
    elif key == "overrides.output_tokens" and origin == "session":
        # Only the loaded model's launch gives this row a session source (core/settings.effective, LOAD_SCREEN).
        row["locked"] = ("Set by this model's launch: change max tokens on its load screen and load it again, or use "
                         "/maxtokens in this session. Runtime → Next session changes only the saved value.")
    elif key == "profile" or key.startswith("overrides."):
        row["locked"] = "Change it in Runtime → Next session" + (f", or with {env}" if env else "") + "."
    elif key == "output.ceiling":
        row["locked"] = "Worked out from the other limits; nothing to set."
    elif origin == "not-applied" or key.endswith(" (in file)"):
        row["locked"] = f"Not applied by this version. Remove it from {settings_path().name} by hand if unwanted."
    elif key == "blender.binary":
        row["locked"] = f"Set {env}, or blender.binary in {settings_path().name}, before starting Dream."
    elif env:
        row["locked"] = f"Set {env} before starting Dream to change it."
    else:
        row["locked"] = "Read-only here."
    return row


def _companion_model_editor(value: Any, provider: str | None) -> dict:
    """DREAM-439 (owner, 2026-11-14: [feedback]): the Ctx Rewrite companion is chosen from Dream's known models for the session's provider, read from
    local catalogs only (no provider is contacted). Blank keeps the conversation model; a saved ID missing from the
    list stays selectable instead of being dropped."""
    from ..core.model_picker import known_models
    known = known_models(provider, 'shared') if isinstance(provider, str) and provider else []
    labels = {'': 'Same as conversation model', **{row['id']: row['label'] for row in known}}
    if isinstance(value, str) and value and value not in labels:
        labels[value] = value + " · saved, not in this provider's list"
    return {'kind': 'choice', 'value': value if isinstance(value, str) else '', 'choices': list(labels),
            'labels': labels}


def _role_editor(name: str, key: str) -> dict:
    """What a role's editor offers, by the role's rule (core/settings): its providers, the words for an unset
    provider (for the critic that is the default itself, so an untouched Save writes nothing), the model field's
    placeholder and the reset button's words."""
    providers, model_required, provider_required = settings.role_rule(name)
    if name == "critic":
        unset, placeholder, reset = "First available (default)", "The program's default model", "Use first available"
    elif name in ("evaluator", "reviewer"):
        unset, placeholder, reset = "Same as main", "Same as main, or the provider's default", "Use main model"
    else:
        unset, placeholder = "Not set · local MachX only", "Same as main"
        reset = ("Use sub-agents default" if key.startswith("roles.subagents.") and key != "roles.subagents.default"
                 else "Use main model")
    return {"providers": [p for p in providers if p != "gemini"], "provider_unset": unset, "model_placeholder": placeholder, "reset": reset,
            "model_required": model_required, "provider_required": provider_required}


def _providers() -> list[dict]:
    rows = []
    for key, spec in PROVIDERS.items():
        if key == 'gemini':
            continue  # Legacy enterprise/API CLI is not offered in setup or Settings.
        if spec.kind == "cli":
            credential = f"signs in through its own program ({spec.cli_cmd})"
        elif spec.kind == "anthropic":
            credential = "signs in through the Claude SDK"
        elif spec.default_api_key is not None:
            credential = "not needed"
        elif spec.api_key_env and os.environ.get(spec.api_key_env):
            credential = f"set in {spec.api_key_env} (hidden)"
        else:
            credential = f"not set ({spec.api_key_env})"
        rows.append({"id": key, "label": spec.label, "kind": {"openai": "HTTP (OpenAI-compatible)",
                     "anthropic": "Claude SDK", "cli": "command-line program"}.get(spec.kind, spec.kind),
                     "endpoint": _clean_url(spec.base_url), "credential": credential})
    return rows


def _blender_row(saved: dict) -> tuple[Any, str]:
    # The order of media/blender_live._configured_blender (read here, not imported: that module starts nothing,
    # but it resolves the path once at import).
    if os.environ.get("DREAM_BLENDER"):
        return os.environ["DREAM_BLENDER"], "env DREAM_BLENDER"
    section = saved.get("blender")
    if isinstance(section, dict) and "binary" in section:
        return str(section["binary"]), "global"
    return "/usr/bin/blender", "default"


# --- rows for values that do not come from core/settings ---------------------------------------------------

def _plain_row(key: str, label: str, help_text: str, value: Any, display: str, *, source: str, source_text: str,
               applies: str, restart: bool = False, restart_label: str | None = None, edit: dict | None = None,
               locked: str | None = None) -> dict:
    """A row of the same shape as _row's, for values that do not come from core/settings."""
    return {"key": key, "label": label, "help": help_text, "value": value, "display": display, "source": source,
            "source_text": source_text, "origin": _origin(source), "applies": applies, "restart": restart,
            "restart_label": restart_label, "edit": edit, "locked": locked}


_STARTED = time.time()       # about when this Dream started: an install that finished later needs a restart


def _semantic_row(saved: dict) -> dict | None:
    """DREAM-828: the "Semantic search" switch, and in its text whether it is installed, installing or failed.
    On means switched on AND installed (or being installed): a new install has the setting on and nothing
    installed, and a switch that read On there would be the claim the owner caught in the explainer video. Switching
    it on installs it (memory/semantic_setup.py). None when DREAM_SEMANTIC_MEMORY decides: that is set where Dream
    is started, and this page shows only what can be changed here. Reading the state loads nothing."""
    if "DREAM_SEMANTIC_MEMORY" in os.environ:
        return None
    try:
        from ..memory import semantic_setup
        state = semantic_setup.state()
    except Exception:  # noqa: BLE001 -- the page must open whatever the embedding cache holds
        return None
    job = state["job"] or {}
    running = job.get("state") == "running"
    on = bool(state["enabled"] and (state["installed"] or running))
    if running:
        status = (f"Installing now: {semantic_setup.STEPS.get(job.get('step'), 'working')}. This can take several "
                  "minutes and carries on if you close this page.")
    elif not state["installed"] and job.get("state") == "failed":
        status = f"The install did not finish: {job.get('message') or 'unknown error'}. Switch it on to try again."
    elif not state["installed"]:
        status = ("Not installed: Dream is using keyword search. Switch it on to install it "
                  "(a download of about 1.5 GB, once).")
    elif not state["enabled"]:
        status = "Installed and switched off: Dream is using keyword search."
    elif job.get("state") == "done" and float(job.get("finished") or 0) > _STARTED:
        status = "Installed. Restart Dream to start using it."
    else:
        status = "Installed and on."
    own = isinstance(saved.get("behaviour"), dict) and "semantic_search" in saved["behaviour"]
    row = _plain_row(settings.SEMANTIC_SETTING, "Semantic search",
                     "Finds memories and tools by what they mean, not only by matching words. It runs on this "
                     "computer's processor; nothing is sent anywhere. " + status,
                     on, "On" if on else "Off", source="global" if own else "default",
                     source_text="Saved on this computer" if own else "Dream's default",
                     applies="When Dream starts.", restart=True, restart_label="Restart Dream",
                     edit={"kind": "switch"})
    row["scopes"], row["busy"] = ["global"], running
    return row


# --- the engine layout (phase S3's module, read here) -----------------------------------------------------

def engine_layout() -> tuple[list[dict], str]:
    """The read-only "Local engine layout" rows and the section's text. The one place that reads
    dream.core.engine_layout.layout_view() (phase S3, built separately): without the module the section says the
    view is not available; a mapping gives one row per top-level entry (engine.<name>), anything else one row
    (engine.layout). Values pass through _mask like every other row's. Neither a missing module nor one that fails
    to import or to run may break the view: each is a note in the section's text."""
    tail = " Nothing to set here; Dream never restarts the engine from this tab."
    try:
        module = importlib.import_module("dream.core.engine_layout")
    except ImportError:
        return [], ("Which model runs on which card is not available in this build: the layout view arrives with "
                    "the multi-model engine (phase S3)." + tail)
    except Exception as exc:  # noqa: BLE001 -- an error while the module loads is its problem, not the tab's
        return [], f"The layout view failed to load ({type(exc).__name__})." + tail
    try:
        data = module.layout_view()
    except Exception as exc:  # noqa: BLE001 -- the tab must open whatever the layout module does
        return [], f"The engine layout could not be read ({type(exc).__name__})." + tail
    entries = list(data.items()) if isinstance(data, dict) else [("layout", data)]
    rows = [_layout_row(f"engine.{name}", value) for name, value in entries]
    return rows, ("Which model runs on which card, read from the engine layout. A change to the layout applies "
                  "when the engine restarts; Dream never restarts the engine from this tab.")


def _layout_row(key: str, value: Any) -> dict:
    masked = _mask(value, key)
    display = json.dumps(masked, ensure_ascii=False) if isinstance(masked, (dict, list)) else _display(masked, "Not set")
    return _plain_row(key, key.removeprefix("engine.").replace("_", " ").capitalize(),
                      "Read from the engine layout.", masked, display, source="global (engine layout)",
                      source_text="Read from the engine layout", applies="When the engine restarts.", restart=True,
                      restart_label="Engine restart",
                      locked="Read-only here: edit the layout itself; the change applies when the engine restarts.")


def _warnings(rows: list[dict], saved: dict, choices: dict[str, dict]) -> list[str]:
    """What the owner should look at, in plain words: rows not used in this session, the verifier caveat, and a
    critic whose program is not installed."""
    notes = []
    critic = saved.get("roles", {}).get("critic")
    if isinstance(critic, dict) and choices.get(critic.get("provider"), {}).get("available") is False:
        notes.append(f"Critic (roles.critic) names {critic['provider']}, whose program is not installed here; "
                     "/critique reports that failure until it is.")
    for row in rows:
        if row["origin"] != "not-applied":
            continue
        reason = row["source_text"].removeprefix("Not used in this session: ")
        if "keeps it in the file" in reason:
            notes.append(f"{row['label']} ({row['key']}) is kept in the settings file, but this version of Dream "
                         "does not use it.")
        else:
            notes.append(f"{row['label']} ({row['key']}) is not used in this session: {reason}.")
    if "verifier" in saved.get("roles", {}):
        notes.append("Verifier (roles.verifier): on an engine that holds one conversation at a time, the check still "
                     "runs on the main model, or is skipped, unless the engine shows it can serve the verifier's "
                     "model on its own. That is checked when the verifier runs.")
    return notes


# These editors have one owner. Filtering affects only this page, never storage.
_RELOCATED_SECTIONS = frozenset({"models", "roles", "agents", "engine", "permissions", "media"})
_RELOCATED_KEYS = frozenset({settings.STYLE_SETTING, "overrides.context_limit", "overrides.output_tokens",
                             "overrides.idle_timeout_s"})


def view(*, provider: str, model: str | None, session: dict | None = None, mode: str | None = None,
         running_max_tokens: int | None = None, include_engine_layout: bool = True) -> dict:
    """Return editable page rows without probing providers or the local engine.

    Existing keyword arguments remain accepted for callers. Effective values and
    save validation still come from core/settings. Read-only rows are omitted,
    including rows whose environment or model launch prevents editing here.
    """
    project = settings.project_path()
    result: dict[str, Any] = {"ok": True, "error": None, "provider": provider, "model": model,
                              "file": str(settings_path()),
                              "project_file": str(project) if project is not None else None,
                              "sections": [], "warnings": [], "relocated": {}}
    try:
        saved = settings.read_runtime()
        # What this provider's next conversation uses: the saved frontier section over "overrides" for a cloud
        # provider (DREAM-779), so the Runtime form and the context control show the number that is in effect.
        limits = {**saved.get("overrides", {}), **(saved.get("frontier", {}) if _cloud(provider) else {})}
        result["profile_default"] = {
            "profile": saved.get("profile", "auto"),
            "overrides": {key: limits.get(key) for key in ("output_tokens", "idle_timeout_s", "vision")
                          if key in limits},
        }
        result["context_default"] = {"configured_limit": limits.get("context_limit")}
        rows = settings.effective(provider=provider, model=model, session=session, strict=False)
        context_row = rows.get('overrides.context_limit')
        if context_row is not None and (context_row.source.startswith('env ') or 'models[' in context_row.source):
            value = 'Automatic' if context_row.value is None else f'{context_row.value:,} tokens'
            result['context_default']['notice'] = (
                f'The effective default for this model is {value}, from {context_row.source}. '
                'It takes precedence over the saved computer default. Apply to current chat changes this chat only.')
    except ValueError as exc:
        result.update(ok=False, error=_operation_error(exc) or _file_error(exc))
        return result
    problem = settings.project_problem()
    result["project_error"] = (
        f"The project file {project} cannot be used and is ignored: {problem}. Dream never rewrites it; repair it "
        "by hand, then refresh. Saves to this computer still work; saves to this workspace are refused until then."
        if problem else None)
    grouped: dict[str, list[dict]] = {section: [] for section, *_ in SECTIONS}
    for key, (value, source) in rows.items():
        if key == settings.NESTED_SETTING:
            result["relocated"][key] = _row(key, value, source, saved)
        section = _section_of(key)
        if section in _RELOCATED_SECTIONS or key in _RELOCATED_KEYS:
            continue
        row = _row(key, value, source, saved, provider=provider)
        if row["edit"] is not None:
            # A global-only preference must not offer a workspace save that the
            # validated writer will inevitably refuse.
            row["scopes"] = (["global", "project"] if key == "output.max_tokens" or key.startswith("behaviour.")
                             else ["global"])
            grouped[section].append(row)
    semantic = _semantic_row(saved)
    if semantic is not None:
        grouped["memory"].insert(0, semantic)
    result["sections"] = [{"id": section, "title": title, "intro": intro, "rows": grouped[section]}
                          for section, title, intro in SECTIONS if grouped[section]]
    if result["project_error"]:
        result["warnings"].append(result["project_error"])
    if warning := settings.evaluator_adapter_warning(rows["roles.evaluator"].value, provider):
        result["warnings"].append(warning)
    return result


def _role_value(key: str, value: Any, scope: str = "global") -> dict:
    """A role's entry ({"model"?, "provider"?}), checked in plain words against the role's rule before anything
    is written. In the project scope (DREAM-146) the entry is the model alone; the provider stays the global file's."""
    name = key.removeprefix("roles.").split(".")[0]
    if name == "subagents" and not settings._AGENT.match(key.removeprefix("roles.subagents.")):
        raise ValueError(f"{key}: a sub-agent name uses lowercase letters, digits, - and _ (up to 64).")
    if not isinstance(value, dict):
        raise ValueError(f"{key}: enter a model name or choose a provider.")
    if set(value) - {"model", "provider"}:
        raise ValueError(f"{key}: a role holds only a model and a provider.")
    providers, model_required, provider_required = settings.role_rule(name)
    model, provider = value.get("model") or "", value.get("provider") or ""
    if scope == "project":
        if provider:
            raise ValueError(f"{key}.provider: a project file names models only; the provider comes from the global "
                             "file (save it with the global scope).")
        model_required, provider_required = True, False
    # The one model rule (core/settings._model_name, DREAM-147): printable text -- no control, invisible or
    # unencodable characters -- up to 256 characters, no space at either end.
    if (not isinstance(model, str) or (model_required and not model.strip()) or model != model.strip()
            or len(model) > 256 or not model.isprintable()):
        raise ValueError(f"{key}.model: enter a model name (printable text, up to 256 characters, no spaces at "
                         "either end).")
    if scope == "project":
        nested: dict = {"model": model}
        for part in reversed(key.removeprefix("roles.").split(".")):
            nested = {part: nested}
        settings.validate_project({"roles": nested})      # the project writer's own rules
        return {"model": model}
    if not isinstance(provider, str) or (provider and provider not in providers) or (provider_required and not provider):
        unset = (" (First available keeps the default and saves nothing)" if provider_required
                 else ", or leave it unset for the local MachX engine" if name not in ("evaluator", "reviewer")
                 else ", or leave it unset for the main model")
        raise ValueError(f"{key}.provider: choose {', '.join(providers)}{unset}.")
    if not model and not provider:
        raise ValueError(f"{key}: enter a model name or choose a provider.")
    entry = {**({"model": model} if model else {}), **({"provider": provider} if provider else {})}
    nested: dict = entry
    for part in reversed(key.removeprefix("roles.").split(".")):
        nested = {part: nested}
    settings.validate({"roles": nested})       # the writer's own rules, before anything is written
    return entry


def _max_tokens(value: Any) -> int:
    text = str(value) if type(value) is int else value if isinstance(value, str) else ""
    text = text.strip()
    digits = text.replace("_", "").replace(",", "").lstrip("0") or "0"
    number = int(digits) if _ASCII_NUMBER.match(text) and len(digits) <= len(str(MAX_OVERRIDE_NUMBER)) else None
    if number is None or not settings.MIN_MAX_TOKENS <= number <= MAX_OVERRIDE_NUMBER:
        raise ValueError(f"output.max_tokens: enter a whole number from {settings.MIN_MAX_TOKENS:,} to "
                         f"{MAX_OVERRIDE_NUMBER:,}, in digits 0-9.")
    return number


_MAX_AGENTS_REFUSAL = "enter a whole number of 1 or more, or leave it empty for no limit."


def _max_agents(value: Any) -> str | None:
    """nested.max_agents from a control: an integer of 1 or more, or its digits (a number field posts text) -> the text
    `set_value` parses; an empty value -> None (cleared: no limit). Anything else is refused in one sentence."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    text = str(value) if type(value) is int else value.strip() if isinstance(value, str) else ""
    digits = text.lstrip("0") or "0"
    if not (text.isascii() and text.isdigit()) or len(digits) > 1024 or int(digits) < 1:
        raise ValueError(f"{settings.NESTED_SETTING}: {_MAX_AGENTS_REFUSAL}")
    return text


def _cloud(provider: str | None) -> bool:
    """Whether `provider` names a cloud provider, the ones the saved frontier section applies to (DREAM-779)."""
    return provider in PROVIDERS and not profiles.is_local(PROVIDERS[provider])


def save(key: Any, value: Any, scope: Any = "global", provider: str | None = None) -> dict:
    """The `settings_save` action: set (or, with value null, remove) one editable setting, in the global file or
    (`scope` "project", DREAM-146) the workspace's project file. A refused value raises ValueError with a plain
    sentence naming the key, and nothing is written. `provider` is the conversation's: a profile limit the saved
    frontier section holds is saved there from a cloud conversation (DREAM-779), in `overrides` otherwise."""
    if not isinstance(key, str) or not key:
        raise ValueError("Choose a setting to save: the request named no key.")
    if scope not in settings.SCOPES:
        raise ValueError("scope: choose global (this computer) or project (this workspace).")
    if not _editable(key):
        raise ValueError(f"{key} cannot be changed here" + (
            "; change it in Runtime \u2192 Next session." if key == "profile" or key.startswith("overrides.")
            else "."))
    env = _governing_env(key)
    if env:
        raise ValueError(f"{key} is set by the environment variable {env}. Change or unset it where Dream is "
                         "started, then restart Dream.")
    if key == settings.SEMANTIC_SETTING and scope != "global":
        raise ValueError(f"{key}: semantic search is installed for this computer (the global scope); a project file "
                         "may not set it.")
    if key == settings.NESTED_SETTING and scope != "global":
        raise ValueError(f"{key}: the agent limit is set on this computer only (the global scope); a project file may "
                         "not set it.")
    if key == settings.NESTED_SETTING:
        value = _max_agents(value)          # an empty field clears it: no limit
    if (key in settings.NUMERIC_KEYS or key.startswith("overrides.")) and scope != "global":
        raise ValueError(f"{key}: this setting is saved on this computer only (the global scope); a project file may "
                         "not set it.")
    if key.startswith("overrides."):
        return _save_override(key, value, cloud=_cloud(provider))
    try:
        # An unusable file is refused before any write: for the project scope either file, for the global scope
        # the global file alone -- a bad project file does not block saves to this computer (gate round 2).
        settings.read() if scope == "project" else settings.read_global()
    except ValueError as exc:
        raise ValueError(f"{key} was not saved. " + _file_error(exc)) from None
    try:
        if value is None:
            settings.unset_value(key, scope=scope)
        elif key == "output.max_tokens":
            settings.set_value(key, str(_max_tokens(value)), scope=scope)
        elif key in {"behaviour.vitals", "behaviour.context_self_edit"}:
            if type(value) is not bool:
                raise ValueError(f"{key}: choose on or off.")
            settings.set_value(key, "on" if value else "off", scope=scope)
        elif key == settings.SEMANTIC_SETTING:
            if type(value) is not bool:
                raise ValueError(f"{key}: choose on or off.")
            settings.set_value(key, "on" if value else "off", scope=scope)
            if value:
                # DREAM-828: switching it on installs what it needs, once, in a process of its own.
                from ..memory import semantic_setup
                if not semantic_setup.state()["installed"]:
                    semantic_setup.start()
        elif key == settings.NESTED_SETTING:
            settings.set_value(key, value, scope=scope)
        elif key in settings.NUMERIC_KEYS:
            settings.set_value(key, value if isinstance(value, str) else str(value), scope=scope)
        elif key in (settings.STYLE_SETTING, *settings.CONTEXT_SETTINGS):
            if isinstance(value, bool) or not isinstance(value, (str, int)):
                raise ValueError(f"{key}: choose one of the listed values.")
            settings.set_value(key, str(value), scope=scope)
        else:
            settings.set_role(key, _role_value(key, value, scope), scope=scope)    # the whole role in one validated write
    except ValueError as exc:
        message = str(exc)
        operational = _operation_error(exc)
        if operational:
            message = f"{key}: {operational}"
        elif message.startswith(("Cannot use project settings", "Cannot read runtime settings",
                               "Cannot use runtime settings")):
            message = f"{key} was not saved. " + _file_error(exc)     # the file's problem, with its entry named
        elif not message.startswith(key) or "'" in message:           # the writer's own wording: keep only the key
            message = f"{key}: Dream refused this value; nothing was saved."
        raise ValueError(message) from None
    except OSError as exc:
        raise ValueError(f"{key}: the settings file could not be written ({exc.strerror or 'unknown error'}); "
                         "nothing was saved.") from None
    applies = ("Removed. " if value is None else "Saved. ") + _applies(key)[0]
    if scope == "project":
        applies += " In this workspace's project file."
    return {"key": key, "scope": scope, "applies": applies}



def save_profile(payload: dict, provider: str | None = None) -> dict:
    """Save one profile form through the same writer before or during a chat. `provider` is the conversation's: from
    a cloud conversation a limit the saved frontier section holds is saved there (DREAM-779)."""
    if not isinstance(payload, dict) or payload.get("action") != "profile":
        raise ValueError("Expected a profile settings action")
    if set(payload) - {"action", "profile", "overrides", "replace"} or "profile" not in payload:
        raise ValueError("A profile save requires a profile and only profile fields")
    if not isinstance(payload["profile"], str):
        raise ValueError("Choose a supported profile")
    overrides = payload.get("overrides")
    if overrides is not None and not isinstance(overrides, dict):
        raise ValueError("Profile overrides must be an object")
    if "replace" in payload:
        profiles.update_profile_fields(payload["profile"], overrides or {}, payload["replace"],
                                       cloud=_cloud(provider))
    else:
        profiles.save_settings(payload["profile"], overrides)
    return {"applies": "new sessions", "profile": payload["profile"]}


def _save_override(key: str, value: Any, *, cloud: bool = False) -> dict:
    """overrides.<field> from this tab: the global file's "overrides" section, the one Runtime -> Next session saves
    (core/profiles validates it); `value` None removes the field (the profile's own value again). A number field posts
    text; an empty one removes the override too. From a cloud conversation (`cloud`), a field the saved "frontier"
    section holds is changed there instead (DREAM-779): that is the value the conversation showed and uses, and the
    local engine's number in "overrides" is left alone."""
    field = key.removeprefix("overrides.")
    if field == "auto_filer":
        if value is not None and type(value) is not bool:
            raise ValueError(f"{key}: choose on or off.")
    elif field == "vision_helper":
        value = None if value in (None, "", "off") else value   # off = no override (the profile's: no describer)
    elif value is not None:
        text = str(value).strip().replace(",", "").replace("_", "")
        if text == "":
            value = None
        else:
            try:
                number = float(text)
            except ValueError:
                raise ValueError(f"{key} must be a number, not {text!r}.") from None
            if not math.isfinite(number):
                raise ValueError(f"{key} must be a finite number; nothing was saved.")
            value = number if field in _FLOAT_OVERRIDES else int(number) if number.is_integer() else number

    def change(saved):
        frontier = saved.get("frontier", {})
        section = "frontier" if cloud and isinstance(frontier, dict) and field in frontier else "overrides"
        overrides = dict(saved.get(section, {})) if isinstance(saved.get(section, {}), dict) else {}
        if value is None:
            overrides.pop(field, None)
        else:
            overrides[field] = value
        return {**saved, "version": 1, section: overrides}
    try:
        profiles.update_settings(change)
    except ValueError as exc:
        message = str(exc).replace("frontier." + field, key)
        raise ValueError(_operation_error(exc) or (message if message.startswith(("overrides.", "Unknown")) else
                         f"{key} was not saved. " + _file_error(exc))) from None
    except OSError as exc:
        raise ValueError(f"{key}: the settings file could not be written ({exc.strerror or 'unknown error'}); "
                         "nothing was saved.") from None
    return {"key": key, "scope": "global", "applies": ("Removed. " if value is None else "Saved. ") + _applies(key)[0]}
