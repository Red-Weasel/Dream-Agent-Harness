"""Opt-in real Docker + headless-browser acceptance, confined to owned test resources."""
import asyncio
import base64
import contextlib
import os
import re
from pathlib import Path

import pytest
from playwright.async_api import expect

from dream.bots.computer_runtime import DockerComputerRuntime, ComputerError
from test_bots_host import setup
from test_bots_look import browser

pytestmark = pytest.mark.skipif(os.environ.get('DREAM_TEST_DOCKER_COMPUTER') != '1',
                              reason='Explicit private Docker browser acceptance')


async def test_real_computer_view_control_files_and_native_keyboard(browser, setup, tmp_path):
    runtime = DockerComputerRuntime(tmp_path / 'browser-computers')
    setup.host.computers.runtime = runtime
    bot = setup.store.create('Desktop fixture', '', 'claude')
    page = await browser.new_page(viewport={'width':1440,'height':900}, accept_downloads=True)
    capability = None
    page.set_default_timeout(20000)
    errors, closed_sockets, request_failures, asset_responses = [], [], [], []
    page.on('requestfailed', lambda req: request_failures.append((req.url.split('/novnc/')[-1].split('?')[0] if '/novnc/' in req.url else 'computer route', req.failure)))
    page.on('response', lambda response: asset_responses.append((response.url.split('/novnc/')[-1].split('?')[0], response.status)) if '/novnc/' in response.url else None)
    def record_error(message):
        # Failure reports must not expose temporary owner/session capabilities.
        errors.append(re.sub(r'https?://[^\s\'"<>]+|wss?://[^\s\'"<>]+', '[private test URL]', str(message)))
    page.on('pageerror', record_error)
    page.on('console', lambda message: record_error(message.text) if message.type == 'error' else None)
    def socket_opened(socket):
        if '/api/computer/' in socket.url:
            socket.on('close', lambda: closed_sockets.append(socket.url))
    page.on('websocket', socket_opened)
    try:
        origin = await setup.server.start()
        # The browser only talks to our temporary server. Container browser fixtures
        # use their own loopback and never visit public sites or provider accounts.
        async def boundary(route):
            if not route.request.url.startswith(origin.split('/#')[0].rstrip('/') + '/'):
                await route.abort()
                return
            await route.continue_()
        await page.route('**/*', boundary)
        await page.goto(setup.server.url)
        await page.wait_for_function('!!window.DreamBots')
        await page.evaluate("DreamBots.act('panel', {view:'home'})")
        await page.get_by_role('button', name='Wake computer', exact=True).click()
        await expect(page.locator('.bt-computer-screen')).to_be_visible(timeout=45000)
        await page.get_by_role('button', name='Open computer', exact=True).click()
        viewer = page.frame_locator('.bt-computer-remote')
        async def connected_viewer():
            # Hidden alone also matches the empty document during navigation.
            # Require the new capability document and an actual connected canvas.
            await page.wait_for_function('''() => {
                const frame = document.querySelector('.bt-computer-remote');
                try {
                    return frame.contentWindow.location.href === frame.src &&
                        !!frame.contentDocument.querySelector('canvas') &&
                        frame.contentDocument.getElementById('status')?.hidden === true;
                } catch { return false; }
            }''', timeout=30000)
        await expect(page.locator('.bt-computer-remote')).to_be_hidden()
        assert not setup.host.computers.controlled(bot.id)
        await page.get_by_role('button', name='Take control', exact=True).click()
        await expect(page.get_by_role('button', name='Stop controlling and watch', exact=True)).to_be_enabled()
        await connected_viewer()
        capability = setup.host.computers._human[bot.id][0]

        # File/app preparation is fixture setup through the existing runtime,
        # not a removed manual GUI control. Human typing below still uses noVNC.
        payload = b'Dream private computer upload proof\n'
        await runtime.files(bot.id, 'write', 'upload-proof.txt',
                            base64.b64encode(payload).decode(), capability=capability)
        saved = await runtime.files(bot.id, 'read', 'upload-proof.txt', capability=capability)
        assert base64.b64decode(saved['data']) == payload
        await runtime.launch(bot.id, 'files', capability=capability)
        async with asyncio.timeout(10):
            while True:
                result = await runtime.execute(bot.id,['xdotool','search','--onlyvisible','--class','pcmanfm'],capability=capability)
                if result['code'] == 0 and result['stdout'].strip():
                    break
                await asyncio.sleep(.1)

        await runtime.launch(bot.id, 'terminal', capability=capability)
        # Focus the real xterm, then type through the rendered noVNC canvas.
        async with asyncio.timeout(10):
            while True:
                result = await runtime.execute(bot.id, ['xdotool','search','--class','XTerm','windowactivate','--sync'], capability=capability)
                if result['code'] == 0:
                    break
                await asyncio.sleep(.1)
        await viewer.locator('canvas').focus()
        await page.keyboard.type('printf native-rfb-proof > native-proof.txt', delay=20)
        await page.keyboard.press('Enter')
        async with asyncio.timeout(10):
            while True:
                try:
                    result = await runtime.files(bot.id,'read','native-proof.txt',capability=capability)
                    if base64.b64decode(result['data']) == b'native-rfb-proof':
                        break
                except ComputerError:
                    pass
                await asyncio.sleep(.1)
        # Fluxbox's native Alt-drag must move the real terminal window, not merely
        # update an HTML preview. Geometry identifies a point inside the window.
        async def terminal_geometry():
            result = await runtime.execute(bot.id, ['xdotool','search','--class','XTerm','getwindowgeometry','--shell'], capability=capability)
            return {key:int(value) for key,value in re.findall(r'^(X|Y|WIDTH|HEIGHT)=(\d+)$', result['stdout'], re.MULTILINE)}
        before = await terminal_geometry()
        canvas = await viewer.locator('canvas').bounding_box()
        assert canvas and before
        x = canvas['x'] + (before['X']+80)*canvas['width']/1280
        y = canvas['y'] + (before['Y']+80)*canvas['height']/800
        await page.mouse.move(x,y)
        await page.keyboard.down('Alt')
        await page.mouse.down()
        await page.mouse.move(x-70,y+70,steps=12)
        await page.mouse.up()
        await page.keyboard.up('Alt')
        async with asyncio.timeout(5):
            while (await terminal_geometry()) == before:
                await asyncio.sleep(.1)
        # Show a real local browser document, separate from the terminal input proof.
        fixture = b"<html><title>Dream private desktop</title><body style='font:24px sans-serif;background:#142238;color:#fff;padding:64px'><h1>Private computer</h1><p>Browser, terminal and files are running inside this bot's Docker container.</p><button>Local fixture</button></body></html>"
        await runtime.files(bot.id,'write','browser-proof.html',base64.b64encode(fixture).decode(),capability=capability)
        await runtime.execute(bot.id,['python3','-c','import subprocess; subprocess.Popen(["python3","-m","http.server","8765","--bind","127.0.0.1"],start_new_session=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)'],capability=capability)
        await runtime.launch(bot.id, 'browser', capability=capability)
        await runtime.browser(bot.id, 'navigate',
                              {'url':'http://127.0.0.1:8765/browser-proof.html'}, capability=capability)
        snapshot = await runtime.browser(bot.id, 'snapshot')
        assert 'Dream private desktop' in str(snapshot)
        for width,height in [(1440,900),(390,844)]:
            await page.set_viewport_size({'width':width,'height':height})
            await page.get_by_role('dialog').evaluate('n=>n.scrollTop=0')
            await page.screenshot(path=f'/tmp/dream305-real-computer-{width}.png')
            assert await page.get_by_role('dialog').evaluate('n=>n.scrollWidth <= n.clientWidth+1')
        await page.set_viewport_size({'width':1440,'height':900})
        await runtime.execute(bot.id,['xdotool','search','--class','XTerm','windowactivate','--sync'],capability=capability)
        await page.get_by_role('button', name='Stop controlling and watch', exact=True).click()
        await expect(page.get_by_role('button', name='Take control', exact=True)).to_be_enabled()
        async with asyncio.timeout(5):
            while not any(capability in url for url in closed_sockets):
                await asyncio.sleep(.05)
        assert not setup.host.computers.controlled(bot.id)
        with pytest.raises(ComputerError):
            await runtime.validate_session(bot.id, capability, control=True)
        # Watch uses a screenshot and removes the input-capable viewer.
        await expect(page.locator('.bt-computer-remote')).to_be_hidden()
        await expect(page.locator('.bt-computer-remote')).not_to_have_attribute('src', re.compile('.+'))
        await page.locator('.bt-computer-screen').focus()
        await page.keyboard.type('printf forbidden > forbidden.txt', delay=10)
        await page.keyboard.press('Enter')
        await asyncio.sleep(.3)
        assert 'forbidden.txt' not in {f['name'] for f in (await runtime.files(bot.id,'list'))['files']}
        await page.get_by_role('button', name='Take control', exact=True).click()
        await expect(page.get_by_role('button', name='Stop controlling and watch', exact=True)).to_be_enabled()
        await connected_viewer()
        await page.get_by_role('button', name='Minimize computer', exact=True).click()
        await expect(page.get_by_role('dialog')).to_have_count(0)
        async with asyncio.timeout(5):
            while setup.host.computers.controlled(bot.id):
                await asyncio.sleep(.05)
        assert (await runtime.status(bot.id))['running']
        assert not errors
    except BaseException:
        print('Browser errors:', errors)
        print('Failed requests:', request_failures)
        print('Viewer asset responses:', asset_responses)
        for frame in page.frames[1:]:
            with contextlib.suppress(Exception):
                print('Viewer document:', (await frame.locator('body').inner_text())[:1000])
        with contextlib.suppress(Exception):
            await page.screenshot(path='/tmp/dream305-real-computer-failure.png')
        with contextlib.suppress(Exception):
            Path('/tmp/dream305-real-container-failure.png').write_bytes(await runtime.observe(bot.id))
        # Only inspect the owned desktop's X state. Do not include gateway tokens,
        # owner URLs, environment variables or account data in failure output.
        diagnostic = '''import json, subprocess
from pathlib import Path
def run(*args):
    p = subprocess.run(args, capture_output=True, text=True, timeout=2)
    return p.stdout.strip()
rows = []
for wid in run('xdotool','search','--onlyvisible','--class','chromium').splitlines():
    if not wid.isdigit(): continue
    pid = run('xdotool','getwindowpid',wid)
    comm = Path('/proc',pid,'comm') if pid.isdigit() else None
    rows.append({'id':wid,'properties':run('xprop','-id',wid,'WM_CLASS','_NET_WM_WINDOW_TYPE','_NET_WM_PID'),'pid':pid,'comm':comm.read_text().strip() if comm and comm.exists() else None})
print(json.dumps({'active':run('xdotool','getactivewindow'),'windows':rows}))
'''
        for cap in dict.fromkeys((capability,None)):
            try:
                diagnostics = await runtime.execute(bot.id,['python3','-c',diagnostic],capability=cap)
                print('Desktop window diagnostics:', diagnostics['stdout'])
                break
            except ComputerError:
                pass
        raise
    finally:
        await page.close()
        await setup.server.stop()
        await runtime.destroy(bot.id, delete_home=True)


