"""DREAM-609: the Chat page keeps the full text of only its newest finished rows.

The real ``dream/gui/static/feed.js`` runs under Node against the small DOM stand-in below. No browser is
started, so the page around it (index.html, the stylesheets, layout and scrolling) is not exercised here.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FEED = ROOT / 'dream/gui/static/feed.js'
KEEP = 200   # KEEP_FULL in feed.js

pytestmark = pytest.mark.skipif(shutil.which('node') is None, reason='Node runs the real feed.js')

# The stand-in: elements with the few properties and selectors feed.js uses. OPS counts every element made, every
# read or write of one, and every node a selector looks at, so a rescan of the whole feed shows up as more work.
DOM = r"""
'use strict';
const fs = require('fs'), vm = require('vm');
let OPS = 0;
const pending = new Set();   // <details> whose open state changed: the browser sends each a 'toggle' afterwards
const camel = s => s.replace(/-([a-z])/g, (_, c) => c.toUpperCase());
function parse(selector) {
  return selector.split(',').map(one => {
    const parts = []; let comb = ' ';
    for(const tok of one.trim().replace(/\s*>\s*/g, ' > ').split(/\s+/)) {
      if(tok === '>') { comb = '>'; continue; }
      parts.push({comb, tok}); comb = ' ';
    }
    return parts;
  });
}
function simple(el, tok, scope) {
  if(tok === ':scope') return el === scope;
  const m = tok.match(/^([a-z]+)?((?:\.[\w-]+)*)((?:\[[\w-]+\])*)$/i);
  if(!m) throw Error('selector not supported by the stand-in: ' + tok);
  if(m[1] && el.tagName !== m[1].toUpperCase()) return false;
  const names = el.className.split(/\s+/);
  for(const c of m[2].split('.').filter(Boolean)) if(!names.includes(c)) return false;
  for(const a of m[3].match(/[\w-]+/g) || []) if(!el.has(a)) return false;
  return true;
}
function matches(el, parts, i, scope) {
  if(!simple(el, parts[i].tok, scope)) return false;
  if(i === 0) return true;
  if(parts[i].comb === '>') return !!el.parentNode && matches(el.parentNode, parts, i - 1, scope);
  for(let p = el.parentNode; p; p = p.parentNode) if(matches(p, parts, i - 1, scope)) return true;
  return false;
}
class El {
  constructor(tag) {
    OPS++; this.tagName = String(tag).toUpperCase(); this.children = []; this.parentNode = null; this.own = '';
    this.className = ''; this.attrs = {}; this.listeners = {}; this._hidden = false; this._open = false;
    this.scrollTop = 0; this.scrollHeight = 0; this.clientHeight = 0;
    this.dataset = new Proxy({}, {get: (t, k) => { OPS++; return t[k]; }, set: (t, k, v) => { OPS++; t[k] = String(v); return true; }});
  }
  get textContent() { OPS++; return this.own + this.children.map(c => c.textContent).join(''); }
  set textContent(v) { OPS++; for(const c of this.children) c.parentNode = null; this.children = []; this.own = String(v ?? ''); }
  get hidden() { OPS++; return this._hidden; }
  set hidden(v) { OPS++; this._hidden = !!v; }
  get open() { OPS++; return this._open; }
  set open(v) { OPS++; v = !!v; if(v !== this._open) { this._open = v; if(this.tagName === 'DETAILS') pending.add(this); } }
  get isConnected() { for(let n = this; n; n = n.parentNode) if(n === HTML) return true; return false; }
  get classList() {
    const el = this, list = () => el.className.split(/\s+/).filter(Boolean);
    const put = (c, on) => { OPS++; el.className = (on ? [...new Set([...list(), c])] : list().filter(x => x !== c)).join(' '); return on; };
    return {contains: c => list().includes(c), add: c => put(c, true), remove: c => put(c, false),
            toggle: (c, force) => put(c, force === undefined ? !list().includes(c) : !!force)};
  }
  has(name) { return name.startsWith('data-') ? this.dataset[camel(name.slice(5))] !== undefined : name in this.attrs; }
  setAttribute(name, value) { OPS++; this.attrs[name] = String(value); }
  getAttribute(name) { OPS++; return this.attrs[name] ?? null; }
  append(...nodes) { for(const n of nodes) { n.remove(); n.parentNode = this; this.children.push(n); } }
  beside(nodes, offset) {
    const parent = this.parentNode; if(!parent) return;
    for(const n of nodes) { n.remove(); n.parentNode = parent; }
    parent.children.splice(parent.children.indexOf(this) + offset, 0, ...nodes);
  }
  before(...nodes) { this.beside(nodes, 0); }
  after(...nodes) { this.beside(nodes, 1); }
  remove() { OPS++; const parent = this.parentNode; if(!parent) return; parent.children.splice(parent.children.indexOf(this), 1); this.parentNode = null; }
  addEventListener(type, fn) { OPS++; (this.listeners[type] ||= []).push(fn); }
  fire(type) { for(const fn of this.listeners[type] || []) fn({type, target: this}); }
  find(selector, first) {
    const lists = parse(selector), out = [];
    const walk = n => { for(const c of n.children) { OPS++; if(lists.some(parts => matches(c, parts, parts.length - 1, this))) { out.push(c); if(first) return true; } if(walk(c)) return true; } return false; };
    walk(this); return out;
  }
  querySelectorAll(selector) { return this.find(selector, false); }
  querySelector(selector) { return this.find(selector, true)[0] ?? null; }
}
const HTML = new El('html'), MAIN = new El('main'); HTML.append(MAIN);
const saved = {};
globalThis.window = globalThis;
globalThis.document = {createElement: tag => new El(tag)};
globalThis.Option = function(text, value) { const o = new El('option'); o.textContent = text; o.value = value; return o; };
globalThis.localStorage = {getItem: k => saved[k] ?? null, setItem: (k, v) => { saved[k] = String(v); }};
globalThis.setInterval = () => 1; globalThis.clearInterval = () => {};   // the row clocks never tick here
globalThis.replayingHistory = false;   // index.html's flag, read by feed.js
vm.runInThisContext(fs.readFileSync(FEED, 'utf8'), {filename: FEED});

