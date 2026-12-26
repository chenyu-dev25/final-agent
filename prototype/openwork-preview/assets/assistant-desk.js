window.mountAssistantDesk = function ({api, tasks, focus, notify, reloadInbox, needsAnswer, taskName}) {
  const el = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  };
  const id = s => document.getElementById(s);
  const dialog = el('dialog');
  dialog.id = 'fa-desk';
  dialog.setAttribute('aria-labelledby', 'desk-title');
  id('window').append(dialog);
  const head = el('div','desk-head'), tabs = el('div','desk-tabs'), body = el('div','desk-body');
  const error = el('div','desk-error');
  error.setAttribute('role','alert');
  const row = (...children) => {
    const r = el('div','desk-row');
    r.append(...children);
    return r;
  };
  function btn(text, fn, cls) {
    const b = el('button', cls, text);
    b.type = 'button';
    b.onclick = fn;
    return b;
  }
  const close = btn('×', () => dialog.close());
  close.setAttribute('aria-label', '关闭');
  const heading = el('h2');
  heading.id = 'desk-title';
  head.append(row(heading, close), tabs, error);
  dialog.append(head,body);
  dialog.addEventListener('close', () => window.__syncNativePanelBrowser?.());
  dialog.onclick = e => {
    if (e.target !== dialog) return;
    const r = dialog.getBoundingClientRect();
    if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) dialog.close();
  };
  const hint = s => el('div', 'desk-hint', s);
  const title = s => el('h3','',s);
  const copy = (s, sub) => {
    const n = el('div','desk-copy',s);
    if (sub) n.append(hint(sub));
    return n;
  };
  const reportsTabs = ['日报','周报'];
  let active = '日报', data, busy = false;
  const switches = [...document.querySelectorAll('[data-desk-pref]')];
  function displaySettings() {
    for (const input of switches) {
      input.checked = !!data.prefs[input.dataset.deskPref];
      input.disabled = false;
    }
    const suggestions = id('desk-suggestions');
    suggestions.replaceChildren();
    for (const item of data.proposals || []) {
      suggestions.append(row(copy(item.rule,'建议 · 采纳后用于工作概览'),
        btn('采纳',()=>sync({op:'accept',id:item.id})),btn('忽略',()=>sync({op:'ignore',id:item.id}))));
    }
    for (const item of data.reviews || []) {
      suggestions.append(row(copy(item.rule,item.accepted?'已采纳':'已忽略'),btn('撤回',()=>sync({op:'revoke',id:item.id}))));
    }
  }
  async function sync(payload) {
    if (busy) {
      if (payload && data) displaySettings();
      return;
    }
    busy = true;
    error.textContent = '';
    try {
      const res = await fetch(api + '/api/desk', {method:payload?'POST':'GET',
        headers:{'X-FA-Prompt-Token':window.__FA_PROMPT_TOKEN__ || '', 'Content-Type':'application/json'},
        body:payload?JSON.stringify(payload):undefined});
      const next = await res.json();
      if (!res.ok) throw Error(next.error || '读取失败');
      if (!next?.prefs || !Array.isArray(next.days)) throw Error('请使用支持工作总结的桌面版');
      data = next;
      displaySettings();
      if (payload?.key === 'filter') await reloadInbox();
      if (dialog.open) draw();
    } catch (e) {
      if (data) displaySettings();
      if (dialog.open) {
        error.textContent = e.message;
        if (data) draw();
        else body.replaceChildren(btn('重新读取',()=>sync()));
      } else if (payload) notify(e.message);
    } finally {busy=false;}
  }
  function open() {
    active = '日报';
    body.scrollTop = 0;
    if (!dialog.open) {
      dialog.showModal();
      window.__syncNativePanelBrowser?.();
    }
    heading.textContent = '工作总结';
    dialog.classList.add('is-report');
    error.textContent = '';
    tabs.replaceChildren();
    body.replaceChildren(hint('正在读取…'));
    sync();
  }
  function draw() {
    tabs.replaceChildren();
    for (const p of reportsTabs) {
      const b = btn(p, () => {active=p; error.textContent='';body.scrollTop=0;draw();});
      b.setAttribute('aria-pressed',String(active===p));
      tabs.append(b);
    }
    body.replaceChildren();
    renderReport(active === '周报');
  }
  function renderReport(weekly) {
    const now = new Date();
    const today = [now.getFullYear(), now.getMonth()+1, now.getDate()].map(n=>String(n).padStart(2,'0')).join('-');
    const dateText = iso => iso.split('-').slice(1).map(Number).join('月')+'日';
    const period = weekly && data.week !== today ? dateText(data.week)+' – '+dateText(today) : dateText(today);
    const lines = [{kind:'title',text:'工作'+active},{kind:'note',text:today.slice(0,4)+'年'+period}];
    const exportBtn = btn('导出 PDF', () => {
      const bridge = window.webkit?.messageHandlers?.faPanel;
      if (bridge) bridge.postMessage({action:'exportWorkReport',period:active,lines});
      else window.print();
    });
    const meta = row(el('time','',today.slice(0,4)+'年'+period),exportBtn);
    meta.classList.add('report-meta');
    body.append(meta);

    // One row per task. Use the last recorded round in the period, even for archived tasks.
    const latest = new Map(), decisions = [];
    const byId = new Map(tasks().map(t=>[t.id,t]));
    for (const day of data.days) {
      if (!weekly && day.date !== today) continue;
      decisions.push(...(day.decisions || []));
      for (const [key,r] of Object.entries(day.runs || {}).reverse()) {
        if (!latest.has(r.task)) latest.set(r.task,{...r,key});
      }
    }
    const pending = [], questions = [], running = [], finished = [];
    const short = (value, limit) => {
      const text = (value || '').trim().replace(/\s+/g,' ');
      return text.length > limit ? text.slice(0,limit)+'…' : text;
    };
    const name = t => t?.text ? short(taskName(t.text),72) : '';
    for (const t of byId.values()) {
      if (t.archived) continue;
      const busy = ['running','queued','stopping'].includes(t.state);
      if (!busy && !['waiting','interrupted'].includes(t.state)) continue;
      latest.delete(t.id);
      const state = {running:'正在执行',queued:'排队中',stopping:'正在停止',waiting:'等待续接',interrupted:'上次执行已中断'}[t.state];
      if (needsAnswer(t)) questions.push({t,text:name(t),note:short(t.question,100)});
      else (busy || t.state === 'waiting' ? running : pending).push({t,text:name(t),note:state});
    }
    for (const r of latest.values()) {
      const t = byId.get(r.task);
      // The original journal stores the title between the date/round and the verdict.
      const fallback = r.summary.split(' · ').slice(2,-1).join(' · ');
      const text = name(t) || fallback || r.task;
      const currentRound = t && r.key === t.id+'/'+(t.round+1);
      const needsReview = currentRound && t.attention;
      const ok = !needsReview && (r.ok || (currentRound && t.verdict === 'accepted'));
      const outcome = currentRound ? t.result?.trim().split('\n').find(line=>line.trim()) : '';
      const timeout = currentRound && t.state === 'failed' && /^timeout after (\d+)s$/i.exec(t.error || '');
      const note = timeout ? `执行超时（${timeout[1]} 秒），未获得结果`
        : ok ? short(outcome,100) : short(needsReview || r.label,60);
      (ok ? finished : pending).push({text,t,note:note === text ? '' : note});
    }
    function section(label,items) {
      if (!items.length) return;
      const h = title(label);
      h.append(el('span','',items.length));
      body.append(h);
      lines.push({kind:'heading',text:label});
      for (const {text,t,note} of items) {
        const line = t ? btn('',()=>{dialog.close();focus(t);},'report-task') : el('div','report-task');
        line.append(copy(text,note));
        body.append(line);
        lines.push({kind:'item',text});
        if (note) lines.push({kind:'note',text:note});
      }
    }
    section('等你答复',questions);
    section('已完成',finished);
    section('进行中',running);
    section('未完成与待复核',pending);
    section('已决定',decisions.map(text=>({text})));
    if (weekly) {
      section('下周计划',data.next.map(g=>({text:g.text})));
    }
    if (lines.length === 2) {
      exportBtn.hidden = true;
      body.append(el('p','report-empty', (weekly?'本周':'今天')+'还没有工作记录'));
    }
  }
  for (const input of switches) {
    input.onchange = () => sync({op:'prefs',key:input.dataset.deskPref,value:input.checked});
  }
  window.addEventListener('fa-report-saved', () => {
    const button = dialog.querySelector('.report-meta button');
    if (!button || !dialog.open) return;
    button.textContent = '已导出';
    setTimeout(()=>{button.textContent='导出 PDF';},1800);
  });
  id('desk-open').onclick = open;
  if (window.__FA_PROMPT_TOKEN__) sync();
};