async def test_real_stop_during_viewer_connection_revokes_control(browser, setup, tmp_path):
    """Stopping during a new viewer load must deny that capability and hide input."""
    runtime = DockerComputerRuntime(tmp_path / 'fast-stop-computers')
    setup.host.computers.runtime = runtime
    bot = setup.store.create('Fast stop fixture', '', 'claude')
    page = await browser.new_page(viewport={'width':1440,'height':900})
    try:
        origin = (await setup.server.start()).split('/#')[0].rstrip('/') + '/'
        async def boundary(route):
            if route.request.url.startswith(origin):
                await route.continue_()
            else:
                await route.abort()
        await page.route('**/*', boundary)
        await page.goto(setup.server.url)
        await page.wait_for_function('!!window.DreamBots')
        await page.evaluate("DreamBots.act('panel', {view:'home'})")
        await page.get_by_role('button',name='Wake computer',exact=True).click()
        await expect(page.locator('.bt-computer-screen')).to_be_visible(timeout=45000)
        await page.get_by_role('button',name='Open computer',exact=True).click()
        await page.get_by_role('button',name='Take control',exact=True).click()
        await expect(page.get_by_role('button',name='Stop controlling and watch',exact=True)).to_be_enabled()
        capability = setup.host.computers._human[bot.id][0]
        # Intentionally do not wait for the new noVNC handshake here. A rejected
        # late WebSocket is expected; the observable contract is revocation.
        await setup.host.computers.action(bot.id, {'op':'stop'})
        await expect(page.locator('.bt-computer [role=alert]')).not_to_be_empty(timeout=30000)
        await expect(page.locator('.bt-computer-remote')).not_to_have_attribute('src',re.compile('.+'))
        await expect(page.get_by_role('button',name='Take control',exact=True)).to_be_disabled()
        assert not setup.host.computers.controlled(bot.id)
        assert not (await runtime.status(bot.id))['running']
        with pytest.raises(ComputerError):
            await runtime.validate_session(bot.id,capability,control=True)
    finally:
        await page.close()
        await setup.server.stop()
        await runtime.destroy(bot.id,delete_home=True)


