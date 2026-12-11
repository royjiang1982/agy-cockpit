(() => {
  'use strict';

  const trigger = document.getElementById('dispatchSettingsBtn');
  const C = window.__COCKPIT_DISPATCH_CATALOG__;
  if (!trigger || !C) return;

  const {
    SKIP_WHY, ROLES, DEFAULT_SEAT_POOL, el, dot, engKeyOf, findSpec,
    cleanExpert, fmtTarget, renderTargetEditor,
  } = C;

  const endpoint = '/api/dispatch-policy';
  const sidecarToken = (new URLSearchParams(window.location.search).get('token') || '').trim();
  const withToken = url => (!sidecarToken ? url : `${url}${url.includes('?') ? '&' : '?'}token=${encodeURIComponent(sidecarToken)}`);
  let csrf = document.querySelector('meta[name="cockpit-csrf"]')?.content || '';

  let saved = null, draft = null, loading = false, saving = false, pendingSave = false, conflicted = false, msgTimer = null, expertDirty = false;
  let view = { type: 'home' };

  const drawer = el('dialog', { id: 'dispatchDrawer', 'aria-labelledby': 'dsTitle' });
  const titleEl = el('h2', { id: 'dsTitle' }, '子代理设置');
  const statusEl = el('span', { className: 'ds-status', role: 'status', 'aria-live': 'polite' });
  const closeBtn = el('button', { type: 'button', className: 'ds-close', 'aria-label': '关闭', title: '关闭' }, '✕');
  const warnText = el('span', {});
  const reloadBtn = el('button', { type: 'button', className: 'ds-warn-act', hidden: true }, '重载');
  const warnEl = el('div', { className: 'ds-warn', role: 'alert', hidden: true }, warnText, reloadBtn);
  const fields = el('fieldset', { className: 'ds-fields', 'aria-label': '子代理设置' });
  const bodyEl = el('div', { className: 'ds-body' }, warnEl, fields);
  drawer.append(
    el('div', { className: 'ds-head' },
      el('div', { className: 'ds-head-left' }, titleEl),
      el('div', { className: 'ds-head-right' }, statusEl, closeBtn)),
    bodyEl);
  document.body.append(drawer);

  const withExpert = (seat, v) => {
    const exp = cleanExpert(v);
    if (exp) seat.expert = exp;
    else delete seat.expert;
    return seat;
  };
  const avail = () => saved?.capabilities?.available_engines || [];
  const seatEntries = p => (p.roles.panel.seats || [])
    .map((seat, rawIndex) => ({ seat, rawIndex }))
    .filter(({ seat }) => seat && seat.enabled !== false);
  const enabledSeats = p => seatEntries(p).map(x => x.seat);
  const hasSwarmTarget = p => [
    ...ROLES.map(([role]) => p.roles[role].primary),
    ...enabledSeats(p),
    ...Object.values(p.fallbacks || {}).flat(),
  ].some(target => target?.channel === 'swarm' && target.enabled !== false);

  function setMsg(text, tone = '', autoClear = false) {
    clearTimeout(msgTimer);
    if (tone === 'err') {
      warnEl.hidden = false; warnEl.dataset.tone = 'err'; warnText.textContent = text;
      statusEl.textContent = ''; statusEl.dataset.tone = '';
    } else {
      if (!saved?.read_only_warning) { warnEl.hidden = true; warnEl.dataset.tone = ''; reloadBtn.hidden = true; }
      statusEl.textContent = text; statusEl.dataset.tone = tone;
      if (autoClear && text) {
        msgTimer = setTimeout(() => {
          if (statusEl.textContent === text) { statusEl.textContent = ''; statusEl.dataset.tone = ''; }
        }, 1600);
      }
    }
  }

  function sync() {
    fields.disabled = loading || conflicted || !draft || Boolean(saved?.read_only_warning);
    reloadBtn.disabled = loading;
  }

  function go(nextView) {
    expertDirty = false;
    view = nextView;
    bodyEl.scrollTop = 0;
    render();
    if (drawer.open) closeBtn.focus({ preventScroll: true });
  }

  function renderHome(p) {
    const masterCb = el('input', { type: 'checkbox', className: 'ds-switch', checked: p.enabled, 'aria-label': '接管子代理编排' });
    masterCb.addEventListener('change', () => { p.enabled = masterCb.checked; commit(); });
    const masterCard = el('div', { className: 'ds-card' },
      el('label', { className: 'ds-item ds-item-click' },
        el('div', { className: 'ds-row-col' },
          el('span', { className: 'ds-lbl' }, '接管子代理编排'),
          el('span', { className: 'ds-item-desc' }, '开启后接管编排策略，忽略用户或项目配置；关闭则切回原有设置')),
        masterCb));

    const roleCard = el('div', { className: p.enabled ? 'ds-card' : 'ds-card ds-dimmed', inert: !p.enabled });
    for (const [role, name] of ROLES) {
      const f = fmtTarget(p.roles[role].primary), res = saved.resolved?.[role];
      let note = '';
      if (!pendingSave && !saving && p.enabled && res && (res.reason === 'fallback' || res.reason === 'builtin_fallback')) {
        const rf = fmtTarget(res), why = SKIP_WHY[res.skipped?.[0]?.reason];
        note = el('span', { className: 'ds-hint' }, `${why ? why + ' → ' : '↪ '}${rf.eng} ${rf.text}`);
      }
      const row = el('button', { type: 'button', className: 'ds-row' },
        el('span', { className: 'ds-lbl' }, name),
        el('span', { className: 'ds-eng-col' }, dot(f.brand), el('span', { className: 'ds-val-eng' }, f.eng)),
        el('span', { className: 'ds-val-txt' }, f.text), el('span', { className: 'ds-arrow' }, '›'), note);
      row.addEventListener('click', () => go({ type: 'role', role }));
      roleCard.append(row);
    }

    const seats = enabledSeats(p);
    const preview = seats.slice(0, 2).map(s => fmtTarget(s).short).join(' · ') + (seats.length > 2 ? ` +${seats.length - 2}` : '');
    const skippedSeats = !pendingSave && !saving && p.enabled && Array.isArray(saved.resolved?.panel?.skipped_seats)
      ? saved.resolved.panel.skipped_seats : [];
    let pNote = '';
    if (skippedSeats.length) {
      const first = skippedSeats[0];
      const why = SKIP_WHY[first?.reason];
      const f0 = first ? fmtTarget(first) : null;
      const head = f0 ? `${f0.eng} ${f0.short}${why ? ' ' + why : ''}`.trim() : (why || '部分不可用');
      pNote = el('span', { className: 'ds-hint' },
        skippedSeats.length > 1 ? `已跳过 ${skippedSeats.length} 席（${head} 等）` : `已跳过 ${head}`);
    }
    const pRow = el('button', { type: 'button', className: 'ds-row' },
      el('span', { className: 'ds-lbl' }, '多方会审'),
      el('span', { className: 'ds-eng-col' }, seats[0] ? dot(fmtTarget(seats[0]).brand) : '', el('span', { className: 'ds-val-eng' }, `${seats.length}席`)),
      el('span', { className: 'ds-val-txt' }, preview || '未配置'), el('span', { className: 'ds-arrow' }, '›'), pNote);
    pRow.addEventListener('click', () => go({ type: 'panel' }));
    roleCard.append(pRow);

    return [masterCard, roleCard];
  }

  function renderRoleDetail(p, role) {
    return [renderTargetEditor(p, p.roles[role].primary, {
      availableEngines: avail(),
      onChange: next => {
        p.roles[role].primary = next;
        if (next.channel === 'swarm') p.allow_swarm = true;
        commit();
      },
      onOptCommit: () => commit(false),
    })];
  }

  function renderPanelList(p) {
    const entries = seatEntries(p), seats = entries.map(x => x.seat);
    const kids = [el('div', { className: 'ds-caption' }, '按顺序选用：单方取 #1、两方取前 2 个，不可用自动顺延下一席位。')];
    if (seats.length) {
      const listCard = el('div', { className: 'ds-card' });
      entries.forEach(({ seat, rawIndex }, idx) => {
        const f = fmtTarget(seat), exp = cleanExpert(seat.expert);
        const sum = exp
          ? el('span', { className: 'ds-seat-sum' }, el('span', { className: 'ds-seat-exp' }, exp), el('span', { className: 'ds-val-txt' }, `· ${f.text}`))
          : el('span', { className: 'ds-val-txt' }, f.text);
        const main = el('button', { type: 'button', className: 'ds-seat-main' },
          el('span', { className: 'ds-eng-col' }, dot(f.brand), el('span', { className: 'ds-val-eng' }, f.eng)),
          sum);
        main.addEventListener('click', () => go({ type: 'seat', index: idx }));
        const move = dir => {
          const target = entries[idx + dir];
          if (!target) return;
          const copy = (p.roles.panel.seats || []).map(s => ({ ...s }));
          [copy[rawIndex], copy[target.rawIndex]] = [copy[target.rawIndex], copy[rawIndex]];
          p.roles.panel.seats = copy; commit();
        };
        const up = el('button', { type: 'button', className: 'ds-icon-btn', disabled: idx === 0, 'aria-label': '上移' }, '↑');
        const down = el('button', { type: 'button', className: 'ds-icon-btn', disabled: idx === seats.length - 1, 'aria-label': '下移' }, '↓');
        const del = el('button', { type: 'button', className: 'ds-icon-btn is-del', disabled: seats.length <= 1, 'aria-label': '删除席位' }, '×');
        up.addEventListener('click', () => move(-1));
        down.addEventListener('click', () => move(1));
        del.addEventListener('click', () => {
          p.roles.panel.seats = (p.roles.panel.seats || []).filter((_, i) => i !== rawIndex).map(s => ({ ...s }));
          commit();
        });
        listCard.append(el('div', { className: 'ds-seat-row' }, el('span', { className: 'ds-rank' }, String(idx + 1)), main, el('div', { className: 'ds-seat-acts' }, up, down, del)));
      });
      kids.push(listCard);
    }
    const addBtn = el('button', { type: 'button', className: 'ds-add-btn' }, '+ 添加席位');
    addBtn.addEventListener('click', () => {
      const has = avail();
      const available = c => c.channel !== 'cli' || has.includes(c.engine);
      const modelKey = x => findSpec(engKeyOf(x), x.model)?.id || x.model;
      const sameSeat = (a, b) => a.channel === b.channel && engKeyOf(a) === engKeyOf(b) && modelKey(a) === modelKey(b);
      const nextSeat = DEFAULT_SEAT_POOL.find(c => available(c) && !seats.some(s => sameSeat(s, c)))
        || DEFAULT_SEAT_POOL.find(available);
      go({ type: 'new-seat', seat: { ...nextSeat, enabled: true } });
    });
    kids.push(addBtn);
    return kids;
  }

  function renderSeatDetail(p, index, draftSeat = null) {
    const entries = seatEntries(p), seats = entries.map(x => x.seat), isNew = Boolean(draftSeat);
    if (!isNew && !entries[index]) { view = { type: 'panel' }; return renderPanelList(p); }
    const rawIndex = isNew ? -1 : entries[index].rawIndex;
    const target = isNew ? draftSeat : entries[index].seat;
    const expertInput = el('input', {
      type: 'text', className: 'ds-input', maxlength: '40',
      placeholder: '可选，留空按席位序号', 'aria-label': '专家名称',
      value: cleanExpert(target.expert),
    });
    const syncExpert = (commitChange = false) => {
      const prev = cleanExpert(target.expert), next = cleanExpert(expertInput.value);
      withExpert(target, next);
      if (commitChange) expertInput.value = next;
      if (!isNew && next !== prev) expertDirty = true;
      if (commitChange && !isNew && expertDirty) { expertDirty = false; commit(false); }
    };
    expertInput.addEventListener('input', () => syncExpert(false));
    expertInput.addEventListener('change', () => syncExpert(true));
    expertInput.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); syncExpert(true); } });
    const kids = [
      el('div', { className: 'ds-card' },
        el('div', { className: 'ds-block' }, el('div', { className: 'ds-block-lbl' }, '专家名称'), expertInput)),
      renderTargetEditor(p, target, {
        availableEngines: avail(),
        onChange: next => {
          expertDirty = false;
          const exp = expertInput.value;
          if (isNew) { view = { type: 'new-seat', seat: withExpert({ ...next, enabled: true }, exp) }; render(); return; }
          const copy = (p.roles.panel.seats || []).map(s => ({ ...s }));
          copy[rawIndex] = withExpert({ ...next, enabled: true }, exp);
          p.roles.panel.seats = copy;
          if (next.channel === 'swarm') p.allow_swarm = true;
          commit();
        },
        onOptCommit: () => { expertDirty = false; commit(false); },
      }),
    ];
    if (isNew) {
      const saveBtn = el('button', { type: 'button', className: 'ds-primary-btn' }, '保存');
      saveBtn.addEventListener('click', () => {
        p.roles.panel.seats = [...(p.roles.panel.seats || []).map(s => ({ ...s })), withExpert({ ...draftSeat, enabled: true }, expertInput.value)];
        if (draftSeat.channel === 'swarm') p.allow_swarm = true;
        go({ type: 'panel' }); commit(false);
      });
      kids.push(saveBtn);
    } else if (seats.length > 1) {
      const delBtn = el('button', { type: 'button', className: 'ds-danger-btn' }, '移除此席位');
      delBtn.addEventListener('click', () => {
        p.roles.panel.seats = (p.roles.panel.seats || []).filter((_, i) => i !== rawIndex).map(s => ({ ...s }));
        go({ type: 'panel' }); commit(false);
      });
      kids.push(delBtn);
    }
    return kids;
  }

  function render() {
    if (!draft) return;
    const prevScroll = bodyEl.scrollTop, p = draft, isHome = view.type === 'home';
    if (saved.read_only_warning) {
      warnEl.hidden = false; warnEl.dataset.tone = ''; warnText.textContent = '配置文件异常或来自更高版本，当前只读展示默认值。'; reloadBtn.hidden = true;
    }
    const closeLabel = isHome ? '关闭' : '返回上一级';
    closeBtn.setAttribute('aria-label', closeLabel);
    closeBtn.title = closeLabel;
    titleEl.textContent = isHome ? '子代理设置'
      : view.type === 'role' ? (ROLES.find(r => r[0] === view.role)?.[1] || view.role)
      : view.type === 'panel' ? '多方会审'
      : view.type === 'new-seat' ? '添加席位' : `席位 #${view.index + 1}`;
    fields.className = isHome ? 'ds-fields' : 'ds-fields is-sub';
    const kids = isHome ? renderHome(p)
      : view.type === 'role' ? renderRoleDetail(p, view.role)
      : view.type === 'panel' ? renderPanelList(p)
      : view.type === 'new-seat' ? renderSeatDetail(p, -1, view.seat) : renderSeatDetail(p, view.index);
    fields.replaceChildren(...kids);
    bodyEl.scrollTop = prevScroll;
    sync();
  }

  async function api(url, opts) {
    const res = await fetch(withToken(url), opts), data = await res.json().catch(() => null);
    if (!res.ok || !data || data.ok === false) {
      const err = data?.error || `请求失败 (${res.status})`;
      const msg = res.status === 403 && err === 'invalid CSRF token' ? '面板已重载，请刷新后重试'
        : res.status === 403 ? `保存被拒绝 (${err})` : err;
      throw Object.assign(new Error(msg), { status: res.status, code: err });
    }
    return data;
  }
  async function refreshCsrf() {
    const res = await fetch(withToken('/'), { cache: 'no-store' });
    const hit = res.ok && (await res.text()).match(/<meta\s+name="cockpit-csrf"\s+content="([^"]+)"/i);
    if (!hit?.[1]) return false;
    csrf = hit[1];
    const tag = document.querySelector('meta[name="cockpit-csrf"]');
    if (tag) tag.content = csrf;
    return true;
  }
  async function load() {
    if (loading) return;
    loading = true; sync(); setMsg('读取中…');
    try {
      saved = await api(endpoint + '?resolve=1', { cache: 'no-store' });
      draft = structuredClone(saved.policy); conflicted = false; pendingSave = false; expertDirty = false; reloadBtn.hidden = true;
      render(); setMsg('');
    } catch (e) {
      reloadBtn.textContent = '重试'; reloadBtn.hidden = false; setMsg(e.message, 'err');
    } finally { loading = false; sync(); }
  }
  function commit(shouldRender = true) {
    if (!draft || !saved || conflicted) return;
    if (shouldRender) render();
    pendingSave = true;
    if (!saving) flushSave();
  }
  async function flushSave() {
    if (saving || !saved || !draft) return;
    saving = true; setMsg('保存中…');
    let shouldRender = false;
    try {
      while (pendingSave && !conflicted) {
        pendingSave = false;
        const hadSwarm = hasSwarmTarget(saved.policy);
        const nowSwarm = hasSwarmTarget(draft);
        if (nowSwarm !== hadSwarm) draft.allow_swarm = nowSwarm;
        const snapshot = structuredClone(draft);
        snapshot.revision = saved.policy.revision;
        const post = () => api(endpoint, {
          method: 'POST', cache: 'no-store',
          headers: { 'Content-Type': 'application/json', 'X-Cockpit-CSRF': csrf, ...(location.protocol === 'plugin:' ? { 'X-Cockpit-Plugin-Origin': location.origin } : {}) },
          body: JSON.stringify(snapshot),
        });
        let out;
        try { out = await post(); }
        catch (e) { if (e.status === 403 && e.code === 'invalid CSRF token' && await refreshCsrf()) out = await post(); else throw e; }
        saved.policy = out.policy; saved.resolved = null; saved.exists = true; draft.revision = out.policy.revision;
      }
      if (!conflicted && !pendingSave) {
        setMsg('已保存', 'ok', true);
        const fresh = await api(endpoint + '?resolve=1', { cache: 'no-store' }).catch(() => null);
        if (fresh && !pendingSave && fresh.policy.revision === saved.policy.revision) {
          saved = fresh;
          if (view.type === 'home') shouldRender = true;
        } else if (!fresh && !pendingSave) {
          reloadBtn.textContent = '重试'; reloadBtn.hidden = false;
          setMsg('已保存，解析状态刷新失败', 'err');
          if (view.type === 'home') shouldRender = true;
        }
      }
    } catch (e) {
      pendingSave = false;
      reloadBtn.textContent = '重载'; reloadBtn.hidden = false;
      if (e.status === 409) { conflicted = true; setMsg('配置已在别处变更，请重载', 'err'); sync(); }
      else { draft = structuredClone(saved.policy); shouldRender = true; setMsg(e.message, 'err'); }
    } finally {
      saving = false;
      if (pendingSave && !conflicted) flushSave();
      else if (shouldRender) render();
    }
  }

  const stepBackOrClose = () => {
    if (view.type === 'seat' && expertDirty) { expertDirty = false; go({ type: 'panel' }); commit(false); }
    else if (view.type === 'seat' || view.type === 'new-seat') go({ type: 'panel' });
    else if (view.type !== 'home') go({ type: 'home' });
    else drawer.close();
  };
  closeBtn.addEventListener('click', stepBackOrClose);
  reloadBtn.addEventListener('click', () => load());
  trigger.addEventListener('keydown', e => { if (e.key === 'Enter' || e.key === ' ') e.stopPropagation(); });
  trigger.addEventListener('click', e => {
    e.stopPropagation(); if (drawer.open) return;
    if (document.getElementById('quotaDrawer')?.classList.contains('open')) document.getElementById('qdClose')?.click();
    view = { type: 'home' }; drawer.showModal(); trigger.setAttribute('aria-expanded', 'true');
    if (!loading && !saving && !pendingSave && !conflicted) load(); else render();
  });
  drawer.addEventListener('click', e => {
    if (e.target !== drawer) return;
    const r = drawer.getBoundingClientRect();
    if (e.clientX < r.left || e.clientX >= r.right || e.clientY < r.top || e.clientY >= r.bottom) stepBackOrClose();
  });
  drawer.addEventListener('cancel', e => { e.preventDefault(); stepBackOrClose(); });
  drawer.addEventListener('keydown', e => { if (e.key === 'Escape') { e.stopPropagation(); e.preventDefault(); stepBackOrClose(); } });
  drawer.addEventListener('close', () => { view = { type: 'home' }; trigger.setAttribute('aria-expanded', 'false'); trigger.focus(); });
  sync();
})();
