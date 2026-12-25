/* names.js: the explorer's 1.9 million names, loaded a piece at a time, and the search over them.
 *
 * Used by index.html (the explorer) and leads.html. The export (influence/name_chunks.py) writes
 *   names/h0  the first HEAD rows (the biggest names by money moved and ties): kind, name, city
 *   names/h1  every later candidate, committee, firm, official, bill, measure and government body,
 *             each line led by its distance in rows from the line before
 *   names/aka other spellings a group filed under (manifest.nm.a = 1); a hit gives its row, with g.aka set
 *   names/cNN all rows after the head, in row ranges
 * and lists them in manifest.nm = {h: HEAD, c: [[start, end], ...], k: {kind: count}}.
 *
 *   const nb = NameBook({n: M.n, nm: M.nm, load: path => Promise<text>, onProgress})
 *   await nb.head()        // search works on the head from here on
 *   nb.rest()              // starts loading the chunks; nb.all() resolves when every row is in
 *   await nb.need(rows)    // the chunks holding these rows are in
 *   nb.find('scott wiener', {kind: '', limit: 12}) -> {groups: [{r, n, rows, s}], total, more, partial}
 * nb.K, nb.NM, nb.CT are the kind codes, names and cities by row (undefined until that row is loaded).
 * An export without manifest.nm loads the single names.txt.gz as one chunk.
 */