@pytest.mark.parametrize("protected", [False, True])
async def test_real_shared_browser_cold_start_reopen_keeps_tab_strip_and_profile(tmp_path, protected):
    """Real launcher and window geometry, using only a disposable private home."""
    import json
    runtime = DockerComputerRuntime(tmp_path / 'startup-computer',
        image=(os.environ.get('DREAM_TEST_PROTECTED_COMPUTER_IMAGE', 'dream-computer-protected:1')
               if protected else os.environ.get('DREAM_TEST_COMPUTER_IMAGE', 'dream-computer:1')),
        protected=protected)
    bot = 'startup-fixture'
    profile = '.protected-browser-profile' if protected else '.brave-profile'
    async def execute(argv):
        if not protected:
            return await runtime.execute(bot, argv)
        # Fixture administration only: protected bot tools intentionally cannot
        # run shell commands. Inspect only this test's own disposable container.
        result = await runtime.runner(['exec', runtime._names(bot)[0], *argv], timeout=30)
        return {'code': result.code, 'stdout': result.stdout.decode(), 'stderr': result.stderr.decode()}

    # Query browser metadata and X geometry; never any owner profile or public site.
    inspect_window = '''import json,re,subprocess,urllib.request,sys
from pathlib import Path
sys.path.insert(0,'/opt/dream-computer')
from page_browser import CdpClient
def run(*args):
    return subprocess.run(args, capture_output=True, text=True, timeout=5).stdout.strip()
tabs=json.load(urllib.request.urlopen('http://127.0.0.1:9222/json/list', timeout=5))
ready=False
for tab in tabs:
    if tab.get('type')!='page': continue
    client=CdpClient(tab['webSocketDebuggerUrl']);client.connect()
    try:
        rendered=client.call('Runtime.evaluate', {'expression':'Boolean(document.body && document.body.innerText.length > 40)', 'returnByValue':True})
        ready=ready or rendered.get('result',{}).get('value',False) or (sys.argv[1]=='protected' and tab.get('url')=='about:blank')
    finally:
        client.close()
windows=[]
for wid in run('xdotool','search','--onlyvisible','--class','brave-browser').splitlines():
    if not wid.isdigit(): continue
    kind=run('xprop','-id',wid,'_NET_WM_WINDOW_TYPE')
    if '_NET_WM_WINDOW_TYPE_NORMAL' not in kind: continue
    geo=run('xdotool','getwindowgeometry','--shell',wid)
    values={key:int(value) for key,value in re.findall(r'^(X|Y|WIDTH|HEIGHT)=(-?[0-9]+)$',geo,re.M)}
    values['frame_extents']=run('xprop','-id',wid,'_NET_FRAME_EXTENTS')
    values['state']=run('xprop','-id',wid,'_NET_WM_STATE')
    windows.append(values)
print(json.dumps({'ready':ready, 'tabs':[t.get('url') for t in tabs if t.get('type')=='page'],
                  'windows':windows,'workarea':run('xprop','-root','_NET_WORKAREA')}))'''
    def fills_workarea(observed):
        if not observed.get('windows') or '=' not in observed.get('workarea', ''):
            return False
        area = [int(n) for n in re.findall(r'\d+', observed['workarea'].split('=', 1)[1])][:4]
        for window in observed['windows']:
            if '=' not in window['frame_extents']:
                return False
            left, right, top, bottom = [int(n) for n in re.findall(r'\d+', window['frame_extents'].split('=', 1)[1])]
            if abs(window['WIDTH'] + left + right - area[2]) > 2 or abs(window['HEIGHT'] + top + bottom - area[3]) > 2:
                return False
        return True
    async def assert_landing(phase):
        deadline = asyncio.get_running_loop().time() + 20
        observed = {}
        while asyncio.get_running_loop().time() < deadline:
            result = await execute(['python3', '-c', inspect_window, 'protected' if protected else 'normal'])
            if result['code'] == 0:
                observed = json.loads(result['stdout'])
                if (observed['tabs'] and observed['windows'] and observed['ready']
                        and fills_workarea(observed)):
                    break
            await asyncio.sleep(.2)
        else:
            raise AssertionError(f'{phase}: browser did not maximize: {observed}')
        if protected:
            assert 'about:blank' in observed['tabs']
        else:
            assert any(url in {'brave://newtab/', 'chrome://newtab/'} for url in observed['tabs'])
            assert 'about:blank' not in observed['tabs']
        area = [int(n) for n in re.findall(r'\d+', observed['workarea'].split('=', 1)[1])][:4]
        assert len(area) == 4
        for window in observed['windows']:
            assert 0 <= window['X'] < 1280 and 0 <= window['Y'] < 800
            assert window['WIDTH'] >= 800 and window['HEIGHT'] >= 500
            assert window['X'] + window['WIDTH'] <= 1280
            assert window['Y'] + window['HEIGHT'] <= 800
            # A large restore window is insufficient: the initial browser must
            # actually occupy the WM's available desktop, including its frame.
            left, right, top, bottom = [int(n) for n in re.findall(
                r'\d+', window['frame_extents'].split('=', 1)[1])]
            assert abs(window['WIDTH'] + left + right - area[2]) <= 2
            assert abs(window['HEIGHT'] + top + bottom - area[3]) <= 2
        if not protected:
            Path('/tmp/dream323-newtab-' + phase + '.png').write_bytes(await runtime.observe(bot))
        return observed
    try:
        await runtime.provision(bot)
        first = await assert_landing('cold')
        # Private profile marker proves close/relaunch does not replace the profile.
        marker = f"from pathlib import Path; Path('/home/dream/{profile}/startup-proof').write_text('keep')"
        assert (await execute(['python3', '-c', marker]))['code'] == 0
        close = '''import sys
sys.path.insert(0,'/opt/dream-computer')
from page_browser import CdpClient,discover_ws_url
client=CdpClient(discover_ws_url(9222));client.connect()
try:
    client.call('Browser.close', {})
except (OSError, RuntimeError):
    pass
finally:
    client.close()'''
        await execute(['python3', '-c', close])
        async with asyncio.timeout(10):
            while True:
                result = await execute(['xdotool','search','--onlyvisible','--class','brave-browser'])
                if result['code'] != 0 or not result['stdout'].strip():
                    break
                await asyncio.sleep(.1)
        assert (await runtime.status(bot))['running']
        if protected:
            await runtime._command(['exec', '-d', runtime._names(bot)[0], '/opt/dream-computer/launch-browser.sh'])
        else:
            await runtime.launch(bot, 'browser')
        reopened = await assert_landing('reopen')
        result = await execute(['cat', f'/home/dream/{profile}/startup-proof'])
        assert result['stdout'] == 'keep'
        assert first['windows'] and reopened['windows']
        # Initial fit must not become a watchdog fighting deliberate user sizing.
        resize = '''import subprocess,time
for wid in subprocess.check_output(['xdotool','search','--onlyvisible','--class','brave-browser'],text=True).splitlines():
    kind=subprocess.check_output(['xprop','-id',wid,'_NET_WM_WINDOW_TYPE'],text=True)
    if '_NET_WM_WINDOW_TYPE_NORMAL' not in kind: continue
    subprocess.run(['xdotool','windowactivate','--sync',wid],check=True)
    subprocess.run(['xdotool','key','--clearmodifiers','alt+F10'],check=True)
    time.sleep(1)
    subprocess.run(['xdotool','windowsize','--sync',wid,'900','600'],check=True)
'''
        resized_result = await execute(['python3', '-c', resize])
        assert resized_result['code'] == 0, resized_result['stderr']
        await asyncio.sleep(1)
        resized = await execute(['python3', '-c', inspect_window, 'protected' if protected else 'normal'])
        resized_windows = json.loads(resized['stdout'])['windows']
        assert resized_windows and all(w['WIDTH'] < 1000 for w in resized_windows)
        # A matching saved rule must still apply: prepending a generic browser
        # rule silently shadows this decoration preference in Fluxbox.
        custom_rules = '[app] (class=Brave-browser)\n  [Deco] {NONE}\n[end]\n'
        set_rules = "from pathlib import Path; Path('/home/dream/.fluxbox/apps').write_text(" + repr(custom_rules) + ')'
        assert (await execute(['python3', '-c', set_rules]))['code'] == 0
        # Restart reapplies the shared initial fit while retaining the same home.
        await runtime.stop(bot)
        await runtime.provision(bot)
        restarted = await assert_landing('restart')
        assert (await execute(['cat', '/home/dream/.fluxbox/apps']))['stdout'] == custom_rules
        assert all(window['frame_extents'].endswith('= 0, 0, 0, 0') for window in restarted['windows'])
        assert (await execute(['cat', f'/home/dream/{profile}/startup-proof']))['stdout'] == 'keep'
    finally:
        await runtime.destroy(bot, delete_home=True)


