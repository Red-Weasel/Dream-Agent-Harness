"""Explicit owner skill/plugin invocation; metadata discovery never opens bodies."""
from __future__ import annotations

import shlex

from . import turn_origin


class InvokedPrompt(str):
    """A server-created string carrying the exact owner-task span through input queues."""

    def __new__(cls, text: str, origin: str):
        prompt = super().__new__(cls, text)
        prompt.origin = origin
        return prompt


def _wrapped(prefix: str, task: str) -> InvokedPrompt:
    return InvokedPrompt(prefix + task, f'{turn_origin.INVOKED}:{len(prefix)}:{len(task)}')


def expand_invocation(text: str) -> str:
    if not text.startswith(('/skill ', '/plugin ')):
        return text
    command, rest = text.split(' ', 1)
    lexer = shlex.shlex(rest, posix=True)
    lexer.whitespace += ''.join({char for char in rest if char.isspace()})
    lexer.whitespace_split = True
    lexer.commenters = ''
    try:
        name = next(lexer)
    except StopIteration:
        raise ValueError('Choose a skill or plugin and add your task.')
    except ValueError as exc:
        raise ValueError('The skill or plugin name has an unfinished quote or escape. Close it, then add your task.') from exc
    # shlex's token positions include the separating whitespace; preserve task
    # quotes/newlines instead of round-tripping the whole prompt as shell tokens.
    task = rest[lexer.instream.tell():].strip()
    if not task and command != '/skill':
        raise ValueError('Add your task after the skill or plugin name.')
    # DREAM-826: a skill is invoked with or without a task. Some are a way of working that the owner switches on
    # ("/thinking-out-loud") and follows with ordinary messages.
    start = ('' if task else 'No task came with it. Begin now: if this skill sets a way of working, adopt it and say '
             'so in one line; if it needs a task, ask the owner for it.\n')
    from ..tools.installed_skill_tools import installed
    from ..skills import loader
    if command == '/skill':
        matches = [s for s in installed() if s.name == name]
        if not matches and ':' in name:
            # DREAM-792: a skill shipped by a connected app, named app:skill. One of Dream's own skills of that
            # name is found above and wins. Nothing is fetched or allowed here: the model opens it, the owner
            # is asked then if it is a remote app's, and it is verified as it is read.
            from .. import mcp_skills
            if mcp_skills.is_live(name):
                return _wrapped(
                    f"The owner asked for the skill {name.lower()}, which a connected app ships. Open it with "
                    f"skill_open(name=\"{name.lower()}\") and use it within the existing permissions.\n{start}\n"
                    + ('Owner task:\n' if task else ''), task)
        if len(matches) != 1:
            raise ValueError('That skill is not enabled in this session. Choose it from the slash menu.')
        skill = matches[0]
        body = loader.load_body(skill)
        if isinstance(body, loader.SkillReadFailure):
            raise ValueError('The selected skill could not be opened.')
        return _wrapped(
            f'The owner explicitly invoked the enabled skill {name}. Use this procedure within the existing permissions.\n'
            f'{start}Skill directory: {skill.root}\n\n{body}\n' + ('\nOwner task:\n' if task else ''), task)
    from .. import plugins
    matches = [p for p in plugins.loaded() if p.name == name and p.enabled]
    if len(matches) != 1:
        raise ValueError('That plugin is not enabled. Review it in Settings before use.')
    plugin = matches[0]
    return _wrapped(f'The owner explicitly invoked the enabled plugin {plugin.name}: {plugin.description}.\n'
            f'Use its available capabilities ({", ".join(plugin.parts) or "none declared"}). '
            'Discover and open the relevant skill or tool when needed; existing permissions still apply.\n\n'
            'Owner task:\n', task)


def named_invocation(name: str, task: str = ''):
    """DREAM-826: `/name task` for the enabled skill or plugin called `name`, which is how the slash menu shows
    them ("/thinking-out-loud"); None when nothing enabled is called that. The owner typed the name out instead of
    choosing it, the line reached the command reader as an unknown command, and nothing was said in the chat."""
    from ..tools.installed_skill_tools import installed
    wanted = name.casefold()
    skills = [s.name for s in installed() if s.name.casefold() == wanted]
    if not skills and ':' in name:
        from .. import mcp_skills
        skills = [name] if mcp_skills.is_live(name) else []
    if len(skills) == 1:
        return expand_invocation('/skill ' + shlex.quote(skills[0]) + ' ' + task)
    from .. import plugins
    found = [p.name for p in plugins.loaded() if p.enabled and p.name.casefold() == wanted]
    if len(found) == 1 and task:
        return expand_invocation('/plugin ' + shlex.quote(found[0]) + ' ' + task)
    return None


def expand_scheduled_skill(text: str) -> str:
    """Expand only enabled auto-invocable skills; every other slash is model text.

    The caller must send the return value directly as a generated turn, never
    route it through the owner command dispatcher.
    """
    if not isinstance(text,str) or not text.startswith('/'):
        return text
    try:
        words=shlex.split(text)
        if not words:return text
        name=words[1] if words[0]=='/skill' and len(words)>1 else words[0][1:]
        # Built-in management commands always remain literal, even if a skill
        # attempts to shadow one of them.
        from ..tui.terminal_commands import COMMANDS
        if words[0][1:] in COMMANDS and words[0]!='/skill':
            return text
        from ..tools.installed_skill_tools import installed
        matches=[s for s in installed(refresh=True) if s.name==name and not s.disable_model_invocation]
        if len(matches)!=1:return text
        # /skill needs a task. A bare scheduled skill receives its own recurring
        # directive as the task without executing any nested slash command.
        rest=text[len('/skill '):].strip() if words[0]=='/skill' else text[1:]
        lexer=shlex.shlex(rest,posix=True);lexer.whitespace_split=True;lexer.commenters='';next(lexer)
        task=rest[lexer.instream.tell():].strip() or 'Carry out this scheduled skill within the already authorized task scope.'
        return expand_invocation('/skill '+shlex.quote(name)+' '+task)
    except (ValueError,StopIteration,OSError):
        return text
