/*
 * flow.js: the interactive "Money flow" view of the California influence explorer.
 *
 *   const view = window.FlowView.render(el, data, opts)
 *
 * data = {
 *   center:   {name, kind, row},
 *   inflows:  [{name, kind, row, amount, n, type, label}],  money into the center, one item per counterpart and type
 *   outflows: [{name, kind, row, amount, n, type, label}],  money out of the center
 *   timeline: [{date:'YYYY-MM-DD', amount, dir:'in'|'out', type, label, other:{name, row}}],  dated money, any length
 *   events:   [{date, label, kind:'vote'|'bill'|'award'|'gift'|'other', other:{name, row}}]   dated markers, not money
 * }
 * opts = {
 *   onOpen(row)   open another profile (click, tap twice, or Enter on a name)
 *   money(x)      format dollars for tooltips and the table (default $1,234)
 *   Optional extras:
 *   title         heading, default 'Money flow' ('' hides it)
 *   topN          names on each side before "N others" (default 10, 6 on phones)
 *   credit        a line printed at the foot of downloaded PNGs, such as the site address
 *   onRange(r)    called with {from:'YYYY-MM-DD', to:'YYYY-MM-DD'} (to is exclusive) or null when the dates change
 * }
 * Returns {update(data), setRange(from, to), clearRange(), play(), pause(), download(), destroy()}.
 * Calling render again on the same element replaces the earlier view.
 *
 * One file, vanilla JS and SVG, no dependencies (it does not need d3). Styles are scoped under .fv and read the
 * page's --ink --mute --rule --panel --bg --lob variables, so light and dark mode follow the page. Type colours
 * are --fv-c1..--fv-c8 (a colour-blind-checked palette) and can be overridden by the page.
 */