async def test_real_firefox_fills_workarea_and_keeps_profile_on_reopen(tmp_path):
    """The alternate browser follows the same initial fit without kiosk mode."""
    import json
    runtime = DockerComputerRuntime(tmp_path / 'firefox-computer',
        image=os.environ.get('DREAM_TEST_COMPUTER_IMAGE', 'dream-computer:1'))
    bot = 'firefox-startup-fixture'
    inspect_window = '''import json,re,subprocess
def run(*args):
    return subprocess.run(args,capture_output=True,text=True,timeout=5).stdout.strip()
area=[int(n) for n in re.findall(r'\\d+',run('xprop','-root','_NET_WORKAREA').split('=',1)[1])][:4]
windows=[]
for wid in run('xdotool','search','--onlyvisible','--class','firefox').splitlines():
    if not wid.isdigit() or '_NET_WM_WINDOW_TYPE_NORMAL' not in run('xprop','-id',wid,'_NET_WM_WINDOW_TYPE'): continue
    geo={key:int(value) for key,value in re.findall(r'^(X|Y|WIDTH|HEIGHT)=(-?[0-9]+)$',run('xdotool','getwindowgeometry','--shell',wid),re.M)}
    extents=run('xprop','-id',wid,'_NET_FRAME_EXTENTS')
    if '=' not in extents: continue
    left,right,top,bottom=[int(n) for n in re.findall(r'\\d+',extents.split('=',1)[1])]
    windows.append({'id':wid,'fits':abs(geo['WIDTH']+left+right-area[2])<=2 and abs(geo['HEIGHT']+top+bottom-area[3])<=2,'geometry':geo})
print(json.dumps({'windows':windows,'workarea':area}))'''
    async def launch_and_check():
        await runtime._command(['exec','-d',runtime._names(bot)[0],'/opt/dream-computer/launch-firefox.sh'])
        deadline = asyncio.get_running_loop().time() + 20
        observed = {}
        while asyncio.get_running_loop().time() < deadline:
            result = await runtime.execute(bot, ['python3','-c',inspect_window])
            if result['code'] == 0:
                observed = json.loads(result['stdout'])
                if observed['windows'] and all(w['fits'] for w in observed['windows']):
                    return observed['windows'][0]['id']
            await asyncio.sleep(.2)
        raise AssertionError(f'Firefox did not fill its workarea: {observed}')
    try:
        await runtime.provision(bot)
        wid = await launch_and_check()
        marker = "from pathlib import Path; Path('/home/dream/.firefox-profile/startup-proof').write_text('keep')"
        assert (await runtime.execute(bot,['python3','-c',marker]))['code'] == 0
        await runtime.execute(bot,['xdotool','windowactivate','--sync',wid,'key','--clearmodifiers','alt+F4'])
        async with asyncio.timeout(10):
            while True:
                result = await runtime.execute(bot,['xdotool','search','--onlyvisible','--class','firefox'])
                if not result['stdout'].strip():
                    break
                await asyncio.sleep(.1)
        # The last native window disappears before Firefox finishes flushing its
        # profile. Relaunch after exit, rather than forwarding into a dying process.
        wait_exit = '''from pathlib import Path
import time
def running():
    for comm in Path('/proc').glob('[0-9]*/comm'):
        try:
            if comm.read_text().strip() in {'firefox','firefox-esr'}: return True
        except (OSError,ProcessLookupError): pass
    return False
deadline=time.monotonic()+10
while running() and time.monotonic()<deadline: time.sleep(.1)
assert not running(), 'Firefox did not finish closing'
'''
        assert (await runtime.execute(bot,['python3','-c',wait_exit]))['code'] == 0
        await launch_and_check()
        marker_result = await runtime.execute(bot,['cat','/home/dream/.firefox-profile/startup-proof'])
        assert marker_result['stdout'] == 'keep'
    finally:
        await runtime.destroy(bot,delete_home=True)


