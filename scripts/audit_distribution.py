"""Check a built wheel's layout; this does not certify repository history clean."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path, PurePosixPath
import stat
import tomllib
import zipfile


_raw_spec = importlib.util.spec_from_file_location(
    "dream_raw_privacy", Path(__file__).with_name("audit_raw_privacy.py"))
_raw_policy = importlib.util.module_from_spec(_raw_spec)
_raw_spec.loader.exec_module(_raw_policy)
private_raw_path = _raw_policy.private_raw_path


# Shared by the wheel and source auditors; these are path safeguards, not a
# general detector for secrets stored under otherwise ordinary filenames.
FORBIDDEN_PARTS = frozenset({
    "data", "var", ".remember", ".dream", ".git", ".codex", ".agents",
    ".claude", ".codebase-memory", ".superpowers", "__pycache__", "artifacts",
})
FORBIDDEN_SUFFIXES = frozenset({
    ".db", ".sqlite", ".sqlite3", ".gguf", ".safetensors", ".onnx",
    ".log", ".pyc", ".pem", ".key",
})


def required_runtime_assets(root):
    """Map reviewed source assets to their wheel paths for both release audits."""
    required = {name: name for name in (
        "dream/__init__.py", "dream/__main__.py", "dream/media/player.html",
        "dream/media/cli.py", "dream/desktop/window.py", "dream/desktop/style.css",
        "dream/gui/static/controls.js", "dream/gui/static/companion.js",
        "dream/gui/static/media.js", "dream/gui/static/media.css",
        "dream/gui/static/prompt_optimizer.js", "dream/gui/static/prompt_optimizer.css",
        "dream/gui/static/projects.js", "dream/gui/static/projects.css",
        "dream/gui/static/turn-timing.js", "dream/gui/static/turn-timing.css",
        "dream/bots/computer_image/Dockerfile", "dream/bots/computer_image/gateway.py",
        "dream/bots/computer_image/page_browser.py", "dream/bots/computer_image/start.sh",
        "dream/bots/computer_image/RAKAZO-LICENSE",
    )}
    for directory in ("dream/gui/static", "dream/bots/static"):
        for path in (root / directory).rglob("*"):
            if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
                relative = path.relative_to(root).as_posix()
                if private_raw_path(relative):
                    continue
                required[relative] = relative
    config = tomllib.loads((root / "pyproject.toml").read_text())
    for selected in config["tool"]["hatch"]["build"]["targets"]["wheel"]["only-include"]:
        if not selected.startswith("skills/"):
            continue
        directory = root / selected
        if not any(directory.rglob("SKILL.md")):
            raise ValueError("Selected skill has no reviewed descriptor")
        for path in directory.rglob("*"):
            if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".pyc":
                continue
            relative = path.relative_to(root).as_posix()
            if private_raw_path(relative):
                continue
            if relative != "skills/thinking-out-loud/references/example.md":
                required[relative] = "dream/resources/" + relative
    required["packaging/skills/thinking-out-loud-example.md"] = (
        "dream/resources/skills/thinking-out-loud/references/example.md")
    required["skills/illuminati-handshake/SKILL.md"] = (
        "dream/resources/skills/illuminati-handshake/SKILL.md")
    return required


def audit_skill_example(archive, names):
    """Check the one reviewed substitution, not arbitrary prose or Git history."""
    skill = "dream/resources/skills/thinking-out-loud/SKILL.md"
    example = "dream/resources/skills/thinking-out-loud/references/example.md"
    root = Path(__file__).resolve().parents[1]
    original = root / "skills/thinking-out-loud/references/example.md"
    if original.is_file():
        private_hash = hashlib.sha256(original.read_bytes()).digest()
        for entry in archive.infolist():
            if not entry.is_dir() and hashlib.sha256(archive.read(entry)).digest() == private_hash:
                raise ValueError("Private skill example content appears in distribution")
    if skill not in names or example not in names:
        raise ValueError("Distribution is missing runtime assets for the skill example")
    expected = root / "packaging/skills/thinking-out-loud-example.md"
    if not expected.is_file():
        raise ValueError("Reviewed skill example build input is missing")
    if archive.read(example) != expected.read_bytes():
        raise ValueError("Distribution skill example differs from the reviewed replacement")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    wheels = sorted(args.directory.glob("dream-*.whl"))
    if not wheels:
        parser.error("No Dream wheel found")
    for wheel in wheels:
        with zipfile.ZipFile(wheel) as archive:
            names = archive.namelist()
            metadata_root = "-".join(wheel.name.split("-")[:2]) + ".dist-info"
            seen = set()
            files = set()
            parents = set()
            for entry in archive.infolist():
                name = entry.filename
                if private_raw_path(name):
                    raise ValueError("Private raw capture or configuration path in distribution")
                path = PurePosixPath(name)
                canonical = path.as_posix() + ("/" if entry.is_dir() else "")
                if (name != canonical or name != entry.orig_filename
                        or path.is_absolute() or ".." in path.parts
                        or "\\" in name or ":" in name
                        or any(ord(char) < 32 or ord(char) == 127 for char in name)
                        or len(path.parts) < 2
                        or path.parts[0] not in {"dream", metadata_root}
                        or any(part.endswith(".dist-info") for part in path.parts[1:])):
                    raise ValueError(f"Unexpected distribution path: {name}")
                if path.as_posix() in seen:
                    raise ValueError(f"Duplicate distribution path: {name}")
                ancestors = {parent.as_posix() for parent in path.parents}
                if ancestors & files or (not entry.is_dir() and path.as_posix() in parents):
                    raise ValueError(f"File/directory collision in distribution: {name}")
                seen.add(path.as_posix())
                parents.update(ancestors)
                if not entry.is_dir():
                    files.add(path.as_posix())
                if stat.S_ISLNK(entry.external_attr >> 16):
                    raise ValueError(f"Symlink in distribution: {name}")
                if any(part in FORBIDDEN_PARTS for part in path.parts):
                    raise ValueError(f"Runtime state in distribution: {name}")
                if path.suffix in FORBIDDEN_SUFFIXES or path.name.startswith(".env"):
                    raise ValueError(f"Private/runtime file in distribution: {name}")
            audit_skill_example(archive, set(names))
            required = set(required_runtime_assets(Path(__file__).resolve().parents[1]).values())
            if required - set(names):
                raise ValueError(f"Distribution is missing runtime assets: {sorted(required - set(names))}")
        print(json.dumps({"wheel": wheel.name, "files": len(names), "bytes": wheel.stat().st_size,
                          "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(), "layout_audit": "passed"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