// What the browser and the owner do around the page code.
function settle() { const els = [...pending]; pending.clear(); for(const el of els) el.fire('toggle'); }
function ownerToggles(details) { details.querySelector('summary').fire('click'); details.open = !details._open; settle(); }
function page(detail = 'compact') {   // 'compact' is the desktop Chat's starting choice, 'detailed' the plain page's
  saved['dream.feed.detail'] = detail;
  const stream = new El('div'); MAIN.append(stream);
  return {stream, feed: DreamFeed.mount(stream), select: MAIN.querySelector('select')};
}
function start(p, i, args = 6000) { return p.feed.tool(p.stream, {id: 'call-' + i, name: 'write_file', input: {path: `src/module_${i}.py`, content: 'a'.repeat(args)}}); }
function finish(p, el, i, out = 12000) { p.feed.result(el, {id: 'call-' + i, content: `result ${i}\n`.padEnd(out, 'r')}); settle(); }
function cards(p, from, to, args, out) { const made = []; for(let i = from; i < to; i++) { const el = start(p, i, args); finish(p, el, i, out); made.push(el); } return made; }
function think(p, i, size = 30000) { const el = p.feed.thinking(p.stream); p.feed.thought(el, `thought ${i} `.padEnd(size, 't')); settle(); return el; }
const panes = el => el.querySelectorAll('.feed-full');
const full = el => panes(el).some(pre => pre.textContent.length > 800);
const hiddenChars = root => root.querySelectorAll('.feed-full').reduce((n, pre) => n + (pre._hidden ? pre.textContent.length : 0), 0);
const out = value => process.stdout.write(JSON.stringify(value));
"""


def run(scenario: str, feed: Path = FEED) -> dict:
    script = f'const FEED = {json.dumps(str(feed))};\n' + DOM + scenario
    result = subprocess.run(['node', '-e', script], capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr[-4000:]
    return json.loads(result.stdout)


def test_2000_completed_cards_keep_full_text_for_the_newest_200_only():
    seen = run("""
