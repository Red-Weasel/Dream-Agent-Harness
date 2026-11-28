/* Sample bots for the Bots page's look (DREAM-299): no backend, nothing saved. DREAM-300 replaces this with the
   bot runner's live data (the model lists then come from dream/core/model_catalog.py's model_choices). Everything here
   is invented; no real person, account or business. The query switches below exist only for the look's screenshots:
   ?bot=<id>, ?group=<id>, ?settings=<view>, ?item=<n>, ?new=1, ?empty=1, ?pane=list, ?top=1, ?prefs=<general|models|apps>,
   ?style=rings. */
window.DreamBotsSample = (() => {
  const ENGINES = [
    {id: 'local', label: 'Local', mark: null, ready: true},
    {id: 'claude', label: 'Claude', mark: 'claude', ready: true},
    {id: 'codex', label: 'Codex', mark: 'codex', ready: true},
    {id: 'grok', label: 'Grok', mark: 'grok', ready: true},
    {id: 'gemini', label: 'Gemini', mark: 'gemini', ready: false, reason: 'Gemini: not signed in'},
    {id: 'copilot', label: 'GitHub Copilot', mark: null, ready: false, reason: 'GitHub Copilot: not signed in'},
  ];
  // What each engine may do without asking: [value, full wording, short wording for a list].
  const PERMISSIONS = {
    local: [['accept-edits', 'Asks before running commands', 'Asks first'], ['auto', 'Runs commands without asking', 'Runs without asking'], ['plan', 'Read-only', 'Read-only']],
    claude: [['accept-edits', 'Asks before running commands', 'Asks first'], ['auto', 'Runs commands without asking', 'Runs without asking'], ['plan', 'Read-only', 'Read-only']],
    codex: [['accept-edits', 'Asks before running commands', 'Asks first'], ['auto', 'Runs commands without asking', 'Runs without asking'], ['plan', 'Read-only', 'Read-only']],
    grok: [['accept-edits', 'Asks before running commands', 'Asks first'], ['auto', 'Runs commands without asking', 'Runs without asking'], ['plan', 'Read-only', 'Read-only']],
    gemini: [['accept-edits', 'Asks before running commands', 'Asks first'], ['auto', 'Runs commands without asking', 'Runs without asking'], ['plan', 'Read-only', 'Read-only']],
    copilot: [['accept-edits', 'Asks before running commands', 'Asks first'], ['auto', 'Runs commands without asking', 'Runs without asking'], ['plan', 'Read-only', 'Read-only']],
  };
  // Labels and ids as in Dream's model catalog; the efforts are the thinking levels each one accepts.
  const E5 = ['low', 'medium', 'high', 'xhigh', 'max'];
  const MODELS = {
    local: {signed: true, choices: [], model: null, effort: null},
    copilot: {signed: false, account: 'Not signed in', choices: [], model: null, effort: null},
    claude: {signed: true, account: 'Signed in', effort: 'high', model: 'claude-opus-5-5', choices: [
      ['claude-opus-5-5', 'Opus 5.5', E5], ['claude-fable-5-2', 'Fable 5.2', E5], ['claude-fable-5-1', 'Fable 5.1', E5], ['claude-sonnet-5-5', 'Sonnet 5.5', E5], ['claude-haiku-5-5', 'Haiku 5.5', E5], ['claude-haiku-4-5-20251001', 'Haiku 4.5', E5]]},
    codex: {signed: true, account: 'Signed in', effort: 'medium', model: 'gpt-6.1-sol', choices: [
      ['gpt-6.1-sol', 'GPT-6.1-Sol', E5], ['gpt-6-astra', 'GPT-6-Astra', E5], ['gpt-5.6-sol', 'GPT-5.6-Sol', E5], ['gpt-5.6-luna', 'GPT-5.6-Luna', E5]]},
    grok: {signed: true, account: 'Signed in', effort: 'medium', model: 'grok-4.7', choices: [
      ['grok-4.7', 'Grok 4.7', E5.slice(0, 4)], ['grok-4.7-fast', 'Grok 4.7 Fast', E5.slice(0, 4)], ['grok-4.6', 'Grok 4.6', E5.slice(0, 4)]]},
    gemini: {signed: false, account: 'Not signed in', effort: 'medium', model: 'gemini-3.8-flash', choices: [
      ['gemini-3.8-flash', 'Gemini-3.8-Flash', E5], ['gemini-3.1-pro-preview', 'Gemini-3.1 Pro', E5]]},
  };
  // A server is 'on', 'off' (connected, switched off) or 'connect' (not connected yet). bot.apps lists the ones it may use.
  const APPS = {
    servers: [
      {id: 'browser', name: 'Browser', about: 'Opens and reads web pages', state: 'on'},
      {id: 'files', name: 'Files', about: 'Folders you choose on this PC', state: 'on'},
      {id: 'github', name: 'GitHub', about: 'Issues, pull requests and code', state: 'on'},
      {id: 'gmail', name: 'Gmail', about: 'Read and draft email', state: 'connect'},
      {id: 'calendar', name: 'Google Calendar', about: 'Events and free time', state: 'connect'},
    ],
    plugins: [
      {id: 'notes', name: 'Daily notes', about: 'Keeps one note per day', review: 'reviewed', on: true},
      {id: 'capture', name: 'Window capture', about: 'Takes a picture of one window', review: 'needs', on: false},
    ],
    skills: 23,
  };
  const scout = `# Scout

## Who you are
You find and qualify leads for a small print shop. Plain, short answers.

## Your job
- Find independent restaurants and cafés in Springfield that print menus often.
- Check each one against files/Ideal Client.md.
- Hand me a short list, with a source link for every fact.

## How you work
- Use files/list-template.xlsx for every list.
- Say when a fact is a guess.

## Never
- Never contact anyone or send anything.
- Never make up a phone number, address or price.
`;
  const research = `---
name: Lead research
description: Use when asked to find new prospects.
---

# Lead research

1. Search for places that match files/Ideal Client.md.
2. Keep only places with a working website or a listing from the last year.
3. Fill one row of files/list-template.xlsx per place, with a source link per fact.
4. Stop at ten rows and say how many more you found.
`;
  const bots = [
    {id: 'scout', name: 'Scout', label: 'Finds and qualifies leads', engine: 'claude', picture: 'spark', permission: 'accept-edits',
     status: 'needs', unread: true, instructions: scout,
     memory: '- Lists use the Ideal Client template.\n- Springfield is home base; 10 miles is the usual limit.\n', canSave: true,
     saved: {instructions: 'Saved 2 min ago', memory: 'Saved yesterday'},
     versions: {instructions: [{at: 'Today, 9:20 AM', text: scout.replace('- Say when a fact is a guess.\n', '')},
                               {at: 'Yesterday, 4:02 PM', text: scout.replace(/## Never[\s\S]*$/, '')}],
                memory: [{at: 'Yesterday, 9:12 AM', text: '- Lists use the Ideal Client template.\n'}]},
     apps: ['browser', 'files'],
     files: [{name: 'Ideal Client.md', size: '2 KB'}, {name: 'list-template.xlsx', size: '18 KB'}],
     skills: [{id: 'lead-research', name: 'Lead research', use: 'Use when asked to find new prospects.', on: true, text: research, saved: 'Saved Monday'},
              {id: 'research', name: 'Research', use: 'Use when a question needs sources.', on: true, from: "Dream's skills", saved: 'Copied Monday',
               text: '---\nname: Research\ndescription: Use when a question needs sources.\n---\n\n# Research\n\nFind two independent sources for every claim and link both.\n'}],
     routines: [{id: 'morning', name: 'Morning brief', every: 'weekdays', at: '07:30', tz: 'America/Chicago', on: true, next: 'Fri 7:30 AM',
                 instruction: 'Look for restaurants and cafés that opened or changed hands in Springfield since yesterday. Add any that fit to the list, then tell me what changed in three lines.',
                 runs: [{at: 'Today, 7:30 AM', status: 'Done', ok: true}, {at: 'Yesterday, 7:30 AM', status: 'Done', ok: true},
                        {at: 'Tuesday, 7:30 AM', status: 'Stopped, it needed you', ok: false}]},
                {id: 'wrap', name: 'Friday wrap', every: 'week', days: [4], at: '16:00', tz: 'America/Chicago', on: false, next: 'Fri 4:00 PM',
                 instruction: 'Summarise the week: new leads, leads dropped and why, and anything you could not check.', runs: []}],
     notify: true,
     messages: [
       {t: 'day', text: 'Yesterday'},
       {t: 'msg', who: 'bot', at: '9:02 AM', text: "Hi, I'm Scout. As I read my instructions: I find restaurants and cafés in Springfield that print menus often, check each against your Ideal Client sheet, and hand you a short list with sources. I won't contact anyone. Where should I start?"},
       {t: 'msg', who: 'you', at: '9:04 AM', text: 'Start with independent restaurants. Use the template in your files.'},
       {t: 'tool', text: 'Read', arg: 'files/Ideal Client.md', input: 'files/Ideal Client.md', result: '# Ideal client\n- Independent, one to five locations\n- Prints menus at least four times a year'},
       {t: 'tool', text: 'Searched the web', arg: 'independent restaurant Springfield', input: 'independent restaurant Springfield', result: '12 results'},
       {t: 'msg', who: 'bot', at: '9:11 AM', text: 'Found 9 that fit. Three are strong: seasonal menus, no print shop listed, within 10 miles. The list is below.'},
       {t: 'file', name: 'springfield-restaurants.xlsx', size: '21 KB'},
       {t: 'memory', text: 'Lists use the Ideal Client template.'},
       {t: 'proposal', heading: 'How you work', line: 'Skip chains with more than five locations.', state: 'pending'},
       {t: 'day', text: 'Today'},
       {t: 'routine', name: 'Morning brief', at: '7:30 AM'},
       {t: 'msg', who: 'bot', at: '7:31 AM', text: 'Two new cafés opened in Springfield this week. I can add them to the list after merging the files.'},
       {t: 'choice', q: 'Which list should they go in?', options: ['The main list', 'A separate "new this week" sheet', 'Skip them'], picked: null},
       {t: 'approval', from: 'routine', tool: 'Run a command', folder: 'work/',
        command: 'python3 merge.py springfield-restaurants.xlsx new-this-week.csv \\\n  --sheet "Restaurants" \\\n  --dedupe name,address',
        actions: ['allow', 'deny'], state: 'pending'},
     ]},
    {id: 'writer', name: 'Writer', label: 'Drafts emails and one-pagers', engine: 'codex', picture: 'dream', permission: 'accept-edits',
     status: 'idle', unread: false, instructions: '# Writer\n\n## Who you are\nYou draft short, plain emails and one-page handouts.\n\n## Never\n- Never send anything.\n',
     memory: '', canSave: false, saved: {instructions: 'Saved yesterday', memory: 'Empty'}, versions: {instructions: [], memory: []}, apps: ['files'],
     files: [{name: 'tone-examples.md', size: '4 KB'}], skills: [], routines: [], notify: true,
     messages: [
       {t: 'day', text: 'Yesterday'},
       {t: 'msg', who: 'you', at: '3:10 PM', text: 'Draft a short intro email for the three strong leads.'},
       {t: 'msg', who: 'bot', at: '3:14 PM', text: 'Done. Three versions, under 120 words each, no prices. The draft is in intro-email.md.'},
       {t: 'file', name: 'intro-email.md', size: '3 KB'},
       {t: 'msg', who: 'scout', at: '3:20 PM', text: 'Writer, the farmers market list is in my files if you want examples of tone.'},
     ]},
    {id: 'ledger', name: 'Ledger', label: 'Matches receipts to the books', engine: 'local', picture: 'gronk', permission: 'accept-edits',
     status: 'failed', unread: true, line: 'Stopped: no model loaded',
     instructions: '# Ledger\n\n## Your job\nMatch each receipt in files/ to a line in the books.\n', memory: '', canSave: false,
     saved: {instructions: 'Saved Monday', memory: 'Empty'}, versions: {instructions: [], memory: []}, apps: [], files: [], skills: [],
     routines: [{id: 'month-end', name: 'Month end', every: 'month', day: 1, at: '08:00', tz: 'America/Chicago', on: true, next: 'Nov 1, 8:00 AM',
                 instruction: 'Match every receipt from last month and list the ones without a match.',
                 runs: [{at: 'Today, 8:00 AM', status: 'Stopped, no model loaded', ok: false}]}],
     notify: true,
     messages: [
       {t: 'day', text: 'Today'},
       {t: 'routine', name: 'Month end', at: '8:00 AM'},
       {t: 'failed', text: 'Month end stopped: no local model was loaded at 8:00 AM. Load a model in Dream, then run it again.'},
     ]},
    {id: 'inbox', name: 'Inbox Helper', label: 'Sorts the morning inbox', engine: 'local', picture: 'wisp', permission: 'accept-edits',
     status: 'working', unread: false, instructions: '# Inbox Helper\n\n## Your job\nSort the inbox export into urgent, this week and later.\n',
     memory: '', canSave: false, saved: {instructions: 'Saved Tuesday', memory: 'Empty'}, versions: {instructions: [], memory: []}, apps: ['files'],
     files: [], skills: [], routines: [{id: 'sweep', name: 'Inbox sweep', every: 'hours', n: 3, at: '09:00', tz: 'America/Chicago', on: true, next: 'Today, 12:00 PM',
       instruction: 'Sort anything new into urgent, this week and later.', runs: []}], notify: false,
     messages: [
       {t: 'day', text: 'Today'},
       {t: 'msg', who: 'you', at: '8:40 AM', text: "Sort yesterday's inbox export into urgent, this week and later."},
       {t: 'tool', text: 'Read', arg: 'files/inbox-export.csv', input: 'files/inbox-export.csv', result: '214 rows'},
     ]},
    {id: 'trends', name: 'Trend Watch', label: 'Reads what people are saying', engine: 'grok', picture: 'echo', permission: 'plan',
     status: 'idle', unread: false, instructions: '# Trend Watch\n', memory: '', canSave: false,
     saved: {instructions: 'Saved Sunday', memory: 'Empty'}, versions: {instructions: [], memory: []}, apps: ['browser'], files: [], skills: [], routines: [], notify: true,
     messages: [
       {t: 'day', text: 'Today'},
       {t: 'msg', who: 'bot', at: '7:05 AM', text: 'Three topics worth a look today. Seasonal menus are the biggest; two local news stories mention them.'},
     ]},
  ];
  const groups = [
    {id: 'launch', name: 'Launch team', members: ['scout', 'writer', 'trends'], status: 'idle', unread: false,
     messages: [
       {t: 'day', text: 'Today'},
       {t: 'msg', who: 'you', at: '10:12 AM', text: "@Writer redo the intro email for Scout's list. Trend Watch, anything we should mention?"},
       {t: 'msg', who: 'trends', at: '10:13 AM', text: 'Seasonal menus are in two local stories this week. Worth one line.'},
       {t: 'handoff', from: 'Scout', to: 'Writer', text: 'shared springfield-restaurants.xlsx', at: '10:14 AM'},
       {t: 'msg', who: 'writer', at: '10:16 AM', text: 'Done. The email now mentions seasonal menus in the second line.'},
       {t: 'file', name: 'intro-email.md', size: '3 KB'},
     ]},
  ];
  const q = new URLSearchParams(location.search);
  if(q.get('empty') === '1'){bots.length = 0; groups.length = 0;}
  const start = {bot: q.get('bot'), group: q.get('group'), settings: q.get('settings'), item: q.get('item'), newBot: q.get('new') === '1',
    pane: q.get('pane'), top: q.get('top') === '1', prefs: q.get('prefs')};
  return {ENGINES, PERMISSIONS, MODELS, APPS, style: q.get('style') === 'rings' ? 'rings' : 'clouds', bots, groups, start};
})();