(function (root) {
  'use strict';

  // Search form of a text: lowercase letters and digits, single spaces, accents dropped, "PG&E" and "AT&T" joined
  // (pge, att) and a lone "&" read as "and", periods and apostrophes dropped (U.S. -> us, O'Brien -> obrien),
  // letters and digits split (AB5 -> ab 5). New lines are kept, so a whole chunk can be folded at once.
  function fold(s) {
    return String(s).normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase()
      .replace(/['\u2018\u2019`.]/g, '')
      .replace(/([a-z0-9])&(?=[a-z0-9])/g, '$1')
      .replace(/&/g, ' and ')
      .replace(/([a-z])(?=\d)|(\d)(?=[a-z])/g, '$1$2 ')
      .replace(/[^a-z0-9\n]+/g, ' ');
  }
  const SYN = { proposition: 'prop', props: 'prop', assemblymember: 'assembly', assemblyman: 'assembly', assemblywoman: 'assembly' };
  function queryTokens(q) {
    return fold(q).trim().split(' ').filter(Boolean).map(t => SYN[t] || t).slice(0, 8);
  }
  const SKIP_ACR = new Set('of and the for in on at to a an by de la del los las inc llc corp co ltd'.split(' '));
  const ENDINGS = new Set('inc incorporated corp corporation co company llc llp lp ltd'.split(' '));
  const ACR_KINDS = new Set(['o', 'c', 'f', 'a']);
  // kinds people usually mean when they type a name: candidates and officials first, people last
  const KB = { k: 12, l: 8, c: 6, a: 6, f: 5, b: 5, m: 5, o: 3, p: 0 };
  const PEOPLE = new Set(['p', 'k', 'l', 'o']);   // kinds where a one-word name is usually a scrap of a person's name

  function NameBook(opt) {
    const n = opt.n, load = opt.load, onProgress = opt.onProgress || (() => {});
    const nm = opt.nm && opt.nm.c ? opt.nm : null;
    const K = new Array(n), NM = new Array(n), CT = new Array(n);
    const inHead = new Uint8Array(n);
    const blocks = [];          // {s: folded text, off: line starts, rows: row of each line or null, base, len, head}
    const HEAD = nm ? nm.h : 0;
    const CH = nm ? nm.c.map(([a, b], i) => ({ a, b, f: `names/c${String(i).padStart(2, '0')}.txt.gz`, p: null, done: false }))
      : [{ a: 0, b: n, f: 'names.txt.gz', p: null, done: false }];
    let headP = null, allP = null, loadedRows = 0, headDone = false;
    const LOGN = Math.log10(n + 20);
    const tick = () => new Promise(r => setTimeout(r, 0));

    // one search line per name: ' word word ' and, for companies, committees, firms and agencies of the head,
    // '|acronym ' (California Teachers Association -> |cta), which a word search cannot hit by accident
    function addBlock(names, rows, base, head) {
      let s = fold(' ' + names.join(' \n ') + ' ').replace(/ +/g, ' ');
      if (head) {
        const lines = s.split('\n');
        for (let i = 0; i < lines.length; i++) {
          const r = rows ? rows[i] : base + i;
          if (!ACR_KINDS.has(K[r])) continue;
          const w = lines[i].trim().split(' ').filter(x => x && !SKIP_ACR.has(x) && !/^\d/.test(x));
          if (w.length >= 3) lines[i] += '|' + w.map(x => x[0]).join('').slice(0, 8) + ' ';
        }
        s = lines.join('\n');
      }
      const off = new Int32Array(names.length + 1);
      let p = 0;
      for (let i = 0; i < names.length; i++) { off[i] = p; const nl = s.indexOf('\n', p); p = nl < 0 ? s.length + 1 : nl + 1; }
      off[names.length] = s.length + 1;
      blocks.push({ s, off, rows, base, len: names.length, head });
      blocks.sort((x, y) => (y.head - x.head) || (x.base - y.base));
    }

    // "k\tname\tcity" lines for rows a.., or with lead "d\t" (row distance) when gaps
    function parse(txt, a, gaps) {
      const names = [], rows = gaps ? [] : null;
      let p = 0, r = a - 1;
      while (p < txt.length) {
        let nl = txt.indexOf('\n', p); if (nl < 0) nl = txt.length;
        if (nl > p) {
          let q = p;
          if (gaps) { const t0 = txt.indexOf('\t', q); r += +txt.slice(q, t0); q = t0 + 1; } else r++;
          const t1 = txt.indexOf('\t', q), t2 = txt.indexOf('\t', t1 + 1);
          if (r >= 0 && r < n && t1 > q) {
            K[r] = txt.slice(q, t1);
            NM[r] = t2 < 0 ? txt.slice(t1 + 1, nl) : txt.slice(t1 + 1, t2);
            CT[r] = t2 < 0 ? '' : txt.slice(t2 + 1, nl);
            names.push(NM[r]);
            if (gaps) rows.push(r);
          }
        }
        p = nl + 1;
      }
      return { names, rows };
    }

    function head() {
      if (headP) return headP;
      if (!nm) { headP = Promise.resolve(); headDone = true; return headP; }
      headP = Promise.all([load('names/h0.txt.gz'), load('names/h1.txt.gz')]).then(async ([t0, t1]) => {
        const a = parse(t0, 0, false); await tick();
        const b = parse(t1, HEAD, true);
        for (let r = 0; r < HEAD && r < n; r++) inHead[r] = 1;
        for (const r of b.rows) inHead[r] = 1;
        addBlock(a.names, null, 0, true); await tick();
        addBlock(b.names, Int32Array.from(b.rows), -1, true);
        loadedRows = a.names.length + b.names.length; headDone = true;
        if (nm.a) load('names/aka.txt.gz').then(addAka).then(() => onProgress(progress())).catch(() => {});
        onProgress(progress());
      });
      return headP;
    }

    function loadChunk(c) {
      if (!c.p) c.p = (nm ? head() : Promise.resolve()).then(() => load(c.f)).then(async txt => {
        await tick();
        const x = parse(txt, c.a, false);
        await tick();
        addBlock(x.names, null, c.a, false);
        let fresh = 0; for (let r = c.a; r < c.b; r++) if (!inHead[r]) fresh++;
        loadedRows += fresh; c.done = true;
        onProgress(progress());
      }).catch(e => { c.p = null; throw e; });
      return c.p;
    }

    // other spellings of a group's name ("SEIU UHW"): "d\tspelling" lines, several to a row
    function addAka(txt) {
      const names = [], rows = []; let r = 0;
      for (const ln of txt.split('\n')) { const t = ln.indexOf('\t'); if (t < 0) continue; r += +ln.slice(0, t); if (r >= 0 && r < n) { rows.push(r); names.push(ln.slice(t + 1)); } }
      if (names.length) { addBlock(names, Int32Array.from(rows), -2, false); blocks.find(B => B.base === -2).aka = names; }
    }

    // all chunks, a few at a time, in row order (biggest names first)
    function all() {
      if (allP) return allP;
      allP = (async () => {
        let next = 0;
        const worker = async () => { while (next < CH.length) { const c = CH[next++]; for (let t = 0; ; t++) { try { await loadChunk(c); break; } catch (e) { if (t >= 2) throw e; await new Promise(r => setTimeout(r, 1500 * (t + 1))); } } } };
        await Promise.all([worker(), worker(), worker()]);
      })();
      allP.catch(() => { allP = null; });
      return allP;
    }

    function chunkOf(r) { let lo = 0, hi = CH.length - 1; while (lo < hi) { const m = (lo + hi + 1) >> 1; if (CH[m].a <= r) lo = m; else hi = m - 1; } return CH[lo]; }
    async function need(rows) {
      await head();
      const want = new Set();
      for (const r of rows) if (typeof r === 'number' && r >= 0 && r < n && K[r] === undefined) want.add(chunkOf(r));
      if (want.size) await Promise.all([...want].map(loadChunk));
    }
    // every row number found in a nested array or object (amounts and dates may come along; they only load more)
    function needIn(x, cap = 20000) {
      const rows = []; const walk = v => { if (rows.length >= cap) return; if (typeof v === 'number') { if (Number.isInteger(v) && v >= 0 && v < n) rows.push(v); } else if (Array.isArray(v)) { for (const y of v) walk(y); } else if (v && typeof v === 'object') { for (const k in v) walk(v[k]); } };
      walk(x); return need(rows);
    }

    function progress() { return { rows: loadedRows, n, done: CH.every(c => c.done) && headDone, head: headDone }; }
    const complete = () => headDone && CH.every(c => c.done);

    // ---------- search ----------
    function rowAt(B, i) { return B.rows ? B.rows[i] : B.base + i; }
    function lineOf(B, pos) { const off = B.off; let lo = 0, hi = B.len - 1; while (lo < hi) { const m = (lo + hi + 1) >> 1; if (off[m] <= pos) lo = m; else hi = m - 1; } return lo; }
    const imp = r => 24 * (1 - Math.log10(r + 20) / LOGN);

    // score of one name line for the query tokens; -1 when a token is missing. Sets CORE to the line without
    // its acronym and initials, which also keys the grouping of same-name rows.
    let CORE = '';
    function scoreLine(line, toks, qcore, r, k) {
      let s = 0;
      for (let j = 0; j < toks.length; j++) {
        const t = toks[j];
        if (line.indexOf(' ' + t + ' ') >= 0) s += 10;
        else if (j < toks.length - 1 && /^\d/.test(t)) return -1;   // a number before the last word must match whole
        else if (line.indexOf(' ' + t) >= 0) s += /^\d/.test(t) ? 1 : 4;
        else return -1;
      }
      const bar = line.indexOf('|');
      let core = bar >= 0 ? line.slice(0, bar) : line;
      if (/ [a-z] /.test(core)) core = core.replace(/ [a-z](?= )/g, '');   // initials: "Scott D. Wiener" reads as "scott wiener"
      CORE = core;
      let nw = 0; for (let i = 1; i < core.length; i++) if (core.charCodeAt(i) === 32) nw++;
      const qs = ' ' + qcore.join(' ');
      if (qcore.length > 1 && core.indexOf(qs) >= 0) s += 8;              // the words in this order
      if (core === qs + ' ' && (nw > 1 || !PEOPLE.has(k))) s += 6;   // the whole name (a lone surname is not a whole name)
      if (qcore.length && core.startsWith(' ' + qcore[0])) s += 4;
      else if (PEOPLE.has(k) && nw > 1 && core.endsWith(' ' + qcore[qcore.length - 1] + ' ')) s += 4;   // a surname
      const extra = nw - qcore.length; if (extra > 0 && k !== 'b' && k !== 'm') s -= Math.min(extra, 5) * 1.2;   // a bill's title is not extra
      return s + (KB[k] || 0) + imp(r);
    }
    function coreOf(line) { const bar = line.indexOf('|'); let c = bar >= 0 ? line.slice(0, bar) : line; if (/ [a-z] /.test(c)) c = c.replace(/ [a-z](?= )/g, ''); return c; }

    function find(q, o = {}) {
      const kind = o.kind || '', limit = o.limit || 12, cap = o.cap || 4000;
      const toks = queryTokens(q), ends = [];
      while (toks.length > 1 && ENDINGS.has(toks[toks.length - 1])) ends.push(toks.pop());   // "Chevron Corporation" also finds "Chevron"
      const res = { groups: [], total: 0, rows: 0, more: false, partial: !complete(), toks };
      if (!toks.length || (toks.length === 1 && toks[0].length < 2 && !/\d/.test(toks[0]))) return res;
      const qcore = toks.filter(t => t.length > 1 || /\d/.test(t));
      let probe = toks[0];
      for (const t of toks) if (t.length > probe.length || (/^\d/.test(t) && !/^\d/.test(probe) && t.length >= 2)) probe = t;
      const acr = toks.length === 1 && /^[a-z]{2,8}$/.test(toks[0]) ? '|' + toks[0] : null;
      const best = new Map();   // row -> [score, core line]
      outer:
      for (const B of blocks) {
        const S = B.s;
        for (const pat of acr && B.head ? [' ' + probe, acr] : [' ' + probe]) {
          let pos = S.indexOf(pat);
          while (pos >= 0) {
            const i = lineOf(B, pos), r = rowAt(B, i), end = B.off[i + 1] - 1;
            if ((B.head || B.aka || !inHead[r]) && K[r] !== undefined && (!kind || K[r] === kind)) {
              const line = S.slice(B.off[i], end);
              let s, core;
              if (pat[0] === '|') {
                const a = line.slice(line.indexOf('|') + 1).trim();
                s = 5 + (a === toks[0] ? 4 : 0) + (KB[K[r]] || 0) + imp(r); core = coreOf(line);
              } else { s = scoreLine(line, toks, qcore, r, K[r]); core = CORE; if (s >= 0) for (const e of ends) if (line.indexOf(' ' + e + ' ') >= 0) s += 2; }
              if (B.aka) core = '#' + r;                 // never grouped with a name that reads the same
              if (s >= 0) { const v = best.get(r); if (!v || s > v[0]) best.set(r, [s, core, B.aka ? B.aka[i] : '']); }
              if (best.size >= cap && !B.head) { res.more = true; break outer; }
            }
            pos = S.indexOf(pat, end + 1);
          }
        }
      }
      // one entry per kind and name; the rest of the same name count under it
      const groups = new Map();
      for (const [r, [s, core]] of best) {
        const key = K[r] + core;
        const g = groups.get(key);
        if (!g) groups.set(key, { r, s, n: 1, rows: [r] });
        else { g.n++; g.rows.push(r); if (s > g.s || (s === g.s && r < g.r)) { g.r = r; g.s = s; } }
      }
      const list = [...groups.values()].sort((a, b) => (b.s - a.s) || (a.r - b.r));
      res.total = list.length; res.rows = best.size;
      res.groups = list.slice(0, limit);
      for (const g of res.groups) { const a = best.get(g.r)[2]; if (a) g.aka = a; }
      for (const g of res.groups) if (g.rows.length > 1) g.rows.sort((a, b) => (best.get(b)[0] - best.get(a)[0]) || (a - b));
      return res;
    }

    return { K, NM, CT, head, rest: all, all, need, needIn, find, progress, complete, fold, queryTokens, get headRows() { return HEAD; } };
  }

  NameBook.fold = fold;
  NameBook.queryTokens = queryTokens;
  root.NameBook = NameBook;
  if (typeof module === 'object' && module.exports) module.exports = NameBook;
})(typeof window !== 'undefined' ? window : globalThis);