const p = page(), made = cards(p, 0, 2000), old = made[100], young = made[1900];
const kept = made.map((el, i) => full(el) ? i : -1).filter(i => i >= 0);
out({kept: kept.length, first: kept[0], last: kept[kept.length - 1],
     rows: p.stream.querySelectorAll('.tool').length, hidden: hiddenChars(p.stream),
     oldLine: old.querySelector('summary').textContent, oldPreview: old.querySelector('.feed-preview').textContent,
     oldPanes: panes(old).map(pre => pre.textContent), oldButtons: old.querySelectorAll('.feed-inspect').map(b => b.textContent),
     youngPanes: panes(young).map(pre => pre.textContent.length), youngButtons: young.querySelectorAll('.feed-inspect').map(b => b.textContent)});
""")
    assert (seen['kept'], seen['first'], seen['last']) == (KEEP, 2000 - KEEP, 1999)
    assert seen['rows'] == 2000                                   # every card is still in place
    assert seen['hidden'] < KEEP * 2 * 20100 + 1800 * 2 * 200       # was 2,000 x 18,000 characters
    assert 'write_file' in seen['oldLine'] and 'src/module_100.py' in seen['oldLine'] and 'Completed' in seen['oldLine']
    assert seen['oldPreview'].startswith('result 100\n') and len(seen['oldPreview']) == 800
    assert all('no longer kept in this view' in text and len(text) < 200 for text in seen['oldPanes'])
    assert all('no longer kept in this view' in label for label in seen['oldButtons'])
    assert seen['oldButtons'][0].startswith('Inspect arguments · 6,') and seen['oldButtons'][1].startswith('Inspect result · 12,000 returned characters')
    assert seen['youngPanes'][1] == 12000 and seen['youngPanes'][0] > 6000
    assert not any('no longer kept' in label for label in seen['youngButtons'])


def test_text_no_longer_than_the_preview_stays_and_is_not_called_dropped():
    seen = run("""
const p = page(), small = start(p, 0, 40); finish(p, small, 0, 300);
const ended = start(p, 1); p.feed.finishTool(ended, 'No result returned');   // a turn that ended without this result
cards(p, 2, 300);
out({panes: panes(small).map(pre => pre.textContent), buttons: small.querySelectorAll('.feed-inspect').map(b => b.textContent),
     ended: panes(ended).map(pre => pre.textContent), endedBadge: ended.querySelector('.badge').textContent});
""")
    assert 'src/module_0.py' in seen['panes'][0] and seen['panes'][1].startswith('result 0\n') and len(seen['panes'][1]) == 300
    assert not any('no longer kept' in label for label in seen['buttons'])
    assert seen['endedBadge'] == 'No result returned'             # finished without a result: it ages out the same way
    assert len(seen['ended']) == 1 and 'no longer kept in this view' in seen['ended'][0]


def test_a_card_the_owner_has_open_is_not_trimmed_until_closed():
    seen = run("""
const p = page(), made = cards(p, 0, 10), opened = made[3], inspected = made[5], failed = start(p, 10);
p.feed.result(failed, {id: 'call-10', content: 'x'.repeat(9000), is_error: true}); settle();   // Compact opens a failed card by itself
ownerToggles(opened);                                    // the owner opens one card
ownerToggles(inspected); inspected.querySelectorAll('.feed-inspect')[1].onclick();   // and reads another one's full result
cards(p, 11, 500);
const during = {opened: full(opened), inspected: full(inspected), neighbour: full(made[4]), failed: full(failed), failedOpen: failed._open,
                shown: panes(inspected)[1].textContent.length};
ownerToggles(opened);                                    // closes the first
inspected.querySelectorAll('.feed-inspect')[1].onclick();   // hides the full result, the card itself stays open
const hiddenOnly = full(inspected);
ownerToggles(inspected);
out({during, hiddenOnly, after: {opened: full(opened), inspected: full(inspected)}});
""")
    assert seen['during'] == {'opened': True, 'inspected': True, 'neighbour': False, 'failed': False, 'failedOpen': True, 'shown': 12000}
    assert seen['hiddenOnly'] is True                             # still open by the owner's hand
    assert seen['after'] == {'opened': False, 'inspected': False}


def test_detailed_view_trims_cards_it_opened_itself_but_not_text_the_owner_is_reading():
    seen = run("""
