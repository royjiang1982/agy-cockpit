(() => {
  'use strict';

  const PRIMARY_ENGINES = ['native', 'swarm', 'agy', 'codex', 'grok', 'droid'];
  const ENG = {
    native: { label: 'AGY 内置', brand: 'native' },
    swarm: { label: 'AGY Swarm', brand: 'swarm' },
    agy: { label: 'AGY ACP', brand: 'agy' },
    codex: { label: 'Codex', brand: 'codex' },
    grok: { label: 'Grok', brand: 'grok' },
    droid: { label: 'Droid', brand: 'droid' },
  };
  const EFF = { '': '', low: '低', medium: '中', high: '高', xhigh: '极高', max: 'Max', ultra: 'Ultra', same: '同档' };
  const SKIP_WHY = {
    cli_unavailable: '未装',
    external_disabled: 'CLI已关',
    swarm_disabled: 'Swarm已关',
    candidate_disabled: '已禁用',
  };
  const ROLES = [['scout', '快搜侦察'], ['standard', '视觉任务'], ['deep', '逻辑任务'], ['expert', '专家攻坚']];
  const E3 = ['low', 'medium', 'high'];
  const E4 = ['low', 'medium', 'high', 'xhigh'];
  const E4M = ['low', 'medium', 'high', 'max'];
  const E5 = ['low', 'medium', 'high', 'xhigh', 'max'];
  const E6 = [...E5, 'ultra'];

  const fam = (id, label, efforts, re, brand, group) => ({
    id, label, efforts, re, ...(brand ? { brand } : {}), ...(group ? { group } : {}),
  });
  const AGY_MODELS = [
    fam('hydrogen', 'Hydrogen', E4, /^hydrogen$|^gemini-[\d.]+-hydrogen(?:-[a-z]+)?$/, 'agy', 'Gemini'),
    fam('neon', 'Neon', E4, /^neon$|^gemini-[\d.]+-neon(?:-[a-z]+)?$/, 'agy', 'Gemini'),
    fam('argon', 'Argon', E3, /^argon$|^gemini-[\d.]+-argon(?:-[a-z]+)?$/, 'agy', 'Gemini'),
    fam('carbon', 'Carbon', E3, /^carbon$|^gemini-[\d.]+-carbon(?:-[a-z]+)?$/, 'agy', 'Gemini'),
    fam('flash', 'Flash', E3, /^flash$|^gemini-[\d.]+-flash(?:-[a-z]+)?$/, 'agy', 'Gemini'),
    fam('opus', 'Opus', E4M, /^opus$|^claude-opus-[\d.-]+(?:-[a-z]+)?$/, 'claude', 'Claude'),
    fam('sonnet', 'Sonnet', E4M, /^sonnet$|^claude-sonnet-[\d.-]+(?:-[a-z]+)?$/, 'claude', 'Claude'),
  ];
  const CODEX_MODELS = [
    fam('sol', 'Sol', E6, /^sol$|^gpt-[\d.]+-sol$/, 'codex', 'GPT'),
    fam('astra', 'Astra', E6, /^astra$|^gpt-[\d.]+-astra$/, 'codex', 'GPT'),
    fam('terra', 'Terra', E6, /^terra$|^gpt-[\d.]+-terra$/, 'codex', 'GPT'),
    fam('luna', 'Luna', E5, /^luna$|^gpt-[\d.]+-luna$/, 'codex', 'GPT'),
  ];
  const GROK_MODELS = [
    fam('grok', 'Grok', E4, /^grok$|^grok-[\d.]+$/, 'grok', 'Grok'),
    fam('grok-fast', 'Grok Fast', E4, /^grok-fast$|^grok-[\d.]+-(?:build-)?fast$/, 'grok', 'Grok'),
  ];
  const CATALOG = {
    native: [
      fam('flash', 'Flash', [], /^flash$/),
      fam('inherit', '跟随主模型', [], /^inherit$/),
      fam('pro', 'Pro', [], /^pro$/),
    ],
    agy: AGY_MODELS,
    swarm: AGY_MODELS,
    codex: CODEX_MODELS,
    grok: GROK_MODELS,
    droid: [...CODEX_MODELS, ...AGY_MODELS, ...GROK_MODELS],
  };

  const t = (engine, model, effort = '', channel = 'cli', extra = {}) => ({ channel, engine, model, effort, ...extra });
  const DEFAULT_SEAT_POOL = [
    ...['pro', 'inherit', 'flash'].map(model => t('agy', model, '', 'invoke_subagent', { enabled: true })),
    t('agy', 'neon', 'xhigh', 'cli', { enabled: true }),
    t('agy', 'carbon', 'high', 'cli', { enabled: true }),
    t('agy', 'opus', 'high', 'cli', { enabled: true }),
    t('codex', 'astra', 'xhigh', 'cli', { enabled: true }),
    t('grok', 'grok', 'xhigh', 'cli', { enabled: true }),
    t('codex', 'sol', 'xhigh', 'cli', { enabled: true }),
    t('droid', 'astra', 'xhigh', 'cli', { enabled: true }),
  ];

  const el = (tag, attrs = {}, ...kids) => {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (typeof v === 'boolean' || k === 'value' || k === 'className') n[k] = v;
      else n.setAttribute(k, v);
    }
    n.append(...kids);
    return n;
  };
  const dot = b => el('span', { className: 'ds-dot', 'data-b': b, 'aria-hidden': 'true' });
  const engKeyOf = x => (x.channel === 'invoke_subagent' ? 'native' : x.channel === 'swarm' ? 'swarm' : x.engine);
  const modelsFor = ek => CATALOG[ek] || [];
  const findSpec = (ek, mod) => modelsFor(ek).find(s => s.re.test(String(mod || '').toLowerCase()));
  const effortOf = x => x.effort || (/(?:[-:])(low|medium|high|xhigh|max|ultra)$/i.exec(x.model || '')?.[1]?.toLowerCase() || '');
  const cleanExpert = v => String(v ?? '').trim().slice(0, 40);
  const buildTarget = (ek, spec, effort, extra = {}) => {
    if (ek === 'native') return t('agy', spec.id, '', 'invoke_subagent', extra);
    const eff = spec.efforts.includes(effort)
      ? effort
      : (spec.efforts.includes('high') ? 'high' : (spec.efforts[spec.efforts.length - 1] || ''));
    return ek === 'swarm' ? t('agy', spec.id, eff, 'swarm', extra) : t(ek, spec.id, eff, 'cli', extra);
  };
  function fmtTarget(x) {
    const ek = engKeyOf(x), em = ENG[ek] || { label: ek, brand: 'agy' };
    const spec = findSpec(ek, x.model);
    const lbl = spec ? spec.label : String(x.model || '');
    const eff = EFF[effortOf(x)];
    const brand = ek === 'droid' || ek === 'swarm' ? em.brand
      : (spec?.brand || (ek === 'agy' && /claude|opus|sonnet/i.test(x.model || '') ? 'claude' : em.brand));
    return { eng: em.label, short: lbl, text: eff && ek !== 'native' ? `${lbl} · ${eff}` : lbl, brand };
  }

  function renderTargetEditor(p, target, { availableEngines, onChange, onOptCommit }) {
    const ek = engKeyOf(target), em = ENG[ek] || { label: ek, brand: 'agy' };
    const spec = findSpec(ek, target.model) || { id: target.model, label: fmtTarget(target).short, efforts: target.effort ? E4 : [] };
    const curEffRaw = effortOf(target), card = el('div', { className: 'ds-card' });
    const keep = () => { const ex = cleanExpert(target.expert); return ex ? { expert: ex } : {}; };

    const available = k => k === 'native' || k === 'swarm' || availableEngines.includes(k);
    const engKeys = PRIMARY_ENGINES.filter(e => available(e) || e === ek);
    if (!engKeys.includes(ek)) engKeys.unshift(ek);
    card.append(el('div', { className: 'ds-block' }, el('div', { className: 'ds-block-lbl' }, '引擎'),
      el('div', { className: 'ds-chips' }, ...engKeys.map(k => {
        const miss = PRIMARY_ENGINES.includes(k) && !available(k);
        const btn = el('button', { type: 'button', className: k === ek ? 'ds-chip is-on' : 'ds-chip' },
          dot(ENG[k]?.brand || 'agy'), ENG[k]?.label || k, miss ? el('span', { className: 'ds-chip-meta' }, '未装') : '');
        btn.addEventListener('click', () => {
          const list = modelsFor(k);
          if (k !== ek && list.length) onChange(buildTarget(k, list[0], curEffRaw || 'high', keep()));
        });
        return btn;
      }))));

    const modList = modelsFor(ek), modItems = modList.some(x => x.id === spec.id) ? modList : [spec, ...modList];
    const mkChip = x => {
      const btn = el('button', { type: 'button', className: x.id === spec.id ? 'ds-chip is-on' : 'ds-chip' },
        dot(x.brand || em.brand), x.label);
      btn.addEventListener('click', () => { if (x.id !== spec.id) onChange(buildTarget(ek, x, curEffRaw || 'high', keep())); });
      return btn;
    };
    const groups = [...new Set(modItems.map(x => x.group).filter(Boolean))];
    const modBlock = el('div', { className: 'ds-block' }, el('div', { className: 'ds-block-lbl' }, '模型'));
    if (groups.length > 1) {
      for (const g of groups) {
        modBlock.append(el('div', { className: 'ds-mod-grp' },
          el('span', { className: 'ds-mod-sub' }, g),
          el('div', { className: 'ds-chips' }, ...modItems.filter(x => x.group === g).map(mkChip))));
      }
      const rest = modItems.filter(x => !x.group);
      if (rest.length) modBlock.append(el('div', { className: 'ds-chips' }, ...rest.map(mkChip)));
    } else {
      modBlock.append(el('div', { className: 'ds-chips' }, ...modItems.map(mkChip)));
    }
    card.append(modBlock);

    if (ek !== 'native' && PRIMARY_ENGINES.includes(ek) && spec.efforts.length) {
      const efforts = curEffRaw && !spec.efforts.includes(curEffRaw) ? [...spec.efforts, curEffRaw] : spec.efforts;
      const curEff = efforts.includes(curEffRaw) ? curEffRaw : '';
      card.append(el('div', { className: 'ds-block' }, el('div', { className: 'ds-block-lbl' }, '推理档位'),
        el('div', { className: 'ds-seg' }, ...efforts.map(e => {
          const btn = el('button', { type: 'button', className: e === curEff ? 'is-on' : '' }, EFF[e] || e);
          btn.addEventListener('click', () => { if (e !== curEff) onChange(buildTarget(ek, spec, e, keep())); });
          return btn;
        }))));
    }

    if (ek === 'codex') {
      const fastCb = el('input', { type: 'checkbox', className: 'ds-switch', checked: p.codex_fast, 'aria-label': 'Codex Fast 模式' });
      fastCb.addEventListener('change', () => { p.codex_fast = fastCb.checked; onOptCommit(); });
      card.append(el('label', { className: 'ds-item ds-item-click' },
        el('span', { className: 'ds-lbl-sub' }, 'Codex Fast 模式'), fastCb));
    }
    return card;
  }

  window.__COCKPIT_DISPATCH_CATALOG__ = {
    SKIP_WHY, ROLES, DEFAULT_SEAT_POOL, el, dot, engKeyOf, findSpec,
    cleanExpert, fmtTarget, renderTargetEditor,
  };
})();