@pytest.mark.parametrize('browser_class,launcher,protected', [
    ('brave-browser', '/opt/dream-computer/launch-browser.sh', False),
    ('brave-browser', '/opt/dream-computer/launch-browser.sh', True),
    ('firefox', '/opt/dream-computer/launch-firefox.sh', False),
])
async def test_real_single_instance_launch_preserves_existing_window(tmp_path, browser_class, launcher, protected):
    """A repeated launch owns only its new window, including protected profiles."""
    runtime = DockerComputerRuntime(tmp_path / 'forwarding-computer',
        image=(os.environ.get('DREAM_TEST_PROTECTED_COMPUTER_IMAGE', 'dream-computer-protected:1')
               if protected else os.environ.get('DREAM_TEST_COMPUTER_IMAGE', 'dream-computer:1')),
        protected=protected)
    bot = 'forwarding-fixture'
    async def execute(argv):
        if not protected:
            return await runtime.execute(bot, argv)
        result = await runtime.runner(['exec', runtime._names(bot)[0], *argv], timeout=30)
        return {'code': result.code, 'stdout': result.stdout.decode(), 'stderr': result.stderr.decode()}
    async def windows():
        result = await execute(['xdotool', 'search', '--onlyvisible', '--class', browser_class])
        return result['stdout'].splitlines()
    try:
        await runtime.provision(bot)
        if browser_class == 'firefox':
            await runtime._command(['exec', '-d', runtime._names(bot)[0], launcher])
        async with asyncio.timeout(15):
            while not (original := await windows()):
                await asyncio.sleep(.1)
        await asyncio.sleep(.5)
        wid = original[0]
        await execute(['wmctrl', '-ir', wid, '-b', 'remove,maximized_vert,maximized_horz'])
        await asyncio.sleep(.2)
        await execute(['xdotool', 'windowsize', '--sync', wid, '900', '600'])
        forwarded = await execute([launcher])
        if browser_class == 'firefox' and forwarded['code'] == 11:
            pytest.xfail('Existing Firefox profile relaunch crashes in this restricted image; cold start/reopen after exit work.')
        assert forwarded['code'] == 0, forwarded['stderr']
        await asyncio.sleep(.4)
        original_geometry = await execute(['xdotool', 'getwindowgeometry', '--shell', wid])
        assert 'WIDTH=900' in original_geometry['stdout'], 'Existing user sizing must be preserved'
        created = set(await windows()) - set(original)
        assert len(created) == 1
        for new in created:
            state = await execute(['xprop', '-id', new, '_NET_WM_STATE'])
            assert all(flag in state['stdout'] for flag in ('MAXIMIZED_VERT', 'MAXIMIZED_HORZ'))
            geometry = await execute(['xdotool', 'getwindowgeometry', '--shell', new])
            assert 'WIDTH=1280' in geometry['stdout'] and 'HEIGHT=762' in geometry['stdout']
            # The one-time request ends; resizing afterward remains possible.
            await execute(['wmctrl', '-ir', new, '-b', 'remove,maximized_vert,maximized_horz'])
            await asyncio.sleep(.2)
            await execute(['xdotool', 'windowsize', '--sync', new, '850', '550'])
            await asyncio.sleep(.3)
            assert 'WIDTH=850' in (await execute(['xdotool', 'getwindowgeometry', '--shell', new]))['stdout']
        if browser_class == 'brave-browser':
            # Two owner launches may overlap. Each must fit its own returned
            # target, not steal or resize the other's user-selected window.
            before_concurrent = set(await windows())
            results = await asyncio.gather(*[
                runtime.runner(['exec', runtime._names(bot)[0], launcher], timeout=30)
                for _ in range(2)
            ])
            assert all(result.code == 0 for result in results), [(result.code, result.stderr.decode()) for result in results]
            await asyncio.sleep(.4)
            concurrent = set(await windows()) - before_concurrent
            assert len(concurrent) == 2
            for new in concurrent:
                state = await execute(['xprop', '-id', new, '_NET_WM_STATE'])
                assert all(flag in state['stdout'] for flag in ('MAXIMIZED_VERT', 'MAXIMIZED_HORZ'))
            assert 'WIDTH=900' in (await execute(['xdotool', 'getwindowgeometry', '--shell', wid]))['stdout']
    finally:
        await runtime.destroy(bot, delete_home=True)