const p = page('detailed'), made = cards(p, 0, 10), inspected = made[5];
inspected.querySelectorAll('.feed-inspect')[0].onclick();
cards(p, 10, 500);
const during = {open: made.every(el => el._open), inspected: full(inspected), others: made.filter(full).length};
inspected.querySelectorAll('.feed-inspect')[0].onclick();
out({during, after: full(inspected)});
""")
    assert seen['during'] == {'open': True, 'inspected': True, 'others': 1}
    assert seen['after'] is False


def test_a_running_card_is_not_trimmed():
    seen = run("""
const p = page(), running = start(p, 0, 15000);
cards(p, 1, 600);
const during = {badge: running.querySelector('.badge').textContent, args: panes(running)[0].textContent.length,
                label: running.querySelector('.feed-inspect').textContent};
finish(p, running, 0);
out({during, after: full(running), newest: panes(running).map(pre => pre.textContent.length)});
""")
    assert seen['during']['badge'] == 'Running' and seen['during']['args'] > 15000
    assert 'no longer kept' not in seen['during']['label']
    assert seen['after'] is True and seen['newest'][1] == 12000    # it finished last, so it is the newest


def test_expanding_a_trimmed_card_shows_the_preview_and_the_note():
    seen = run("""
const p = page(), made = cards(p, 0, 300), old = made[0], steps = [];
ownerToggles(old);
const [argsButton, resultButton] = old.querySelectorAll('.feed-inspect'), [argsPane, resultPane] = panes(old);
steps.push({open: old._open, preview: old.querySelector('.feed-preview').textContent});
for(const [button, pane] of [[argsButton, argsPane], [resultButton, resultPane]]) {
  button.onclick();
  steps.push({label: button.textContent, expanded: button.attrs['aria-expanded'], hidden: pane._hidden, text: pane.textContent});
  button.onclick();
  steps.push({expanded: button.attrs['aria-expanded'], hidden: pane._hidden});
}
out(steps);
""")
    assert seen[0]['open'] is True and seen[0]['preview'].startswith('result 0\n') and len(seen[0]['preview']) == 800
    for shown, closed in ((seen[1], seen[2]), (seen[3], seen[4])):
        assert shown['expanded'] == 'true' and shown['hidden'] is False
        assert shown['text'].strip() and 'no longer kept in this view' in shown['text']      # never an empty box
        assert 'no longer kept in this view' in shown['label']
        assert closed == {'expanded': 'false', 'hidden': True}


def test_history_rebuild_ends_bounded():
    seen = run("""
const p = page(), before = cards(p, 0, 600), stale = before[599];
for(let i = 0; i < 300; i++) p.feed.finishThinking(think(p, i));
// What index.html's 'history' case does: reset the feed, remove the rows, replay the saved events.
function rebuild(count) {
  replayingHistory = true; p.feed.reset();
  p.stream.querySelectorAll('.msg,.tool,.think,.sys,.permission-card,.turn-timing').forEach(el => el.remove());
  const made = cards(p, 0, count), thoughts = [];
  for(let i = 0; i < count; i++) { const el = think(p, i); p.feed.finishThinking(el); thoughts.push(el); }
  replayingHistory = false;
  return {made, thoughts};
}
const big = rebuild(1500), bigState = {rows: p.stream.querySelectorAll('.tool').length, kept: big.made.filter(full).length,
  first: big.made.findIndex(full), thoughts: big.thoughts.filter(el => el.querySelector('div').textContent.length > 5000).length};
const small = rebuild(50), smallKept = small.made.filter(full).length;
const live = cards(p, 50, 250);           // 250 finished cards since the rebuild: one window and 50 over
out({big: bigState, smallKept, afterLive: small.made.filter(full).length, live: live.filter(full).length,
     stale: full(stale), staleConnected: stale.isConnected});
""")
    assert seen['big'] == {'rows': 1500, 'kept': KEEP, 'first': 1500 - KEEP, 'thoughts': KEEP}
    assert seen['smallKept'] == 50
    assert (seen['afterLive'], seen['live']) == (0, KEEP)
    # A removed card is let go at the rebuild: the feed neither keeps it nor counts it among the newest.
    assert seen['staleConnected'] is False and seen['stale'] is True
    handler = re.search(r"case 'history': \{.*?\n    \}", (ROOT / 'dream/gui/static/index.html').read_text(), re.S).group()
    assert 'feed.reset()' in handler and 'handle(event)' in handler


def test_work_per_completed_card_does_not_grow_with_the_feed():
    seen = run("""
