// The graph never takes ownership of the live stream or a worker session.
window.setupPortraitSettings = function ({api, thread, openGraph, openStream}) {
  const get = id => document.getElementById('portrait-' + id);
  const map = get('map'), help = get('help'), summary = get('summary'), retry = get('retry');
  const dialog = get('dialog'), detail = get('detail'), back = get('return');
  const manage = get('manage');
  const settings = map.closest('#settings-view'), toolbar = get('toolbar'), path = get('path');
  const more = get('more'), menu = get('menu'), zoom = get('zoom'), compactZoom = get('zoom-compact');
  const status = get('status');
  let sources = {}, snapshot, detailOpener, saving = false;
  let visible = false, renderer, timer, loading, reading, located, initialPath, skill = '';

  // The settings categories form a horizontal strip in compact windows.
  const nav = settings.querySelector('#rail-settings');
  const navResize = new ResizeObserver(() => {
    if (visible && nav.clientWidth && nav.scrollWidth > nav.clientWidth) {
      nav.querySelector('.is-active')?.scrollIntoView({block:'nearest', inline:'nearest'});
    }
  });

  function setMenu(open, restoreFocus = false) {
    menu.hidden = !open;
    more.setAttribute('aria-expanded', String(open));
    if (restoreFocus) more.focus({preventScroll:true});
  }
  more.onclick = () => setMenu(menu.hidden, true);
  // Capture before a command opens its own panel, so focus can return to More.
  menu.addEventListener('click', event => {
    if (!menu.hidden && event.target.closest('button')) setMenu(false, true);
  }, true);
  function outsideMenu(event) {
    if (!menu.hidden && !menu.contains(event.target) && !more.contains(event.target)) setMenu(false);
  }
  settings.addEventListener('pointerdown', outsideMenu);
  settings.addEventListener('focusin', outsideMenu);
  toolbar.addEventListener('keydown', event => {
    if (!['ArrowDown','ArrowUp'].includes(event.key)) return;
    if (event.target !== more && !menu.contains(event.target)) return;
    event.preventDefault();
    setMenu(true);
    const items = [...menu.querySelectorAll('button:enabled')].filter(b => b.getClientRects().length);
    const index = items.indexOf(event.target);
    const next = event.key === 'ArrowDown' ? index + 1 : index > 0 ? index - 1 : items.length - 1;
    items[next % items.length].focus();
  });

  function setZoom(expanded) {
    settings.classList.toggle('portrait-zoomed', expanded);
    if (visible) renderer?.resize();
    const label = expanded ? '恢复大小' : '放大关系图';
    zoom.title = compactZoom.querySelector('span').textContent = label;
    zoom.setAttribute('aria-label', label);
    zoom.setAttribute('aria-pressed', String(expanded));
    for (const control of [zoom, compactZoom]) {
      control.querySelector('use').setAttribute('href', expanded ? '#i-minimize-2' : '#i-maximize-2');
    }
  }
  zoom.onclick = compactZoom.onclick = () => setZoom(!settings.classList.contains('portrait-zoomed'));

  function dismissLayer() {
    if (!visible) return false;
    if (dialog.open) closeDetail();
    else if (!menu.hidden) setMenu(false, true);
    else if (!renderer?.escape?.()) {
      if (!settings.classList.contains('portrait-zoomed')) return false;
      setZoom(false);
    }
    return true;
  }

  function updateContext(curator) {
    if (!curator || !get('editor')) return;
    const state = !curator.enabled ? 'disabled' : !curator.configured ? 'unconfigured' : curator.status;
    get('state').textContent = {
      disabled: '已关闭', unconfigured: '尚未配置 Router 模型', idle: '已开启，等待新消息',
      pending: '等待后台整理', running: '正在后台整理…', failed: '上次整理失败，可在「记忆与偏好」重试'
    }[state] || '状态未知';
    get('context').textContent = curator.context || '当前没有提供给 Router 的画像内容。';
  }

  function showRules() {
    openDetail('记忆设置');
    const explanation = skill.replace(/^#+\s*/gm, '').replace(/\*\*/g, '');
    if (!snapshot.curator || !window.__FA_PROMPT_TOKEN__) {
      detail.textContent = explanation;
      return;
    }
    detail.append(get('editor-template').content.firstElementChild.cloneNode(true));
    const form = get('editor'), enabled = get('auto'), useProfile = get('use'), rules = get('rules');
    const save = get('save'), reset = get('defaults'), result = get('result');
    let base, busy = false;
    // A background update may refresh context and status, never an editor draft
    // or its version. A stale save must still reach the revision check.
    function validate(message = '') {
      const length = Array.from(rules.value).length;
      const error = !rules.value.trim() ? '请填写整理规则' : length > 4000 ? '规则最多 4000 字' : '';
      get('length').textContent = length + ' / 4000';
      result.textContent = error || message;
      rules.setAttribute('aria-invalid', String(!!error));
      save.disabled = busy || !!error || (enabled.checked === base.enabled && useProfile.checked === (base.useProfile !== false) && rules.value === base.rules);
      reset.disabled = busy || rules.value === base.defaultRules;
    }
    function load(curator) {
      base = curator;
      enabled.checked = base.enabled;
      useProfile.checked = base.useProfile !== false;
      rules.value = base.rules;
      validate();
      updateContext(base);
    }
    get('explanation').textContent = explanation;
    load(snapshot.curator);
    form.oninput = () => validate(enabled.checked !== base.enabled || useProfile.checked !== (base.useProfile !== false) ? '保存后生效' : '');
    reset.onclick = () => {
      rules.value = base.defaultRules;
      validate('保存后生效');
      rules.focus();
    };
    form.onsubmit = async event => {
      event.preventDefault();
      if (save.disabled) return;
      const draft = {enabled:enabled.checked, useProfile:useProfile.checked, rules:rules.value, revision:base.revision};
      busy = enabled.disabled = useProfile.disabled = rules.readOnly = true;
      validate('正在保存…');
      let message;
      try {
        const res = await fetch(api+'/api/memory/portrait/settings', {
          method:'POST', headers:{'X-FA-Prompt-Token':window.__FA_PROMPT_TOKEN__, 'Content-Type':'application/json'},
          body:JSON.stringify(draft)
        });
        if (res.status === 400) {
          message = '请检查规则长度并移除疑似凭据的内容，草稿已保留';
          return;
        }
        const conflict = res.status === 409;
        if (!conflict && (!res.ok || !(await res.json()).ok)) throw new Error('settings');
        if (!visible) return;
        await refresh();
        if (!form.isConnected) return;
        if (!snapshot.curator || !retry.hidden || snapshot.curator.revision === base.revision) {
          message = conflict ? '版本冲突，请重新加载后再试' : '已保存，请重新加载';
        } else {
          load(snapshot.curator);
          if (conflict) {
            const previous = document.createElement('details');
            const title = document.createElement('summary');
            title.textContent = '查看未保存的草稿';
            const copy = document.createElement('div');
            copy.textContent = (draft.enabled ? '开启' : '关闭') + '模型自动整理\n' + (draft.useProfile ? '使用' : '不使用') + '画像\n' + draft.rules;
            previous.append(title, copy);
            form.append(previous);
          }
          message = conflict ? '设置已变更，已重读最新版本，草稿保留在下方' : '已保存';
        }
      } catch {
        message = '未能保存，草稿已保留，请重试';
      } finally {
        busy = enabled.disabled = useProfile.disabled = rules.readOnly = false;
        if (form.isConnected) validate(message);
      }
    };
  }

  async function read(path, signal) {
    const token = window.__FA_PROMPT_TOKEN__;
    const headers = token ? {'X-FA-Prompt-Token': token} : {};
    const res = await fetch(api + '/api/memory/portrait' + path, {headers, signal, cache: 'no-store'});
    if (!res.ok) throw new Error(String(res.status));
    return res.json();
  }

  function dismiss() {
    back.hidden = true;
    if (located) located.classList.remove('portrait-located');
    located = null;
  }

  function openDetail(title) {
    get('dialog-title').textContent = title;
    detail.replaceChildren();
    // This is a subpage inside Settings. Leave the graph mounted behind it.
    if (!dialog.open) {
      detailOpener = map.contains(document.activeElement) ? document.activeElement : more;
      toolbar.hidden = true;
      path.hidden = false;
      dialog.show();
      get('close').focus({preventScroll:true});
    }
  }

  function closeDetail() {
    reading?.abort();
    dialog.close();
    detail.replaceChildren();
    path.hidden = true;
    toolbar.hidden = !visible;
    if (visible) (detailOpener?.isConnected ? detailOpener : more).focus({preventScroll:true});
    detailOpener = null;
  }

  // Return only the selected user's text when the graph requests a quote.
  async function readQuote(seq, signal) {
    if (!Number.isSafeInteger(seq) || seq === 0) throw new Error('Invalid source');
    let text;
    if (seq < 0) {
      text = sources[seq]?.excerpt;
    } else {
      const {messages} = await read('/source?seq=' + seq, signal);
      text = messages.find(m => m.seq === seq && m.role === 'user')?.text;
    }
    if (typeof text !== 'string' || !text) throw new Error('404');
    return text;
  }

  async function onSource(seq) {
    if (!Number.isSafeInteger(seq)) return;
    if (seq < 0) {
      const ref = sources[seq];
      if (!ref) return;
      openDetail(ref.title);
      const origin = document.createElement('small');
      origin.textContent = ref.origin + ' · 本机摘录';
      const quote = document.createElement('div');
      quote.textContent = ref.excerpt;
      detail.append(origin, quote);
      return;
    }
    const row = thread.querySelector('.msg-user[data-event-seq="' + seq + '"]');
    if (row) {
      openStream();
      located = row;
      row.classList.add('portrait-located');
      back.hidden = false;
      requestAnimationFrame(() => {
        row.scrollIntoView({block: 'center'});
        get('back').focus({preventScroll: true});
      });
      return;
    }
    // stream_clear removes old DOM nodes. Show that conversation read-only
    // without replaying it into the active thread or changing the draft.
    openDetail('历史对话 · 只读');
    detail.textContent = '正在读取原对话…';
    reading = new AbortController();
    const {signal} = reading;
    try {
      const {messages} = await read('/source?seq=' + seq, signal);
      if (signal.aborted) return;
      const fragment = document.createDocumentFragment();
      let target;
      for (const m of messages) {
        const item = document.createElement('div');
        item.className = m.role === 'user' ? 'portrait-user' : 'portrait-reply';
        item.textContent = m.text;
        fragment.appendChild(item);
        if (m.seq === seq) target = item;
      }
      if (!target) throw new Error('404');
      target.classList.add('portrait-located');
      detail.replaceChildren(fragment);
      target.scrollIntoView({block: 'center'});
    } catch (error) {
      if (!signal.aborted) detail.textContent = error.message === '404'
        ? '原消息已不可用。' : '无法读取对话，请稍后再试。';
    }
  }

  async function refresh() {
    loading?.abort();
    loading = new AbortController();
    const {signal} = loading;
    try {
      const graph = await read('', signal);
      if (signal.aborted) return;
      if (!renderer) renderer = window.FAPortrait.mount(map, {onSource, readQuote, initialPath});
      snapshot = graph;
      manage.hidden = !graph.edges.length || !graph.facets || !window.__FA_PROMPT_TOKEN__;
      sources = graph.sources || {};
      renderer.update(graph);
      skill = graph.skill || '';
      help.hidden = !skill && !(graph.curator && window.__FA_PROMPT_TOKEN__);
      updateContext(graph.curator);
      retry.hidden = true;
      status.classList.add('is-ready');
      const n = graph.edges.length;
      summary.textContent = n
        ? '从 ' + Object.keys(sources).length + ' 条本机记录中整理出 ' + n + ' 条关系'
        : graph.curator?.enabled && graph.curator.configured
          ? '照常聊天就好。FA 会从你的选择和反馈里整理特点，记录依据。'
          : '本机规则会记录明确的自述。打开「记忆设置」可查看模型整理设置。';
    } catch (error) {
      if (signal.aborted) return;
      summary.textContent = error.message === '404'
        ? '当前后端还不支持关系图，请更新并重新启动 Preview。' : '关系图加载失败，请检查本机后端。';
      status.classList.remove('is-ready');
      retry.hidden = false;
    }
  }

  // Review the exact source → predicate → target triple, including shared
  // nodes. Never mutate the local chat stream to correct a classification.
  function showManager(message = '', scroll = 0) {
    openDetail('管理记忆');
    const labels = new Map(snapshot.nodes.map(n => [n.id, n.label]));
    const status = document.createElement('p');
    status.className = 'portrait-notice';
    status.setAttribute('role','status');
    status.textContent = message || (snapshot.localArchive
      ? '本机已有的摘录仅供查看。这里的更改只在试用版生效。'
      : '更改会同步到主 Router 的画像。移除后仍保留原对话和摘录。');
    detail.append(status);
    const membership = new Map();
    for (const f of snapshot.facets) for (const i of f.edges) membership.set(i,f.id);
    for (const [i,edge] of snapshot.edges.entries()) {
      const {source,relation,target,time,basis,confirmed,scope,confidence} = edge;
      const row = document.createElement('div');
      row.className = 'portrait-record';
      const description = document.createElement('div');
      description.textContent = [labels.get(source),relation,labels.get(target)].join(' · ');
      const note = document.createElement('small');
      const kind = {explicit:'本人自述',observed:'整理观察',tentative:'待核实'}[basis] || '待核实';
      note.dataset.basis = confirmed ? 'confirmed' : basis;
      const facts = [confirmed ? '已确认' : kind];
      if (typeof scope === 'string' && scope) facts.push(scope);
      if (!confirmed && basis !== 'explicit' && Number.isFinite(confidence) && confidence >= 0 && confidence <= 1) {
        facts.push('模型置信度 ' + Math.round(confidence * 100) + '%');
      }
      facts.push(time ? new Date(time*1000).toLocaleDateString('zh-CN') : '无日期', edge.sources.length + ' 条来源');
      note.textContent = facts.join(' · ');
      description.append(note);
      row.append(description);
      const controls = document.createElement('div');
      controls.className = 'portrait-actions';
      row.append(controls);
      detail.append(row);
      async function save(action, facet) {
        if (saving) return;
        saving = true;
        const offset = detail.scrollTop;
        try {
          const res = await fetch(api+'/api/memory/portrait/review', {
            method:'POST', headers:{'X-FA-Prompt-Token':window.__FA_PROMPT_TOKEN__, 'Content-Type':'application/json'},
            body:JSON.stringify({source,relation,target,action,facet})
          });
          if (!res.ok || !(await res.json()).ok) throw new Error('review');
          if (!visible) return;
          await refresh();
          if (dialog.open && detail.contains(status)) {
            showManager(retry.hidden ? '已更新本机画像。' : '已保存，请重新加载画像。',offset);
          }
        } catch {
          if (dialog.open && detail.contains(status)) showManager('未能保存，请重新加载后再试。',offset);
        } finally { saving = false; }
      }
      if (source === 'me') {
        const select = document.createElement('select');
        select.setAttribute('aria-label',labels.get(target)+' 所属维度');
        for (const f of snapshot.facets) select.add(new Option(f.label,f.id));
        select.value = membership.get(i);
        select.onchange = () => save('classify',select.value);
        controls.append(select);
      }
      function action(label, handler) {
        const b = document.createElement('button');
        b.type = 'button';
        b.className = 'set-btn';
        b.textContent = label;
        b.onclick = handler;
        controls.append(b);
        return b;
      }
      if (!confirmed) action('确认',()=>save('confirm'));
      action('移除',()=>{
        controls.replaceChildren();
        const warning = document.createElement('small');
        warning.textContent = '仅由这条关系连接的分支也会隐藏。';
        controls.append(warning);
        action('取消',()=>showManager('',detail.scrollTop));
        action('确定移除',()=>save('remove')).focus({preventScroll:true});
      });
    }
    detail.scrollTop = scroll;
    if (document.activeElement === document.body) get('close').focus({preventScroll:true});
  }
  manage.onclick = () => showManager();
  help.onclick = showRules;
  retry.onclick = refresh;
  get('close').onclick = closeDetail;
  get('dismiss').onclick = dismiss;
  get('back').onclick = openGraph;
  return {
    show() {
      dismiss();
      if (visible) {
        if (dialog.open) closeDetail();
        return;
      }
      visible = true;
      settings.classList.add('portrait-active');
      toolbar.hidden = false;
      status.classList.remove('is-ready');
      summary.textContent = '正在读取本机对话…';
      retry.hidden = manage.hidden = help.hidden = true;
      navResize.observe(nav);
      map.closest('.settings-scroll').scrollTop = 0;
      refresh();
    },
    invalidate() {
      if (!visible) return;
      clearTimeout(timer);
      timer = setTimeout(refresh, 100);
    },
    hide() {
      if (!visible) return;
      visible = false;
      navResize.disconnect();
      clearTimeout(timer);
      loading?.abort();
      if (dialog.open) closeDetail();
      setMenu(false);
      setZoom(false);
      settings.classList.remove('portrait-active');
      toolbar.hidden = true;
      if (renderer) initialPath = renderer.getPath();
      renderer?.destroy();
      renderer = null;
    },
    dismiss, dismissLayer
  };
};