(function () {
  'use strict';

  const NS = 'http://www.w3.org/2000/svg';
  const DIRS = ['in', 'out'];

  // Types of money, grouped for colour and for the toggles. The groups present in a profile take palette slots
  // 1..8 in this fixed order, decided once per profile, so filters and the Play animation never repaint a group.
  const GROUPS = [
    ['donations', 'Campaign donations', ['gave', 'contribution']],
    ['federal', 'Federal donations', ['fed_gave']],
    ['support', 'Outside spending to support', ['ie_support']],
    ['oppose', 'Outside spending to oppose', ['ie_oppose']],
    ['services', 'Payments for services', ['paid', 'bond_work']],
    ['lobbying', 'Lobbying fees', ['hired']],
    ['gifts', 'Gifts and income', ['gift', 'income']],
    ['behested', 'Behested payments', ['behested', 'requested', 'behest_payer']],
    ['public', 'Grants and government payments', ['state_paid', 'city_paid', 'awarded', 'grant', 'public_match']]
  ];
  const G_OTHER = GROUPS.length, NG = G_OTHER + 1, SLOTS = 8;
  const TYPE_GROUP = Object.create(null);
  GROUPS.forEach((g, i) => g[2].forEach(t => { TYPE_GROUP[t] = i; }));
  const groupOf = t => (TYPE_GROUP[t] === undefined ? G_OTHER : TYPE_GROUP[t]);
  const groupLabel = g => (g === G_OTHER ? 'Other money' : GROUPS[g][1]);
  const TYPE_LABEL = Object.assign(Object.create(null), {
    gave: 'Campaign contributions', contribution: 'Campaign contributions', fed_gave: 'Federal contributions',
    paid: 'Payments for services', hired: 'Lobbying fees', behested: 'Behested payments',
    requested: 'Payments an official asked for', behest_payer: "Payments made at an official's request",
    gift: 'Gifts and meals', income: 'Income', ie_support: 'Outside spending to support',
    ie_oppose: 'Outside spending to oppose', grant: 'Grants', state_paid: 'State payments', awarded: 'Government awards', city_paid: 'City payments',
    bond_work: 'Fees on public bonds', public_match: 'Public campaign money'
  });
  const KIND_LABEL = Object.assign(Object.create(null), {
    person: 'Person', org: 'Company or group', committee: 'Committee', candidate: 'Candidate', firm: 'Lobbying firm',
    official: 'Official', bill: 'Bill', measure: 'Ballot measure', agency: 'Government body',
    p: 'Person', o: 'Company or group', c: 'Committee', k: 'Candidate', f: 'Lobbying firm', l: 'Official',
    b: 'Bill', m: 'Ballot measure', a: 'Government body'
  });
  const EVK = ['vote', 'bill', 'award', 'gift', 'other'];
  const EVK_LANE = ['Votes', 'Bills', 'Awards', 'Gifts', 'Other'];
  const EVK_NOUN = [['vote', 'votes'], ['bill action', 'bill actions'], ['award', 'awards'], ['gift', 'gifts'],
    ['other event', 'other events']];
  const MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  const MAXY = new Date().getFullYear() + 2;
  const GAP = 2; // surface gap between stacked bar segments, px

  const CSS = `
.fv{--fv-ink:var(--ink,light-dark(#13242e,#e6eef0));--fv-mute:var(--mute,light-dark(#53646c,#9db0b7));--fv-rule:var(--rule,light-dark(#d9dccd,#25414d));--fv-surface:var(--panel,light-dark(#fff,#10252f));--fv-focus:var(--lob,light-dark(#d6127e,#ff5fae));
--fv-c0:light-dark(#87949a,#71848c);--fv-c1:light-dark(#257de0,#338ced);--fv-c2:light-dark(#f47230,#e76624);--fv-c3:light-dark(#00b894,#00a888);--fv-c4:light-dark(#f2a600,#d28e05);--fv-c5:light-dark(#ee7fac,#e24d8b);--fv-c6:light-dark(#008a17,#0aac23);--fv-c7:light-dark(#6a4ce2,#9887ef);--fv-c8:light-dark(#ec4647,#eb6263);
--fv-lo:.42;position:relative;color:var(--fv-ink);font-size:15px;line-height:1.45}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]) .fv{--fv-lo:.55}}
:root[data-theme=dark] .fv{--fv-lo:.55}
.fv *{box-sizing:border-box}
.fv [hidden]{display:none!important}
.fv-head{display:flex;flex-wrap:wrap;align-items:baseline;justify-content:space-between;gap:8px 16px}
.fv-title{display:flex;flex-wrap:wrap;align-items:baseline;gap:2px 12px;min-width:0}
.fv-t{font-weight:800;font-size:18px;letter-spacing:-.01em}
.fv-period{font-weight:800;font-size:clamp(20px,2.6vw,28px);line-height:1.15;letter-spacing:-.01em;white-space:nowrap}
@media (max-width:600px){.fv-period{flex-basis:100%}}
.fv-actions{display:flex;flex-wrap:wrap;gap:6px}
.fv-btn,.fv-select,.fv-chip{font:inherit;font-size:14px;line-height:1.2;color:var(--fv-ink);background:var(--fv-surface);border:1px solid var(--fv-rule);border-radius:6px;min-height:36px;padding:6px 11px;cursor:pointer}
.fv-select{padding:5px 8px;max-width:13em}
.fv-btn[aria-pressed=true]{background:var(--fv-ink);color:var(--fv-surface);border-color:var(--fv-ink)}
.fv-btn:disabled,.fv-select:disabled{opacity:.45;cursor:default}
.fv-btn:focus-visible,.fv-select:focus-visible,.fv-chip:focus-visible,.fv-lnk:focus-visible{outline:3px solid var(--fv-focus);outline-offset:2px}
.fv-play{font-weight:700;min-width:7.2em}
.fv-chips{display:flex;flex-wrap:wrap;gap:6px;margin-top:10px}
.fv-chip{display:inline-flex;align-items:center;gap:7px;border-radius:20px;padding:6px 12px 6px 10px}
.fv-chip small{color:var(--fv-mute);font-size:13px}
.fv-chip[aria-pressed=false]{opacity:.55}
.fv-chip[aria-pressed=false] .fv-sw{background:transparent!important;box-shadow:inset 0 0 0 2px var(--fv-mute)}
.fv-chip[aria-pressed=false] .fv-cl{text-decoration:line-through}
.fv-sw{width:12px;height:12px;border-radius:3px;flex:none;display:inline-block}
.fv-ctrl{display:flex;flex-wrap:wrap;align-items:center;gap:8px 18px;margin:10px 0 12px;font-size:14px;color:var(--fv-mute)}
.fv-grp{display:inline-flex;flex-wrap:wrap;align-items:center;gap:6px}
.fv-fig{margin:0 0 12px;background:var(--fv-surface);border:1px solid var(--fv-rule);border-radius:8px;padding:10px 12px}
.fv-svg{display:block;overflow:visible;-webkit-tap-highlight-color:transparent}
.fv-svg text{fill:var(--fv-ink);font-family:inherit}
.fv-svg .fv-m,.fv-svg .fv-amt{fill:var(--fv-mute)}
.fv-ht{font-weight:700}
.fv-msgt{font-weight:600}
.fv-tm{font-size:13px}
.fv-cn{font-weight:800}
.fv-nm{font-weight:600}
.fv-link{fill-opacity:var(--fv-lo);transition:fill-opacity .15s}
.fv-hl .fv-link{fill-opacity:calc(var(--fv-lo)*.3)}
.fv-hl .fv-link.fv-on{fill-opacity:min(.95,calc(var(--fv-lo)*1.75))}
.fv-hl .fv-node:not(.fv-on) text{opacity:.5}
.fv-bar,.fv-cbar{fill:var(--fv-ink)}
.fv-oth .fv-bar{fill:var(--fv-mute)}
.fv-node{cursor:pointer;outline:none}
.fv-node.fv-plain{cursor:default}
.fv-hit{fill:transparent}
.fv-ring{fill:none;stroke:none}
.fv-node:focus-visible .fv-ring{stroke:var(--fv-focus);stroke-width:2.5px}
.fv-center{cursor:default}
.fv-note{font-size:13px;color:var(--fv-mute);margin-top:6px}
.fv-tlhead{display:flex;flex-wrap:wrap;align-items:baseline;justify-content:space-between;gap:4px 14px;margin-bottom:6px}
.fv-tlhead b{font-size:16px}
.fv-hint{font-size:13px;color:var(--fv-mute)}
.fv-bin{transition:opacity .2s}
.fv-bin.fv-dim{opacity:.25}
.fv-grid{stroke:var(--fv-rule);stroke-width:1px;shape-rendering:crispEdges}
.fv-zero{stroke:var(--fv-mute);stroke-width:1px;shape-rendering:crispEdges}
.fv-tk{font-size:11px;font-variant-numeric:tabular-nums}
.fv-selr{fill:var(--fv-ink);fill-opacity:.06;stroke:var(--fv-ink);stroke-width:1.5px}
.fv-grip{fill:var(--fv-ink)}
.fv-hov{fill:var(--fv-ink);fill-opacity:.08}
.fv-mk{fill:var(--fv-ink);fill-opacity:.8;stroke:var(--fv-surface);stroke-width:2px}
.fv-ov{fill:transparent;cursor:crosshair;touch-action:pan-y}
.fv-tl .fv-svg:focus{outline:none}
.fv-tl .fv-svg:focus-visible{outline:3px solid var(--fv-focus);outline-offset:3px;border-radius:2px}
.fv-tip{position:absolute;left:0;top:0;z-index:30;pointer-events:none;background:var(--fv-surface);color:var(--fv-ink);border:1px solid var(--fv-rule);border-radius:8px;box-shadow:0 8px 28px rgb(0 0 0/.18);padding:9px 11px;font-size:13px;line-height:1.35;width:max-content;max-width:min(340px,calc(100% - 8px))}
.fv-tt-h{font-weight:700;font-size:14px;overflow-wrap:anywhere}
.fv-tt-s{color:var(--fv-mute);font-size:12px;margin-bottom:3px}
.fv-tt-v{font-weight:800;font-size:17px;margin:1px 0 3px}
.fv-tt-k{font-weight:700;margin-top:6px}
.fv-tt-r{display:flex;align-items:baseline;gap:6px;margin-top:2px}
.fv-tt-r i{display:inline-block;width:12px;height:3px;border-radius:2px;flex:none;position:relative;top:-3px}
.fv-tt-r b{font-weight:700;white-space:nowrap;flex:none}
.fv-tt-r span{flex:1 1 auto;overflow-wrap:anywhere}
.fv-tt-e{margin-top:2px;overflow-wrap:anywhere}
.fv-tt-e span{color:var(--fv-mute)}
.fv-tt-f{color:var(--fv-mute);font-size:12px;margin-top:6px}
.fv-tables{margin:4px 0 12px}
.fv-tables h4{margin:14px 0 6px;font-size:15px}
.fv-tw{overflow-x:auto}
.fv-tables table{border-collapse:collapse;width:100%;font-size:14px}
.fv-tables th,.fv-tables td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--fv-rule);vertical-align:top}
.fv-tables th{font-weight:600;color:var(--fv-mute);font-size:13px}
.fv-tables .fv-n{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}
.fv-tables .fv-k{display:block;font-size:12px;color:var(--fv-mute)}
.fv-lnk{font:inherit;background:none;border:0;color:inherit;cursor:pointer;padding:0;text-align:left;text-decoration:underline;text-decoration-thickness:1px;text-underline-offset:2px}
.fv-sr{position:absolute!important;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);clip-path:inset(50%);white-space:nowrap}
@media (pointer:coarse){.fv-btn,.fv-select,.fv-chip{min-height:44px}}
@media (max-width:600px){.fv-chip{font-size:13px;padding:4px 10px 4px 8px;gap:5px;flex:none}.fv-chip small{font-size:12px}.fv-btn,.fv-select{font-size:13px}.fv-chips{flex-wrap:nowrap;overflow-x:auto;overscroll-behavior-x:contain;scrollbar-width:none;padding:2px 1px 3px;margin:8px -1px 0}.fv-chips::-webkit-scrollbar{display:none}.fv-chips.fv-more-r{-webkit-mask-image:linear-gradient(90deg,#000 calc(100% - 36px),transparent);mask-image:linear-gradient(90deg,#000 calc(100% - 36px),transparent)}.fv-chips.fv-more-l{-webkit-mask-image:linear-gradient(90deg,transparent,#000 36px);mask-image:linear-gradient(90deg,transparent,#000 36px)}.fv-chips.fv-more-l.fv-more-r{-webkit-mask-image:linear-gradient(90deg,transparent,#000 36px,#000 calc(100% - 36px),transparent);mask-image:linear-gradient(90deg,transparent,#000 36px,#000 calc(100% - 36px),transparent)}}
@media (prefers-reduced-motion:reduce){.fv-link,.fv-bin{transition:none}}
`;

  // ---------------------------------------------------------------- small helpers
  const clamp = (x, a, b) => Math.max(a, Math.min(b, x));
  const r1 = v => Math.round(v * 10) / 10;
  const str = v => (v == null ? '' : String(v).trim());
  const num = v => { const x = +v; return isFinite(x) ? x : 0; };
  const rowOf = v => (v == null || v === '' ? null : v);
  const keyOf = (row, name) => (row != null ? 'r' + row : 'n' + String(name).toLowerCase());
  const fmtInt = x => Math.round(x).toLocaleString('en-US');
  const usd = x => (x < 0 ? '-$' : '$') + Math.round(Math.abs(x)).toLocaleString('en-US');
  const plural = (n, one, many) => `${fmtInt(n)} ${Math.round(n) === 1 ? one : many}`;
  const kindLabel = k => (k && KIND_LABEL[k]) || '';
  const colorOf = (M, g) => `var(--fv-c${M.slot[g] || 0})`;

  function short(x) {
    const a = Math.abs(x), sign = x < 0 ? '-' : '';
    for (const [u, suf] of [[1e9, 'B'], [1e6, 'M'], [1e3, 'K']]) {
      if (a >= u * 0.9995) {
        const v = a / u;
        let t = v.toFixed(v < 9.995 ? 1 : 0);
        if (t.endsWith('.0')) t = t.slice(0, -2);
        return sign + '$' + t + suf;
      }
    }
    return sign + '$' + Math.round(a);
  }
  function pct(p, compact) {
    if (!(p > 0)) return '0%';
    if (p < 0.005) return compact ? '<1%' : 'under 1%';
    return Math.round(p * 100) + '%';
  }

  function h(tag, attrs, parent, text) {
    const e = document.createElement(tag);
    if (attrs) for (const k in attrs) { const v = attrs[k]; if (v != null && v !== false) e.setAttribute(k, v === true ? '' : v); }
    if (text != null) e.textContent = text;
    if (parent) parent.appendChild(e);
    return e;
  }
  function sv(tag, attrs, parent) {
    const e = document.createElementNS(NS, tag);
    if (attrs) for (const k in attrs) if (attrs[k] != null) e.setAttribute(k, attrs[k]);
    if (parent) parent.appendChild(e);
    return e;
  }
  function svText(parent, x, y, text, cls, anchor) {
    const t = sv('text', { x: r1(x), y: r1(y), class: cls || null, 'text-anchor': anchor || null }, parent);
    t.textContent = text;
    return t;
  }
  function injectCSS() {
    if (document.getElementById('fv-style')) return;
    const s = document.createElement('style');
    s.id = 'fv-style';
    s.textContent = CSS;
    document.head.appendChild(s);
  }

  // dates: dk = yyyymmdd as a number, mi = year*12 + month-1
  function parseDate(v) {
    if (v == null) return null;
    const m = /^(\d{4})-(\d{1,2})(?:-(\d{1,2}))?/.exec(String(v).trim());
    if (!m) return null;
    const y = +m[1], mo = +m[2], d = m[3] ? +m[3] : 1;
    if (y < 1900 || y > MAXY || mo < 1 || mo > 12 || d < 1 || d > 31) return null;
    return { dk: y * 10000 + mo * 100 + d, mi: y * 12 + mo - 1 };
  }
  const dkOfMi = mi => Math.floor(mi / 12) * 10000 + (mi % 12 + 1) * 100 + 1;
  const miOfDk = dk => Math.floor(dk / 10000) * 12 + (Math.floor(dk / 100) % 100) - 1;
  const lastMiOf = to => (to % 100 === 1 ? miOfDk(to) - 1 : miOfDk(to));
  const isoOfDk = dk => `${Math.floor(dk / 10000)}-${String(Math.floor(dk / 100) % 100).padStart(2, '0')}-${String(dk % 100).padStart(2, '0')}`;
  const fmtDay = dk => `${MON[(Math.floor(dk / 100) % 100) - 1]} ${dk % 100}, ${Math.floor(dk / 10000)}`;
  const monLabel = mi => `${MON[mi % 12]} ${Math.floor(mi / 12)}`;
  function lowerBound(arr, v) {
    let lo = 0, hi = arr.length;
    while (lo < hi) { const mid = (lo + hi) >> 1; if (arr[mid] < v) lo = mid + 1; else hi = mid; }
    return lo;
  }
  function periodLabel(r) {
    if (!r) return 'All dates';
    if (r.label) return r.label;
    const m0 = miOfDk(r.from), m1 = lastMiOf(r.to);
    if (m1 < m0) return monLabel(m0);
    if (m0 % 12 === 0 && m1 % 12 === 11) {
      const y0 = Math.floor(m0 / 12), y1 = Math.floor(m1 / 12);
      return y0 === y1 ? String(y0) : `${y0} to ${y1}`;
    }
    return m0 === m1 ? monLabel(m0) : `${monLabel(m0)} to ${monLabel(m1)}`;
  }

  // text measuring and fitting
  let mctx = null;
  function textW(t, font) {
    if (!mctx) mctx = document.createElement('canvas').getContext('2d');
    mctx.font = font;
    return mctx.measureText(t).width;
  }
  function ellipsize(t, w, font) {
    t = String(t);
    if (textW(t, font) <= w) return t;
    let lo = 0, hi = t.length;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      if (textW(t.slice(0, mid).trimEnd() + '…', font) <= w) lo = mid; else hi = mid - 1;
    }
    return lo ? t.slice(0, lo).trimEnd() + '…' : '…';
  }
  function wrap(t, w, font, maxLines) {
    const words = String(t).split(/\s+/).filter(Boolean);
    const lines = [];
    let i = 0;
    while (i < words.length && lines.length < maxLines) {
      if (lines.length === maxLines - 1) { lines.push(ellipsize(words.slice(i).join(' '), w, font)); break; }
      let cur = words[i++];
      if (textW(cur, font) > w) { lines.push(ellipsize(cur, w, font)); continue; }
      while (i < words.length && textW(cur + ' ' + words[i], font) <= w) cur += ' ' + words[i++];
      lines.push(cur);
    }
    return lines.length ? lines : [''];
  }
  // Names cut to the same visible text ("California Teachers Ass…" three times)
  // show their shared start once, cut, and then the part that tells them apart.
  const SEP = /[\s/,;:\u2013\u2014-]/, SEPS = /^[\s/,;:\u2013\u2014-]+|[\s/,;:\u2013\u2014-]+$/g;
  function disambiguate(nodes, w, font, nl) {
    const groups = new Map();
    for (const n of nodes) {
      if (n.others) continue;
      const key = n.lines.join('\n');
      if (!key.endsWith('\u2026')) continue;
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(n);
    }
    for (const g of groups.values()) {
      if (g.length < 2) continue;
      const names = g.map(n => String(n.name)), low = names.map(x => x.toLowerCase());
      let p = 0;
      while (low.every(x => p < x.length && x[p] === low[0][p])) p++;
      while (p > 0 && !low.every(x => p >= x.length || SEP.test(x[p]))) p--;
      if (p < 4) continue;
      const tails = names.map(x => x.slice(p).replace(SEPS, ''));
      if (new Set(tails.map(x => x.toLowerCase())).size < 2) continue;
      g.forEach((n, i) => {
        if (!tails[i]) return; // the shared start is this whole name: its own cut is already different now
        const head = names[i].slice(0, p).replace(SEPS, '');
        if (nl >= 2) n.lines = [ellipsize(head, w, font), ellipsize(tails[i], w, font)];
        else {
          const t = ellipsize(tails[i], w * 0.6, font);
          n.lines = [ellipsize(head, Math.max(w - textW(' ' + t, font), w * 0.3), font) + ' ' + t];
        }
      });
    }
  }
  function niceStep(max, count) {
    const raw = max / Math.max(1, count), p = Math.pow(10, Math.floor(Math.log10(raw))), f = raw / p;
    return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 2.5 ? 2.5 : f <= 5 ? 5 : 10) * p;
  }
  function ticks(max, count) {
    if (!(max > 0) || count < 1) return [];
    let step = niceStep(max, count);
    for (let c = count + 1; step > max && c <= count + 4; c++) step = niceStep(max, c);
    const out = [];
    for (let v = step; v <= max * 1.0001 && out.length < 12; v += step) out.push(v);
    return out;
  }
  function barPath(x, y, w, hgt, r, end) {
    r = Math.min(r, w / 2, hgt);
    x = r1(x); y = r1(y); w = r1(w); hgt = Math.max(0, r1(hgt));
    if (r < 0.6) return `M${x},${y}h${w}v${hgt}h${-w}Z`;
    r = r1(r);
    if (end === 'top') return `M${x},${y + hgt}V${y + r}a${r},${r} 0 0 1 ${r},${-r}H${x + w - r}a${r},${r} 0 0 1 ${r},${r}V${y + hgt}Z`;
    return `M${x},${y}H${x + w}V${y + hgt - r}a${r},${r} 0 0 1 ${-r},${r}H${x + r}a${r},${r} 0 0 1 ${-r},${-r}Z`;
  }
  function band(x0, y0, x1, y1, w) {
    const xm = r1((x0 + x1) / 2);
    x0 = r1(x0); x1 = r1(x1); y0 = r1(y0); y1 = r1(y1); w = r1(w);
    return `M${x0},${y0}C${xm},${y0} ${xm},${y1} ${x1},${y1}L${x1},${r1(y1 + w)}C${xm},${r1(y1 + w)} ${xm},${r1(y0 + w)} ${x0},${r1(y0 + w)}Z`;
  }
  function marker(parent, k, x, y, r) {
    let e;
    if (k === 0) e = sv('circle', { cx: r1(x), cy: r1(y), r: r1(r) });
    else if (k === 1) e = sv('rect', { x: r1(x - r * 0.9), y: r1(y - r * 0.9), width: r1(r * 1.8), height: r1(r * 1.8), rx: 1.5 });
    else if (k === 2) e = sv('path', { d: `M${r1(x)},${r1(y - r * 1.25)}L${r1(x + r * 1.25)},${r1(y)}L${r1(x)},${r1(y + r * 1.25)}L${r1(x - r * 1.25)},${r1(y)}Z` });
    else if (k === 3) e = sv('path', { d: `M${r1(x)},${r1(y - r * 1.2)}L${r1(x + r * 1.2)},${r1(y + r)}L${r1(x - r * 1.2)},${r1(y + r)}Z` });
    else e = sv('rect', { x: r1(x - 2), y: r1(y - r * 1.1), width: 4, height: r1(r * 2.2), rx: 1 });
    e.setAttribute('class', 'fv-mk');
    parent.appendChild(e);
    return e;
  }

  // ---------------------------------------------------------------- data
  function buildModel(data) {
    data = data && typeof data === 'object' ? data : {};
    const c = data.center && typeof data.center === 'object' ? data.center : {};
    const center = { name: str(c.name) || 'This profile', kind: str(c.kind), row: rowOf(c.row) };
    const labels = new Map(), kinds = new Map();
    const flows = { in: [], out: [] };
    for (const dir of DIRS) {
      const arr = data[dir === 'in' ? 'inflows' : 'outflows'];
      if (!Array.isArray(arr)) continue;
      for (const x of arr) {
        if (!x || typeof x !== 'object') continue;
        const amount = num(x.amount);
        if (!(amount > 0)) continue;
        const type = str(x.type).toLowerCase() || 'other';
        const f = { name: str(x.name) || 'Unnamed', kind: str(x.kind), row: rowOf(x.row), amount,
          n: Math.max(0, Math.round(num(x.n))), type, g: groupOf(type), label: str(x.label) };
        if (f.label && !labels.has(type)) labels.set(type, f.label);
        if (f.kind) kinds.set(keyOf(f.row, f.name), f.kind);
        flows[dir].push(f);
      }
    }
    const items = [];
    let undated = 0;
    if (Array.isArray(data.timeline)) {
      for (const x of data.timeline) {
        if (!x || typeof x !== 'object') continue;
        const amount = num(x.amount);
        const dir = x.dir === 'in' || x.dir === 'out' ? x.dir : null;
        if (!(amount > 0) || !dir) continue;
        const d = parseDate(x.date);
        if (!d) { undated++; continue; }
        const type = str(x.type).toLowerCase() || 'other', o = x.other && typeof x.other === 'object' ? x.other : {};
        const label = str(x.label);
        if (label && !labels.has(type)) labels.set(type, label);
        items.push({ dk: d.dk, mi: d.mi, amount, dir, type, g: groupOf(type), label, name: str(o.name) || 'Unnamed',
          row: rowOf(o.row), n: Math.max(1, Math.round(num(x.n)) || 1) });
      }
    }
    items.sort((a, b) => a.dk - b.dk);
    const events = [];
    if (Array.isArray(data.events)) {
      for (const x of data.events) {
        if (!x || typeof x !== 'object') continue;
        const d = parseDate(x.date);
        if (!d) continue;
        let k = EVK.indexOf(str(x.kind).toLowerCase());
        if (k < 0) k = 4;
        const o = x.other && typeof x.other === 'object' ? x.other : {};
        events.push({ dk: d.dk, mi: d.mi, k, label: str(x.label) || str(o.name) || EVK_NOUN[k][0], name: str(o.name), row: rowOf(o.row) });
      }
    }
    events.sort((a, b) => a.dk - b.dk);
    const typeLabel = t => labels.get(t) || TYPE_LABEL[t] || t.replace(/_/g, ' ');
    for (const dir of DIRS) for (const f of flows[dir]) if (!f.label) f.label = typeLabel(f.type);
    for (const it of items) if (!it.label) it.label = typeLabel(it.type);

    // which groups are present; at most 8 named groups keep a colour, the smallest of any extra fold into "Other money"
    const flowsFromItems = !flows.in.length && !flows.out.length;
    const gTot = new Float64Array(NG), gHas = new Uint8Array(NG);
    for (const dir of DIRS) for (const f of flows[dir]) { gTot[f.g] += f.amount; gHas[f.g] = 1; }
    for (const it of items) { gHas[it.g] = 1; if (flowsFromItems) gTot[it.g] += it.amount; }
    let named = [];
    for (let g = 0; g < G_OTHER; g++) if (gHas[g]) named.push(g);
    if (named.length > SLOTS) {
      const keep = new Set(named.slice().sort((a, b) => gTot[b] - gTot[a]).slice(0, SLOTS));
      const fold = g => (g === G_OTHER || keep.has(g) ? g : G_OTHER);
      for (const dir of DIRS) for (const f of flows[dir]) f.g = fold(f.g);
      for (const it of items) it.g = fold(it.g);
      for (const g of named) if (!keep.has(g)) { gTot[G_OTHER] += gTot[g]; gTot[g] = 0; gHas[g] = 0; gHas[G_OTHER] = 1; }
      named = named.filter(g => keep.has(g));
    }
    const slot = new Int8Array(NG);
    named.forEach((g, i) => { slot[g] = i + 1; });
    const present = named.slice();
    if (gHas[G_OTHER]) present.push(G_OTHER);

    const hasIn = flows.in.length > 0 || items.some(it => it.dir === 'in');
    const hasOut = flows.out.length > 0 || items.some(it => it.dir === 'out');
    const mode = hasIn && hasOut ? 'both' : hasIn ? 'in' : hasOut ? 'out' : 'none';
    let span = null, moneySpan = null;
    if (items.length) moneySpan = { m0: items[0].mi, m1: items[items.length - 1].mi };
    if (items.length || events.length) {
      const all = [items[0], items[items.length - 1], events[0], events[events.length - 1]].filter(Boolean);
      span = { m0: Math.min(...all.map(x => x.mi)), m1: Math.max(...all.map(x => x.mi)) };
    }
    const evHas = EVK.map((_, k) => events.some(e => e.k === k));
    const cpCount = {};
    for (const dir of DIRS) {
      const a = new Set(flows[dir].map(f => keyOf(f.row, f.name))), b = new Set();
      for (const it of items) if (it.dir === dir) b.add(keyOf(it.row, it.name));
      cpCount[dir] = Math.max(a.size, b.size);
    }
    return { center, flows, items, cpCount, idk: Int32Array.from(items, x => x.dk), events, edk: Int32Array.from(events, x => x.dk),
      kinds, slot, present, gTot, mode, span, moneySpan, evHas, undated, flowsFromItems };
  }

  // Money by counterpart for the current filters: the full lists for "all dates", the dated records for a range.
  function flowSides(M, st, range) {
    const maps = { in: new Map(), out: new Map() };
    const add = (dir, name, kind, row, type, g, label, amount, n) => {
      const key = keyOf(row, name);
      let cp = maps[dir].get(key);
      if (!cp) { cp = { key, name, kind, row, total: 0, n: 0, tmap: new Map() }; maps[dir].set(key, cp); }
      cp.total += amount; cp.n += n;
      let t = cp.tmap.get(type);
      if (!t) { t = { type, g, label, amount: 0, n: 0 }; cp.tmap.set(type, t); }
      t.amount += amount; t.n += n;
    };
    if (range || M.flowsFromItems) {
      const lo = range ? lowerBound(M.idk, range.from) : 0, hi = range ? lowerBound(M.idk, range.to) : M.items.length;
      for (let i = lo; i < hi; i++) {
        const it = M.items[i];
        if (st.off.has(it.g)) continue;
        add(it.dir, it.name, M.kinds.get(keyOf(it.row, it.name)) || '', it.row, it.type, it.g, it.label, it.amount, it.n);
      }
    } else {
      for (const dir of DIRS) for (const f of M.flows[dir]) if (!st.off.has(f.g)) add(dir, f.name, f.kind, f.row, f.type, f.g, f.label, f.amount, f.n);
    }
    const out = {};
    for (const dir of DIRS) {
      const arr = Array.from(maps[dir].values());
      for (const cp of arr) { cp.types = Array.from(cp.tmap.values()).sort((a, b) => a.g - b.g || b.amount - a.amount); delete cp.tmap; }
      arr.sort((a, b) => b.total - a.total || (a.name < b.name ? -1 : a.name > b.name ? 1 : 0));
      out[dir] = arr;
      out[dir + 'Total'] = arr.reduce((s, x) => s + x.total, 0);
    }
    return out;
  }

  function fitK(nodes, H, minSlot, gap) {
    if (!nodes.length) return Infinity;
    const tot = nodes.reduce((s, n) => s + n.total, 0);
    if (!(tot > 0)) return Infinity;
    const room = H - (nodes.length - 1) * gap;
    const f = k => { let s = 0; for (const n of nodes) s += Math.max(n.total * k, minSlot); return s; };
    let lo = 0, hi = room / tot;
    if (!(hi > 0)) return 0;
    if (f(hi) <= room) return hi;
    for (let i = 0; i < 42; i++) { const mid = (lo + hi) / 2; if (f(mid) <= room) lo = mid; else hi = mid; }
    return lo;
  }

  // Sankey-style layout: sources | center | destinations. Pure geometry, no DOM.
  function layoutFlow(sides, o) {
    const W = o.W, narrow = W < 560, fam = o.family;
    const fs = narrow ? 12 : W < 900 ? 13 : 14, lineH = fs + 3;
    const F = { name: `600 ${fs}px ${fam}`, head: `700 ${fs + 1}px ${fam}`, sub: `${fs - 1}px ${fam}`, center: `800 ${fs + 2}px ${fam}`, note: `${fs}px ${fam}` };
    const pad = 2, nodeW = narrow ? 8 : 11, centerW = narrow ? 12 : 16, gap = narrow ? 6 : 8, lgap = 6, mode = o.mode;
    let Lw, Rw;
    if (mode === 'in') { Lw = clamp(W * 0.36, 96, 340); Rw = clamp(W * 0.2, 76, 190); }
    else if (mode === 'out') { Lw = clamp(W * 0.2, 76, 190); Rw = clamp(W * 0.36, 96, 340); }
    else { Lw = Rw = narrow ? clamp(W * 0.34, 84, 170) : clamp(W * 0.25, 84, 280); }
    const xIn = pad + Lw, xOut = W - pad - Rw - nodeW;
    const cx = mode === 'in' ? W - pad - Rw - centerW : mode === 'out' ? pad + Lw : Math.round(W / 2 - centerW / 2);
    const L = { W, H: 0, narrow, lineH, fs, nodes: [], links: [], nodeMap: new Map(), linkMap: new Map(), head: [], notes: [], k: 0, empty: false, center: null,
      totIn: sides.inTotal, totOut: sides.outTotal, nIn: sides.in.length, nOut: sides.out.length };
    const cfg = {};
    for (const side of DIRS) {
      const lw = (side === 'in' ? Lw : Rw) - lgap - pad, nl = lw < 170 ? 2 : 1;
      cfg[side] = { lw, nl, minSlot: lineH * (nl + 1) + 6 };
    }
    // the height is reserved for the most names this profile can show, so date filters and Play never move the page
    const headH = 46;
    const most = side => Math.min(o.cp[side] || 0, Math.max(1, o.topN + (o.extra[side] || 0)) + 1);
    const need = (cnt, side) => (cnt ? cnt * cfg[side].minSlot + (cnt - 1) * gap : 0);
    const base = clamp(Math.round(W * (narrow ? 0.8 : 0.42)), 230, 500);
    const plotH = Math.max(base, need(most('in'), 'in'), need(most('out'), 'out'));
    if (!(sides.inTotal > 0) && !(sides.outTotal > 0)) { L.empty = true; L.H = mode === 'none' ? (narrow ? 110 : 130) : headH + plotH + 6; return L; }
    const pick = (list, side) => {
      const N = Math.max(1, o.topN + (o.extra[side] || 0));
      let shown = list, rest = [];
      if (list.length > N + 1) { shown = list.slice(0, N); rest = list.slice(N); }
      const nodes = shown.map(cp => Object.assign({}, cp, { id: side + ':' + cp.key, side }));
      if (rest.length) {
        const tm = new Map();
        let total = 0, n = 0;
        for (const cp of rest) {
          total += cp.total; n += cp.n;
          for (const t of cp.types) {
            const x = tm.get(t.type) || { type: t.type, g: t.g, label: t.label, amount: 0, n: 0 };
            x.amount += t.amount; x.n += t.n; tm.set(t.type, x);
          }
        }
        nodes.push({ id: side + ':others', key: 'others', side, others: true, count: rest.length,
          name: `${fmtInt(rest.length)} others`, kind: '', row: null, total, n, top: rest.slice(0, 5),
          types: Array.from(tm.values()).sort((a, b) => a.g - b.g || b.amount - a.amount) });
      }
      return nodes;
    };
    const nIn = pick(sides.in, 'in'), nOut = pick(sides.out, 'out');
    let k = Math.min(fitK(nIn, plotH, cfg.in.minSlot, gap), fitK(nOut, plotH, cfg.out.minSlot, gap));
    if (!isFinite(k)) k = 0;
    if (o.kFixed > 0) k = Math.min(k, o.kFixed);
    L.k = k; L.H = headH + plotH + 6;
    const top = headH;
    const place = (nodes, side) => {
      const c = cfg[side], tot = side === 'in' ? sides.inTotal : sides.outTotal;
      for (const n of nodes) { n.h = Math.max(n.total * k, 1); n.slotH = Math.max(n.h, c.minSlot); n.share = tot ? n.total / tot : 0; }
      const colH = nodes.reduce((s, n) => s + n.slotH, 0) + Math.max(0, nodes.length - 1) * gap;
      let y = top + Math.max(0, (plotH - colH) / 2);
      for (const n of nodes) {
        n.slotY = y; n.y = y + (n.slotH - n.h) / 2; n.cy = y + n.slotH / 2;
        n.x = side === 'in' ? xIn : xOut; n.w = nodeW;
        n.lines = wrap(n.name, c.lw, F.name, c.nl);
        n.fs = fs;
        n.lx = side === 'in' ? xIn - lgap : xOut + nodeW + lgap;
        n.anchor = side === 'in' ? 'end' : 'start';
        n.hitX = side === 'in' ? pad : xOut;
        n.hitW = side === 'in' ? xIn + nodeW - pad : W - pad - xOut;
        y += n.slotH + gap;
        L.nodes.push(n); L.nodeMap.set(n.id, n);
      }
      disambiguate(nodes, c.lw, F.name, c.nl);
    };
    place(nIn, 'in'); place(nOut, 'out');
    const totIn = sides.inTotal, totOut = sides.outTotal;
    const ch = Math.max(Math.max(totIn, totOut) * k, 2);
    const center = L.center = { x: cx, w: centerW, h: ch, y: top + (plotH - ch) / 2 };
    let ty = center.y + (ch - totIn * k) / 2;
    for (const n of nIn) {
      let sy = n.y;
      for (const t of n.types) {
        const w = t.amount * k;
        L.links.push({ id: n.id + '|' + t.type, node: n.id, side: 'in', g: t.g, type: t.type, label: t.label, amount: t.amount, n: t.n,
          x0: n.x + nodeW, y0: sy, x1: cx, y1: ty, w, from: n.name, to: o.centerName, others: !!n.others });
        sy += w; ty += w;
      }
    }
    let sy2 = center.y + (ch - totOut * k) / 2;
    for (const n of nOut) {
      let y2 = n.y;
      for (const t of n.types) {
        const w = t.amount * k;
        L.links.push({ id: n.id + '|' + t.type, node: n.id, side: 'out', g: t.g, type: t.type, label: t.label, amount: t.amount, n: t.n,
          x0: cx + centerW, y0: sy2, x1: n.x, y1: y2, w, from: o.centerName, to: n.name, others: !!n.others });
        sy2 += w; y2 += w;
      }
    }
    L.linkMap = new Map(L.links.map(l => [l.id, l]));

    // headers and notes
    const head = L.head;
    let wl = 0, wr = 0;
    const side = (dir, x, anchor) => {
      const tot = dir === 'in' ? totIn : totOut, cnt = dir === 'in' ? sides.in.length : sides.out.length;
      const word = dir === 'in' ? 'Money in' : 'Money out';
      const who = dir === 'in' ? plural(cnt, 'source', 'sources') : plural(cnt, 'recipient', 'recipients');
      const t1 = narrow ? `${dir === 'in' ? 'In' : 'Out'} ${short(tot)}` : word;
      const t2 = narrow ? who : `${short(tot)} ${dir === 'in' ? 'from' : 'to'} ${who}`;
      head.push({ x, y: 16, a: anchor, t: t1, c: 'fv-ht', s: fs + 1 }, { x, y: 34, a: anchor, t: t2, c: 'fv-m', s: fs - 1 });
      return Math.max(textW(t1, F.head), textW(t2, F.sub));
    };
    if (mode !== 'out' && totIn > 0) wl = side('in', pad, 'start');
    if (mode !== 'in' && totOut > 0) wr = side('out', W - pad, 'end');
    const centerMid = cx + centerW / 2;
    if (mode === 'both') {
      const room = W - 2 * (Math.max(wl, wr) + 16);
      if (room > 70) head.push({ x: centerMid, y: 16, a: 'middle', t: ellipsize(o.centerName, room, F.center), c: 'fv-cn', s: fs + 2 });
    }
    const why = o.range ? (o.filtered ? 'for these dates and types' : 'in these dates') : o.filtered ? 'for the types shown' : 'on record';
    const noteBlock = (dir) => {
      const right = dir === 'out';
      const x = right ? cx + centerW + 10 : cx - 10, anchor = right ? 'start' : 'end';
      const room = right ? W - pad - x : x - pad;
      const lines = [];
      if (mode !== 'both') wrap(o.centerName, room, F.center, 3).forEach(t => lines.push({ t, c: 'fv-cn', s: fs + 2 }));
      wrap(`No money ${right ? 'out' : 'in'} ${why}`, room, F.note, 4).forEach(t => lines.push({ t, c: 'fv-m', s: fs }));
      const y0 = center.y + center.h / 2 - (lines.length * (lineH + 1)) / 2 + lineH * 0.8;
      lines.forEach((ln, i) => L.notes.push({ x, y: y0 + i * (lineH + 1), a: anchor, t: ln.t, c: ln.c, s: ln.s }));
    };
    if (!(totIn > 0)) noteBlock('in');
    if (!(totOut > 0)) noteBlock('out');
    return L;
  }

  // ---------------------------------------------------------------- the view
  function createView(el, data, opts) {
    const reduceMotion = !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
    const money = x => {
      if (typeof opts.money === 'function') {
        try { const s = opts.money(x); if (s != null && s !== '') return String(s); } catch (e) { /* use the default */ }
      }
      return usd(x);
    };
    const canOpen = typeof opts.onOpen === 'function';
    let M = buildModel(data);
    const st = { off: new Set(), range: null, gran: 'auto', topN: +opts.topN > 0 ? Math.round(+opts.topN) : 0,
      extra: { in: 0, out: 0 }, playing: false, playPos: null, playMode: 'each', speed: 1, kFixed: null, table: false,
      cursor: -1, anchor: -1, armed: null, touch: false };
    let destroyed = false, TL = null, curL = null, anim = null, playTimer = 0, raf = 0, liveRaf = 0, lastW = -1, annT = 0;

    // ---- DOM
    el.textContent = '';
    const root = h('div', { class: 'fv', role: 'region' }, el);
    const head = h('div', { class: 'fv-head' }, root);
    const titleBox = h('div', { class: 'fv-title' }, head);
    const tTitle = h('span', { class: 'fv-t' }, titleBox, opts.title == null ? 'Money flow' : String(opts.title));
    if (!tTitle.textContent) tTitle.hidden = true;
    const tPeriod = h('span', { class: 'fv-period', 'aria-live': 'off' }, titleBox, 'All dates');
    const actions = h('div', { class: 'fv-actions' }, head);
    const bTable = h('button', { type: 'button', class: 'fv-btn', 'aria-pressed': 'false' }, actions, 'Table');
    const bPng = h('button', { type: 'button', class: 'fv-btn' }, actions, 'Download as PNG');
    const chipsRow = h('div', { class: 'fv-chips', role: 'group', 'aria-label': 'Types of money shown' }, root);
    const ctrl = h('div', { class: 'fv-ctrl' }, root);
    const gDates = h('div', { class: 'fv-grp', role: 'group', 'aria-label': 'Dates' }, ctrl);
    h('span', null, gDates, 'Dates');
    const selFrom = h('select', { class: 'fv-select', 'aria-label': 'From' }, gDates);
    h('span', null, gDates, 'to');
    const selTo = h('select', { class: 'fv-select', 'aria-label': 'To' }, gDates);
    const bAll = h('button', { type: 'button', class: 'fv-btn' }, gDates, 'All dates');
    const gPlay = h('div', { class: 'fv-grp', role: 'group', 'aria-label': 'Play by year' }, ctrl);
    const bPlay = h('button', { type: 'button', class: 'fv-btn fv-play' }, gPlay, '▶ Play years');
    const selMode = h('select', { class: 'fv-select', 'aria-label': 'How to play' }, gPlay);
    h('option', { value: 'each' }, selMode, 'One year at a time');
    h('option', { value: 'running' }, selMode, 'Adding up over time');
    const selSpeed = h('select', { class: 'fv-select', 'aria-label': 'Speed' }, gPlay);
    [['2', 'Slow'], ['1', 'Normal'], ['0', 'Fast']].forEach(([v, t]) => h('option', { value: v }, selSpeed, t));
    selSpeed.value = '1';
    const gTop = h('label', { class: 'fv-grp' }, ctrl);
    h('span', null, gTop, 'Names on each side');
    const selTop = h('select', { class: 'fv-select' }, gTop);
    [5, 6, 8, 10, 15, 20, 30].forEach(v => h('option', { value: String(v) }, selTop, String(v)));

    const flowFig = h('figure', { class: 'fv-fig fv-flow' }, root);
    const flowSvg = sv('svg', { class: 'fv-svg', role: 'group' }, flowFig);
    const gHead = sv('g', null, flowSvg), gLinks = sv('g', null, flowSvg), gNodes = sv('g', null, flowSvg);
    const gCenter = sv('g', { class: 'fv-center' }, flowSvg), gMsg = sv('g', null, flowSvg);
    const cBar = sv('rect', { class: 'fv-cbar', rx: 2.5 }, gCenter);
    const flowNote = h('figcaption', { class: 'fv-note' }, flowFig);

    const tlFig = h('figure', { class: 'fv-fig fv-tl' }, root);
    const tlHead = h('div', { class: 'fv-tlhead' }, tlFig);
    const tlTitle = h('div', null, tlHead);
    h('b', null, tlTitle, 'Money over time');
    const tlHint = h('div', { class: 'fv-hint' }, tlTitle);
    const gGran = h('label', { class: 'fv-grp fv-hint' }, tlHead);
    h('span', null, gGran, 'Bars by');
    const selGran = h('select', { class: 'fv-select' }, gGran);
    const tlSvg = sv('svg', { class: 'fv-svg', role: 'group', tabindex: '0' }, tlFig);
    const tlNote = h('figcaption', { class: 'fv-note' }, tlFig);
    const tableBox = h('div', { class: 'fv-tables', hidden: true }, root);
    const tip = h('div', { class: 'fv-tip', hidden: true, 'aria-hidden': 'true' }, root);
    const live = h('div', { class: 'fv-sr', 'aria-live': 'polite' }, root);
    const probe = h('i', { 'aria-hidden': 'true', style: 'display:none' }, root);

    const nodeDom = new Map(), linkDom = new Map();
    let headEls = [], hoverId = null;

    // ---- utilities bound to the view
    function contentWidth(fig) {
      const cs = getComputedStyle(fig);
      return Math.floor(fig.clientWidth - parseFloat(cs.paddingLeft || 0) - parseFloat(cs.paddingRight || 0));
    }
    const family = () => getComputedStyle(root).fontFamily || 'system-ui, sans-serif';
    const narrowNow = () => root.clientWidth < 560;
    const topN = () => st.topN || (narrowNow() ? 6 : 10);
    const filtered = () => M.present.some(g => st.off.has(g));
    function announce(msg) { clearTimeout(annT); annT = setTimeout(() => { live.textContent = msg; }, 150); }
    function resolve(v) { probe.style.color = `var(${v})`; return getComputedStyle(probe).color; }

    // ---- tooltip
    function tipClear() { tip.textContent = ''; }
    function tipLine(cls, text, parent) { return h('div', { class: cls }, parent || tip, text); }
    function tipRow(color, value, label) {
      const r = h('div', { class: 'fv-tt-r' }, tip);
      const i = h('i', null, r);
      i.style.background = color;
      h('b', null, r, value);
      h('span', null, r, label);
    }
    function tipShow(px, py, prefer) {
      tip.hidden = false;
      const rw = root.clientWidth, rh = root.clientHeight, tw = tip.offsetWidth, th = tip.offsetHeight;
      let x = prefer === 'left' ? px - tw - 14 : px + 14, y = py + 14;
      if (x + tw > rw - 4) x = px - tw - 14;
      if (x < 4) x = clamp(px - tw / 2, 4, Math.max(4, rw - tw - 4));
      if (y + th > rh - 4) y = py - th - 14;
      if (y < 4) y = 4;
      tip.style.transform = `translate(${Math.round(x)}px,${Math.round(y)}px)`;
    }
    function tipHide() { tip.hidden = true; }
    function rootXY(ev) { const r = root.getBoundingClientRect(); return [ev.clientX - r.left, ev.clientY - r.top]; }
    function rectXY(elm) {
      const r = elm.getBoundingClientRect(), rr = root.getBoundingClientRect();
      return { l: r.left - rr.left, r: r.right - rr.left, t: r.top - rr.top, b: r.bottom - rr.top };
    }

    // ---- type chips
    function buildChips() {
      chipsRow.textContent = '';
      for (const g of M.present) {
        const b = h('button', { type: 'button', class: 'fv-chip', 'aria-pressed': st.off.has(g) ? 'false' : 'true',
          title: 'Click to hide or show. Double-click to show only this type.' }, chipsRow);
        const sw = h('span', { class: 'fv-sw', 'aria-hidden': 'true' }, b);
        sw.style.background = colorOf(M, g);
        h('span', { class: 'fv-cl' }, b, groupLabel(g));
        h('small', null, b, short(M.gTot[g]));
        b.addEventListener('click', ev => {
          if (ev.detail === 2) solo(g, b.__before);
          else if (ev.detail < 2) { b.__before = new Set(st.off); toggle(g); }
        });
      }
      chipsRow.hidden = !M.present.length;
      chipFades();
    }
    function chipFades() { // on phones the chips scroll sideways; fade the edge that has more
      const sl = chipsRow.scrollLeft, more = chipsRow.scrollWidth - chipsRow.clientWidth;
      chipsRow.classList.toggle('fv-more-l', more > 2 && sl > 2);
      chipsRow.classList.toggle('fv-more-r', more > 2 && sl < more - 2);
    }
    chipsRow.addEventListener('scroll', chipFades, { passive: true });
    function syncChips() {
      Array.from(chipsRow.children).forEach((b, i) => b.setAttribute('aria-pressed', st.off.has(M.present[i]) ? 'false' : 'true'));
    }
    function typesChanged(msg) {
      stopPlay(true); st.kFixed = null;
      syncChips(); drawTimeline(); drawFlow(450); if (st.table) drawTable();
      announce(msg);
    }
    function toggle(g) {
      if (st.off.has(g)) st.off.delete(g); else st.off.add(g);
      typesChanged(`${st.off.has(g) ? 'Hiding' : 'Showing'} ${groupLabel(g)}.`);
    }
    function solo(g, before) {
      const off = before || st.off;
      const only = M.present.every(x => x === g || off.has(x)) && !off.has(g);
      st.off.clear();
      if (!only) M.present.forEach(x => { if (x !== g) st.off.add(x); });
      typesChanged(only ? 'Showing every type of money.' : `Showing only ${groupLabel(g)}.`);
    }

    // ---- flow diagram
    function flowCfg(W, range, kFixed) {
      return { W, mode: M.mode, topN: topN(), extra: st.extra, kFixed, family: family(), centerName: M.center.name, cp: M.cpCount,
        range: !!range, filtered: filtered() };
    }
    function drawFlow(ms) {
      if (destroyed) return null;
      const W = contentWidth(flowFig);
      if (W < 120) return null;
      const sides = flowSides(M, st, st.range);
      const L = layoutFlow(sides, flowCfg(W, st.range, st.kFixed));
      paintFlow(L, reduceMotion ? 0 : ms || 0);
      flowNote.textContent = flowNoteText(L);
      flowSvg.setAttribute('aria-label', flowAria(L));
      return L;
    }
    function flowNoteText(L) {
      if (L.empty && M.mode === 'none') return '';
      const bits = [];
      if (st.range) bits.push(`Money dated ${periodLabel(st.range).replace(/^Through /, 'through ')}.${M.flowsFromItems ? '' : ' Records without a date are left out.'}`);
      else bits.push('Band widths show dollars.');
      bits.push(canOpen ? 'Hover or tab to a name for totals; click a name to open its profile.' : 'Hover or tab to a name for totals.');
      return bits.join(' ');
    }
    function flowAria(L) {
      const n = M.center.name;
      if (L.empty) return `Money flow for ${n}: no money to show.`;
      return `Money flow for ${n}, ${periodLabel(st.range)}: ${short(L.totIn)} in from ${plural(L.nIn, 'source', 'sources')} on the left, ` +
        `${short(L.totOut)} out to ${plural(L.nOut, 'recipient', 'recipients')} on the right. Tab moves through the names.`;
    }
    function nodeAria(n) {
      const dir = n.side === 'in' ? 'in' : 'out';
      const what = n.types.map(t => `${short(t.amount)} ${t.label}`).join(', ');
      let s = n.others ? `${n.count} smaller ${n.side === 'in' ? 'sources' : 'recipients'}` : n.name;
      if (!n.others && kindLabel(n.kind)) s += `, ${kindLabel(n.kind)}`;
      s += `: ${money(n.total)}, ${pct(n.share)} of money ${dir}${n.n ? `, ${plural(n.n, 'record', 'records')}` : ''}. ${what}.`;
      if (n.others) s += ' Press Enter to show more names.';
      else if (n.row != null && canOpen) s += ' Press Enter to open.';
      return s;
    }
    function detailText(total, share) { return `${short(total)} · ${pct(share, true)}`; }
    function bindNode(g, n) {
      g.__n = n;
      g.classList.toggle('fv-oth', !!n.others);
      const actionable = n.others || (n.row != null && canOpen);
      g.classList.toggle('fv-plain', !actionable);
      g.setAttribute('role', actionable ? 'button' : 'img');
      g.setAttribute('tabindex', '0');
      g.removeAttribute('aria-hidden');
      g.setAttribute('aria-label', nodeAria(n));
      const t = g.txt;
      t.textContent = '';
      t.setAttribute('text-anchor', n.anchor);
      t.setAttribute('font-size', n.fs);
      for (const line of n.lines) { const ts = sv('tspan', { class: 'fv-nm', x: r1(n.lx) }, t); ts.textContent = line; }
      g.amt = sv('tspan', { class: 'fv-amt', x: r1(n.lx), 'font-size': n.fs - 1 }, t);
    }
    function makeNode(n) {
      const g = sv('g', { class: 'fv-node', 'data-id': n.id }, gNodes);
      g.hit = sv('rect', { class: 'fv-hit fv-noexp' }, g);
      g.ring = sv('rect', { class: 'fv-ring fv-noexp', rx: 6 }, g);
      g.bar = sv('rect', { class: 'fv-bar', rx: 1.5 }, g);
      g.txt = sv('text', null, g);
      nodeDom.set(n.id, g);
      return g;
    }
    function placeNode(g, n, c, lineH) {
      g.bar.setAttribute('x', r1(n.x)); g.bar.setAttribute('y', r1(c.y));
      g.bar.setAttribute('width', n.w); g.bar.setAttribute('height', r1(Math.max(0, c.h)));
      const hy = r1(c.slotY), hh = r1(Math.max(0, c.slotH));
      g.hit.setAttribute('x', r1(n.hitX)); g.hit.setAttribute('y', hy); g.hit.setAttribute('width', r1(n.hitW)); g.hit.setAttribute('height', hh);
      g.ring.setAttribute('x', r1(n.hitX - 3)); g.ring.setAttribute('y', r1(c.slotY - 3));
      g.ring.setAttribute('width', r1(n.hitW + 6)); g.ring.setAttribute('height', r1(Math.max(0, c.slotH + 6)));
      const ts = g.txt.childNodes, cnt = ts.length;
      const y0 = c.cy - (cnt * lineH) / 2 + lineH * 0.78;
      for (let i = 0; i < cnt; i++) ts[i].setAttribute('y', r1(y0 + i * lineH));
      if (g.amt) g.amt.textContent = detailText(c.total, c.share);
      g.style.opacity = c.op >= 1 ? '' : String(r1(c.op * 100) / 100);
    }
    const lerp = (a, b, t) => a + (b - a) * t;
    const ease = t => (t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2);
    // exits are gone by 40% of the tween, entries start at 40%: old and new labels never overlap
    const fadeOut = e => Math.max(0, 1 - e * 2.5), fadeIn = e => clamp((e - 0.4) / 0.6, 0, 1);
    function nodeState(a, b, e) {
      if (a && b) return { y: lerp(a.y, b.y, e), h: lerp(a.h, b.h, e), cy: lerp(a.cy, b.cy, e), slotY: lerp(a.slotY, b.slotY, e),
        slotH: lerp(a.slotH, b.slotH, e), total: lerp(a.total, b.total, e), share: lerp(a.share, b.share, e), op: 1 };
      if (b) return { y: lerp(b.cy, b.y, e), h: lerp(0, b.h, e), cy: b.cy, slotY: b.slotY, slotH: b.slotH, total: b.total, share: b.share, op: fadeIn(e) };
      return { y: lerp(a.y, a.cy, e), h: lerp(a.h, 0, e), cy: a.cy, slotY: a.slotY, slotH: a.slotH, total: a.total, share: a.share, op: fadeOut(e) };
    }
    function linkState(a, b, e) {
      if (a && b) return { x0: lerp(a.x0, b.x0, e), y0: lerp(a.y0, b.y0, e), x1: lerp(a.x1, b.x1, e), y1: lerp(a.y1, b.y1, e), w: lerp(a.w, b.w, e), op: 1 };
      if (b) return { x0: b.x0, y0: b.y0, x1: b.x1, y1: b.y1, w: lerp(0, b.w, e), op: fadeIn(e) };
      return { x0: a.x0, y0: a.y0, x1: a.x1, y1: a.y1, w: lerp(a.w, 0, e), op: fadeOut(e) };
    }
    function frame(A, B, e) {
      const lineH = B.lineH;
      for (const n of B.nodes) placeNode(nodeDom.get(n.id), n, nodeState(A && A.nodeMap.get(n.id), n, e), lineH);
      if (A) for (const a of A.nodes) if (!B.nodeMap.has(a.id)) { const g = nodeDom.get(a.id); if (g) placeNode(g, a, nodeState(a, null, e), A.lineH); }
      for (const l of B.links) {
        const c = linkState(A && A.linkMap && A.linkMap.get(l.id), l, e), p = linkDom.get(l.id);
        p.setAttribute('d', band(c.x0, c.y0, c.x1, c.y1, Math.max(c.w, 0.6)));
        p.style.opacity = c.op >= 1 ? '' : String(r1(c.op * 100) / 100);
      }
      if (A && A.linkMap) for (const a of A.links) if (!B.linkMap.has(a.id)) {
        const p = linkDom.get(a.id);
        if (p) { const c = linkState(a, null, e); p.setAttribute('d', band(c.x0, c.y0, c.x1, c.y1, Math.max(c.w, 0.6))); p.style.opacity = String(r1(c.op * 100) / 100); }
      }
      const ca = A && A.center, cb = B.center;
      if (cb) {
        const y = ca ? lerp(ca.y, cb.y, e) : cb.y, hh = ca ? lerp(ca.h, cb.h, e) : cb.h;
        cBar.setAttribute('x', r1(cb.x)); cBar.setAttribute('width', cb.w); cBar.setAttribute('y', r1(y)); cBar.setAttribute('height', r1(hh));
        cBar.style.opacity = ca ? '' : String(e);
      } else if (ca) {
        cBar.setAttribute('height', r1(lerp(ca.h, 0, e))); cBar.setAttribute('y', r1(lerp(ca.y, ca.y + ca.h / 2, e)));
        cBar.style.opacity = String(1 - e);
      }
    }
    function finishFlow(B) {
      for (const [id, g] of nodeDom) if (!B.nodeMap.has(id)) { g.remove(); nodeDom.delete(id); }
      for (const [id, p] of linkDom) if (!B.linkMap || !B.linkMap.has(id)) { p.remove(); linkDom.delete(id); }
      if (!B.center) cBar.setAttribute('height', 0);
      flowSvg.setAttribute('height', B.H);
      flowSvg.setAttribute('viewBox', `0 0 ${B.W} ${B.H}`);
    }
    function paintFlow(L, ms) {
      if (anim) { cancelAnimationFrame(anim.raf); const T = anim.to; anim = null; frame(T, T, 1); finishFlow(T); }
      const prev = curL && curL.W === L.W ? curL : null;
      curL = L;
      flowSvg.setAttribute('width', L.W);
      const H = prev ? Math.max(prev.H, L.H) : L.H;
      flowSvg.setAttribute('height', H);
      flowSvg.setAttribute('viewBox', `0 0 ${L.W} ${H}`);
      if (!prev) { // fresh start or new width: rebuild the DOM
        for (const g of nodeDom.values()) g.remove();
        for (const p of linkDom.values()) p.remove();
        nodeDom.clear(); linkDom.clear();
      }
      // headers and notes, immediate
      gHead.textContent = ''; gMsg.textContent = '';
      headEls = L.head.map(x => { const t = svText(gHead, x.x, x.y, x.t, x.c, x.a); t.setAttribute('font-size', x.s); return t; });
      for (const x of L.notes) svText(gMsg, x.x, x.y, x.t, x.c, x.a).setAttribute('font-size', x.s);
      if (L.empty) {
        let msg = `No money in or out on record for ${M.center.name.length > 90 ? M.center.name.slice(0, 88).trimEnd() + '…' : M.center.name.replace(/[.\s]+$/, '')}.`;
        if (M.mode !== 'none') {
          const parts = [];
          if (st.range) parts.push(/^Through/.test(periodLabel(st.range)) ? periodLabel(st.range).replace(/^Through/, 'through') : 'in ' + periodLabel(st.range));
          if (filtered()) parts.push('for the types shown');
          msg = parts.length ? `No money recorded ${parts.join(' ')}.` : 'No money to show.';
        }
        const lines = wrap(msg, Math.min(L.W - 24, 640), `600 15px ${family()}`, 3), y0 = Math.max(44, L.H / 2 - (lines.length - 1) * 10);
        lines.forEach((t, i) => { const e = svText(gMsg, L.W / 2, y0 + i * 20, t, 'fv-msgt', 'middle'); e.setAttribute('font-size', 15); });
      }
      // nodes: create or rebind, then keep DOM order = reading order for Tab
      for (const n of L.nodes) { const g = nodeDom.get(n.id) || makeNode(n); bindNode(g, n); }
      if (prev) for (const a of prev.nodes) if (!L.nodeMap.has(a.id)) { const g = nodeDom.get(a.id); if (g) { g.removeAttribute('tabindex'); g.setAttribute('aria-hidden', 'true'); g.__n = null; } }
      const want = L.nodes.map(n => nodeDom.get(n.id));
      const have = Array.from(gNodes.children).filter(g => g.__n);
      if (want.some((g, i) => have[i] !== g)) {
        const focused = document.activeElement;
        want.forEach(g => gNodes.appendChild(g));
        if (focused && gNodes.contains(focused) && focused.focus) focused.focus({ preventScroll: true });
      }
      for (const l of L.links) {
        let p = linkDom.get(l.id);
        if (!p) { p = sv('path', { class: 'fv-link', 'aria-hidden': 'true' }, gLinks); linkDom.set(l.id, p); }
        p.__l = l;
        p.style.fill = colorOf(M, l.g);
      }
      if (prev && prev.linkMap) for (const a of prev.links) if (!L.linkMap.has(a.id)) { const p = linkDom.get(a.id); if (p) p.__l = null; }
      applyHighlight();
      if (!prev || ms <= 0) { frame(prev, L, 1); finishFlow(L); return; }
      const t0 = performance.now();
      const step = now => {
        const t = Math.min(1, (now - t0) / ms);
        frame(prev, L, ease(t));
        if (t < 1) anim.raf = requestAnimationFrame(step);
        else { anim = null; finishFlow(L); }
      };
      anim = { raf: requestAnimationFrame(step), to: L };
    }
    function applyHighlight() {
      const id = hoverId;
      flowSvg.classList.toggle('fv-hl', !!id);
      for (const p of linkDom.values()) {
        const l = p.__l;
        p.classList.toggle('fv-on', !!(id && l && (id === 'center' || l.id === id || l.node === id)));
      }
      for (const g of nodeDom.values()) {
        const n = g.__n;
        let on = false;
        if (id && n) on = id === 'center' || n.id === id || (curL && curL.linkMap && curL.linkMap.has(id) && curL.linkMap.get(id).node === n.id);
        g.classList.toggle('fv-on', on);
      }
    }
    function setHover(id) { if (hoverId !== id) { hoverId = id; applyHighlight(); } }

    function nodeTip(n, how) {
      tipClear();
      tipLine('fv-tt-h', n.others ? `${fmtInt(n.count)} smaller ${n.side === 'in' ? 'sources' : 'recipients'}` : n.name);
      const sub = [];
      if (!n.others && kindLabel(n.kind)) sub.push(kindLabel(n.kind));
      sub.push(`${pct(n.share)} of money ${n.side === 'in' ? 'in' : 'out'}`);
      if (n.n) sub.push(plural(n.n, 'record', 'records'));
      tipLine('fv-tt-s', sub.join(' · '));
      tipLine('fv-tt-v', money(n.total));
      for (const t of n.types) tipRow(colorOf(M, t.g), money(t.amount), t.label + (t.n && n.types.length > 1 ? ` · ${plural(t.n, 'record', 'records')}` : ''));
      if (n.others && n.top.length) tipLine('fv-tt-f', 'Largest: ' + n.top.slice(0, 4).map(x => `${x.name} (${short(x.total)})`).join(', ') + (n.count > 4 ? ', …' : ''));
      const verb = how === 'touch' ? 'Tap again' : how === 'key' ? 'Press Enter' : 'Click';
      if (n.others) tipLine('fv-tt-f', `${verb} to show 10 more names.`);
      else if (n.row != null && canOpen) tipLine('fv-tt-f', `${verb} to open this profile.`);
    }
    function linkTip(l) {
      tipClear();
      tipLine('fv-tt-h', `${l.from} → ${l.to}`);
      tipLine('fv-tt-s', l.label + (l.n ? ` · ${plural(l.n, 'record', 'records')}` : ''));
      tipLine('fv-tt-v', money(l.amount));
      tipRow(colorOf(M, l.g), groupLabel(l.g), '');
    }
    function centerTip() {
      tipClear();
      tipLine('fv-tt-h', M.center.name);
      const L = curL;
      if (kindLabel(M.center.kind)) tipLine('fv-tt-s', kindLabel(M.center.kind) + ' · ' + periodLabel(st.range));
      if (L) {
        if (L.totIn > 0) tipLine('fv-tt-e', `${money(L.totIn)} in from ${plural(L.nIn, 'source', 'sources')}`);
        if (L.totOut > 0) tipLine('fv-tt-e', `${money(L.totOut)} out to ${plural(L.nOut, 'recipient', 'recipients')}`);
      }
    }
    function activate(n) {
      if (!n) return;
      if (n.others) {
        st.extra[n.side] = Math.min((st.extra[n.side] || 0) + 10, 60);
        tipHide();
        drawFlow(450);
        announce(`Showing ${topN() + st.extra[n.side]} names on this side.`);
        return;
      }
      if (n.row != null && canOpen) opts.onOpen(n.row);
    }
    flowSvg.addEventListener('pointerdown', ev => { st.touch = ev.pointerType === 'touch'; });
    flowSvg.addEventListener('pointermove', ev => {
      if (ev.pointerType === 'touch') return;
      const t = ev.target.closest && ev.target.closest('.fv-node,.fv-link,.fv-center');
      const [x, y] = rootXY(ev);
      if (!t) { setHover(null); tipHide(); return; }
      if (t.classList.contains('fv-node')) {
        if (!t.__n) return;
        setHover(t.__n.id); nodeTip(t.__n, 'mouse'); tipShow(x, y);
      } else if (t.classList.contains('fv-link')) {
        if (!t.__l) return;
        setHover(t.__l.id); linkTip(t.__l); tipShow(x, y);
      } else { setHover('center'); centerTip(); tipShow(x, y); }
    });
    flowSvg.addEventListener('pointerleave', ev => { if (ev.pointerType !== 'touch') { setHover(null); if (!flowSvg.contains(document.activeElement)) tipHide(); } });
    flowSvg.addEventListener('click', ev => {
      const g = ev.target.closest && ev.target.closest('.fv-node');
      if (!g || !g.__n) {
        if (st.touch) { st.armed = null; setHover(null); tipHide(); }
        if (st.touch && ev.target.closest && ev.target.closest('.fv-center')) { setHover('center'); centerTip(); const [x, y] = rootXY(ev); tipShow(x, y); }
        return;
      }
      const n = g.__n;
      if (st.touch && st.armed !== n.id && (n.others || (n.row != null && canOpen))) {
        st.armed = n.id; setHover(n.id); nodeTip(n, 'touch');
        const r = rectXY(g); tipShow(n.side === 'in' ? r.l + 10 : r.l, r.b - 6);
        return;
      }
      st.armed = null;
      activate(n);
    });
    flowSvg.addEventListener('keydown', ev => {
      const g = ev.target.closest && ev.target.closest('.fv-node');
      if (!g || !g.__n || !curL) return;
      const n = g.__n, k = ev.key;
      if (k === 'Enter' || k === ' ') { ev.preventDefault(); activate(n); return; }
      if (k === 'Escape') { tipHide(); setHover(null); return; }
      let target = null;
      const col = curL.nodes.filter(x => x.side === n.side), i = col.findIndex(x => x.id === n.id);
      if (k === 'ArrowDown') target = col[i + 1];
      else if (k === 'ArrowUp') target = col[i - 1];
      else if (k === 'Home') target = col[0];
      else if (k === 'End') target = col[col.length - 1];
      else if (k === 'ArrowLeft' || k === 'ArrowRight') {
        const other = curL.nodes.filter(x => x.side !== n.side);
        if ((k === 'ArrowRight') === (n.side === 'in') && other.length) target = other.reduce((b, x) => (Math.abs(x.cy - n.cy) < Math.abs(b.cy - n.cy) ? x : b));
      } else return;
      ev.preventDefault();
      if (target) { const tg = nodeDom.get(target.id); if (tg) tg.focus(); }
    });
    flowSvg.addEventListener('focusin', ev => {
      const g = ev.target.closest && ev.target.closest('.fv-node');
      if (!g || !g.__n) return;
      const n = g.__n;
      setHover(n.id); nodeTip(n, 'key');
      const r = rectXY(g);
      if (n.side === 'in') tipShow(r.r - 4, r.t + 4); else tipShow(r.l + 4, r.t + 4, 'left');
    });
    flowSvg.addEventListener('focusout', () => { setTimeout(() => { if (!flowSvg.contains(document.activeElement)) { setHover(null); tipHide(); } }, 0); });

    // ---- timeline
    function autoGran(span) {
      if (!span) return 'year';
      const months = span.m1 - span.m0 + 1;
      return months <= 36 ? 'month' : months <= 120 ? 'quarter' : 'year';
    }
    function makeBins(span, gran) {
      if (!span) return null;
      const per = gran === 'month' ? 1 : gran === 'quarter' ? 3 : 12;
      const a = Math.floor(span.m0 / per) * per, b = Math.floor(span.m1 / per) * per;
      const bins = [];
      for (let m = a; m <= b; m += per) {
        const y = Math.floor(m / 12), mo = m % 12;
        bins.push({ m, y, mo, start: dkOfMi(m), end: dkOfMi(m + per),
          label: per === 12 ? String(y) : per === 3 ? `${MON[mo]} to ${MON[mo + 2]} ${y}` : `${MON[mo]} ${y}` });
      }
      return { per, a, bins };
    }
    function buildGranSelect() {
      const auto = autoGran(M.span);
      selGran.textContent = '';
      h('option', { value: 'auto' }, selGran, `Auto (${auto === 'month' ? 'months' : auto === 'quarter' ? 'quarters' : 'years'})`);
      [['month', 'Months'], ['quarter', 'Quarters'], ['year', 'Years']].forEach(([v, t]) => h('option', { value: v }, selGran, t));
      selGran.value = st.gran;
    }
    function drawTimeline() {
      if (destroyed) return;
      const W = contentWidth(tlFig);
      if (W < 120) return;
      tlSvg.textContent = '';
      const narrow = W < 560;
      const B = makeBins(M.span, st.gran === 'auto' ? autoGran(M.span) : st.gran);
      tlFig.hidden = false;
      if (!B) {
        TL = null;
        tlSvg.setAttribute('width', W); tlSvg.setAttribute('height', 40); tlSvg.setAttribute('viewBox', `0 0 ${W} 40`);
        svText(tlSvg, W / 2, 24, 'No dated records to plot.', 'fv-m fv-tm', 'middle');
        tlHint.textContent = ''; tlNote.textContent = '';
        tlSvg.setAttribute('aria-label', 'No dated records.');
        gGran.hidden = true;
        syncSelects();
        return;
      }
      gGran.hidden = false;
      const { per, a, bins } = B, nb = bins.length;
      const inA = new Float64Array(nb * NG), outA = new Float64Array(nb * NG), rec = new Float64Array(nb * 2);
      for (const it of M.items) {
        if (st.off.has(it.g)) continue;
        const b = ((it.mi - a) / per) | 0;
        if (b < 0 || b >= nb) continue;
        (it.dir === 'in' ? inA : outA)[b * NG + it.g] += it.amount;
        rec[b * 2 + (it.dir === 'in' ? 0 : 1)] += it.n;
      }
      const evc = new Int32Array(nb * 5);
      for (const e of M.events) { const b = ((e.mi - a) / per) | 0; if (b >= 0 && b < nb) evc[b * 5 + e.k]++; }
      const tin = new Float64Array(nb), tout = new Float64Array(nb);
      let maxIn = 0, maxOut = 0;
      for (let b = 0; b < nb; b++) {
        let si = 0, so = 0;
        for (let g = 0; g < NG; g++) { si += inA[b * NG + g]; so += outA[b * NG + g]; }
        tin[b] = si; tout[b] = so;
        if (si > maxIn) maxIn = si;
        if (so > maxOut) maxOut = so;
      }
      const lanes = [];
      M.evHas.forEach((has, k) => { if (has) lanes.push(k); });
      const left = narrow ? 46 : 58, right = 8, top = 10;
      const barsH = M.items.length ? (narrow ? 130 : 170) : 0;
      const laneH = 20, lanesTop = top + barsH + (lanes.length && barsH ? 14 : 0);
      const axisTop = lanesTop + lanes.length * laneH + 6;
      const axisH = per === 1 ? 32 : 20, H = axisTop + axisH;
      const plotW = Math.max(20, W - left - right), bw = plotW / nb;
      const barW = bw > 4 ? Math.min(24, bw - 2) : Math.max(0.8, bw - 0.4);
      const head = 1.06, span = (maxIn + maxOut) * head;
      const ky = barsH && span > 0 ? (barsH - 2) / span : 0;
      const zeroY = top + 1 + (span > 0 ? maxIn * head * ky : barsH / 2);
      tlSvg.setAttribute('width', W); tlSvg.setAttribute('height', H); tlSvg.setAttribute('viewBox', `0 0 ${W} ${H}`);

      const hov = sv('rect', { class: 'fv-hov fv-noexp', x: left, y: top - 4, width: r1(bw), height: axisTop - top + 2, visibility: 'hidden' }, tlSvg);
      const gGrid = sv('g', null, tlSvg);
      if (barsH) {
        const tk = (max, px) => ticks(max, Math.floor(px / 36));
        for (const v of tk(maxIn * head, maxIn * head * ky)) {
          const y = r1(zeroY - v * ky) + 0.5;
          sv('line', { class: 'fv-grid', x1: left, x2: W - right, y1: y, y2: y }, gGrid);
          svText(gGrid, left - 8, y + 4, short(v), 'fv-m fv-tk', 'end');
        }
        for (const v of tk(maxOut * head, maxOut * head * ky)) {
          const y = r1(zeroY + v * ky) + 0.5;
          sv('line', { class: 'fv-grid', x1: left, x2: W - right, y1: y, y2: y }, gGrid);
          svText(gGrid, left - 8, y + 4, short(v), 'fv-m fv-tk', 'end');
        }
        if (span > 0) {
          if (maxIn > 0) svText(gGrid, left - 8, zeroY - 5, 'In', 'fv-ht fv-tk', 'end');
          if (maxOut > 0) svText(gGrid, left - 8, zeroY + 14, 'Out', 'fv-ht fv-tk', 'end');
        } else svText(gGrid, left + plotW / 2, top + barsH / 2, 'No dated money for the types shown.', 'fv-m fv-tm', 'middle');
        sv('line', { class: 'fv-zero', x1: left, x2: W - right, y1: r1(zeroY) + 0.5, y2: r1(zeroY) + 0.5 }, gGrid);
      }
      if (lanes.length) {
        if (barsH) sv('line', { class: 'fv-grid', x1: left, x2: W - right, y1: lanesTop - 7.5, y2: lanesTop - 7.5 }, gGrid);
        lanes.forEach((k, li) => svText(gGrid, left - 8, lanesTop + li * laneH + laneH / 2 + 4, EVK_LANE[k], 'fv-m fv-tk', 'end'));
      }
      const gBins = sv('g', null, tlSvg), binEls = [];
      for (let b = 0; b < nb; b++) {
        const g = sv('g', { class: 'fv-bin' }, gBins);
        binEls.push(g);
        if (ky) {
          const x = left + b * bw + (bw - barW) / 2;
          stack(g, inA, b, x, barW, zeroY, ky, -1);
          stack(g, outA, b, x, barW, zeroY, ky, 1);
        }
        lanes.forEach((k, li) => {
          const c = evc[b * 5 + k];
          if (c) marker(g, k, left + (b + 0.5) * bw, lanesTop + li * laneH + laneH / 2, clamp(4 + 1.1 * Math.log10(c), 4, 7));
        });
      }
      // x axis
      const gAx = sv('g', null, tlSvg);
      const ty1 = axisTop + 13, ty2 = axisTop + 27;
      if (per === 12) {
        const stride = Math.max(1, Math.ceil(38 / bw));
        bins.forEach((bin, b) => { if (bin.y % stride === 0 || nb === 1) svText(gAx, left + (b + 0.5) * bw, ty1, String(bin.y), 'fv-m fv-tk', 'middle'); });
      } else {
        const perYear = 12 / per, yStride = Math.max(1, Math.ceil(40 / (bw * perYear)));
        bins.forEach((bin, b) => {
          if (bin.mo === 0 || b === 0) {
            const x = r1(left + b * bw) + 0.5;
            sv('line', { class: 'fv-grid', x1: x, x2: x, y1: axisTop - 2, y2: axisTop + (per === 1 ? 30 : 16) }, gAx);
            const room = (bin.mo === 0 ? perYear : perYear - bin.mo / per) * bw;
            if ((bin.y % yStride === 0 && (bin.mo === 0 || room > 34)) || (b === 0 && room > 34)) svText(gAx, x + 4, per === 1 ? ty2 : ty1, String(bin.y), 'fv-m fv-tk', 'start');
          }
          if (per === 1) {
            const every = bw >= 26 ? 1 : bw * 3 >= 26 ? 3 : bw * 6 >= 26 ? 6 : 0;
            if (every && bin.mo % every === 0) svText(gAx, left + (b + 0.5) * bw, ty1, MON[bin.mo], 'fv-m fv-tk', 'middle');
          }
        });
      }
      const gSel = sv('g', { visibility: 'hidden' }, tlSvg);
      const selR = sv('rect', { class: 'fv-selr', y: top - 4, height: axisTop - top + 2, rx: 3 }, gSel);
      const gripL = sv('rect', { class: 'fv-grip', width: 5, height: 18, rx: 2.5 }, gSel);
      const gripR = sv('rect', { class: 'fv-grip', width: 5, height: 18, rx: 2.5 }, gSel);
      sv('rect', { class: 'fv-ov fv-noexp', x: left - 6, y: 0, width: plotW + 12, height: axisTop }, tlSvg);
      TL = { W, H, nb, bins, per, a, left, right, top, bw, barsH, zeroY, ky, lanes, lanesTop, laneH, axisTop,
        inA, outA, rec, evc, tin, tout, binEls, hov, gSel, selR, gripL, gripR, plotW };

      // words around the chart
      tlHint.textContent = (barsH && maxIn > 0 && maxOut > 0 ? 'Bars above the line are money in; below, money out. ' : '') +
        (nb > 1 ? (barsH ? 'Drag across the chart to pick dates, or click one bar.' : 'Hover a marker for details; drag to pick dates.') : '');
      const datedTot = M.items.reduce((s, it) => s + (st.off.has(it.g) ? 0 : it.amount), 0);
      let allTot = 0;
      if (!M.flowsFromItems) for (const dir of DIRS) for (const f of M.flows[dir]) if (!st.off.has(f.g)) allTot += f.amount;
      const notes = [];
      if (!M.items.length && M.events.length) notes.push('No dated money records; the markers show other dated events.');
      else if (allTot > 0 && datedTot < allTot * 0.99) notes.push(`The bars count records with a date: ${short(datedTot)} of the ${short(allTot)} total.`);
      if (lanes.length) notes.push(`Markers${barsH ? ' below the bars' : ''} count ` + lanes.map(k => EVK_NOUN[k][1]).join(', ') + ' in each period; bigger means more.');
      tlNote.textContent = notes.join(' ');
      const sumIn = tin.reduce((s, v) => s + v, 0), sumOut = tout.reduce((s, v) => s + v, 0);
      tlSvg.setAttribute('aria-label', `Money over time, ${bins[0].label} to ${bins[nb - 1].label}, by ${per === 12 ? 'year' : per === 3 ? 'quarter' : 'month'}: ` +
        `${short(sumIn)} in, ${short(sumOut)} out. Left and right arrows move between periods, Enter picks one, Shift with arrows picks a range, Escape shows all dates.`);
      updateSelection();
      syncSelects();
    }
    function stack(parent, arr, b, x, w, zeroY, ky, dir) {
      const segs = [];
      let tot = 0;
      for (const g of M.present) { const v = arr[b * NG + g]; if (v > 0) { segs.push([g, v * ky]); tot += v * ky; } }
      if (!segs.length) return;
      if (tot < 1) { segs.forEach(s => { s[1] /= tot; }); }
      let y0 = zeroY;
      segs.forEach(([g, hp], i) => {
        const last = i === segs.length - 1, hh = !last && hp > GAP + 1 ? hp - GAP : hp;
        const y = dir < 0 ? y0 - hp + (hp - hh) : y0;
        const p = sv('path', { d: barPath(x, y, w, hh, last ? 4 : 0, dir < 0 ? 'top' : 'bottom') }, parent);
        p.style.fill = colorOf(M, g);
        y0 = dir < 0 ? y0 - hp : y0 + hp;
      });
    }
    function selBins() {
      if (!st.range || !TL) return null;
      const m0 = miOfDk(st.range.from), m1 = lastMiOf(st.range.to);
      const i0 = Math.floor((m0 - TL.a) / TL.per), i1 = Math.floor((m1 - TL.a) / TL.per);
      if (i1 < 0 || i0 > TL.nb - 1 || i1 < i0) return [-1, -1];
      return [clamp(i0, 0, TL.nb - 1), clamp(i1, 0, TL.nb - 1)];
    }
    function updateSelection() {
      if (!TL) return;
      const sb = selBins();
      TL.binEls.forEach((g, b) => g.classList.toggle('fv-dim', !!sb && (b < sb[0] || b > sb[1])));
      if (!sb || sb[0] < 0) { TL.gSel.setAttribute('visibility', 'hidden'); return; }
      const x0 = TL.left + sb[0] * TL.bw, x1 = TL.left + (sb[1] + 1) * TL.bw, ym = (TL.top + TL.axisTop) / 2 - 9;
      TL.selR.setAttribute('x', r1(x0)); TL.selR.setAttribute('width', r1(Math.max(2, x1 - x0)));
      TL.gripL.setAttribute('x', r1(x0 - 2.5)); TL.gripL.setAttribute('y', r1(ym));
      TL.gripR.setAttribute('x', r1(x1 - 2.5)); TL.gripR.setAttribute('y', r1(ym));
      TL.gSel.setAttribute('visibility', 'visible');
    }
    function syncSelects() {
      const bins = TL ? TL.bins : [];
      if (selFrom.__bins !== bins) {
        selFrom.textContent = ''; selTo.textContent = '';
        bins.forEach((bin, i) => { h('option', { value: String(i) }, selFrom, bin.label); h('option', { value: String(i) }, selTo, bin.label); });
        selFrom.__bins = bins;
      }
      const sb = selBins();
      if (bins.length) {
        selFrom.value = String(sb && sb[0] >= 0 ? sb[0] : 0);
        selTo.value = String(sb && sb[1] >= 0 ? sb[1] : bins.length - 1);
      }
      selFrom.disabled = selTo.disabled = !bins.length;
      bAll.disabled = !st.range;
      const years = playYears();
      bPlay.disabled = years.length < 2 && !st.playing;
      selMode.disabled = selSpeed.disabled = bPlay.disabled;
    }
    function binTip(b) {
      const bin = TL.bins[b];
      tipClear();
      tipLine('fv-tt-h', bin.label);
      if (M.items.length) {
        for (const [dir, arr, tot] of [['in', TL.inA, TL.tin[b]], ['out', TL.outA, TL.tout[b]]]) {
          if (M.mode !== 'both' && M.mode !== dir) continue;
          const r = tipLine('fv-tt-k', '');
          h('span', null, r, dir === 'in' ? 'Money in ' : 'Money out ');
          h('span', null, r, money(tot));
          for (const g of M.present) { const v = arr[b * NG + g]; if (v > 0) tipRow(colorOf(M, g), short(v), groupLabel(g)); }
        }
        const n = TL.rec[b * 2] + TL.rec[b * 2 + 1];
        if (n) tipLine('fv-tt-s', plural(n, 'dated record', 'dated records'));
      }
      const ev = TL.lanes.map(k => [k, TL.evc[b * 5 + k]]).filter(x => x[1]);
      if (ev.length) tipLine('fv-tt-e', ev.map(([k, c]) => `${fmtInt(c)} ${EVK_NOUN[k][c === 1 ? 0 : 1]}`).join(' · '));
      tipLine('fv-tt-f', TL.nb > 1 ? 'Click to show this period in the flow above. Drag to pick a range.' : '');
    }
    function laneTip(b, k) {
      const bin = TL.bins[b], c = TL.evc[b * 5 + k];
      tipClear();
      tipLine('fv-tt-h', `${EVK_LANE[k]} · ${bin.label}`);
      if (!c) { tipLine('fv-tt-s', `No ${EVK_NOUN[k][1]} in this period.`); return; }
      tipLine('fv-tt-s', plural(c, EVK_NOUN[k][0], EVK_NOUN[k][1]));
      const lo = lowerBound(M.edk, bin.start), hi = lowerBound(M.edk, bin.end);
      let shown = 0;
      for (let i = lo; i < hi && shown < 6; i++) {
        const e = M.events[i];
        if (e.k !== k) continue;
        const r = tipLine('fv-tt-e', '');
        h('span', null, r, fmtDay(e.dk) + '  ');
        r.appendChild(document.createTextNode(e.label.length > 120 ? e.label.slice(0, 118) + '…' : e.label));
        shown++;
      }
      if (c > shown) tipLine('fv-tt-f', `and ${fmtInt(c - shown)} more`);
    }
    function binAt(ev) {
      const r = tlSvg.getBoundingClientRect();
      const x = ev.clientX - r.left, y = ev.clientY - r.top;
      return [clamp(Math.floor((x - TL.left) / TL.bw), 0, TL.nb - 1), y];
    }
    function showBin(b, y, px, py) {
      TL.hov.setAttribute('x', r1(TL.left + b * TL.bw)); TL.hov.setAttribute('visibility', 'visible');
      let lane = -1;
      if (TL.lanes.length && y >= TL.lanesTop - 4 && y < TL.axisTop) lane = clamp(Math.floor((y - TL.lanesTop) / TL.laneH), 0, TL.lanes.length - 1);
      if (lane >= 0) laneTip(b, TL.lanes[lane]); else binTip(b);
      tipShow(px, py);
    }
    function hideHover() { if (TL) TL.hov.setAttribute('visibility', 'hidden'); tipHide(); }
    function setRangeBins(i0, i1, o) {
      if (!TL) return;
      i0 = clamp(i0, 0, TL.nb - 1); i1 = clamp(i1, i0, TL.nb - 1);
      applyRange({ from: TL.bins[i0].start, to: TL.bins[i1].end }, o);
    }
    function clickBin(b) {
      const sb = selBins();
      if (sb && sb[0] === b && sb[1] === b) applyRange(null);
      else setRangeBins(b, b);
    }
    let drag = null;
    tlSvg.addEventListener('pointerdown', ev => {
      if (!TL || !ev.target.classList.contains('fv-ov') || ev.button !== 0) return;
      const [b] = binAt(ev);
      drag = { b0: b, x0: ev.clientX, moved: false, id: ev.pointerId, anchor: null, type: ev.pointerType };
      const sb = selBins();
      if (sb && sb[0] >= 0) {
        const r = tlSvg.getBoundingClientRect(), x = ev.clientX - r.left;
        const xl = TL.left + sb[0] * TL.bw, xr = TL.left + (sb[1] + 1) * TL.bw;
        if (Math.abs(x - xl) <= 8) drag.anchor = sb[1]; else if (Math.abs(x - xr) <= 8) drag.anchor = sb[0];
      }
      try { ev.target.setPointerCapture(ev.pointerId); } catch (e) { /* ignore */ }
    });
    tlSvg.addEventListener('pointermove', ev => {
      if (!TL) return;
      if (drag && drag.id === ev.pointerId) {
        if (!drag.moved && Math.abs(ev.clientX - drag.x0) < 5) return;
        drag.moved = true;
        const [b] = binAt(ev), anchor = drag.anchor != null ? drag.anchor : drag.b0;
        tipHide(); TL.hov.setAttribute('visibility', 'hidden');
        setRangeBins(Math.min(anchor, b), Math.max(anchor, b), { live: true });
        return;
      }
      if (ev.pointerType === 'touch' || !ev.target.classList.contains('fv-ov')) return;
      const [b, y] = binAt(ev), [px, py] = rootXY(ev);
      showBin(b, y, px, py);
    });
    const endDrag = ev => {
      if (!drag || drag.id !== ev.pointerId) return;
      const d = drag;
      drag = null;
      if (ev.type === 'pointercancel') { if (d.moved) applyRange(st.range); return; }
      if (d.moved) { applyRange(st.range); return; }
      clickBin(d.b0);
      if (d.type === 'touch' && TL) { const [px, py] = rootXY(ev); showBin(d.b0, binAt(ev)[1], px, py); }
    };
    tlSvg.addEventListener('pointerup', endDrag);
    tlSvg.addEventListener('pointercancel', endDrag);
    tlSvg.addEventListener('pointerleave', ev => { if (!drag && ev.pointerType !== 'touch') hideHover(); });
    function cursorShow() {
      if (!TL) return;
      const b = st.cursor;
      TL.hov.setAttribute('x', r1(TL.left + b * TL.bw)); TL.hov.setAttribute('visibility', 'visible');
      binTip(b);
      const r = rectXY(tlSvg), x = r.l + TL.left + (b + 0.5) * TL.bw;
      tipShow(x, r.t + TL.top + 10);
      const bin = TL.bins[b];
      announce(`${bin.label}: ${short(TL.tin[b])} in, ${short(TL.tout[b])} out.`);
    }
    tlSvg.addEventListener('keydown', ev => {
      if (!TL || !TL.nb) return;
      const k = ev.key, sb = selBins();
      const c = st.cursor >= 0 ? st.cursor : sb && sb[0] >= 0 ? sb[0] : TL.nb - 1;
      if (k === 'ArrowRight' || k === 'ArrowLeft' || k === 'Home' || k === 'End') {
        ev.preventDefault();
        const nc = k === 'Home' ? 0 : k === 'End' ? TL.nb - 1 : clamp(c + (k === 'ArrowRight' ? 1 : -1), 0, TL.nb - 1);
        if (ev.shiftKey) { if (st.anchor < 0) st.anchor = c; setRangeBins(Math.min(st.anchor, nc), Math.max(st.anchor, nc)); }
        else st.anchor = -1;
        st.cursor = nc; cursorShow();
      } else if (k === 'Enter' || k === ' ') {
        ev.preventDefault(); st.cursor = c; st.anchor = -1; clickBin(c); cursorShow();
      } else if (k === 'Escape') {
        st.anchor = -1; if (st.range) applyRange(null); hideHover();
      }
    });
    tlSvg.addEventListener('focus', () => {
      if (!TL) return;
      if (st.cursor < 0 || st.cursor >= TL.nb) { const sb = selBins(); st.cursor = sb && sb[0] >= 0 ? sb[0] : TL.nb - 1; }
      if (tlSvg.matches(':focus-visible')) cursorShow();
    });
    tlSvg.addEventListener('blur', () => { st.anchor = -1; hideHover(); });

    // ---- dates
    function applyRange(r, o) {
      o = o || {};
      if (!o.fromPlay) { stopPlay(true); st.kFixed = null; st.playPos = null; }
      st.range = r || null;
      tPeriod.textContent = periodLabel(st.range);
      updateSelection();
      if (o.live) {
        if (!liveRaf) liveRaf = requestAnimationFrame(() => { liveRaf = 0; drawFlow(0); });
        return;
      }
      if (liveRaf) { cancelAnimationFrame(liveRaf); liveRaf = 0; }
      syncSelects();
      const L = drawFlow(o.anim != null ? o.anim : 450);
      if (st.table) drawTable();
      if (typeof opts.onRange === 'function') {
        try { opts.onRange(st.range ? { from: isoOfDk(st.range.from), to: isoOfDk(st.range.to) } : null); } catch (e) { /* the page's problem */ }
      }
      if (L) announce(L.empty ? `${periodLabel(st.range)}: no money to show.` : `${periodLabel(st.range)}: ${short(L.totIn)} in, ${short(L.totOut)} out.`);
    }
    selFrom.addEventListener('change', () => {
      if (!TL) return;
      const i0 = +selFrom.value, sb = selBins();
      const i1 = Math.max(i0, sb && sb[1] >= 0 ? sb[1] : TL.nb - 1);
      if (i0 === 0 && i1 === TL.nb - 1 && !st.range) return;
      setRangeBins(i0, i1);
    });
    selTo.addEventListener('change', () => {
      if (!TL) return;
      const i1 = +selTo.value, sb = selBins();
      const i0 = Math.min(i1, sb && sb[0] >= 0 ? sb[0] : 0);
      setRangeBins(i0, i1);
    });
    bAll.addEventListener('click', () => applyRange(null));
    selGran.addEventListener('change', () => { st.gran = selGran.value; st.cursor = -1; drawTimeline(); });
    selTop.addEventListener('change', () => { st.topN = +selTop.value; st.extra = { in: 0, out: 0 }; drawFlow(450); });

    // ---- play
    function playYears() {
      const sp = M.moneySpan;
      if (!sp) return [];
      const out = [];
      for (let y = Math.floor(sp.m0 / 12); y <= Math.floor(sp.m1 / 12); y++) out.push(y);
      return out;
    }
    function stepRange(y, ys) {
      return st.playMode === 'running' ? { from: ys[0] * 10000 + 101, to: (y + 1) * 10000 + 101, label: `Through ${y}` }
        : { from: y * 10000 + 101, to: (y + 1) * 10000 + 101 };
    }
    function updatePlayBtn() {
      bPlay.textContent = st.playing ? '❚❚ Pause' : '▶ Play years';
      bPlay.setAttribute('aria-label', st.playing ? 'Pause' : 'Play the money year by year');
    }
    function startPlay() {
      const ys = playYears();
      if (ys.length < 2 || destroyed) return;
      tipHide();
      let i = st.playPos != null && st.playPos < ys.length ? st.playPos : 0;
      st.playMode = selMode.value;
      // one scale for the whole animation, so bands grow and shrink honestly from year to year
      const W = contentWidth(flowFig);
      let kMin = Infinity;
      if (W >= 120) for (const y of ys) {
        const r = stepRange(y, ys);
        const L = layoutFlow(flowSides(M, st, r), flowCfg(W, r, null));
        if (!L.empty && L.k > 0) kMin = Math.min(kMin, L.k);
      }
      st.kFixed = isFinite(kMin) ? kMin : null;
      st.playing = true;
      updatePlayBtn();
      const hold = [1000, 1700, 2700][+selSpeed.value] || 1700;
      const tween = Math.round(Math.min(800, hold * 0.45));
      const tick = () => {
        if (!st.playing || destroyed) return;
        applyRange(stepRange(ys[i], ys), { anim: tween, fromPlay: true });
        st.playPos = ++i;
        if (i >= ys.length) playTimer = setTimeout(() => { st.playPos = null; stopPlay(false); }, hold);
        else playTimer = setTimeout(tick, hold);
      };
      tick();
    }
    function stopPlay(byUser) {
      clearTimeout(playTimer); playTimer = 0;
      if (!st.playing) return;
      st.playing = false;
      if (!byUser) st.playPos = null;
      updatePlayBtn();
      syncSelects();
    }
    bPlay.addEventListener('click', () => { if (st.playing) stopPlay(true); else startPlay(); });
    selMode.addEventListener('change', () => { st.playMode = selMode.value; if (st.playing) { stopPlay(true); st.playPos = null; startPlay(); } else st.playPos = null; });
    selSpeed.addEventListener('change', () => { if (st.playing) { stopPlay(true); startPlay(); } });

    // ---- table view
    function drawTable() {
      tableBox.textContent = '';
      const sides = flowSides(M, st, st.range);
      const per = periodLabel(st.range).toLowerCase().replace(/^all dates$/, 'all dates');
      let any = false;
      for (const dir of DIRS) {
        const list = sides[dir];
        if (!list.length) continue;
        any = true;
        h('h4', null, tableBox, `${dir === 'in' ? 'Money in' : 'Money out'}: ${money(sides[dir + 'Total'])} ${dir === 'in' ? 'from' : 'to'} ${plural(list.length, dir === 'in' ? 'source' : 'recipient', dir === 'in' ? 'sources' : 'recipients')} (${per})`);
        const wrapEl = h('div', { class: 'fv-tw' }, tableBox);
        const t = h('table', null, wrapEl);
        const tr = h('tr', null, h('thead', null, t));
        ['Name', 'Type of money', 'Amount', 'Share', 'Records'].forEach((x, i) => h('th', { class: i > 1 ? 'fv-n' : null, scope: 'col' }, tr, x));
        const tb = h('tbody', null, t), tot = sides[dir + 'Total'];
        for (const cp of list.slice(0, 200)) {
          const r = h('tr', null, tb);
          const td = h('td', null, r);
          if (cp.row != null && canOpen) { const b = h('button', { type: 'button', class: 'fv-lnk' }, td, cp.name); b.addEventListener('click', () => opts.onOpen(cp.row)); }
          else td.textContent = cp.name;
          if (kindLabel(cp.kind)) h('span', { class: 'fv-k' }, td, kindLabel(cp.kind));
          h('td', null, r, cp.types.map(x => x.label).join(', '));
          h('td', { class: 'fv-n' }, r, money(cp.total));
          h('td', { class: 'fv-n' }, r, pct(tot ? cp.total / tot : 0, true));
          h('td', { class: 'fv-n' }, r, cp.n ? fmtInt(cp.n) : '');
        }
        if (list.length > 200) h('p', { class: 'fv-note' }, tableBox, `And ${fmtInt(list.length - 200)} more, ${money(list.slice(200).reduce((s, x) => s + x.total, 0))} in all.`);
      }
      if (TL) {
        any = true;
        h('h4', null, tableBox, `Over time, by ${TL.per === 12 ? 'year' : TL.per === 3 ? 'quarter' : 'month'}`);
        const wrapEl = h('div', { class: 'fv-tw' }, tableBox);
        const t = h('table', null, wrapEl);
        const tr = h('tr', null, h('thead', null, t));
        const cols = ['Period', 'Money in', 'Money out', 'Records'].concat(TL.lanes.map(k => EVK_LANE[k]));
        cols.forEach((x, i) => h('th', { class: i ? 'fv-n' : null, scope: 'col' }, tr, x));
        const tb = h('tbody', null, t);
        TL.bins.forEach((bin, b) => {
          const n = TL.rec[b * 2] + TL.rec[b * 2 + 1], evs = TL.lanes.map(k => TL.evc[b * 5 + k]);
          if (!TL.tin[b] && !TL.tout[b] && !evs.some(Boolean)) return;
          const r = h('tr', null, tb);
          h('td', null, r, bin.label);
          h('td', { class: 'fv-n' }, r, TL.tin[b] ? money(TL.tin[b]) : '');
          h('td', { class: 'fv-n' }, r, TL.tout[b] ? money(TL.tout[b]) : '');
          h('td', { class: 'fv-n' }, r, n ? fmtInt(n) : '');
          evs.forEach(c => h('td', { class: 'fv-n' }, r, c ? fmtInt(c) : ''));
        });
      }
      if (!any) h('p', { class: 'fv-note' }, tableBox, 'Nothing to list.');
    }
    bTable.addEventListener('click', () => {
      st.table = !st.table;
      bTable.setAttribute('aria-pressed', String(st.table));
      tableBox.hidden = !st.table;
      if (st.table) drawTable(); else tableBox.textContent = '';
    });

    // ---- PNG download: the two SVGs, with resolved colours, under a title and legend, drawn onto a canvas
    const EXPORT_PROPS = ['fill', 'fill-opacity', 'stroke', 'stroke-width', 'stroke-opacity', 'opacity', 'font-family', 'font-size',
      'font-weight', 'font-variant-numeric', 'text-anchor', 'visibility', 'display', 'shape-rendering'];
    function cloneStyled(svg, x, y) {
      const c = svg.cloneNode(true);
      const a = [svg].concat(Array.from(svg.querySelectorAll('*'))), b = [c].concat(Array.from(c.querySelectorAll('*')));
      const drop = [];
      for (let i = 0; i < a.length; i++) {
        const e = b[i];
        if (a[i].classList && a[i].classList.contains('fv-noexp')) { drop.push(e); continue; }
        const cs = getComputedStyle(a[i]);
        let s = '';
        for (const p of EXPORT_PROPS) { const v = cs.getPropertyValue(p); if (v) s += `${p}:${v};`; }
        e.setAttribute('style', s);
        ['class', 'tabindex', 'role', 'aria-label', 'aria-hidden', 'data-id'].forEach(k => e.removeAttribute(k));
      }
      drop.forEach(e => e.remove());
      c.setAttribute('x', x); c.setAttribute('y', y);
      c.style.overflow = 'visible';
      return c;
    }
    function exportSvg() {
      const P = 24, fam = family();
      const fw = +flowSvg.getAttribute('width') || 0, fh = +flowSvg.getAttribute('height') || 0;
      const tw = TL ? +tlSvg.getAttribute('width') : 0, th = TL ? +tlSvg.getAttribute('height') : 0;
      const W = Math.max(fw, tw, 320) + 2 * P;
      const ink = resolve('--fv-ink'), mute = resolve('--fv-mute'), surf = resolve('--fv-surface');
      const out = document.createElementNS(NS, 'svg');
      const bg = sv('rect', { x: 0, y: 0, width: W, fill: surf }, out);
      const txt = (x, y, s, size, weight, fill) => {
        const t = sv('text', { x, y, fill, 'font-family': fam, 'font-size': size, 'font-weight': weight }, out);
        t.textContent = s;
        return t;
      };
      let y = P;
      const title = `${tTitle.hidden ? 'Money flow' : tTitle.textContent}: ${M.center.name}`;
      for (const line of wrap(title, W - 2 * P, `800 22px ${fam}`, 2)) { y += 26; txt(P, y, line, 22, 800, ink); }
      const hiddenTypes = M.present.filter(g => st.off.has(g)).map(groupLabel);
      y += 22;
      txt(P, y, periodLabel(st.range) + (hiddenTypes.length ? ` · Not shown: ${hiddenTypes.join(', ')}` : ''), 15, 400, mute);
      const shownGroups = M.present.filter(g => !st.off.has(g));
      if (shownGroups.length) {
        y += 12;
        let x = P;
        for (const g of shownGroups) {
          const label = groupLabel(g), wv = 18 + textW(label, `13px ${fam}`) + 18;
          if (x + wv > W - P && x > P) { x = P; y += 22; }
          sv('rect', { x, y: y + 2, width: 12, height: 12, rx: 3, fill: resolve(`--fv-c${M.slot[g] || 0}`) }, out);
          txt(x + 18, y + 13, label, 13, 400, ink);
          x += wv;
        }
        y += 18;
      }
      y += 16;
      const fc = cloneStyled(flowSvg, P, y);
      let y0 = Infinity, y1 = -Infinity;
      for (const g of [gLinks, gNodes, gCenter, gMsg]) {
        let bb = null;
        try { bb = g.getBBox(); } catch (e) { bb = null; }
        if (bb && (bb.width > 0 || bb.height > 0)) { y0 = Math.min(y0, bb.y); y1 = Math.max(y1, bb.y + bb.height); }
      }
      let fh2 = fh;
      if (isFinite(y0)) {
        const shift = Math.max(0, y0 - 54);
        if (shift > 0) Array.from(fc.children).slice(1).forEach(c => c.setAttribute('transform', `translate(0,${-r1(shift)})`));
        fh2 = Math.min(fh, Math.ceil(y1 - shift + 10));
        fc.setAttribute('height', fh2); fc.setAttribute('viewBox', `0 0 ${fw} ${fh2}`);
      }
      out.appendChild(fc);
      y += fh2;
      if (TL && th) {
        y += 30;
        txt(P, y, 'Money over time', 15, 700, ink);
        y += 10;
        out.appendChild(cloneStyled(tlSvg, P, y));
        y += th;
      }
      if (opts.credit) { y += 26; txt(P, y, String(opts.credit), 12, 400, mute); }
      y += P;
      bg.setAttribute('height', y);
      out.setAttribute('width', W); out.setAttribute('height', y); out.setAttribute('viewBox', `0 0 ${W} ${y}`);
      return { svg: out, W, H: y };
    }
    function download() {
      const { svg, W, H } = exportSvg();
      const xml = new XMLSerializer().serializeToString(svg);
      const url = URL.createObjectURL(new Blob([xml], { type: 'image/svg+xml;charset=utf-8' }));
      const img = new Image();
      return new Promise((resolveP, reject) => {
        img.onload = () => {
          try {
            const scale = Math.max(2, Math.min(3, window.devicePixelRatio || 1));
            const cv = document.createElement('canvas');
            cv.width = Math.round(W * scale); cv.height = Math.round(H * scale);
            const ctx = cv.getContext('2d');
            ctx.scale(scale, scale);
            ctx.drawImage(img, 0, 0, W, H);
            URL.revokeObjectURL(url);
            cv.toBlob(blob => {
              if (!blob) { reject(new Error('PNG failed')); return; }
              const a = document.createElement('a');
              const slug = s => String(s).toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '').slice(0, 60);
              a.download = `money-flow-${slug(M.center.name) || 'profile'}${st.range ? '-' + slug(periodLabel(st.range)) : ''}.png`;
              a.href = URL.createObjectURL(blob);
              document.body.appendChild(a);
              a.click();
              a.remove();
              setTimeout(() => URL.revokeObjectURL(a.href), 5000);
              announce('Downloaded the chart as a PNG.');
              resolveP(blob);
            }, 'image/png');
          } catch (e) { reject(e); }
        };
        img.onerror = () => { URL.revokeObjectURL(url); reject(new Error('Could not draw the chart')); };
        img.src = url;
      });
    }
    bPng.addEventListener('click', () => {
      bPng.disabled = true;
      download().catch(() => announce('Sorry, the PNG could not be made.')).then(() => { bPng.disabled = false; });
    });

    // ---- (re)draw everything
    function setup() {
      root.setAttribute('aria-label', `Money flow for ${M.center.name}`);
      st.off.clear(); st.range = null; st.extra = { in: 0, out: 0 }; st.kFixed = null; st.playPos = null; st.cursor = -1; st.anchor = -1;
      tPeriod.textContent = 'All dates';
      gPlay.hidden = gTop.hidden = M.mode === 'none';
      selTop.value = String(topN());
      if (!selTop.value) { h('option', { value: String(topN()) }, selTop, String(topN())); selTop.value = String(topN()); }
      curL = null;
      buildChips(); buildGranSelect(); drawTimeline(); drawFlow(0);
      if (st.table) drawTable();
    }
    function redraw() {
      raf = 0;
      if (destroyed) return;
      const w = root.clientWidth;
      if (w === lastW) return;
      const first = lastW <= 0;
      lastW = w;
      if (!st.topN) selTop.value = String(topN());
      chipFades(); drawTimeline(); drawFlow(0);
      if (first && st.table) drawTable();
    }
    let ro = null;
    if (window.ResizeObserver) { ro = new ResizeObserver(() => { if (!raf) raf = requestAnimationFrame(redraw); }); ro.observe(root); }
    const onWinResize = () => { if (!raf) raf = requestAnimationFrame(redraw); };
    if (!ro) window.addEventListener('resize', onWinResize);
    setup();
    lastW = root.clientWidth;
    if (document.fonts && document.fonts.status !== 'loaded') document.fonts.ready.then(() => { if (!destroyed) { lastW = -1; redraw(); } });

    const api = {
      el: root,
      update(d) { stopPlay(false); M = buildModel(d); setup(); },
      setRange(from, to) {
        const a = parseDate(from), b = parseDate(to);
        if (!a || !b || b.dk <= a.dk) { applyRange(null); return; }
        applyRange({ from: a.dk, to: b.dk });
      },
      clearRange() { applyRange(null); },
      play() { if (!st.playing) startPlay(); },
      pause() { stopPlay(true); },
      download,
      destroy() {
        if (destroyed) return;
        destroyed = true;
        stopPlay(false);
        clearTimeout(annT);
        if (anim) cancelAnimationFrame(anim.raf);
        if (raf) cancelAnimationFrame(raf);
        if (liveRaf) cancelAnimationFrame(liveRaf);
        if (ro) ro.disconnect(); else window.removeEventListener('resize', onWinResize);
        root.remove();
        if (el.__fv === api) delete el.__fv;
      },
      get state() { return { range: st.range ? { from: isoOfDk(st.range.from), to: isoOfDk(st.range.to) } : null, playing: st.playing, hidden: M.present.filter(g => st.off.has(g)).map(groupLabel) }; }
    };
    return api;
  }

  function render(el, data, opts) {
    if (typeof el === 'string') el = document.querySelector(el);
    if (!el) throw new Error('FlowView.render: no element');
    if (el.__fv && el.__fv.destroy) el.__fv.destroy();
    injectCSS();
    const api = createView(el, data, opts || {});
    el.__fv = api;
    return api;
  }

  window.FlowView = { render, version: '1.0', groups: GROUPS.map(g => ({ id: g[0], label: g[1], types: g[2].slice() })) };
})();
