/* A reading pane over the existing, server-paginated inbox. The original cards own
   fetching, attachment validation, notes, dispatch and their native event handlers. */
(() => {
  'use strict';
  const byId = id => document.getElementById(id);
  function element(tag, cls, text) {
    const el = document.createElement(tag);
    el.className = cls;
    if (text != null) el.textContent = text;
    return el;
  }

  let list, scroll, filters, statusLabel, statusCount;
  let items = [], cursor = -1, requested, query, savedTop = 0;
  const current = () => items[cursor];

  function mount() {
    const view = byId('inbox-view');
    const pane = byId('inbox-full-list');
    scroll = view.querySelector('.subview-scroll');
    list = element('div', 'ib-index');
    list.setAttribute('aria-label', '消息列表');
    list.setAttribute('role', 'group');
    pane.before(list);
    view.append(pane);
    pane.setAttribute('role', 'region');
    pane.setAttribute('aria-label', '消息正文');

    filters = element('div', 'ib-index-head');
    const head = view.querySelector('.sv-head');
    head.before(filters);
    filters.append(head, byId('inbox-filters'));
    const config = head.querySelector('.js-config');
    config.title = config.textContent.trim();
    const settings = byId('inbox-sync-btn').querySelector('svg').cloneNode(true);
    settings.querySelector('use').setAttribute('href', '#i-settings');
    config.prepend(settings);

    const tabs = byId('inbox-status-tabs');
    const statusPicker = element('details', 'ib-status-picker');
    const summary = element('summary', '');
    statusLabel = element('span', 'ib-selected-status');
    statusCount = element('span', 'ib-selected-count');
    const dropdown = settings.cloneNode(true);
    dropdown.querySelector('use').setAttribute('href', '#i-chevron-down');
    summary.append(statusLabel, statusCount, dropdown);
    const options = element('div', 'ib-tabs');
    tabs.querySelector('[data-istatus=pending]').firstChild.textContent = '待处理 ';
    options.append(...tabs.children);
    tabs.classList.remove('ib-tabs');
    tabs.append(statusPicker);
    statusPicker.append(summary, options);
    const close = () => {
      statusPicker.open = false;
      summary.focus({preventScroll: true});
    };
    options.addEventListener('click', e => { if (e.target.closest('button')) close(); });
    statusPicker.addEventListener('keydown', e => {
      if (e.key === 'Escape' && statusPicker.open) {
        e.stopPropagation();
        close();
      }
    });
    document.addEventListener('pointerdown', e => {
      if (statusPicker.open && !statusPicker.contains(e.target)) statusPicker.open = false;
    });
    statusPicker.addEventListener('focusout', e => {
      if (e.relatedTarget && !statusPicker.contains(e.relatedTarget)) statusPicker.open = false;
    });
    list.addEventListener('keydown', event => {
      if (event.altKey || event.metaKey || event.ctrlKey || event.shiftKey) return;
      const next = { ArrowUp: cursor - 1, ArrowDown: cursor + 1, Home: 0, End: items.length - 1 };
      if (Object.hasOwn(next, event.key)) {
        event.preventDefault();
        select(next[event.key], true);
      }
    });
  }

  function reveal(button) {
    const rect = button.getBoundingClientRect();
    const frame = scroll.getBoundingClientRect();
    const top = frame.top + filters.offsetHeight;
    const bottom = frame.bottom - byId('inbox-pages').offsetHeight;
    if (rect.top < top) scroll.scrollTop -= top - rect.top;
    else if (rect.bottom > bottom) scroll.scrollTop += rect.bottom - bottom;
  }

  function select(index, focusRow = false, revealRow = true) {
    if (!items[index]) return;
    const previous = current();
    const next = items[index];
    if (previous && previous !== next) {
      // Closing the real details element also cancels any outstanding context request.
      const context = previous.card.querySelector('.ib-context[open]');
      if (context) context.open = false;
      previous.card.hidden = true;
      previous.button.tabIndex = -1;
      previous.button.removeAttribute('aria-current');
    }
    cursor = index;
    next.button.setAttribute('aria-current', 'true');
    next.button.tabIndex = 0;
    next.card.hidden = false;
    if (focusRow) next.button.focus({ preventScroll: true });
    if (revealRow) reveal(next.button);
  }

  function avatar(label) {
    const name = label.trim();
    const node = element('span', 'ib-initial');
    node.setAttribute('aria-hidden', 'true');
    node.dataset.tint = String((name.codePointAt(0) || 0) % 5);
    node.dataset.initial = (/^\p{Script=Han}+$/u.test(name) ? name.slice(-1) : Array.from(name)[0] || '').toUpperCase();
    return node;
  }

  function avatars(body) {
    for (const header of body.querySelectorAll('.ib-quote-head')) {
      const name = header.querySelector('.ib-quote-sender')?.textContent;
      if (name) header.prepend(avatar(name));
    }
  }

  function dateParts(row) {
    const timestamp = Number(row.timestamp);
    const time = timestamp > 0 ? new Date(timestamp < 1e11 ? timestamp * 1000 : timestamp)
      : new Date(row.createdAt || NaN);
    if (Number.isNaN(time.getTime())) return ['', row.relativeTime || row.timeLabel || ''];
    const today = new Date();
    const yesterday = new Date();
    yesterday.setDate(today.getDate() - 1);
    const group = time.toDateString() === today.toDateString() ? '今天'
      : time.toDateString() === yesterday.toDateString() ? '昨天'
      : time.toLocaleDateString('zh-CN', {year: time.getFullYear() === today.getFullYear() ? undefined : 'numeric', month:'long', day:'numeric'});
    return [group, time.toLocaleTimeString('zh-CN', {hour: '2-digit', minute:'2-digit', hour12: false})];
  }

  function makeRow(card, row, index, time) {
    const button = element('button', 'ib-index-row');
    button.type = 'button';
    button.tabIndex = -1;
    button.dataset.candidate = String(row.id);
    card.id = 'ib-message-' + index;
    button.setAttribute('aria-controls', card.id);
    const source = card.querySelector('.ib-source-logo').cloneNode(true);
    source.removeAttribute('aria-describedby');
    const title = card.querySelector('.ib-title-text').textContent;
    const git = ['github', 'enterprise_git'].includes(row.source);
    const sender = !row.direct && !git ? card.querySelector('.ib-meta-line').textContent : '';
    const headline = git && row.groupName ? row.groupName : title;
    const brief = git && row.groupName ? title : row.snippet || row.text || row.messages?.at(-1)?.text;
    const fallback = Array.isArray(row.attachments)
      ? row.attachments.filter(Boolean).map(a => a.name || (a.type === 'image' ? '[图片]' : '[附件]')).join(' ') : '';
    const preview = [sender !== headline && sender, brief || fallback].filter(Boolean).join(' · ');
    const state = card.querySelector('.ib-status')?.cloneNode(true);
    const name = element('span', 'ib-index-title', headline);
    const text = element('span', 'ib-index-text', preview);
    const stamp = element('span', 'ib-index-time', time);
    stamp.title = card.querySelector('.ri-time').title;
    button.title = [headline, preview].filter(Boolean).join('\n');
    button.append(source, name, stamp, text);
    if (state) button.append(state);
    else if (row.status === 'pending' && row.priority === 'high') {
      const priority = element('span', 'ib-index-high');
      priority.setAttribute('role', 'img');
      priority.setAttribute('aria-label', '优先看');
      priority.title = source.title || '优先看';
      button.append(priority);
    }
    button.addEventListener('click', () => select(index, true));
    return button;
  }

  function edit(card, box) {
    const foot = card.querySelector('.ib-foot');
    foot.prepend(box);
    card.querySelector('.ib-note-preview')?.remove();
    const input = box.querySelector('input');
    input.placeholder = '补充说明（不会自动回复）';
    const ok = foot.querySelector('.ib-ok');
    const canDispatch = !ok.querySelector('use[href="#i-external-link"]');
    if (canDispatch) {
      ok.setAttribute('aria-keyshortcuts', 'Meta+Enter Control+Enter');
      ok.title += ' · ⌘ Enter';
    }
    input.addEventListener('keydown', event => {
      if (canDispatch && !event.repeat && event.key === 'Enter' && (event.metaKey || event.ctrlKey) && !event.isComposing) {
        event.preventDefault();
        event.stopPropagation();
        ok.click();
      }
    });
    const toggle = foot.querySelector('.ib-note-trigger');
    box.append(toggle);
    toggle.replaceChildren('收起');
    toggle.title = '收起补充说明';
    toggle.setAttribute('aria-label', toggle.title);
    if (!card.hidden) input.focus({preventScroll: true});
  }

  function prepareCard(card, row, index, model) {
    const { makeIcon, runtimeIcon, agentMetaOf, runtime } = model;
    const nav = element('div', 'ib-skip');
    for (const [delta, label] of [[-1, '上一条消息'], [1, '下一条消息']]) {
      const arrow = element('button', delta === -1 ? 'ib-up' : '');
      arrow.type = 'button';
      arrow.title = label;
      arrow.setAttribute('aria-label', label);
      arrow.append(makeIcon('i-chevron-down'));
      arrow.disabled = !model.rows[index + delta];
      arrow.addEventListener('click', () => {
        select(index + delta);
        const controls = current().card.querySelectorAll('.ib-skip button');
        const preferred = delta === -1 ? 0 : 1;
        controls[controls[preferred].disabled ? 1 - preferred : preferred].focus({ preventScroll:true });
      });
      nav.append(arrow);
    }
    const top = card.querySelector('.ib-top');
    const meta = top.querySelector('.ib-meta-line');
    const title = top.querySelector('.ib-title-text');
    const stamp = top.querySelector('.ri-time');
    const name = row.direct || !meta.textContent ? title : meta;
    const author = element('div', 'ib-author');
    if (name.textContent) author.append(avatar(name.textContent));
    if (row.direct) author.append(element('span', '', title.textContent));
    meta.classList.toggle('ib-direct', !!row.direct);
    author.append(meta, stamp);
    top.after(author);
    top.append(nav);
    const quote = card.querySelector('.ib-quote');
    const text = quote.querySelector('.ib-quote-txt')?.textContent;
    if (text && text.length <= 72 && !quote.querySelector('a')) quote.classList.add('ib-short');
    if (quote.classList.contains('is-single') && !row.direct && !meta.textContent) author.prepend(element('span', '', title.textContent));
    avatars(quote);

    const foot = card.querySelector('.ib-foot');
    const actions = foot.querySelector('.ib-acts');
    const toggle = actions.lastElementChild;
    toggle.classList.add('ib-note-trigger');
    toggle.setAttribute('aria-label', '补充说明');
    foot.prepend(toggle);
    const box = card.querySelector('.ib-note-box');
    const preview = card.querySelector('.ib-note-preview');
    if (preview) toggle.replaceChildren(preview);
    const target = row.existingTaskId ? row.existingRuntime : runtime;
    if (target && row.status !== 'confirmed') {
      const agent = element('span', 'ib-target');
      const showTier = window.__faTierState(target).tier_models && !row.existingTaskId;
      agent.append(runtimeIcon(target), element('span', '', agentMetaOf(target).name));
      if (showTier) agent.append(element('span', 'ib-tier', byId('tier-btn-label').textContent));
      actions.prepend(agent);
    }
    const ok = actions.querySelector('.ib-ok');
    if (row.status !== 'confirmed') ok.title = byId('inbox-filters').querySelector('.inbox-hint').textContent;
    if (box) edit(card, box);
  }

  function render(model) {
    if (!list) mount();
    const { rows, source, priority, status, offset, focusedId } = model;
    statusLabel.textContent = byId('inbox-status-tabs').querySelector('.is-active')?.firstChild?.textContent.trim() || '收件箱';
    statusCount.textContent = byId('ib-cnt-' + status)?.textContent || '';
    statusLabel.parentElement.title = byId('inbox-head-sub').textContent;
    byId('inbox-view').classList.toggle('ib-setup', !byId('inbox-start').hidden);
    const key = [source, priority, status, offset].join('/');
    const keep = query === key && requested === undefined;
    const lastId = current()?.card.dataset.candId;
    const prior = cursor;
    const restoreFocus = !!list.querySelector(':focus');
    const anchor = requested ?? (keep ? focusedId || lastId : null);
    query = key;
    const cards = byId('inbox-full-list').querySelectorAll('.ib-card');
    const empty = byId('inbox-full-list').querySelector('.b-empty');
    if (empty && model.makeIcon) {
      empty.prepend(model.makeIcon('i-inbox'));
      const connection = byId('inbox-head-sub').textContent;
      if (connection.includes('等待本机 DSH 连接')) {
        empty.append(element('span', 'ib-disconnected', connection));
      }
    }
    const page = document.createDocumentFragment();
    let group;
    items = rows.map((row, i) => {
      const card = cards[i];
      const [date, time] = dateParts(row);
      if (date && group !== date) page.append(element('div', 'ib-date', date));
      group = date;
      const button = makeRow(card, row, i, time);
      page.append(button);
      card.hidden = true;
      prepareCard(card, row, i, model);
      return { card, button };
    });
    list.replaceChildren(page);
    cursor = -1;
    if (items.length) {
      const found = rows.findIndex(row => String(row.id) === anchor);
      const index = found >= 0 ? found : keep ? Math.min(Math.max(0, prior), items.length - 1) : 0;
      select(index, restoreFocus, !keep || found < 0);
      const selected = current().card;
      if (keep && lastId === selected.dataset.candId) selected.scrollTop = savedTop;
      if (focusedId === selected.dataset.candId) selected.focus({preventScroll:true});
    }
    requested = undefined;
  }

  window.faInboxReader = {
    before() {
      savedTop = current()?.card.scrollTop || 0;
      if (byId('inbox-view').hidden) {
        list?.replaceChildren();
        items = [];
        cursor = -1;
      }
    },
    target(id) { requested = id == null ? null : String(id); },
    render, edit, avatars
  };
})();
