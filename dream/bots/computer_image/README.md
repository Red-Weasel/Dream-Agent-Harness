# Dream private computer image

Build explicitly with `docker build -t dream-computer:1 dream/bots/computer_image`.
Dream never pulls/builds an image implicitly during a bot turn. Each bot receives
an independently labelled persistent home volume. The host adapter publishes
only the authenticated screen gateway on an ephemeral IPv4 loopback port.
CDP and both RFB listeners stay inside the container loopback interface.

For optional Protected browser, build a separate tag without replacing the normal
image:

```bash
docker build --load --target brave -t dream-computer-protected:1 dream/bots/computer_image
```

The protected runtime selects this tag and requires
`DREAM_COMPUTER_PROTECTED=1` plus gateway protocol1. Its labelled persistent home
uses a different namespace, and `.protected-browser-profile` is never mounted
into a normal computer. Startup refuses an unmarked pre-existing protected
profile; it disables password saving/autofill/extensions/sync while retaining
website cookies. Old images cannot qualify by simply setting a UI toggle.
`protected_browser.py` is a fixed broker: owner-only manual sign-in followed by
explicit exact HTTPS origin approval and document-bound page controls. Agent
screen/shell/files/desktop and host tools are disabled for that Bot session.
It does not provide a password vault or defend against trusted host programs or
other full-access Bots. See [website login behavior](../../../docs/bots.md#website-logins-and-protected-browser)
for lifecycle, compatibility and account-action limits.

The default image provides Brave for page automation and Firefox ESR for manual
browsing, with separate persistent profiles and desktop shortcuts. Brave's CDP
endpoint remains the automation target; installing Firefox does not change that
contract. `--target chromium` retains the explicit Chromium recovery build.

All automatic startup, desktop shortcut and browser-relaunch paths share
`launch-browser.sh`. Normal mode opens the browser's internal New Tab page;
protected sign-in opens `about:blank`. Every normal Brave, Chromium and Firefox
window opens maximized above the toolbar, with its tabs and address bar: the
first one, a second one (Ctrl+N), one a page or CDP opens, and the one restored
after a restart. Desktop setup writes three rules for this at the top of
`~/.fluxbox/apps` on every start (window class plus the role `browser`, with
`[Maximized] {yes}`), so a retained home is repaired the next time it starts on
this image. Fluxbox applies a rule once, as the window appears: the owner can
still restore or resize a window, and it is not forced back. Pop-ups, file
pickers and permission dialogs have another role or class and keep their size;
the launcher's own maximize request skips them for the same reason.
Fluxbox uses only the first rule that matches a window, so Dream's rules come
first; any other rule in the file is kept as written, but one that also matches
a normal browser window no longer applies to it. The launcher additionally makes
one bounded maximize request for the window it starts, and when the profile is
already running it uses its verified private loopback CDP connection to create
and maximize one identified new window instead of guessing which window Chromium
forwarded to. Profile initialization is serialized only until browser readiness,
not for the browser's lifetime. The launch size stays 1200×700 on the 1280×800
desktop: Chromium applies it to every window it opens, so it is the size of a
pop-up and of a window the owner restores, and a larger one pushes a pop-up's
title bar off the screen.
No per-bot profile preferences or saved tabs are reset. Fluxbox's bottom Workspace
bar switches virtual desktops and displays application windows, not browser tabs.

When a bot asks the gateway to open the browser and it is closed, the gateway
starts it and waits until its windows have stayed the same for half a second
before bringing the front one forward: a restored session opens several windows
in turn and each takes the focus. It then checks the focus and looks again, up to
three times, if another window took it. The answer is an error only when no
normal browser window appears within about three seconds or none can be focused.

GTK file pickers (Brave's Open File and upload dialogs, Firefox's own) open at
900×560. GTK would size them 1200×900 from the font, taller than the 800 px
screen, and Fluxbox does not shrink a dialog to fit. `start.sh` selects GLib's
keyfile settings backend and desktop setup writes the size to
`~/.config/glib-2.0/settings/keyfile` on every start when none is saved or the
saved one is larger than the work area; a size the owner chose that fits is kept.
Settings an older home saved through dconf are no longer read.

The visible Brave/Chromium runs with `--no-sandbox` inside the unprivileged Docker
boundary. The browser's start-up banner about that flag is hidden by a managed
policy in the image (`CommandLineFlagSecurityWarningsEnabled: false` in
`/etc/brave/policies/managed/dream-computer.json` and the Chromium equivalent);
Brave's policy file also sets `BraveP3AEnabled: false`, which turns off its usage
analytics and the notice about them. Hiding the banner changes nothing else: the
flag is still passed, the browser's inner sandbox is still off, and
`brave://policy` and "Managed by your organization" in the menu show the policy.
The warning itself was real, not an environment error or a claim that the
browser's inner sandbox is enabled. Under the current default restrictions, a
2026-10-17 disposable test without `--no-sandbox` failed namespace creation; using
only `--disable-setuid-sandbox` failed with No usable sandbox. Tests did not relax
seccomp, add capabilities or run privileged. A 2026-11-22 disposable test showed
Brave does start without `--no-sandbox` when Docker's seccomp profile additionally
allows `clone`/`unshare` of new namespaces and `chroot`; that widens what any
program in the container may ask of the host kernel and was not adopted.
See [Chromium's Linux sandbox](https://chromium.googlesource.com/chromium/src/+/main/sandbox/linux)
and [Docker seccomp](https://docs.docker.com/engine/security/seccomp/). Docker's
outer boundary does not supply per-renderer isolation within this bot's profile
and work files. This image must never run privileged, with host networking or with host
credentials, Docker sockets, devices or display mounts. Docker's default bridge
permits outbound internet **and access to reachable private networks**. Deployment
network policy must restrict that when required. Docker desktop isolation does
not itself promise outbound network isolation or a disk quota for named volumes.

`page_browser.py` is copied from Rakazo's Apache-2.0 licensed
`infra/sandboxes/computer/rakazo-page-browser` (2026-10-16 source checkout).
Its license is included as `RAKAZO-LICENSE`. The remaining files are Dream's
implementation. The image contains Debian packages under their respective
licenses, including noVNC (MPL-2.0); their packaged notices remain in the image.

Control leases coordinate the owner and its bot. They do not stop arbitrary code
already running as that desktop user from operating its own X display. Likewise,
container-provided HTML/JavaScript must never be treated as trusted owner-origin
code by the host proxy. Use a separate origin, a suitably sandboxed viewer, or a
host-owned noVNC bundle. PNG observation and validated input endpoints avoid
executing container-provided browser code in the host application's origin.

The desktop uses Debian bookworm, Fluxbox and PCManFM, sharing the host kernel
through Docker rather than booting a virtual machine. PCManFM renders the supplied
`wallpaper.jpg`; Fluxbox uses the image's self-contained dark frame theme. Startup
updates only owned appearance keys, removing stale wallpaper commands/overlays
while preserving other preferences and desktop icon positions. The supplied
wallpaper is a plain dark background made for this repository; replace it with any
1920x1200 image of your own.

Build a separate candidate tag before replacing an installed image. Existing
containers retain their original image until recreated; restarting one is not an
image upgrade. Preserve each named home volume when recreating its container.
Rollback means recreating with the previous retained image ID and the same home
volume; browser profiles/work files are not deleted by desktop setup. Appearance
preferences can be changed again through the desktop after startup. Neither
browser installation nor this theme establishes a fix for a browser SIGTRAP or a
gateway 503: those need container logs and a real smoke test under the runtime's
resource limits.

The host defaults to a 512-task cgroup limit because browser threads also count
as tasks. An owned legacy computer at 256 is upgraded in place on provision,
with the effective limit checked afterward. Memory, CPU and isolation settings
remain enforced; a failed update does not silently proceed.
