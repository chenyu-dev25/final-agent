// The engraving and six geometric marks are adapted from portrait-lab/ink.
(() => {
'use strict';
let serial = 0;
const clamp = (n, min, max) => Math.max(min, Math.min(max, n));
const seqs = values => Array.isArray(values) ? [...new Set(values.filter(Number.isSafeInteger))] : [];

function el(tag, parent, name, label) {
  const e = document.createElement(tag);
  if (name) e.className = 'fap-' + name;
  if (label != null) e.textContent = label;
  parent.append(e);
  return e;
}

function button(parent, name, text, hint, action) {
  const b = el('button', parent, name, text);
  b.type = 'button';
  b.title = hint;
  b.setAttribute('aria-label', hint);
  b.onclick = action;
  return b;
}

function svg(tag, parent, attrs) {
  const e = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [key, value] of Object.entries(attrs)) e.setAttribute(key, value);
  parent.append(e);
  return e;
}

function portrait(uid) {
  return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="-13 -12 606 606" preserveAspectRatio="xMidYMid slice">
<defs>
 <pattern id="fap-${uid}-h" width="4" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(33)"><path d="M0 0V6" stroke="#151d24" stroke-width="1.2"/></pattern>
 <pattern id="fap-${uid}-v" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(-25)"><path d="M0 0V6" stroke="#c0c0ae" stroke-width="1.2"/></pattern>
 <filter id="fap-${uid}-ink"><feTurbulence type="fractalNoise" baseFrequency=".66" numOctaves="3" stitchTiles="stitch"/></filter>
</defs>
<path fill="#f6f1e4" d="M-40 -45H675V750H-40Z"/>
<circle cx="318" cy="298" r="222" fill="#ec643f"/>
<g fill="#1d201f" stroke="#1d201f" stroke-width="3" stroke-linejoin="round">
<!-- neck & jaw -->
<path fill="#f9f1db" d="M196 268Q230 354 189 415L254 493L381 524L355 445L347 400Q406 413 412 393L410 375L420 365L419 354L428 348L420 326Q452 319 445 308L406 262L403 228Q414 176 363 152L227 188Z"/>
<path fill="#bb9576" stroke="none" d="M401 228l-16 46 22-6 19 38-16-40zM444 313l-18-7-15 12-14-1 21 9zM419 356l-25 2 22 4zM344 400Q303 385 276 345L298 410L356 445z"/>
<path d="M347 401L361 466Q322 442 294 383L274 334Q300 382 347 401Z"/>
<path fill="url(#fap-${uid}-h)" stroke="none" d="M206 330L271 322 322 406 346 470 192 396Z"/>
<path d="M400 237Q382 228 356 246L394 243Z M395 260Q386 253 372 259L397 258Z"/>
<path d="M390 256q6 4 1 11l-4-2-1-8z"/>
<path stroke-width="2" fill="none" d="M397 269l-15 2m-5-9 6 2m39 60-14-4q5-6 11-3M427 348l-29 2-7-2m23 17-11 2"/>
<!-- wind swept hair -->
<path d="M206 365Q193 342 169 331L178 353Q147 330 140 300L139 321Q125 302 127 272L117 283Q117 250 128 221Q108 226 92 216Q117 219 134 189Q111 196 94 178Q124 190 165 144L127 147Q172 137 201 111L159 113Q201 107 243 88Q261 82 285 84L253 68Q288 68 314 90Q332 93 376 80L362 96Q409 95 430 148L408 135Q436 173 418 208L398 177L392 214L378 179Q359 220 326 221L345 195Q313 225 308 262L302 247L282 299L267 268L245 298L237 344L223 325L217 353L208 330Z"/>
<g stroke-width="2.2" fill="none">
<path d="M127 255Q98 285 96 253M143 194Q101 207 83 184M125 226Q98 241 74 229M153 154Q122 167 109 149M175 122Q125 133 109 111M185 114Q169 89 145 100M164 126Q202 73 294 91M268 85Q238 58 223 79M323 93Q294 55 261 57M351 93Q389 65 410 91M403 116Q452 132 441 181M419 137Q465 186 412 233M395 168L402 218M370 184Q358 227 328 234M361 196Q354 222 316 228M311 224L297 286M153 319L170 356M209 365L193 332"/>
</g>
<path stroke="none" fill="#33404a" d="M134 233Q174 127 295 106L234 130L268 127L195 153L237 148L177 183L205 174Z"/>
<g fill="none" stroke="#68716a" stroke-width="1.3"><path d="M171 184Q205 141 275 130M192 180L255 151M188 199L227 171M164 194L182 170M150 211L165 193M255 110L288 100M369 110Q392 110 409 143M397 138Q416 166 411 186M140 252Q131 284 150 299"/></g>
<path fill="#f1d6b4" d="M284 284C272 257 244 254 248 281C252 310 275 323 283 306"/>
<path fill="none" stroke-width="2" d="M256 285Q253 262 268 279Q278 285 272 291L266 288L272 300L278 298"/>
<!-- spectacles -->
<path d="M273 268L365 249L375 252L369 257L279 272Z"/>
<path fill="#d2d4c5" fill-opacity=".28" stroke-width="4.5" d="M364 251Q391 242 419 245L414 274Q411 284 381 281Q372 279 364 251Z"/>
<path d="M416 248L430 245L423 266L416 272Z" fill="none" stroke-width="3"/>
<path d="M379 253L395 248L380 273Z" fill="#fffdf7" stroke="none" opacity=".55"/>
<!-- jacket -->
<path d="M100 450L152 393L164 353L211 357L311 407L364 465L357 428L379 447L398 511L490 571L566 700H23Q32 528 90 497L129 469Z"/>
<path d="M113 447L168 368L217 385L184 383L144 423L255 437L157 441L267 489Z" fill="#323634"/>
<path d="M134 460L285 514L168 493L72 562Z" fill="url(#fap-${uid}-v)" stroke="none"/>
<path d="M89 553Q185 497 264 541Q174 503 41 644Z M393 535L430 590L516 650L474 583Z" fill="#323634"/>
<path d="M165 360Q319 411 379 516L352 490Q301 424 165 360Z" stroke="none" fill="#e1dac1"/>
<g fill="none" stroke="#a6aba0" stroke-width="1.8"><path d="M123 448L301 513L360 573M168 371L244 403M164 377L223 403M139 465L223 496M73 567Q148 506 228 532M392 525L475 580M449 572L489 604M59 615L136 563M76 612L104 589M388 547L441 700M385 554L430 700M310 429L325 449M370 460L384 506"/></g>
</g>
<rect x="-30" y="-30" width="680" height="680" filter="url(#fap-${uid}-ink)" opacity=".19" style="mix-blend-mode:multiply"/>
</svg>`;
}

function emblem(j){
 const repeat=(n,f)=>Array.from({length:n},(_,i)=>f(i)).join('')
 let m=''
 if(j===0)m=repeat(14,i=>{const y=-24+i*3.68,x=Math.sqrt(26*26-y*y);return '<path d="M-'+x+' '+y+' H'+x+'" stroke-width="'+(.62+i*.205)+'"/>'})
 if(j===1)m=repeat(14,i=>'<ellipse rx="7.4" ry="15" cy="-11" transform="rotate('+i*360/14+')" stroke-width="1.25"/>')
 if(j===2)m=repeat(7,i=>'<path d="M-22 '+(-11+3.75*i)+'l22 -12 22 12-22 12Z" stroke-width="1.45"/>')
 if(j===3)m=repeat(22,i=>'<path d="M-1.1 -26h2.2L.55 -7h-1.1Z" fill="currentColor" stroke="none" transform="rotate('+i*360/22+')"/>')+'<circle fill="var(--fap-red)" stroke="none" r="3.6"/>'
 if(j===4)m=repeat(10,i=>'<path d="M-26 '+(-5+i*2.6)+'c19 -36 33 16 52 -16" stroke-width="1.7" stroke-linecap="round"/>')
 if(j===5)m=repeat(7,i=>'<rect x="-17" y="-17" width="34" height="34" rx="3" transform="rotate('+i*8+') scale('+(1.15-i*.115)+')" stroke-width="1.7"/>')
 return '<svg viewBox="-28 -28 56 56" fill="none" stroke="currentColor" aria-hidden="true"><g transform="rotate('+[-25,0,-6,0,-8,0][j]+')">'+m+'</g></svg>'
}

// Keep direction and provenance even when exploring an incoming link.
function indexGraph(graph, grouped, days) {
  const nodes = new Map();
  const add = ({id, label, sources}) => {
    if (typeof id === 'string' && !nodes.has(id)) {
      nodes.set(id, {id, label: String(label || id), sources: seqs(sources), links: [], mark: (parseInt(id.slice(-6), 16) || 0) % 6});
    }
  };
  for (const n of graph.nodes || []) if (n) add(n);
  add({id: 'me', label: '我'});
  const me = nodes.get('me');
  const byIndex = [];
  const now = Date.now()/1000;
  const recentEdges = [];
  for (const [i,e] of (graph.edges || []).entries()) {
    const a = nodes.get(e?.source), b = nodes.get(e?.target);
    if (!a || !b || a === b) continue;
    const basis = !e.confirmed && e.basis === 'tentative' ? '待核实'
      : !e.confirmed && e.basis === 'observed' ? '观察' : '';
    const prefix = basis && basis + ' · ';
    const relation = String(e.relation || '相关');
    const recent = days > 0 && Number.isFinite(e.time) && e.time <= now && e.time >= now-days*86400;
    const edge = {
      basis, prefix, relation:prefix+relation, scope:e.scope, predicate:relation,
      label:prefix + a.label + ' · ' + relation + ' · ' + b.label,
      sources:seqs(e.sources), recent, time:e.time
    };
    if (recent) {
      recentEdges.push(edge);
      a.recent = b.recent = true;
    }
    const link = {node: b, edge};
    if (grouped && recent) {
      // The overview represents this relationship, not every mention of its target.
      edge.sources = edge.sources.filter(seq => {
        const stamp = graph.sources?.[seq]?.time;
        return stamp >= now-days*86400 && stamp <= now;
      });
    }
    byIndex[i] = link;
    a.links.push(link);
    b.links.push({node: a, edge, incoming: true});
  }
  // These are views over the same links. Never count a heading as a fact,
  // give it a synthetic timestamp, or replace a source with a category.
  const facets = new Map();
  if (grouped) {
    for (const [i,f] of graph.facets.entries()) {
      const links = f.edges.map(k => byIndex[k]).filter(l => l && (!days || l.edge.recent));
      if (!links.length) continue;
      links.sort((a,b) => (b.edge.time || 0) - (a.edge.time || 0));
      const sources = seqs(links.flatMap(l => l.edge.sources)).sort((a,b) => b-a);
      const recent = links.some(l => l.edge.recent);
      const node = {id:'facet-'+f.id, facet:f.id, label:f.label, slot:i, mark:[1,0,4,3,5,2][i],
                    links, sources, recent};
      facets.set(node.id, node);
    }
    me.groups = [...facets.values()].map(node => ({
      node, edge:{label:node.label, relation:node.links.length+' 条', sources:node.sources, recent:node.recent}
    }));
  }
  return {nodes, facets, recentEdges:recentEdges.sort((a,b) => b.time-a.time)};
}

// Static grain is painted once per size. Both themes use the same alpha mask.
function grain(canvas, w, h) {
  const c = canvas.getContext('2d');
  if (!c) return;
  canvas.width = w;
  canvas.height = h;
  let seed = 682;
  const rand = () => (seed = (1664525 * seed + 1013904223) >>> 0) / 4294967296;
  const area = Math.min(w * h, 600000);
  for (let side = 0; side < 2; side++) {
    if (side) { c.translate(w, h); c.scale(-1, -1); }
    for (let i = 0; i < area / 28; i++) {
      const t = rand(), k = rand();
      const y = .08 + .105 * Math.cos(t * 4 + k * 2.55) + .07 * Math.sin(t * 7 + k * 3.4);
      c.globalAlpha = (.12 + rand() * .45) * (1 - t) ** 2 * (1 - k * .7);
      c.fillRect(t * w * .51, h - h * (y + (rand() - .5) * (.019 + k * .17)), 1, 1);
    }
  }
}
const slots = [[], [2], [5,2], [0,2,4], [0,1,3,4], [0,1,2,3,4], [0,1,2,3,4,5]];
// Mirror the left and right of the network around the fixed portrait.
const homes = [[.27,.20],[.73,.20],[.85,.485],[.73,.77],[.27,.77],[.15,.485]];

// Normalized coordinates keep all six marks stable across period changes.
// Each pair after the mark locates one tip. The full list is one click away.
const wide = [
  [.345,.262, .199,.119,.408,.103,.276,.074,.345,.149,.147,.185,.455,.186],
  [.642,.235, .577,.098,.795,.129,.693,.071,.855,.185,.525,.163,.751,.074],
  [.245,.494, .100,.366,.131,.650,.201,.338,.211,.616,.064,.595,.056,.397],
  [.663,.726, .588,.888,.856,.843,.707,.912,.791,.900,.915,.786,.536,.820],
  [.359,.748, .162,.871,.400,.912,.271,.913,.344,.868,.105,.815,.457,.835],
  [.745,.462, .888,.329,.863,.604,.797,.360,.778,.635,.935,.548,.936,.376]
];
const narrow = [
  [.255,.178, .106,.084,.389,.090,.212,.065,.302,.108],
  [.746,.178, .610,.088,.913,.076,.706,.067,.823,.109],
  [.154,.457, .077,.338,.293,.366,.182,.366,.072,.398],
  [.747,.810, .608,.918,.890,.916,.708,.943,.811,.883],
  [.255,.810, .099,.916,.389,.915,.209,.940,.304,.887],
  [.842,.457, .713,.366,.931,.338,.815,.366,.944,.400]
];

function mount(container, {onSource, readQuote, initialPath} = {}) {
  const uid = ++serial;
  const root = el('div', container, 'graph');
  root.setAttribute('role', 'region');
  root.setAttribute('aria-label', '人物关系图');
  const field = el('canvas', root, 'field');
  field.setAttribute('aria-hidden', 'true');
  const toolbar = el('div', root, 'bar');
  const board = el('div', root, 'board');
  const hint = el('div', root, 'hint');
  hint.setAttribute('role', 'status');
  const panel = el('div', root, 'panel');
  panel.hidden = true;
  panel.setAttribute('role', 'dialog');
  const motion = matchMedia('(prefers-reduced-motion: reduce)');
  let nodes = new Map(), sources = {}, path = [{id: 'me', page: 0}];
  if (Array.isArray(initialPath) && initialPath[0]?.id === 'me') {
    path = initialPath.map(p => ({id:p?.id, page:Number.isSafeInteger(p?.page) ? p.page : 0}));
  }
  let rawGraph, facets = new Map(), recentEdges = [];
  const home = () => path[0];
  home().raw = !!initialPath?.[0]?.raw;
  home().days = [7,30,90].includes(initialPath?.[0]?.days) ? initialPath[0].days : 0;
  const lookup = id => nodes.get(id) || facets.get(id);
  function project() {
    ({nodes,facets,recentEdges} = indexGraph(rawGraph, !home().raw && rawGraph.facets?.length === 6, home().days));
    const missing = path.findIndex(p => !lookup(p.id));
    if (missing > 0) path.length = missing;
  }
  let w = 0, h = 0, cx, cy, radius, markSize, orbit, hub, items = [], drag, opener;
  let reading, leave;
  const control = name => document.getElementById('portrait-' + name);
  const rail = control('period'), menu = control('more'), mode = control('network');
  const recent = control('recent'), search = control('explore');
  const compact = () => w < 555;
  if (rail) {
    for (const days of [0, 7, 30, 90]) {
      const caption = days ? days + ' 天' : '总览';
      const tab = button(rail, 'period-tab', caption, days ? '最近 ' + caption : caption, () => {
        close(false);
        home().days = days;
        project();
        render();
        tab.focus({preventScroll:true});
      });
      tab.dataset.days = days;
    }
  }
  if (mode) mode.onclick = () => {
    path.length = 1;
    home().raw = !home().raw;
    home().page = 0;
    project();
    render(true);
  };
  if (search) search.onclick = () => browse(menu);
  if (recent) recent.onclick = () => recentList(menu);
  function controls(grouped) {
    if (rail) {
      rail.hidden = !grouped;
      for (const tab of rail.children) tab.setAttribute('aria-pressed', String(+tab.dataset.days === home().days));
    }
    if (mode) {
      mode.hidden = rawGraph.facets?.length !== 6 || nodes.size <= 1;
      mode.setAttribute('aria-pressed', String(home().raw));
      mode.querySelector('span').textContent = home().raw ? '返回关于我' : '关系网';
    }
    if (search) search.hidden = nodes.size <= 1;
    if (recent) {
      recent.hidden = !grouped || !home().days || !recentEdges.length;
      recent.querySelector('span').textContent = '最近记忆 · ' + recentEdges.length;
    }
  }
  let time = 0, last = 0, frameId, visible = true, disposed = false;
  const current = () => path[path.length - 1];

  function close(restore = true) {
    if (panel.hidden) return;
    reading?.abort();
    panel.hidden = true;
    panel.replaceChildren();
    if (panel.classList.contains('fap-insight')) {
      panel.classList.remove('fap-insight');
      root.removeAttribute('data-side');
      board.inert = false;
      network?.reset();
    }
    if (restore && opener?.isConnected) opener.focus({preventScroll:true});
    opener = null;
    animate();
  }

  function dialog(title, from) {
    close(false);
    opener = from;
    panel.replaceChildren();
    panel.setAttribute('aria-label', title);
    const top = el('div', panel, 'panel-title');
    el('strong', top, '', title);
    const dismiss = button(top, 'close', '×', '关闭', () => close());
    const list = el('div', panel, 'list');
    panel.hidden = false;
    dismiss.focus({preventScroll:true});
    return list;
  }

  function browse(from, query = '') {
    network?.reset();
    const list = dialog('全部节点 · ' + nodes.size, from);
    const input = el('input', panel, 'search');
    input.type = 'search';
    input.value = query;
    input.placeholder = '搜索节点';
    input.setAttribute('aria-label', input.placeholder);
    panel.insertBefore(input, list);
    let matches, count;
    function appendRows() {
      const slice = matches.slice(count, count + 50);
      for (const n of slice) {
        const row = button(list, 'row', n.label, '查看「' + n.label + '」的关系', () => explore(n));
        el('small', row, '', n.links.length + ' 条关系  ›');
      }
      count += slice.length;
      if (count < matches.length) {
        button(list, 'row', '显示更多', '显示更多节点', e => {
          const lastRow = e.currentTarget.previousElementSibling;
          e.currentTarget.remove();
          appendRows();
          lastRow.nextElementSibling.focus();
        });
      }
    }
    input.oninput = () => {
      const query = input.value.trim().toLowerCase();
      matches = [...nodes.values()].filter(n => n.label.toLowerCase().includes(query));
      count = 0;
      list.replaceChildren();
      if (!matches.length) el('span', list, 'none', '没有匹配的节点');
      appendRows();
    };
    input.oninput();
    input.focus({preventScroll:true});
  }

  function recentList(from) {
    network?.reset();
    const list = dialog('近 '+home().days+' 天提到的关系',from);
    for (const edge of recentEdges) {
      const date = new Date(edge.time*1000).toLocaleDateString('zh-CN');
      const row = button(list,'message','',edge.label+' · 查看来源',()=>{
        close();
        showSources(edge,from);
      });
      el('small',row,'',date+'  ↗');
      el('span',row,'',edge.label);
    }
  }

  function showSources(item, from) {
    network?.reset();
    if (item.sources.length === 1) {
      onSource?.(item.sources[0]);
      return;
    }
    const list = dialog(item.label, from);
    if (!item.sources.length) el('span', list, 'none', '暂无对应消息');
    for (const seq of item.sources) {
      const s = sources[seq];
      const date = new Date(Number(s?.time) * 1000);
      const stamp = s?.time && Number.isFinite(+date)
        ? date.toLocaleString('zh-CN', {year:'numeric', month:'numeric', day:'numeric', hour:'2-digit', minute:'2-digit'}) : '';
      const caption = s?.origin ? s.origin + ' · ' + s.title : '#' + seq + '  ' + stamp;
      const row = button(list, 'message', '', caption + ' ' + (s?.text || ''), () => {
        close();
        onSource?.(seq);
      });
      el('small', row, '', caption + '  ↗');
      if (s?.text) el('span', row, '', s.text);
    }
    list.firstElementChild?.focus?.({preventScroll:true});
  }

  // Fetch only the selected user turn on demand. Never present the graph's
  // extracted triple as a direct quote, or load every conversation at once.
  function insight(parent, index, from) {
    clearTimeout(leave);
    const links = parent.node.links;
    const {node, edge} = links[index];
    const seq = edge.sources.reduce((latest, id) =>
      (sources[id]?.time || 0) > (sources[latest]?.time || 0) ? id : latest, edge.sources[0]);
    const ref = sources[seq];
    const list = dialog(parent.node.label + ' · ' + edge.predicate, from);
    panel.classList.add('fap-insight');
    root.dataset.side = parent.hx < cx ? 'right' : 'left';
    board.inert = true;
    const stamp = el('span', panel.querySelector('strong'), 'stamp');
    stamp.innerHTML = emblem(parent.node.mark);
    el('h3', list, '', node.label);
    const context = [edge.scope, edge.basis].filter(Boolean).join(' · ');
    if (context) el('p', list, '', context);
    const date = ref?.time ? new Date(ref.time * 1000).toLocaleDateString('zh-CN') : '';
    el('small', list, '', [ref?.origin || '对话记录', ref?.title, date].filter(Boolean).join(' · '));
    if (seq != null) {
      const quote = el('blockquote', list, '', '正在读取…');
      const {signal} = reading = new AbortController();
      const unavailable = () => { if (!signal.aborted) quote.textContent = '暂时无法读取这条记录。'; };
      readQuote(seq, signal).then(text => {
        if (signal.aborted) return;
        if (text) quote.textContent = text;
        else unavailable();
      }).catch(unavailable);
      button(list, 'message', seq < 0 ? '查看原摘录  ↗' : '查看原对话  ↗', '查看来源', () => {
        close();
        onSource?.(seq);
      });
      if (edge.sources.length > 1) {
        button(list, 'alt', '其他来源 · ' + edge.sources.length, '查看所有来源', () => {
          close();
          showSources(edge, from);
        });
      }
    } else el('span', list, 'none', '暂无对应消息');
    if (links.length > 1) {
      const foot = el('div', panel, 'foot');
      el('span', foot, '', (index + 1) + ' / ' + links.length);
      button(foot, 'next', '下一条  →', '下一条记忆', () => {
        close(false);
        const next = (index+1) % links.length;
        network?.light(parent);
        insight(parent, next, from);
        panel.querySelector('.fap-next')?.focus({preventScroll:true});
      });
    }
    animate();
  }

  function explore(node) {
    const index = path.findIndex(p => p.id === node.id);
    if (index >= 0) path.length = index + 1;
    else path.push({id: node.id, page: 0});
    render(true);
  }

  function drawIcon(parent, node, name) {
    const b = name === 'hub' && node.groups
      ? el('div', parent, name)
      : button(parent, name, '', node.label + ' · 查看来源消息', e => showSources(node, e.currentTarget));
    const art = el('span', b, 'art');
    art.setAttribute('aria-hidden', 'true');
    // Only the fixed engraving (numeric mount ID) or a locally chosen mark enters this sink.
    art.innerHTML = node.id === 'me' ? portrait(uid + '-' + name + '-' + items.length) : emblem(node.mark);
    if (node.id === 'me') b.classList.add('fap-person');
    el('span', b, 'label', node.label);
    return b;
  }

  // Start with the six large nodes and grow a second, quieter layer from
  // their real adjacency lists. A branch shared by two topics is drawn once.
  function overview(center, svgLayer) {
    const grouped = !!center.groups;
    const me = {node:center, x:cx, y:cy, group:hub};
    const points = new Map([[center, me]]);
    for (const n of items) points.set(n.node, n);
    const satellites = [], lines = [];
    const large = new Set(items.map(n => n.edge));
    const queue = grouped ? items : [...items, me];
    const rx = w*.45, ry = h*.416;
    const full = Math.PI*2;
    // Leave room for each 20px pointer target even on the shorter axis.
    const limit = Math.min(96, points.size + Math.floor(Math.min(rx,ry)*full/22));
    for (const parent of queue) {
      const tips = parent.tips;
      for (const [index, {node, edge}] of parent.node.links.entries()) {
        // Grouped tips represent individual claims, not entities. Two claims
        // can share a target and have different evidence.
        if (grouped && index * 2 >= tips.length) break;
        if (!grouped && (points.has(node) || points.size >= limit)) continue;
        const pos = grouped ? {x:w*tips[index*2],y:h*tips[index*2+1]} : {x:0,y:0};
        const group = button(board,'sat','',node.label + ' · 查看来源消息',e=>{
          if (!grouped) return showSources(node,e.currentTarget);
          inspect(parent);
          insight(parent,index,e.currentTarget);
        });
        const label = el('span',group,'sat-label',node.label);
        const p = {...pos, node, parent, small:true, group, label, hx:pos.x, hy:pos.y};
        if (grouped ? edge.recent : node.recent) group.classList.add('fap-recent');
        if (grouped ? index%2 : node.links.length>1) group.classList.add('fap-junction');
        points.set(grouped ? edge : node,p);
        satellites.push(p);
        if (!grouped) queue.push(p);
      }
    }
    const direction = p => Math.atan2((p.y-cy)/ry,(p.x-cx)/rx);
    if (!grouped && satellites.length) {
      // Start each branch at its primary node's angle. Shared nodes lean
      // toward their other neighbours before we space them out on the rim.
      for (const p of satellites) p.angle = p.parent.angle ?? direction(p.parent);
      for (const p of satellites) {
        let x = 0, y = 0;
        for (const {node} of p.node.links) {
          const other = points.get(node);
          if (!other || other === me) continue;
          const a = other.angle ?? direction(other);
          x += Math.cos(a);
          y += Math.sin(a);
        }
        if (x || y) p.angle = Math.atan2(y,x);
      }
      const rim = [...satellites].sort((a,b)=>a.angle-b.angle);
      // Blend uniform spacing with the original angles. Sparse branches
      // stay close to home and a dense ring has a minimum gap between dots.
      const pitch = Math.min(.26,full/rim.length);
      const spare = 1-pitch*rim.length/full;
      const mean = rim.reduce((sum,p)=>sum+p.angle,0)/rim.length;
      rim.forEach((p,i) => {
        const a = mean + (p.angle-mean)*spare + pitch*(i-(rim.length-1)/2);
        p.x = cx + rx*Math.cos(a);
        p.y = cy + ry*Math.sin(a);
        p.group.style.transform='translate3d('+p.x+'px,'+p.y+'px,0)';
      });
    }
    function trim(p,x,y) {
      const gap = p===me ? radius+12 : p.small ? 5 : markSize*.5+5;
      return Math.min(1, gap/Math.max(1,Math.hypot(x-p.x,y-p.y)));
    }
    const note = points.size<nodes.size ? '已显示 '+points.size+' 个节点　·　' : '';
    const instruction = '悬停查看关联　·　点击查看来源　·　＋ 展开';
    if (!grouped) hint.textContent = note + instruction;
    const all = [];
    for (const p of points.values()) {
      if (grouped && p.small) continue;
      for (const {node,edge,incoming} of p.node.groups || p.node.links) {
        const q = points.get(grouped && p !== me ? edge : node);
        if (!q || incoming || all.length>=360) continue;
        const primary = large.has(edge) && items.find(n=>n.edge===edge);
        if (primary) {
          all.push({p,q,edge,els:[primary.line,primary.bead,primary.tag]});
          continue;
        }
        const link = svg('g',svgLayer,{class:'fap-branch'});
        if (edge.recent) link.classList.add('fap-recent');
        const line = svg('path',link,{fill:'none'});
        const hit = svg('path',link,{fill:'none',class:'fap-hit'});
        const entry = {p,q,edge,line,hit,els:[link]};
        hit.onclick = () => grouped ? q.group.click() : showSources(edge,hub);
        hit.onpointerenter = () => grouped ? inspect(p) : inspect(null,entry);
        hit.onpointerleave = release;
        lines.push(entry);
        all.push(entry);
      }
    }
    let active = null, pinned = null;
    const expand = grouped ? button(toolbar, 'all', '', '查看该维度全部记录', () => explore(pinned.node)) : null;
    if (expand) expand.hidden = true;
    function pin(point) {
      if (pinned && point === pinned) {
        insight(point,0,point.icon);
        return;
      }
      pinned = point;
      for (const n of items) n.icon.setAttribute('aria-pressed',String(n === point));
      expand.hidden = !point;
      if (point) {
        expand.textContent = point.node.label + ' · 全部 ' + point.node.links.length + ' 条  ›';
        expand.setAttribute('aria-label', expand.textContent);
      }
      inspect(point);
    }
    function release() {
      clearTimeout(leave);
      if (grouped) leave = setTimeout(() => inspect(pinned), 380);
      else inspect();
    }
    function inspect(point, link) {
      clearTimeout(leave);
      if (grouped && point?.small) point = point.parent;
      if (grouped && active && point === active) return;
      if (drag || !panel.hidden) return;
      active = point || link || null;
      const near = new Map();
      const hot = new Set();
      if (point) hot.add(point);
      root.classList.toggle('fap-inspect', !!active);
      for (const entry of all) {
        const {p,q,edge,els} = entry;
        const lit = entry===link || point===p || point===q;
        for (const e of els) e.classList.toggle('fap-near',lit);
        if (!lit) continue;
        hot.add(p); hot.add(q);
        if (point) near.set(point===p?q:p, point===p ? edge.relation+' → ' : ' → '+edge.relation);
      }
      // Reserve the highlighted marks and titles before placing captions.
      // Coordinates are relative to the map, even if Settings is scrolled.
      const boxes = [];
      const bounds = board.getBoundingClientRect();
      for (const p of hot) {
        if (p.small) {
          boxes.push({x:p.x-10,y:p.y-10,right:p.x+10,bottom:p.y+10});
        } else {
          for (const el of p.group.querySelectorAll('.fap-art,.fap-label,.fap-expand')) {
            const r = el.getBoundingClientRect();
            boxes.push({x:r.left-bounds.left-5, y:r.top-bounds.top-5,
                        right:r.right-bounds.left+5, bottom:r.bottom-bounds.top+5});
          }
        }
      }
      for (const p of points.values()) {
        p.group.classList.toggle('fap-near',hot.has(p));
        if (!p.small || !hot.has(p)) continue;
        const relation = grouped ? '' : (near.get(p) || '');
        p.label.textContent = relation.startsWith(' →') ? p.node.label+relation : relation+p.node.label;
        const width = p.label.offsetWidth, height = p.label.offsetHeight;
        let best = Infinity, x, y;
        const offsets = [[-.5,-1,0,-11],[-.5,0,0,11],[0,-.5,13,0],[-1,-.5,-13,0],
                         [0,-1,8,-10],[-1,-1,-8,-10],[0,0,8,10],[-1,0,-8,10]];
        for (const [dx,dy,sx,sy] of offsets) {
          const left = clamp(p.x+dx*width+sx, 6, w-width-6);
          const top = clamp(p.y+dy*height+sy, 4, h-height-(grouped ? 4 : 28));
          let score = Math.hypot(left+width/2-p.x,top+height/2-p.y);
          if (grouped && (sx || (p.y < p.parent.y) !== (sy < 0))) score += 40;
          for (const b of boxes) {
            const ox = Math.min(left+width,b.right)-Math.max(left,b.x);
            const oy = Math.min(top+height,b.bottom)-Math.max(top,b.y);
            if (ox>0 && oy>0) score += ox*oy + 60;
          }
          if (score<best) { x=left; y=top; best=score; }
        }
        boxes.push({x,y,right:x+width+3,bottom:y+height+3});
        p.label.style.transform='translate('+(x-p.x)+'px,'+(y-p.y)+'px)';
      }
      if (!grouped) hint.textContent = link ? link.edge.label : point ? point.node.label+' · '+point.node.links.length+' 条关系' : note+instruction;
    }
    for (const p of points.values()) {
      if (grouped && p===me) continue;
      const targets = p.tag ? [p.group,p.tag] : [p.group];
      for (const target of targets) {
        target.addEventListener('pointerenter',()=>inspect(p));
        target.addEventListener('pointerleave',release);
        target.addEventListener('focusin',e=>{if(e.target.matches(':focus-visible')) inspect(p);});
        target.addEventListener('focusout',release);
      }
    }
    return {
      reset: () => grouped ? pin(null) : inspect(),
      unpin() {
        if (!pinned) return false;
        pin(null);
        return true;
      },
      pin, light: inspect,
      draw() {
        if (grouped) for (const p of satellites) {
          p.x = p.hx + (p.parent.x-p.parent.hx)*.13;
          p.y = p.hy + (p.parent.y-p.parent.hy)*.13;
          p.group.style.transform='translate3d('+p.x+'px,'+p.y+'px,0)';
        }
        for (const {p,q,line,hit} of lines) {
          if (grouped) {
            const dx=q.x-p.x,dy=q.y-p.y;
            // Leave the outer label clear: the thread exits the glyph vertically.
            const gap = markSize*.5 + 6;
            const ox = clamp(dx*.11, -.38*gap, .38*gap);
            const x = p.x+ox, y = p.y+Math.sign(dy)*Math.sqrt(gap*gap-ox*ox);
            const bend = (q.y-y)*.56;
            const curve = `M${x} ${y} C${x+dx*.12} ${y+bend} ${q.x-dx*.30} ${q.y-bend*.17} ${q.x} ${q.y}`;
            line.setAttribute('d',curve);
            hit.setAttribute('d',curve);
            continue;
          }
          // Keep longer cross-links close to the rim, clear of the portrait.
          const from = direction(p), to = direction(q);
          const sweep = Math.atan2(Math.sin(to-from),Math.cos(to-from));
          const mid = p===me ? to : q===me ? from : from+sweep/2;
          const arc = Math.min(1.62, .89 + sweep*sweep*.22);
          const reach = p===me || q===me ? .4 : arc;
          const ax = cx + rx*reach*Math.cos(mid), ay = cy + ry*reach*Math.sin(mid);
          const start = trim(p,ax,ay), end = trim(q,ax,ay);
          const x = p.x+(ax-p.x)*start, y = p.y+(ay-p.y)*start;
          const u = q.x+(ax-q.x)*end, v = q.y+(ay-q.y)*end;
          const path = `M${x} ${y} Q${ax} ${ay} ${u} ${v}`;
          line.setAttribute('d',path);
          hit.setAttribute('d',path);
        }
      }
    };
  }

  let network;
  function render(focus = false) {
    clearTimeout(leave);
    if (panel.classList.contains('fap-insight')) close(false);
    network = null;
    root.classList.remove('fap-inspect','fap-overview');
    if (!w || !h || !nodes.size || disposed) return;
    // Keep an open search alive across layout changes and live updates.
    const query = !focus && panel.querySelector('.fap-search')?.value;
    const viewingSources = !focus && !panel.hidden && query === undefined;
    if (!viewingSources) close(false);
    drag = null;
    items = [];
    toolbar.replaceChildren();
    board.replaceChildren();
    const state = current(), center = lookup(state.id);
    const grouped = !!center.groups;
    root.classList.toggle('fap-grouped',grouped);
    controls(grouped);
    const pageSize = !grouped && (w < 420 || h < 340) ? 4 : 6;
    const links = center.groups || center.links;
    const pages = Math.max(1, Math.ceil(links.length / pageSize));
    state.page = clamp(state.page, 0, pages - 1);
    const visibleLinks = links.slice(state.page * pageSize, (state.page + 1) * pageSize);

    if (path.length > 1) {
      button(toolbar, 'tool', '‹ 返回', '返回上一层', () => {path.pop(); render(true);});
      if (path.length > 2) button(toolbar, 'tool', '回到我', '回到我', () => explore(nodes.get('me')));
    }
    if (pages > 1) {
      const pager = el('div', toolbar, 'pager');
      const page = delta => {
        state.page = (state.page + pages + delta) % pages;
        render();
        toolbar.querySelector(delta === 1 ? '.fap-next' : '.fap-prev').focus({preventScroll:true});
      };
      button(pager, 'prev', '‹', '上一组关系', () => page(-1));
      el('span', pager, '', (state.page + 1) + ' / ' + pages);
      button(pager, 'next', '›', '下一组关系', () => page(1));
    }

    cx = w * .5;
    cy = h * .485;
    radius = center.id === 'me' ? clamp(Math.min(w * .08, h * .095), 30, 81) : clamp(h * .062, 21, 44);
    markSize = grouped ? clamp(Math.min(w*.049,h*.062), compact() ? 25 : 29,45)
      : clamp(Math.min(w*.058,h*.064),24,44);
    board.style.setProperty('--fap-radius', radius + 'px');
    board.style.setProperty('--fap-mark', markSize + 'px');
    board.style.setProperty('--fap-max', Math.min(w * (grouped ? .244 : .285), 187) + 'px');
    const svgLayer = svg('svg', board, {class:'fap-lines', 'aria-hidden':true});
    hub = drawIcon(board, center, 'hub');
    orbit = el('span', hub, 'orbit');
    const overviewMode = grouped ? !!visibleLinks.length : center.id==='me' && w>=540 && h>=390 &&
      (nodes.size>visibleLinks.length+1 || visibleLinks.some(l=>l.node.links.length>1));
    root.classList.toggle('fap-overview',overviewMode);
    const marks = new Set();
    for (const [idx, {node, edge, incoming}] of visibleLinks.entries()) {
      if (node.id !== 'me' && !node.facet) {
        while (marks.has(node.mark)) node.mark = (node.mark + 1) % 6;
        marks.add(node.mark);
      }
      const j = grouped ? node.slot : slots[visibleLinks.length][idx];
      let [u,v,...tips] = grouped ? (compact() ? narrow : wide)[j] : homes[j];
      if (!grouped && overviewMode) {
        // Reserve a caption row between each glyph and the outer dots.
        const row = Math.min(h*.23, h*.315-markSize/2-32);
        u = .5 + Math.sign(u-.5)*(v === .485 ? .275 : .19);
        v = .485 + Math.sign(v-.485)*row/h;
      }
      if (!grouped && w < 420 && visibleLinks.length < 3) [u,v] = idx ? [.72,.76] : [.28,.215];
      const group = el('div', board, 'node');
      if (v < .33) group.classList.add('fap-upper');
      if (!grouped) {
        const safeWidth = overviewMode ? w*.23 : Math.min(w*.38, 2*Math.min(u,1-u)*w-16);
        group.style.setProperty('--fap-max', Math.min(safeWidth,187)+'px');
      }
      const icon = drawIcon(group, node, 'icon');
      if (node.facet) {
        group.classList.add('fap-facet', u < .5 ? 'fap-west' : 'fap-east');
        if (v > .69) group.classList.add('fap-low');
        const first = node.links[0];
        const title = first.edge.prefix + first.node.label;
        icon.title = node.label + ' · ' + title + ' · 单击固定，再次点击查看来源';
        icon.setAttribute('aria-pressed','false');
        icon.setAttribute('aria-label', icon.title);
        const label = icon.querySelector('.fap-label');
        label.replaceChildren();
        const category = el('small', label, 'sample', node.label);
        if (first.edge.basis) el('span', category, 'basis', first.edge.basis);
        el('strong', label, '', first.node.label);
        const space = compact() ? Math.min(150, w*.29-10) : Math.min(u,1-u)*w - markSize*.5 - 32;
        group.style.setProperty('--fap-max', space+'px');
      }
      const more = !node.facet && node.links.filter(link => link.node !== center && !(center.facet && link.node.id==='me')).length;
      if (more) {
        const plus = button(group, 'expand', '+', '展开「' + node.label + '」的其他 ' + more + ' 条关系', () => explore(node));
        plus.style.setProperty('--fap-side', u < .5 ? '-1' : '1');
      }
      const line = svg('path', svgLayer, {fill:'none'});
      const bead = grouped ? svg('circle',svgLayer,{r:2.1}) : svg('path', svgLayer, {d:'M-2.6 -2.4 L2 0 L-2.6 2.4', fill:'none', 'stroke-linecap':'round'});
      const tag = button(board, 'tag', edge.relation, edge.label + ' · 查看来源消息', e => showSources(edge, e.currentTarget));
      if (!grouped && v === .485) {
        const available = Math.abs(u-.5)*w - radius - markSize/2 - 23;
        tag.style.maxWidth = clamp(available, 30, 130)+'px';
      }
      const n = {node, edge, group, icon, line, bead, tag, incoming, x:u*w, y:v*h, hx:u*w, hy:v*h, vx:0, vy:0,
        tips, p:j*2.39+.62, bend:[-.20,.2,-.22,-.20,.21,-.22][j]};
      if (edge.recent) for (const element of [group,line,bead,tag]) element.classList.add('fap-recent');
      items.push(n);
      interact(n);
    }
    hint.textContent = items.length ? '点击节点或关系查看来源' + (board.querySelector('.fap-expand') ? '　＋ 展开关系' : '　·　可拖动节点')
      : center.id === 'me' && !center.sources.length ? '还没有画像，聊过之后会在这里慢慢形成。' : '暂无关联节点';
    hint.hidden = grouped && !!items.length;
    if (grouped && !items.length) {
      hint.replaceChildren();
      const undated = home().days && center.sources.length && !center.sources.some(seq => sources[seq]?.time);
      if (undated) {
        el('strong',hint,'','已有记录没有日期');
        el('span',hint,'','切回「总览」可以查看这些关系。');
      } else {
        el('strong',hint,'',home().days ? '这段时间还没有新记录' : '从下一次对话开始');
        el('span',hint,'',home().days ? '切回总览，看看之前的记忆。' : '聊得多了，你提过的习惯和偏好会出现在这里。');
      }
    }
    if (overviewMode) network = overview(center,svgLayer);
    if (!grouped) {
      // Read final text widths once per layout, never in the animation loop.
      const margin = hub.querySelector('.fap-label').offsetWidth/2 + 9;
      const middle = items.find(n => n.hy === cy);
      const rowBottom = middle ? markSize/2 + middle.icon.querySelector('.fap-label').offsetHeight + 7 : 0;
      for (const n of items) {
        n.clearance = margin + n.tag.offsetWidth/2;
        n.rowGap = rowBottom + n.tag.offsetHeight/2;
      }
    }
    paint();
    if (focus) {
      const target = grouped ? rail?.querySelector('[aria-pressed="true"]') || menu : hub;
      target?.focus({preventScroll:true});
    } else if (typeof query === 'string') browse(menu, query);
    animate();
  }

  function interact(n) {
    const toggle = on => {
      n.lit = on;
      for (const e of [n.group, n.line, n.bead, n.tag]) e.classList.toggle('fap-lit', on);
    };
    for (const e of [n.group, n.tag]) {
      e.onpointerenter = ev => {if (ev.pointerType === 'mouse') toggle(true);};
      e.onpointerleave = () => {if (!drag) toggle(false);};
      e.onfocusin = ev => {if (ev.target.matches(':focus-visible')) toggle(true);};
      e.onfocusout = () => toggle(false);
    }
    const b = n.icon;
    let suppress = false;
    b.onpointerdown = e => {
      if (e.button !== 0 || drag) return;
      suppress = false;
      const r = b.querySelector('.fap-label').getBoundingClientRect();
      const bounds = board.getBoundingClientRect();
      drag = {
        n, id:e.pointerId, x:e.clientX, y:e.clientY, ox:n.x, oy:n.y,
        minX:Math.max(24, n.x+bounds.left+8-r.left),
        maxX:Math.min(w-24, n.x+bounds.right-8-r.right),
        minY:Math.max(24, n.y+bounds.top+8-r.top),
        maxY:Math.min(h-24, n.y+bounds.bottom-8-r.bottom)
      };
      b.setPointerCapture(e.pointerId);
      toggle(true);
    };
    b.onpointermove = e => {
      if (drag?.n !== n || drag.id !== e.pointerId) return;
      const dx = e.clientX - drag.x, dy = e.clientY - drag.y;
      if (!suppress && Math.hypot(dx,dy) < 5) return;
      suppress = true;
      n.x = clamp(drag.ox + dx, drag.minX, drag.maxX);
      n.y = clamp(drag.oy + dy, drag.minY, drag.maxY);
      paint();
    };
    b.onlostpointercapture = b.onpointerup = b.onpointercancel = e => {
      if (drag?.n !== n || drag.id !== e.pointerId) return;
      drag = null;
      if (suppress) network?.reset();
      toggle(false);
      if (motion.matches) { n.x = n.hx; n.y = n.hy; paint(); }
    };
    b.onclick = e => {
      if (!suppress || !e.detail) {
        if (n.node.facet) network.pin(n);
        else showSources(lookup(current().id)?.facet ? n.edge : n.node, b);
      }
      suppress = false;
    };
  }

  function spin() {
    orbit.style.transform = 'rotate(' + (42 + time * 3.8) + 'deg)';
  }

  function paint() {
    network?.draw();
    spin();
    for (const n of items) {
      n.group.style.transform = 'translate3d(' + Math.round(n.x*2)/2 + 'px,' + Math.round(n.y*2)/2 + 'px,0)';
      const dx = n.x - cx, dy = n.y - cy, len = Math.max(1,Math.hypot(dx,dy));
      const ux = dx / len, uy = dy / len, start = radius + 12;
      const gap = (n.node.facet ? markSize*.5 : clamp(h * .038, 15, 24)) + 6;
      const reach = len - start - gap;
      const off = n.node.facet ? n.bend * reach * (1 + .21 * Math.sin(time * .61 + n.p))
        : Math.sign(dx*dy) * .095 * reach;
      const x = cx + ux * start, y = cy + uy * start;
      let ax = x + ux * reach * .32 - uy * off, ay = y + uy * reach * .32 + ux * off;
      let bx = x + ux * reach * .64 + uy * off * .55, by = y + uy * reach * .64 - ux * off * .55;
      let ex = x + ux * reach, ey = y + uy * reach;
      if (n.node.facet && compact() && Math.abs(n.hy-cy) > h*.21) {
        // The caption is stacked on narrow sheets. Approach from the side.
        const sign = n.hx < cx ? 1 : -1;
        ex = n.x + sign*gap; ey = n.y;
        ax = cx-sign*.075*w; ay = y+.36*(ey-y);
        bx = cx-sign*.028*w; by = ey+.01*(y-ey);
      }
      n.line.setAttribute('d', reach > 0 ? 'M'+x+' '+y+'C'+ax+' '+ay+' '+bx+' '+by+' '+ex+' '+ey : '');
      const t = n.node.facet ? .5+.31*Math.sin(time*.62+n.p) : n.incoming ? .84 : .16, a = 1-t;
      const px = a**3*x + 3*a*a*t*ax + 3*a*t*t*bx + t**3*ex;
      const py = a**3*y + 3*a*a*t*ay + 3*a*t*t*by + t**3*ey;
      if (n.node.facet) {
        n.bead.setAttribute('cx',px);
        n.bead.setAttribute('cy',py);
        n.bead.style.visibility = reach > 0 ? '' : 'hidden';
        n.tag.hidden = true;
        continue;
      }
      const angle = Math.atan2(a*a*(ay-y)+2*a*t*(by-ay)+t*t*(ey-by),
        a*a*(ax-x)+2*a*t*(bx-ax)+t*t*(ex-bx)) * 180 / Math.PI;
      n.bead.setAttribute('transform', 'translate('+px+' '+py+') rotate('+(angle+(n.incoming?180:0))+')');
      n.tag.hidden = reach < 18;
      n.bead.style.visibility = reach < 18 ? 'hidden' : '';
      let tx = (x+ex)*.5-uy*off*.17, ty = (y+ey)*.5+ux*off*.17;
      if (n.hy > cy && dy > 0) {
        tx = cx + Math.sign(dx)*Math.max(n.clearance, Math.abs(tx-cx));
        ty = Math.max(ty, cy+n.rowGap);
      }
      n.tag.style.transform = 'translate3d(' + tx + 'px,' + ty + 'px,0) translate(-50%,-50%)';
    }
  }

  function step(dt) {
    const amp = Math.min(w,h)*.008, k = dt * 60;
    for (const n of items) {
      if (n.lit || drag?.n === n || n.icon.getAttribute('aria-pressed') === 'true') { n.vx = n.vy = 0; continue; }
      const tx = n.node.facet ? n.hx + amp * (Math.sin(.62*time+n.p) + .39*Math.cos(time*1.13+n.p*3)) : n.hx;
      const ty = n.node.facet ? n.hy + amp * (Math.cos(.74*time+n.p*1.7) + .44*Math.sin(.4*time+n.p)) : n.hy;
      const fx = (tx-n.x)*.019, fy = (ty-n.y)*.019;
      n.vx = (n.vx + fx*k) * .825**k;
      n.vy = (n.vy + fy*k) * .825**k;
      n.x += n.vx*k; n.y += n.vy*k;
      if (!n.node.facet && Math.hypot(n.x-n.hx,n.y-n.hy,n.vx,n.vy)<.05) {
        n.x = n.hx; n.y = n.hy; n.vx = n.vy = 0;
      }
    }
  }

  function animate() {
    cancelAnimationFrame(frameId);
    last = 0;
    if (disposed || !items.length || motion.matches || !visible || !panel.hidden || !w || !h) return;
    function tick(now) {
      const dt = last ? Math.min(1/30,(now-last)/1000) : 1/60;
      last = now;
      time += dt;
      // The ring rests on its anchors. Only the tiny orbit needs to move.
      if (items.some(n=>n.node.facet || n.x!==n.hx || n.y!==n.hy)) {
        step(dt);
        paint();
      } else spin();
      frameId = requestAnimationFrame(tick);
    }
    frameId = requestAnimationFrame(tick);
  }

  function resize() {
    if (w === root.clientWidth && h === root.clientHeight) return;
    w = root.clientWidth;
    h = root.clientHeight;
    if (w && h) { grain(field,w,h); render(); }
    else animate();
  }
  const observer = new ResizeObserver(resize);
  observer.observe(root);
  const viewport = new IntersectionObserver(([entry]) => {
    visible = entry.isIntersecting;
    animate();
  });
  viewport.observe(root);
  motion.addEventListener('change', animate);
  root.addEventListener('click', e => {
    if (panel.contains(e.target) || e.target.closest('button,.fap-hit')) return;
    if (!panel.hidden) close();
    else network?.unpin();
  });
  function escape() {
    if (!panel.hidden) close();
    else if (network?.unpin()) return true;
    else if (path.length > 1) { path.pop(); render(true); }
    else if (home().raw) mode.click();
    else return false;
    return true;
  }
  resize();
  return {
    escape,
    resize,
    getPath() { return path.map(p => ({...p})); },
    update(graph = {}) {
      if (disposed) return;
      rawGraph = graph || {};
      sources = rawGraph.sources || {};
      project();
      render();
    },
    destroy() {
      disposed = true;
      reading?.abort();
      clearTimeout(leave);
      rail?.replaceChildren();
      for (const item of [mode,search,recent]) if (item) {
        item.hidden = true;
        item.onclick = null;
      }
      observer.disconnect();
      viewport.disconnect();
      motion.removeEventListener('change', animate);
      cancelAnimationFrame(frameId);
      root.remove();
    }
  };
}
window.FAPortrait = {mount};
})();
