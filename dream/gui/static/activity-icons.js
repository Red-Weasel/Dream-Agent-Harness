/* Dream's weather-for-every-state icon set. No network, canvas, or markup parsing. */
(() => {
  'use strict';
  if (window.DreamActivityIcons) return;
  const NS = 'http://www.w3.org/2000/svg';
  const colors = Object.freeze({purple:'#c79cff', violet:'#b49bff', blue:'#68c7f5',
    periwinkle:'#96afff', cyan:'#6bdcf0', mint:'#71e4c8', gold:'#f6ce6d', peach:'#ffad88', pink:'#ff8094'});
  const shape = (tag, attributes) => [tag, attributes, []];
  const path = (d, color, filled = false) => shape('path', {d, ...(filled ? {fill:colors[color], stroke:'none', 'fill-rule':'evenodd'} : {stroke:colors[color]})});
  const circle = (cx, cy, r, color, filled = false) => shape('circle', {cx, cy, r, ...(filled ? {fill:colors[color], stroke:'none'} : {stroke:colors[color]})});
  const ellipse = (cx, cy, rx, ry, color, transform) => shape('ellipse', {cx, cy, rx, ry, stroke:colors[color], ...(transform ? {transform} : {})});
  const part = (name, motion, children, delay = 0) => ['g', {'class':'dai-part'+(delay ? ' dai-delay-'+delay : ''), 'data-part':name, 'data-motion':motion}, children];
  const star = (x, y, r, color) => path(`M${x} ${y-r} Q${x+1} ${y-1} ${x+r} ${y} Q${x+1} ${y+1} ${x} ${y+r} Q${x-1} ${y+1} ${x-r} ${y} Q${x-1} ${y-1} ${x} ${y-r}Z`, color, true);
  const cloud = (color) => path('M19 45H15C5 45 4 30 13 27C15 26 18 26 20 27C22 11 44 10 48 26C62 23 65 45 51 45H43', color);
  const crescent = (color) => path('M39 8C19 9 8 27 17 44C24 58 43 59 54 45C38 51 21 38 24 23C25 16 31 11 39 8Z', color);
  const arrow = (direction, color) => path(direction === 'down' ? 'M32 31V54M26 48L32 54L38 48' : 'M32 55V32M26 38L32 32L38 38', color);
  const bolt = (color) => path('M39 6L19 34H31L24 58L45 29H33Z', color, true);
  const definitions = {
    thinking: [part('thought-cloud','float',[path('M24 43C9 47 4 28 18 24C20 10 39 8 45 23C62 21 64 42 48 43C41 54 27 50 24 43Z','purple')]), part('near-thought','bubble',[circle(16,51,3,'purple',true)]), part('far-thought','bubble',[circle(9,58,2.3,'purple',true)],2)],
    reasoning: [part('spiral','turn',[path('M8 29C11 5 41 3 51 20C61 39 43 58 26 52C10 47 11 27 24 21C36 15 48 29 40 38C35 45 24 39 28 32C30 29 34 30 34 34','periwinkle')])],
    dreaming: [part('moon','sway',[crescent('gold')])],
    planning: [part('connection','trace',[path('M19 40L45 19M47 22L45 43','periwinkle')]), part('origin','twinkle',[star(12,45,8,'purple')]), part('destination','twinkle',[star(51,13,8,'purple')],2), part('milestone','twinkle',[star(44,51,7,'blue')],4)],
    insight: [part('spark','shine',[star(32,32,22,'gold')])],
    'deep-thought': [part('moon','sway',[path('M28 9C8 13 7 42 26 49C31 51 36 51 39 49M28 9C18 23 19 33 25 38','purple')]), part('cloud','float',[path('M37 48H32C21 48 22 33 33 32C35 18 53 18 56 33C69 32 68 49 56 49H37','periwinkle')])],
    'tool-call': [part('bolt','energize',[bolt('gold')])],
    terminal: [part('prompt','enter',[path('M13 19L27 32L13 45','mint')]), part('cursor','settle',[path('M36 45H53','mint')])],
    coding: [part('left-bracket','nudge-left',[path('M13 19L1 32L13 45','purple')]), part('right-bracket','nudge-right',[path('M51 19L63 32L51 45','purple')]), part('code-spark','shine',[star(32,32,14,'gold')])],
    writing: [part('quill','write',[path('M12 49C15 29 30 16 51 7C48 25 38 43 20 48L12 49ZM8 57L36 30M16 46L16 38M26 39L34 38','peach')])],
    reading: [part('upper-line','flow',[path('M13 27H40','cyan')]), part('lower-line','flow',[path('M2 39H36C47 39 47 50 37 50H22','cyan')],2), part('reading-spark','twinkle',[star(53,26,12,'gold')])],
    editing: [part('pencil','write',[path('M13 45L43 15L53 25L23 55L9 60L13 45ZM38 20L48 30M13 45L23 55','peach')]), part('edit-spark','twinkle',[star(56,10,8,'gold')],2)],
    browsing: [part('globe','breathe',[circle(31,32,22,'blue'),ellipse(31,32,9,22,'blue'),path('M11 23H50M10 40H50','blue')]), part('orbit','orbit',[path('M53 17C76 10 56 31 29 43C1 56 -9 46 11 36','purple')])],
    searching: [part('glass','scan',[circle(27,27,17,'cyan'),path('M40 40L55 55','cyan')]), part('found','shine',[star(27,27,11,'gold')])],
    exploring: [part('near-trail','shoot',[path('M20 32L54 8L31 31Z','periwinkle',true)]), part('far-trail','shoot',[path('M33 37L65 7L44 32Z','periwinkle',true)],2), part('explorer','twinkle',[star(19,44,11,'gold')])],
    fetching: [part('source','rain',[path('M32 7V24','blue')]), part('drop','drop',[path('M32 31C28 39 22 42 22 49C22 62 42 62 42 49C42 42 36 39 32 31Z','blue',true)])],
    download: [part('cloud','still',[cloud('blue')]), part('arrow','down',[arrow('down','blue')])],
    upload: [part('cloud','still',[cloud('mint')]), part('arrow','up',[arrow('up','mint')])],
    streaming: [part('first-stream','flow',[path('M9 48L24 20','cyan')]), part('second-stream','flow',[path('M25 46L38 22','cyan')],2), part('third-stream','flow',[path('M39 48L54 20','cyan')],4)],
    processing: [part('vortex','turn',[path('M56 11C26 -1 8 15 12 33C14 45 31 45 36 34C40 26 32 20 27 25C21 31 26 35 30 32M8 56C38 68 58 47 49 30C44 20 31 20 28 29M10 39C1 23 17 4 35 8M53 26C62 45 42 63 23 58','purple')])],
    parallel: [part('upper-current','flow',[path('M10 25H38C51 25 51 9 38 9','cyan')]), part('middle-current','flow',[path('M3 36H56C68 36 68 19 56 19','cyan')],2), part('lower-current','flow',[path('M25 46H40C50 46 50 55 40 55H35','cyan')],4)],
    agents: [part('lead','twinkle',[star(32,13,12,'purple')]), part('left-agent','twinkle',[star(10,36,12,'cyan')],2), part('right-agent','twinkle',[star(50,43,14,'gold')],4)],
    delegating: [part('lead','breathe',[circle(8,32,4.5,'purple',true)]), part('branches','trace',[path('M18 32C33 31 31 17 44 16M18 32C31 33 33 49 44 48','purple')]), part('upper-agent','twinkle',[star(56,16,10,'gold')],2), part('lower-agent','twinkle',[star(56,49,10,'gold')],4)],
    merging: [part('upper-branch','trace',[path('M3 15H18C29 15 34 32 48 32','mint')]), part('lower-branch','trace',[path('M3 49H18C29 49 34 32 48 32','mint')],2), part('merged-arrow','nudge-right',[path('M48 32H62M57 27L62 32L57 37','mint')])],
    memory: [part('planet','still',[circle(31,32,20,'purple')]), part('memory-orbit','orbit',[ellipse(31,32,33,7,'peach','rotate(-29 31 32)')])],
    context: [part('upper-context','gather',[path('M16 20H49','periwinkle')]), part('middle-context','breathe',[path('M5 32H61','periwinkle')]), part('lower-context','gather',[path('M16 44H49','periwinkle')],2)],
    waiting: [part('hourglass','wait',[path('M16 10C16 31 47 31 47 10M16 53C16 32 47 32 47 53M32 26V37','purple')])],
    paused: [part('left-pause','settle',[path('M25 20V45','gold')]), part('right-pause','settle',[path('M39 20V45','gold')],1)],
    retrying: [part('retry-arrow','turn',[path('M14 20C27 2 49 12 52 28M45 24L52 28L57 20M11 28C6 49 28 63 45 49','blue')])],
    testing: [part('test-sun','breathe',[circle(32,32,16,'mint')]), part('check','enter',[path('M25 33L30 38L39 28','mint')]), part('rays','twinkle',[path('M32 2V9M32 55V62M2 32H9M55 32H62M11 11L16 16M48 48L53 53M11 53L16 48M48 16L53 11','gold')])],
    running: [part('upper-funnel','funnel',[ellipse(32,12,25,6,'periwinkle')]), part('middle-funnel','funnel',[path('M13 20C3 31 42 34 51 25','periwinkle')],1), part('lower-funnel','funnel',[path('M20 32C8 40 37 45 43 37','periwinkle')],2), part('tail','funnel',[path('M28 43C18 49 34 51 42 45C39 55 33 58 27 60','periwinkle')],3)],
    complete: [part('sunrise','rise',[path('M16 49C16 20 49 20 49 49','gold')]), part('horizon','still',[path('M1 49H63','gold')]), part('sun-rays','arrive',[path('M32 12V21M13 18L18 25M3 33L11 36M52 18L47 25M61 33L53 36','gold')])],
    warning: [part('storm-cloud','still',[path('M18 41H15C2 41 3 23 16 22C18 5 41 4 46 21C61 18 66 40 51 41','purple')]), part('warning-bolt','notice',[path('M35 28L23 46H32L25 61L44 40H34L35 28Z','peach',true)])],
    error: [part('broken-bolt','error',[path('M39 4L20 31H33L27 41L45 24H33Z','pink',true),path('M26 41L20 59L31 45Z','pink',true)])],
    interrupted: [part('eclipse','arrive',[path('M35 9C7 1 2 49 29 55C43 59 57 48 57 32C57 17 45 9 35 9ZM35 9C20 17 18 43 35 54C47 53 56 43 56 32C56 19 46 10 35 9Z','purple',true)])],
    resting: [part('resting-moon','sway',[path('M33 27C16 30 17 53 32 57C40 59 48 55 50 49C36 53 25 40 33 27Z','purple')]), part('left-star','twinkle',[star(10,23,11,'gold')]), part('right-star','twinkle',[star(58,15,8,'gold')],3)]
  };
  const names = Object.freeze(Object.keys(definitions));
  const resolve = name => typeof name === 'string' && Object.hasOwn(definitions, name.toLowerCase().trim().replace(/[ _]+/g,'-')) ? name.toLowerCase().trim().replace(/[ _]+/g,'-') : 'thinking';
  function node([tag, attributes, children]) {
    const element = document.createElementNS(NS, tag);
    for (const [key,value] of Object.entries(attributes)) element.setAttribute(key, String(value));
    for (const child of children) element.append(node(child));
    return element;
  }
  function settings(name, options = {}) {
    const key = resolve(name), source = options && typeof options === 'object' ? options : {};
    const size = typeof source.size === 'number' && Number.isFinite(source.size) ? Math.max(12, Math.min(256, source.size)) : 24;
    const label = typeof source.label === 'string' ? source.label : key.replaceAll('-',' ').replace(/^./, c => c.toUpperCase());
    return {key, size, label, animated:source.animated !== false};
  }
  function create(name, options) {
    const {key,size,label,animated} = settings(name,options), host = document.createElement('span');
    host.className='dai'; host.dataset.dreamActivityIcon=''; host.dataset.icon=key; host.dataset.animated=String(animated); host.dataset.size=String(size);
    if (label) {host.setAttribute('role','img');host.setAttribute('aria-label',label);} else host.setAttribute('aria-hidden','true');
    const svg=node(['svg',{viewBox:'0 0 72 72',width:size,height:size,fill:'none','stroke-width':2.8,'stroke-linecap':'round','stroke-linejoin':'round','aria-hidden':'true',focusable:'false'},[
      ['g',{transform:'translate(4 4)'},definitions[key]]
    ]]);
    host.append(svg); return host;
  }
  function set(host, name, options) {
    if (!host || host.nodeType !== 1 || typeof host.append !== 'function') throw new TypeError('Choose an element to hold the activity icon.');
    const spec=settings(name,options), existing=[...host.children].find(child => child.matches('span.dai[data-dream-activity-icon]'));
    if (existing && existing.dataset.icon===spec.key && existing.dataset.size===String(spec.size) && existing.dataset.animated===String(spec.animated) && (existing.getAttribute('aria-label')||'')===spec.label) return existing;
    const icon=create(spec.key,spec); if(existing)existing.replaceWith(icon);else host.prepend(icon);return icon;
  }
  function visibility(){document.documentElement.dataset.dreamIconsPaused=String(document.hidden);}
  document.addEventListener('visibilitychange',visibility);visibility();
  window.DreamActivityIcons=Object.freeze({names,create,set});
})();
