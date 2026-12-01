"""DREAM-172 domain skills: format, real Dream tool names, working links, the owner's
disclaimers and scope lines, and no near-duplicate text of the installed third-party skill packs (word 8-gram overlap;
DREAM_SKILL_OVERLAP_ROOTS, default ~/.claude/plugins and ~/.claude/skills, skipped where none exist)."""
import os
import re
from pathlib import Path

import pytest

from dream import config
from dream.skills import loader
from dream.tools import installed_skill_tools as ist, registry
from dream.tools.capability_tools import CAPABILITY_TOOLS
from dream.tools.demonstration_tools import DEMONSTRATION_TOOLS
from dream.tools.native import NATIVE_TOOLS

ROOT = Path(__file__).resolve().parents[1] / "skills" / "domains"
TOOLS = list(registry._BASE_TOOLS) + list(NATIVE_TOOLS) + DEMONSTRATION_TOOLS + CAPABILITY_TOOLS
# The domains whose skills must carry the owner's line (DREAM-172). They were the built-in skill presets' lists;
# the presets are gone (DREAM-818), the skills and their lines stay.
CARRY_A_LINE = {
    "not legal advice": ("contract-review", "clause-comparison", "nda-triage", "legal-research-memo",
                         "compliance-checklist"),
    "not financial, tax or investment advice": ("financial-statements", "variance-analysis", "cash-flow-forecast",
                                                "reconciliation", "unit-economics"),
    "Defensive use only": ("threat-model", "secure-code-review", "dependency-audit", "incident-triage",
                           "hardening-checklist"),
}
SKILLS, WARNINGS = loader.discover([ROOT])


def test_every_domain_skill_is_well_formed():
    assert not WARNINGS and len(SKILLS) == len(list(ROOT.iterdir())) == 34
    for skill in SKILLS:
        text = skill.manifest.read_text(encoding="utf-8")
        assert skill.root.name == skill.name and not skill.curated and skill.provenance == "dream-owned", skill.name
        assert 0 < len(skill.description) <= 150 and 1500 <= len(text) <= 3500, skill.name
        assert all(f"\n## {h}\n" in text for h in ("Method", "Output", "Checks", "Pitfalls")), skill.name
        for link in re.findall(r"\]\(([^)]+)\)", text):
            assert link.startswith("https://") or (skill.root / link).is_file(), (skill.name, link)


def test_the_tools_named_are_real_and_declared():
    groups = {t.name: t.handler.__module__.rsplit(".", 1)[-1] for t in TOOLS}   # a tool's group: its module
    curated = loader.discover(config.bundled_skill_dirs())[0]
    for skill in SKILLS + curated:
        text = skill.manifest.read_text(encoding="utf-8")
        named = {t for t in re.findall(r"`([a-z][a-z0-9_]+)`", text) if "_" in t or t in groups}
        if skill.curated:
            named &= set(groups)                    # curated texts also quote argument names such as `page_count`
        assert named <= set(groups), (skill.name, named - set(groups))
        if not skill.curated:
            assert set(skill.capabilities) == named, skill.name              # the manifest declares what it uses


def test_legal_finance_and_security_carry_their_lines():
    for line, names in CARRY_A_LINE.items():
        for name in names:
            assert line in (ROOT / name / "SKILL.md").read_text(), name


def test_search_sees_them_and_the_curated_index_does_not_list_them(monkeypatch):
    monkeypatch.setattr(ist, "_CACHE", None)
    names = {s.name for s in ist.installed(refresh=True)}
    assert {s.name for s in SKILLS} <= names
    assert not any(line.startswith("contract-review") for line in ist.index_lines())


def _shingles(text: str, n: int = 8) -> set[tuple[str, ...]]:
    words = re.findall(r"[a-z0-9']+", text.lower())
    return {tuple(words[i:i + n]) for i in range(len(words) - n + 1)}


def test_no_near_duplicate_of_the_installed_third_party_skill_packs():
    env = os.environ.get("DREAM_SKILL_OVERLAP_ROOTS")
    roots = [Path(p) for p in env.split(os.pathsep)] if env else [Path.home() / ".claude" / "plugins",
                                                                     Path.home() / ".claude" / "skills"]
    files = [f for r in roots if r.is_dir() for f in r.rglob("*.md") if f.is_file() and f.stat().st_size < 200_000]
    if not files:
        pytest.skip("no third-party skill packs to compare against (set DREAM_SKILL_OVERLAP_ROOTS)")
    reference: dict[tuple[str, ...], Path] = {}
    for f in files:
        for gram in _shingles(f.read_text(encoding="utf-8", errors="replace")):
            reference.setdefault(gram, f)
    for skill in SKILLS:
        shared = [g for g in _shingles(skill.manifest.read_text(encoding="utf-8")) if g in reference]
        assert len(shared) < 2, (skill.name, [(" ".join(g), str(reference[g])) for g in shared[:5]])