const p = page(), made = [];
function measured(i) {
  const leaving = made[made.length - 200], was = full(leaving), at = OPS;
  const el = start(p, i); finish(p, el, i); const work = OPS - at;
  made.push(el); return {work, trimmed: was && !full(leaving)};
}
for(let i = 0; i < 400; i++) { const el = start(p, i); finish(p, el, i); made.push(el); }
const short = measured(400);
for(let i = 401; i < 4000; i++) { const el = start(p, i); finish(p, el, i); made.push(el); }
const long = measured(4000);
const thoughts = [];
function thought(i) {
  const el = think(p, i), leaving = thoughts[thoughts.length - 200].querySelector('div'), was = leaving.textContent.length, at = OPS;
  p.feed.finishThinking(el); settle(); const work = OPS - at;
  thoughts.push(el); return {work, trimmed: was === 30000 && leaving.textContent.length < 4200};
}
for(let i = 0; i < 300; i++) { const el = think(p, i); p.feed.finishThinking(el); thoughts.push(el); }
const shortThought = thought(300);
for(let i = 301; i < 2000; i++) { const el = think(p, i); p.feed.finishThinking(el); thoughts.push(el); }
out({short, long, shortThought, longThought: thought(2000)});
""")
    assert seen['short']['trimmed'] and seen['long']['trimmed']    # each finished card pushed exactly one out
    assert seen['long']['work'] == seen['short']['work']
    assert seen['shortThought']['trimmed'] and seen['longThought']['trimmed']
    assert seen['longThought']['work'] == seen['shortThought']['work']


def test_older_thinking_keeps_its_beginning_and_says_so():
    seen = run("""
const p = page(), running = think(p, 'running'), brief = think(p, 'brief', 900); p.feed.finishThinking(brief);
const opened = think(p, 'opened'); p.feed.finishThinking(opened); ownerToggles(opened);
const made = []; for(let i = 0; i < 450; i++) { const el = think(p, i); p.feed.finishThinking(el); made.push(el); }
const text = el => el.querySelector('div').textContent;
const during = text(opened).length;
ownerToggles(opened);
out({rows: p.stream.querySelectorAll('.think').length, kept: made.filter(el => text(el).length === 30000).length,
     firstKept: made.findIndex(el => text(el).length === 30000), old: text(made[0]), oldLine: made[0].querySelector('summary').textContent.slice(0, 40),
     brief: text(brief).length, running: text(running).length, during, after: text(opened).length});
""")
    assert seen['rows'] == 453 and (seen['kept'], seen['firstKept']) == (KEEP, 450 - KEEP)
    note, _, head = seen['old'].partition('\n')
    assert 'kept in this view' in note and '4,000' in note and '30,000' in note
    assert head == 'thought 0 '.ljust(4000, 't')
    assert seen['oldLine'].startswith('Thinking')
    assert seen['brief'] == 900                                    # nothing to drop: left as it was
    assert seen['running'] == 30000                                # still being written
    assert seen['during'] == 30000 and seen['after'] < 4200        # kept while the owner had it open


def test_helper_cards_keep_their_own_bound():
    seen = run("""
const p = page(), event = (kind, tool) => p.feed.activity({run_id: 'helper-1', agent: 'Reviewer', kind, tool});
for(let i = 0; i < 40; i++) {
  event('tool_use', {id: 'h' + i, name: 'read_file', input: {path: 'notes.md', content: 'a'.repeat(6000)}});
  event('tool_result', {id: 'h' + i, content: 'r'.repeat(12000)});
}
cards(p, 0, 600);
const helper = p.stream.querySelector('.agent-card');
out({helper: helper.querySelectorAll('.tool').filter(full).length, main: p.stream.querySelectorAll('.tool').filter(el => el.parentNode === p.stream && full(el)).length});
""")
    assert seen == {'helper': 40, 'main': KEEP}