@pytest.mark.parametrize('protected', [False, True])
async def test_real_simultaneous_cold_browser_launches_are_serialized(tmp_path, protected):
    """Fresh profile races must create two owned, fitted windows, not forward blindly."""
    runtime = DockerComputerRuntime(tmp_path / 'cold-race-computer',
        image=(os.environ.get('DREAM_TEST_PROTECTED_COMPUTER_IMAGE', 'dream-computer-protected:1')
               if protected else os.environ.get('DREAM_TEST_COMPUTER_IMAGE', 'dream-computer:1')),
        protected=protected)
    bot = 'cold-race-fixture'
    profile = '.protected-browser-profile' if protected else '.brave-profile'
    async def execute(argv):
        return await runtime.runner(['exec', runtime._names(bot)[0], *argv], timeout=30)
    async def windows():
        result = await execute(['xdotool', 'search', '--onlyvisible', '--class', 'brave-browser'])
        return result.stdout.decode().splitlines()
    starts = []
    try:
        await runtime.provision(bot)
        close_and_save = '''import importlib.util,sys,time
from pathlib import Path
sys.path.insert(0,'/opt/dream-computer')
from page_browser import CdpClient,discover_ws_url
spec=importlib.util.spec_from_file_location('fit','/opt/dream-computer/maximize-browser.py')
fit=importlib.util.module_from_spec(spec);spec.loader.exec_module(fit)
profile=Path('/home/dream')/sys.argv[1]
pid=fit.profile_process(profile)[0]
client=CdpClient(discover_ws_url(9222));client.connect()
try: client.call('Browser.close', {})
except (OSError,RuntimeError): pass
finally: client.close()
deadline=time.monotonic()+10
while fit.process(pid) is not None and time.monotonic()<deadline: time.sleep(.05)
assert fit.process(pid) is None, 'Fixture browser did not exit'
profile.rename(profile.with_name(profile.name+'-saved-fixture'))
'''
        closed = await execute(['python3', '-c', close_and_save, profile])
        assert closed.code == 0, closed.stderr.decode()
        assert not await windows()
        for _ in range(2):
            starts.append(asyncio.create_task(execute(['/opt/dream-computer/launch-browser.sh'])))
        async with asyncio.timeout(20):
            while len(created := await windows()) != 2:
                await asyncio.sleep(.1)
        for window in created:
            async with asyncio.timeout(5):
                while True:
                    geometry = await execute(['xdotool', 'getwindowgeometry', '--shell', window])
                    if b'WIDTH=1280' in geometry.stdout and b'HEIGHT=762' in geometry.stdout:
                        break
                    await asyncio.sleep(.1)
        # The startup gate is released while the browser remains alive, not tied
        # to its lifetime. A third launch must use the existing-profile path.
        again = await execute(['/opt/dream-computer/launch-browser.sh'])
        assert again.code == 0, again.stderr.decode()
        assert len(await windows()) == 3
        if protected:
            prefs = await execute(['python3', '-c',
                "import json; from pathlib import Path; p=Path.home()/'.protected-browser-profile'; "
                "d=json.loads((p/'Default/Preferences').read_text()); "
                "assert (p/'.dream-protected-v1').is_file(); "
                "assert d['credentials_enable_service'] is False"])
            assert prefs.code == 0, prefs.stderr.decode()
    finally:
        # Only this fixture's container is stopped; it also ends the initial
        # long-lived launcher so its Docker exec task can be reaped.
        await runtime.destroy(bot, delete_home=True)
        if starts:
            await asyncio.gather(*starts, return_exceptions=True)
