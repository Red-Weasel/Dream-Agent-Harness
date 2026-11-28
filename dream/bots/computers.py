"""Owner-facing private computers; authorization stays outside the container.

The host owns membership and the agent/human handoff. The Docker adapter owns
container identity, resource bounds and capability enforcement inside its gateway.
No Docker address or administration secret is returned to a page or model.
"""
from __future__ import annotations

import asyncio
import inspect
import time
from typing import Callable


class ComputerConflict(ValueError):
    pass


class Computers:
    def __init__(self, store, runtime=None, *, busy: Callable[[str], bool] | None = None,
                 changed: Callable[[str], None] | None = None,
                 policy_changed: Callable[[str], None] | None = None, protected_runtime=None):
        self.store = store
        if runtime is None:
            from .computer_runtime import DockerComputerRuntime
            # mkdir(parents=True) applies mode only to the leaf. Create the
            # private Bots parent first so .computers cannot give it the umask's
            # broader default permissions on a fresh installation.
            store.root().mkdir(mode=0o700, parents=True, exist_ok=True)
            runtime = DockerComputerRuntime(store.root() / ".computers")
        self.runtime = runtime
        from .computer_policy import ComputerPolicy
        self.policy = ComputerPolicy(store.root()) if hasattr(store, 'root') else None
        self._protected_runtime = protected_runtime
        self._protected_ready: set[str] = set()
        self.policy_changed = policy_changed or (lambda _bot: None)
        self.busy = busy or (lambda _bot: True)  # host must explicitly establish safe takeover
        self.changed = changed or (lambda _bot: None)
        self._human: dict[str, tuple[str, float]] = {}
        self._taking: set[str] = set()
        self._locks: dict[str, asyncio.Lock] = {}

    def _bot(self, bot_id):
        try:
            return self.store.get(bot_id)
        except (KeyError, TypeError):
            raise ValueError("That bot no longer exists. Reload the page.") from None

    def controlled(self, bot_id):
        lease = self._human.get(bot_id)
        if lease and lease[1] <= time.monotonic():
            self._human.pop(bot_id, None)
            lease = None
        return (bot_id in self._taking or lease is not None
                or self.selection(bot_id)['mode'] == 'protected' and bot_id not in self._protected_ready)

    def selection(self, bot_id):
        return self.policy.read(bot_id) if self.policy else {'mode': 'normal', 'revision': 0}

    def _runtime(self, bot_id):
        if self.selection(bot_id)['mode'] == 'normal':
            return self.runtime
        if self._protected_runtime is None:
            from .computer_runtime import DockerComputerRuntime
            self._protected_runtime = DockerComputerRuntime(self.store.root() / '.protected-computers', protected=True)
        return self._protected_runtime

    @staticmethod
    async def _invoke_runtime(runtime, method, *args, **kwargs):
        result = getattr(runtime, method)(*args, **kwargs)
        return await result if inspect.isawaitable(result) else result

    async def _call(self, method, *args, **kwargs):
        bot_id = args[0]
        selected = self.selection(bot_id)
        result = await self._invoke_runtime(self._runtime(bot_id), method, *args, **kwargs)
        self._bot(bot_id)
        if self.selection(bot_id) != selected:
            raise ComputerConflict('Computer mode changed. Reopen this computer.')
        return result

    async def _status(self, bot_id):
        self.controlled(bot_id)  # prune expired owner leases before reporting
        selected = self.selection(bot_id)
        result = await self._call('status', bot_id)
        if selected['mode'] == 'protected' and result.get('login_required', True):
            self._protected_ready.discard(bot_id)
        return {**result, 'mode': selected['mode'], 'mode_revision': selected['revision'],
                'login_required': selected['mode'] == 'protected' and bot_id not in self._protected_ready,
                'approved_origin': result.get('approved_origin') if bot_id in self._protected_ready else None,
                'human_control': bot_id in self._human or bot_id in self._taking}

    async def _set_mode(self, bot_id, payload):
        async with self._locks.setdefault(bot_id, asyncio.Lock()):
            self._bot(bot_id)
            self.controlled(bot_id)
            if self.policy is None:
                raise ValueError('This computer has no persistent mode configuration.')
            if self.busy(bot_id) or bot_id in self._taking or bot_id in self._human:
                raise ComputerConflict('Stop the bot and release computer control before changing mode.')
            selected = self.selection(bot_id)
            mode, revision = payload.get('mode'), payload.get('expected_revision')
            if mode != 'normal' or type(revision) is not int:           # DREAM-731: the one kind there is
                raise ValueError('A bot has one kind of computer.')
            if revision != selected['revision']:
                raise ComputerConflict('Computer mode changed. Refresh before choosing again.')
            if mode != selected['mode']:
                self._taking.add(bot_id)
                try:
                    runtime = self._runtime(bot_id)
                    if await self._invoke_runtime(runtime, 'registered', bot_id):
                        await self._invoke_runtime(runtime, 'stop', bot_id)
                    if self.busy(bot_id):
                        raise ComputerConflict('Stop the bot before changing computer mode.')
                    self._bot(bot_id)
                    self._protected_ready.discard(bot_id)
                    self.policy.write(bot_id, mode, expected_revision=revision)
                    self.policy_changed(bot_id)
                finally:
                    self._taking.discard(bot_id)
                    self.changed(bot_id)
            return await self._status(bot_id)

    async def _update(self, bot_id, payload):
        async with self._locks.setdefault(bot_id, asyncio.Lock()):
            self._bot(bot_id)
            self.controlled(bot_id)
            selected = self.selection(bot_id)
            if type(payload.get('expected_revision')) is not int or payload['expected_revision'] != selected['revision']:
                raise ComputerConflict('Computer mode changed. Refresh before updating.')
            if payload.get('acknowledge_disposable_state') is not True:
                raise ValueError('Confirm replacement of disposable computer state; the home and browser profile are preserved.')
            if self.busy(bot_id) or bot_id in self._taking or bot_id in self._human:
                raise ComputerConflict('Stop the bot and release computer control before updating.')
            self._taking.add(bot_id)
            def ready():
                self._bot(bot_id)
                if self.busy(bot_id) or self.selection(bot_id) != selected or bot_id in self._human:
                    raise ComputerConflict('Computer or bot state changed. Refresh before updating.')
            try:
                result = await self._call('update', bot_id,
                    expected_image_id=payload.get('expected_image_id'),
                    expected_available_image_id=payload.get('expected_available_image_id'), ready=ready)
                self._protected_ready.discard(bot_id)
                return {**result, 'mode': selected['mode'], 'mode_revision': selected['revision']}
            finally:
                self._taking.discard(bot_id)
                self.changed(bot_id)

    async def _complete_login(self, bot_id, payload):
        async with self._locks.setdefault(bot_id, asyncio.Lock()):
            if self.selection(bot_id)['mode'] != 'protected':
                raise ValueError('Choose Protected browser first.')
            cap = await self._capability(bot_id, payload, control=True)
            if self._human.get(bot_id, (None,))[0] != cap or self.busy(bot_id):
                raise ComputerConflict('Take control again before finishing sign-in.')
            await self._call('complete_login', bot_id, cap, payload.get('origin'))
            # A consumed capability cannot approve a later attempt. Gateway's
            # serialized completion revokes control before reporting success.
            if self._human.get(bot_id, (None,))[0] != cap:
                raise ComputerConflict('The sign-in attempt changed. Take control again.')
            self._human.pop(bot_id, None)
            self._protected_ready.add(bot_id)
            try:
                result = await self._status(bot_id)
            except BaseException:
                self._protected_ready.discard(bot_id)
                raise
            self.changed(bot_id)
            return result

    async def _capability(self, bot_id, payload, *, control=False):
        cap = payload.get("capability")
        if not isinstance(cap, str) or not cap or len(cap) > 512:
            raise ValueError("Open this computer again to get a current viewing session.")
        result = await self._call("validate_session", bot_id, cap, control=control)
        if isinstance(result, dict) and not result.get("valid", True) or result is False:
            raise ValueError("This computer session has expired. Open it again.")
        return cap

    async def action(self, bot_id, payload):
        self._bot(bot_id)
        if not isinstance(payload, dict):
            raise ValueError("Computer action must be an object.")
        op = payload.get("op")
        if not isinstance(op, str):
            raise ValueError("Computer action needs an operation name.")
        if op == "status":
            return await self._status(bot_id)
        if op == 'set_mode':
            return await self._set_mode(bot_id, payload)
        if op == 'update':
            return await self._update(bot_id, payload)
        if op == 'complete_login':                                      # DREAM-731: protected sign-in is gone
            raise ValueError('Unknown computer operation.')
        if op == "start":
            async with self._locks.setdefault(bot_id, asyncio.Lock()):
                self._bot(bot_id)
                return await self._call("provision", bot_id)
        if op == "session":
            control = payload.get("control", False)
            if type(control) is not bool:
                raise ValueError("Choose a viewing or control session.")
            async with self._locks.setdefault(bot_id, asyncio.Lock()):
                if control:
                    self.controlled(bot_id)
                    if self.busy(bot_id) or bot_id in self._taking or bot_id in self._human:
                        raise ComputerConflict("Stop the bot and release any existing control session first.")
                    self._taking.add(bot_id)
                    self._protected_ready.discard(bot_id)
                try:
                    result = await self._call("screen_session", bot_id, control=control)
                    if control:
                        # Provisioning can yield: recheck before granting input.
                        if self.busy(bot_id):
                            await self._call("release_control", bot_id)
                            raise ComputerConflict("Stop the bot before taking control.")
                        self._human[bot_id] = (result["capability"], time.monotonic() + result["expires_in"])
                    return result
                finally:
                    self._taking.discard(bot_id)
                    self.changed(bot_id)
        if op == "release_all":
            # Explicit owner action recovers a browser crash/lost tab. This is
            # never exposed as an agent tool or performed on reconnect.
            async with self._locks.setdefault(bot_id, asyncio.Lock()):
                if self.busy(bot_id):
                    raise ComputerConflict("Stop the bot before releasing computer control.")
                await self._call("release_control", bot_id)
                self._human.pop(bot_id, None)
                self.changed(bot_id)
                return {"released": True}
        if op == "release":
            async with self._locks.setdefault(bot_id, asyncio.Lock()):
                cap = await self._capability(bot_id, payload, control=True)
                if self._human.get(bot_id, (None,))[0] != cap:
                    raise ComputerConflict("This control session has already been released.")
                await self._call("release_control", bot_id)
                self._human.pop(bot_id, None)
                self.changed(bot_id)
                return {"released": True}
        if op == "end_session":
            async with self._locks.setdefault(bot_id, asyncio.Lock()):
                given = payload.get("capability")
                try:
                    cap = await self._capability(bot_id, payload)
                    await self._call("revoke_session", bot_id, cap)
                except Exception:
                    # DREAM-731: the owner's control session had already ended (its view closed first, its time ran
                    # out, the computer restarted). Ending it again is done, not an error; above all the hold it
                    # left is let go, or the bot stayed "under your control" and refused work for 15 minutes.
                    if isinstance(given, str) and given and self._human.get(bot_id, (None,))[0] == given:
                        self._human.pop(bot_id, None)
                        self.changed(bot_id)
                        return {"released": True}
                    raise
                if self._human.get(bot_id, (None,))[0] == cap:
                    self._human.pop(bot_id, None)
                    self.changed(bot_id)
                return {"released": True}
        if op == "stop":
            async with self._locks.setdefault(bot_id, asyncio.Lock()):
                if self.busy(bot_id):
                    raise ComputerConflict("Stop the bot before stopping its computer.")
                await self._call("stop", bot_id)
                self._human.pop(bot_id, None)
                self._protected_ready.discard(bot_id)
                self.changed(bot_id)
                return {"state": "stopped"}
        cap = await self._capability(bot_id, payload, control=op not in {"files", "read"})
        if op == "input":
            events = payload.get("events")
            if not isinstance(events, list) or not 1 <= len(events) <= 32:
                raise ValueError("Send between one and 32 computer actions.")
            events = [dict(event, steps=event.get("clicks", event.get("steps", 1)))
                      if isinstance(event, dict) and event.get("type") == "scroll" else event for event in events]
            return await self._call("actions", bot_id, events, capability=cap)
        if op == "browser":
            return await self._call("browser", bot_id, "navigate", {"url": payload.get("url")}, capability=cap)
        if op == "execute":
            command = payload.get("command")
            if not isinstance(command, str) or not command.strip() or len(command) > 16_000:
                raise ValueError("Enter a command of at most 16,000 characters.")
            result = await self._call("execute", bot_id, ["bash", "-lc", command], timeout=30, capability=cap)
            return {**result, "exit_code": result.get("code")}
        if op == "launch":
            app = payload.get("app")
            if app not in {"browser", "terminal", "files"}:
                raise ValueError("Choose Browser, Terminal or Files.")
            return await self._call("launch", bot_id, app, capability=cap)
        if op in {"files", "read", "write", "mkdir"}:
            path = payload.get("path", "")
            if not isinstance(path, str) or len(path) > 4096:
                raise ValueError("Enter a computer file path.")
            result = await self._call("files", bot_id, "list" if op == "files" else op,
                                      path, data=payload.get("data"), capability=cap)
            if op == "files":
                return {"entries": [{"name": row["name"], "path": "/".join((path.rstrip("/"), row["name"])).lstrip("/"),
                                     "type": "directory" if row.get("directory") else "file", "size": row.get("size"),
                                     "symlink": row.get("symlink", False)} for row in result["files"]]}
            if op == "read":
                return {**result, "name": path.rsplit("/", 1)[-1], "mime": "application/octet-stream"}
            return result
        raise ValueError("Unknown computer action.")

    async def screen(self, bot_id, capability):
        self._bot(bot_id)
        await self._capability(bot_id, {"capability": capability})
        if self.selection(bot_id)['mode'] == 'protected':
            return await self._call('observe', bot_id, capability=capability)
        return await self._call("observe", bot_id)

    async def agent_action(self, bot_id, op, payload):
        """Membership and human control checked on every tool call, including cached tools."""
        self._bot(bot_id)
        if self.selection(bot_id)['mode'] == 'protected':
            async with self._locks.setdefault(bot_id, asyncio.Lock()):
                if self.controlled(bot_id):
                    raise ComputerConflict('Protected browser is paused. Ask the owner to finish sign-in in Computer.')
                if op not in {'start', 'browser'}:
                    raise ComputerConflict('Protected browser permits page controls only; screen, shell and files are unavailable.')
                if op == 'start':
                    return await self._status(bot_id)
                # Never forward model-supplied capabilities to the owner lane.
                result = await self._call('browser', bot_id, payload.get('command'), payload.get('args') or {})
                if self.controlled(bot_id):
                    raise ComputerConflict('Protected browser was paused. No page content was returned.')
                return result
        readonly = (op == "observe" or op == "browser" and payload.get("command") == "snapshot"
                    or op == "files" and payload.get("operation") in {"list", "read"})
        if not readonly and self.controlled(bot_id):
            raise ComputerConflict("The owner has control. Wait until they release the computer.")
        if op == "start":
            return await self.action(bot_id, {"op": "start"})
        if op == "observe":
            return await self._call("observe", bot_id)
        if op == "actions":
            return await self._call("actions", bot_id, payload.get("actions"))
        if op == "browser":
            return await self._call("browser", bot_id, payload.get("command"), payload.get("args") or {})
        if op == "execute":
            command = payload.get("command")
            if not isinstance(command, str) or not command.strip() or len(command) > 16_000:
                raise ValueError("Enter a command of at most 16,000 characters.")
            return await self._call("execute", bot_id, ["bash", "-lc", command], timeout=30)
        if op == "files":
            if payload.get("operation") not in {"list", "read", "write", "mkdir"}:
                raise ValueError("Unknown computer file operation.")
            return await self._call("files", bot_id, payload["operation"], payload.get("path", ""),
                                    data=payload.get("data"))
        raise ValueError("Unknown agent computer operation.")

    async def close(self):
        results = await asyncio.gather(*(self._invoke_runtime(runtime, 'close')
            for runtime in (self.runtime, self._protected_runtime) if runtime is not None), return_exceptions=True)
        self._human.clear()
        self._taking.clear()
        self._protected_ready.clear()
        for result in results:
            if isinstance(result, BaseException):
                raise result

    async def detach(self, bot_id):
        """Stop a deleted bot's computer, retain its home, and release host state."""
        async with self._locks.setdefault(bot_id, asyncio.Lock()):
            # A host restart may not have opened the selected runtime yet.
            # Deletion still has to stop that Bot's registered protected computer.
            self._runtime(bot_id)
            for runtime in (self.runtime, self._protected_runtime):
                if runtime is not None and await self._invoke_runtime(runtime, 'registered', bot_id):
                    await self._invoke_runtime(runtime, 'stop', bot_id)
            self._human.pop(bot_id, None)
            self._taking.discard(bot_id)
            self._protected_ready.discard(bot_id)
            self.changed(bot_id)
        self._locks.pop(bot_id, None)
