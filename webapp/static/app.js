/* Zev Movies mini app. Vanilla JS, no build step.
   All API text is inserted with textContent / text nodes only (never innerHTML). */
const movieHub = () => {
  'use strict';
  const tg = window.Telegram && window.Telegram.WebApp;
  const qs = new URLSearchParams(location.search);
  // Telegram also puts the launch data in the URL fragment (#tgWebAppData=...):
  // read it there when telegram-web-app.js did not load (blocked or slow network).
  const hp = new URLSearchParams(location.hash.slice(1));
  const INIT = (tg && tg.initData) || hp.get('tgWebAppData') || '';
  const IN_TG = !!(tg && tg.initData); // the SDK is loaded and usable
  const LOCAL = location.protocol === 'file:' || /^(localhost|127\.0\.0\.1|\[::1\])$/.test(location.hostname);
  // Dev mode only on this machine; on any real host the page needs Telegram.
  const DEV = LOCAL && (qs.has('dev') || !IN_TG);
  const DEV_DELAY = +qs.get('delay') || 300;
  const MAX_PICK = 10;
  const $ = (id) => document.getElementById(id);
  const top = $('top');
  const BOT = document.body.dataset.bot || ''; // set by webapp/server.py when known

  /* ---------- tiny DOM helper: strings become text nodes ---------- */
  function h(tag, props, ...kids) {
    const e = document.createElement(tag);
    if (props) for (const k in props) {
      const v = props[k];
      if (v == null || v === false) continue;
      if (k === 'class') e.className = v;
      else if (k.startsWith('on') && typeof v === 'function') e.addEventListener(k.slice(2), v);
      else if (typeof v === 'boolean') e[k] = v;
      else e.setAttribute(k, v);
    }
    for (const c of kids.flat()) if (c != null && c !== false) e.append(c);
    return e;
  }
  const uniq = (a) => [...new Set(a.filter(Boolean))];
  const one = (n, w) => `${n} ${w}${n === 1 ? '' : 's'}`;

  /* ---------- feedback ---------- */
  let toastT;
  function toast(msg) {
    const e = $('toast');
    e.textContent = msg;
    e.classList.add('on');
    clearTimeout(toastT);
    toastT = setTimeout(() => e.classList.remove('on'), 2800);
  }
  function haptic(kind) {
    try {
      const H = IN_TG && tg.HapticFeedback;
      if (!H) return;
      if (kind === 'select') H.selectionChanged(); else H.notificationOccurred(kind);
    } catch (_) { /* old client */ }
  }
  function gate(head, text) {
    if (head) $('gate-h').textContent = head;
    if (text) $('gate-p').textContent = text;
    const link = $('gate-link');
    if (/^[A-Za-z0-9_]{5,32}$/.test(BOT)) {
      link.href = `https://t.me/${BOT}`;
      link.textContent = `Open @${BOT}`;
      link.hidden = false;
    }
    $('gate').hidden = false;
    $('dock').hidden = true;
    try { if (IN_TG) tg.BackButton.hide(); } catch (_) { /* ignore */ }
  }

  /* ---------- diagnostics: why the page could not reach the API ----------
     One tiny unauthenticated beacon per reason (max 3 per load), no user data. */
  const diagSent = new Set();
  let apiOk = false;
  function diag(reason, status) {
    if (DEV || diagSent.has(reason) || diagSent.size >= 3) return;
    diagSent.add(reason);
    const body = JSON.stringify({
      reason, status: status || null, sdk_loaded: !!tg, has_initdata: !!INIT,
      platform: (tg && tg.platform) || hp.get('tgWebAppPlatform') || 'unknown',
      version: (tg && tg.version) || hp.get('tgWebAppVersion') || null,
    });
    try {
      if (navigator.sendBeacon && navigator.sendBeacon('api/diag', new Blob([body], { type: 'text/plain' }))) return;
    } catch (_) { /* fall back to fetch */ }
    fetch('api/diag', { method: 'POST', body, keepalive: true }).catch(() => {});
  }
  // telegram-web-app.js's transport, for when it did not load
  function postEvent(type, data) {
    try {
      const msg = JSON.stringify(data || {});
      if (window.TelegramWebviewProxy) window.TelegramWebviewProxy.postEvent(type, msg);
      else if (window.parent !== window) window.parent.postMessage(JSON.stringify({ eventType: type, eventData: data || {} }), '*');
    } catch (_) { /* not inside Telegram */ }
  }

  /* ---------- API ---------- */
  class HttpError extends Error {
    constructor(status, data) { super('HTTP ' + status); this.status = status; this.data = data; }
  }
  async function api(path, body, signal) {
    if (DEV) return mock(path, body || {}, signal);
    let r;
    try {
      r = await fetch(path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Telegram-Init-Data': INIT },
        body: JSON.stringify(body || {}),
        signal,
      });
    } catch (e) {
      if (e.name !== 'AbortError') {
        toast(navigator.onLine === false ? "You're offline" : 'Network error');
        if (!apiOk) diag('network_error');
      }
      throw e;
    }
    let data = null;
    try { data = await r.json(); } catch (_) { /* empty body */ }
    if (r.ok) apiOk = true;
    else if (r.status >= 500 && !apiOk && !disabled(r.status, data)) diag('server_error', r.status);
    if (r.status === 401) {
      diag('auth_rejected', 401);
      gate("Couldn't sign you in", `Close ${document.title} and open it again from the bot's 🎬 Movies button.`);
    }
    else if (r.status === 403) gate('Not available', `This account can't use ${document.title} right now.`);
    else if (disabled(r.status, data)) gate('Temporarily unavailable', `${document.title} is taking a short break. Please try again later.`);
    else if (r.status === 429) {
      const s = data && data.retry_after;
      toast(s ? `Slow down · try again in ${Math.ceil(s)}s` : 'Slow down');
    }
    if (!r.ok) throw new HttpError(r.status, data);
    return data;
  }
  function disabled(status, data) { return status === 503 && !!data && data.error === 'disabled'; }
  // true when the caller should not show its own error state
  const handled = (e) => e.name === 'AbortError' || e.status === 401 || e.status === 403 || disabled(e.status, e.data);

  /* ---------- dev fixtures (localhost / file:// only: ?dev=1, or no Telegram) ----------
     The fixtures live in webapp/dev_fixtures/, which webapp/server.py never serves.
     To use them, serve the whole webapp/ folder with a separate local server:
       python -m http.server 8000 --bind 127.0.0.1 --directory webapp
     and open http://127.0.0.1:8000/static/?dev=1 (or open static/index.html as a
     file:// page in a browser that allows local fetches). */
  const FX = {};
  const fx = (n) => FX[n] || (FX[n] = fetch(`../dev_fixtures/${n}.json`).then((r) => {
    if (!r.ok) throw new HttpError(r.status);
    return r.json();
  }));
  const wait = (ms, signal) => new Promise((ok, no) => {
    const t = setTimeout(ok, ms);
    if (signal) signal.addEventListener('abort', () => { clearTimeout(t); no(new DOMException('Aborted', 'AbortError')); });
  });
  async function mock(path, b, signal) {
    await wait(DEV_DELAY, signal);
    const mode = qs.get('dev');
    if (mode === 'gate') { gate(); throw new HttpError(401); }
    if (mode === 'error') throw new HttpError(500);
    if (path === 'api/home') return fx('home');
    if (path === 'api/search') {
      const q = (b.query || '').trim().toLowerCase();
      const hit = (await fx('search')).titles.filter((t) =>
        (!q || t.title.toLowerCase().includes(q)) && (!b.kind || t.kind === b.kind));
      const res = hit.filter((t) =>
        (!b.lang || t.langs.includes(b.lang)) && (!b.quality || t.qualities.includes(b.quality)));
      const off = b.offset || 0;
      return {
        titles: res.slice(off, off + 24), next: off + 24 < res.length ? off + 24 : null,
        total: res.length, total_capped: false,
        facets: { langs: uniq(hit.flatMap((t) => t.langs)), qualities: uniq(hit.flatMap((t) => t.qualities)) },
      };
    }
    if (path === 'api/title') {
      const r = (await fx('titles'))[b.key];
      if (!r) throw new HttpError(404);
      return b.season == null ? r : { ...r, files: r.files.filter((f) => f.season === b.season) };
    }
    if (path === 'api/send') return { queued: b.ids.length, delete_after: 600, message: 'Sent to your chat' };
    throw new HttpError(404);
  }

  /* ---------- theme ---------- */
  function applyTheme() {
    const root = document.documentElement;
    const force = qs.get('theme');
    const light = force ? force === 'light' : IN_TG && tg.colorScheme === 'light';
    root.dataset.theme = light ? 'light' : 'dark';
    const p = (IN_TG && tg.themeParams) || {};
    for (const [v, k] of [['--bg', 'bg_color'], ['--text', 'text_color']]) {
      if (light && !force && p[k]) root.style.setProperty(v, p[k]); else root.style.removeProperty(v);
    }
    const bg = getComputedStyle(root).getPropertyValue('--bg').trim();
    document.querySelector('meta[name="theme-color"]').setAttribute('content', bg);
    try {
      if (IN_TG && tg.isVersionAtLeast('6.1')) { tg.setHeaderColor(bg); tg.setBackgroundColor(bg); }
    } catch (_) { /* ignore */ }
  }

  /* ---------- posters ---------- */
  function hash(s) { let x = 7; for (const c of s) x = (x * 31 + c.codePointAt(0)) >>> 0; return x; }
  function poster(t, w) {
    const box = h('div', { class: 'poster' });
    const placeholder = () => {
      box.classList.add('ph');
      box.setAttribute('role', 'img');
      box.setAttribute('aria-label', `${t.title} (no poster)`);
      box.style.setProperty('--ph', `hsl(${hash(t.title || '') % 360} 34% 17%)`);
      const longest = Math.max(0, ...String(t.title || '').split(/\s+/).map((w) => w.length));
      box.replaceChildren(h('span', { 'aria-hidden': 'true', class: longest > 10 ? 'long' : null }, t.title || ''));
    };
    const src = t.poster;
    const ok = typeof src === 'string' && (src.startsWith('https://image.tmdb.org/') || (DEV && src.startsWith('data:image/')));
    if (!ok) { placeholder(); return box; }
    const img = h('img', {
      src, alt: `${t.title} poster`, loading: 'lazy', decoding: 'async',
      width: String(w), height: String(Math.round(w * 1.5)),
    });
    img.addEventListener('error', placeholder, { once: true });
    box.append(img);
    return box;
  }
  const yearLine = (t) => [t.year, t.kind === 'series' ? 'Series' : null].filter(Boolean).join(' · ');
  function card(t) {
    return h('button', {
      class: 'card', type: 'button', 'aria-label': [t.title, yearLine(t)].filter(Boolean).join(', '),
      onclick: () => openTitle(t),
    }, poster(t, 112), h('div', { class: 't' }, t.title), h('div', { class: 'y' }, yearLine(t)));
  }
  const skCard = () => h('div', { class: 'card skc', 'aria-hidden': 'true' },
    h('div', { class: 'poster sk' }), h('div', { class: 'sk sk-line' }), h('div', { class: 'sk sk-line short' }));
  function errorBox(retry, msg) {
    return h('div', { class: 'state' }, h('h3', null, msg || "Couldn't load"),
      h('p', { class: 'muted small' }, 'Check your connection and try again.'),
      h('button', { class: 'btn', type: 'button', onclick: retry }, 'Retry'));
  }

  /* ---------- navigation (views + history + Telegram BackButton) ---------- */
  let view = 'home';
  const scrolls = {};
  function show(v) {
    scrolls[view] = window.scrollY;
    view = v;
    for (const s of ['home', 'grid', 'title']) $('v-' + s).hidden = s !== v;
    const open = v === 'grid' && G.mode === 'search';
    top.classList.toggle('open', open);
    $('q').tabIndex = open ? 0 : -1;
    $('sclear').hidden = !open || !$('q').value;
    $('dock').hidden = v !== 'title';
    document.body.classList.toggle('has-dock', v === 'title');
    const deep = v !== 'home';
    if (IN_TG) { try { tg.BackButton[deep ? 'show' : 'hide'](); } catch (_) { /* ignore */ } }
    else $('back').hidden = !deep;
  }
  function nav(v) {
    history.pushState({ v }, '');
    show(v);
    window.scrollTo(0, 0);
  }
  window.addEventListener('popstate', (e) => {
    const v = (e.state && e.state.v) || 'home';
    show(v);
    requestAnimationFrame(() => window.scrollTo(0, scrolls[v] || 0));
  });

  /* ---------- home ---------- */
  async function loadHome() {
    $('featured').replaceChildren(h('div', { class: 'slide sk', 'aria-hidden': 'true' }));
    $('dots').replaceChildren();
    $('rows').replaceChildren(...[0, 1].map(() => h('div', { class: 'row', 'aria-hidden': 'true' },
      h('div', { class: 'row-head' }, h('div', { class: 'sk sk-line', style: 'width:140px;margin:0' })),
      h('div', { class: 'row-scroll' }, [0, 1, 2, 3].map(skCard)))));
    try {
      renderHome(await api('api/home', {}));
    } catch (e) {
      if (handled(e)) return;
      $('featured').replaceChildren();
      $('rows').replaceChildren(errorBox(loadHome));
    }
  }
  function renderHome(d) {
    const feat = (d.featured || []).slice(0, 6);
    const slider = $('featured');
    slider.replaceChildren(...feat.map((t, i) => slide(t, i, feat.length)));
    slider.hidden = !feat.length;
    const dots = feat.length > 1 ? feat.map((t, i) => h('button', {
      type: 'button', 'aria-label': `Show ${t.title}`, 'aria-current': String(i === 0),
      onclick: () => slider.scrollTo({ left: slider.children[i].offsetLeft - 16, behavior: 'smooth' }),
    })) : [];
    $('dots').replaceChildren(...dots);
    let raf = 0;
    slider.onscroll = () => {
      cancelAnimationFrame(raf);
      raf = requestAnimationFrame(() => {
        const w = slider.children[0] ? slider.children[0].offsetWidth + 12 : 1;
        const idx = Math.round(slider.scrollLeft / w);
        dots.forEach((b, i) => b.setAttribute('aria-current', String(i === idx)));
      });
    };
    const rows = (d.rows || []).filter((r) => r.titles && r.titles.length).map((r) => {
      const [k, val] = String(r.id || '').split(':');
      const filter = { mode: 'browse', label: r.label, lang: k === 'lang' ? val : null, kind: k === 'kind' ? val : null };
      return h('section', { class: 'row', 'aria-label': r.label },
        h('div', { class: 'row-head' }, h('h2', null, r.label),
          h('button', { class: 'link', type: 'button', onclick: () => openGrid(filter), 'aria-label': `See all: ${r.label}` }, 'See all')),
        h('div', { class: 'row-scroll' }, r.titles.map(card)));
    });
    if (d.total_files) rows.push(h('p', { class: 'total muted small' }, `${Number(d.total_files).toLocaleString('en')} files in the hub`));
    $('rows').replaceChildren(...rows);
  }
  function slide(t, i, n) {
    const meta = [t.year, t.kind === 'series' ? 'Series' : null].filter(Boolean).join(' · ');
    const second = (t.genres && t.genres.length ? t.genres : t.langs || []).slice(0, 3).join(' · ');
    const bg = poster(t, 116).querySelector('img');
    if (bg) { bg.className = 'bg'; bg.alt = ''; bg.setAttribute('aria-hidden', 'true'); bg.loading = i ? 'lazy' : 'eager'; bg.addEventListener('error', () => bg.remove()); }
    return h('div', { class: 'slide', role: 'group', 'aria-roledescription': 'slide', 'aria-label': `${i + 1} of ${n}: ${t.title}` },
      bg, poster(t, 116),
      h('div', { class: 'info' },
        h('h3', null, t.title),
        h('div', { class: 'meta' }, meta, t.rating != null ? [meta ? ' · ' : '', h('span', { class: 'star' }, '★ '), Number(t.rating).toFixed(1)] : null),
        second ? h('div', { class: 'meta' }, second) : null,
        h('button', { class: 'pill', type: 'button', onclick: () => openTitle(t) }, '▶ Get files')));
  }

  /* ---------- grid: search + "see all" ---------- */
  const G = { mode: 'search', query: '', lang: null, quality: null, kind: null, next: 0, loading: false, ctrl: null, seq: 0, facets: null };
  function openGrid(o) {
    Object.assign(G, { mode: o.mode, lang: o.lang || null, kind: o.kind || null, quality: null, query: o.mode === 'search' ? $('q').value.trim() : '' });
    $('g-label').textContent = o.mode === 'browse' ? o.label : '';
    if (view === 'grid') show('grid'); else nav('grid');
    runSearch(true);
  }
  async function runSearch(reset) {
    const grid = $('grid'), status = $('g-status');
    if (reset) {
      if (G.ctrl) G.ctrl.abort();
      G.next = 0; G.seq++;
      grid.replaceChildren(...Array.from({ length: 9 }, skCard));
      $('g-count').textContent = '';
    } else {
      if (G.loading || G.next == null) return;
      grid.append(...Array.from({ length: 3 }, skCard));
    }
    status.replaceChildren();
    const seq = G.seq, ctrl = new AbortController();
    G.ctrl = ctrl; G.loading = true;
    try {
      const d = await api('api/search', { query: G.query, lang: G.lang, quality: G.quality, kind: G.kind, offset: G.next }, ctrl.signal);
      if (seq !== G.seq) return;
      grid.querySelectorAll('.skc').forEach((e) => e.remove());
      if (reset) { G.facets = d.facets || { langs: [], qualities: [] }; renderChips(); }
      const list = d.titles || [];
      grid.append(...list.map(card));
      G.next = d.next == null ? null : d.next;
      $('g-count').textContent = d.total ? `${d.total.toLocaleString('en')}${d.total_capped ? '+' : ''} ${d.total === 1 ? 'title' : 'titles'}` : '';
      if (reset && !list.length) status.replaceChildren(emptyBox());
    } catch (e) {
      if (seq !== G.seq || handled(e)) return;
      grid.querySelectorAll('.skc').forEach((x) => x.remove());
      status.replaceChildren(errorBox(() => runSearch(reset)));
    } finally {
      if (seq === G.seq) {
        G.loading = false;
        // re-arm the observer so a short page keeps loading
        io.unobserve($('sentinel')); io.observe($('sentinel'));
      }
    }
  }
  function emptyBox() {
    const q = G.query;
    return h('div', { class: 'state' },
      h('h3', null, q ? `Nothing for “${q}”` : 'Nothing here yet'),
      h('p', { class: 'muted small' }, q
        ? 'Tip: check the spelling, use fewer words, or clear the language / quality chips.'
        : 'Try another language or quality.'));
  }
  function renderChips() {
    const f = G.facets;
    const chip = (group, val) => h('button', {
      class: 'chip', type: 'button', 'aria-pressed': String(G[group] === val),
      onclick: () => { G[group] = G[group] === val ? null : val; haptic('select'); renderChips(); runSearch(true); },
    }, val);
    const langs = uniq([...(f.langs || []), G.lang]);
    const quals = uniq([...(f.qualities || []), G.quality]);
    const row = (label, list, group) => (list.length
      ? h('div', { class: 'chips', role: 'group', 'aria-label': label }, list.map((v) => chip(group, v))) : null);
    $('chips').replaceChildren(...[row('Language', langs, 'lang'), row('Quality', quals, 'quality')].filter(Boolean));
  }
  const io = new IntersectionObserver((ents) => {
    if (ents.some((e) => e.isIntersecting) && view === 'grid' && !G.loading && G.next != null && !$('g-status').firstChild) runSearch(false);
  }, { rootMargin: '600px 0px' });
  io.observe($('sentinel'));

  // header search
  let debounce;
  const q = $('q');
  function openSearch() {
    top.classList.add('open'); // expand first so focus works synchronously (iOS keyboard)
    q.tabIndex = 0;
    q.focus();
    if (!(view === 'grid' && G.mode === 'search')) openGrid({ mode: 'search' });
  }
  $('sopen').addEventListener('click', openSearch);
  q.addEventListener('input', () => {
    $('sclear').hidden = !q.value;
    clearTimeout(debounce);
    debounce = setTimeout(() => {
      if (q.value.trim() === G.query) return;
      G.query = q.value.trim();
      runSearch(true);
    }, 350);
  });
  $('sform').addEventListener('submit', (e) => {
    e.preventDefault();
    clearTimeout(debounce);
    q.blur();
    if (q.value.trim() !== G.query || !$('grid').firstChild) { G.query = q.value.trim(); runSearch(true); }
  });
  $('sclear').addEventListener('click', () => {
    q.value = '';
    $('sclear').hidden = true;
    q.focus();
    clearTimeout(debounce);
    if (G.query) { G.query = ''; runSearch(true); }
  });

  /* ---------- title view ---------- */
  const T = { t: null, d: null, season: null, lang: null, seq: 0, sel: new Set(), sent: new Set(), sending: false };
  function openTitle(t) {
    T.t = t; T.d = null; T.season = null; T.lang = null; T.sel.clear();
    nav('title');
    updateDock();
    loadTitle(null);
  }
  async function loadTitle(season) {
    const seq = ++T.seq;
    const body = $('t-body');
    if (season == null) {
      body.replaceChildren(h('div', { class: 't-head t-sk', 'aria-hidden': 'true' }, h('div', { class: 'poster sk' }),
        h('div', { class: 'info', style: 'flex:1' }, h('div', { class: 'sk sk-line', style: 'height:20px' }), h('div', { class: 'sk sk-line short' }), h('div', { class: 'sk sk-line short' }))),
      h('div', { class: 'files' }, [0, 1, 2, 3, 4].map(() => h('div', { class: 'sk', style: 'height:44px;margin-top:10px' }))));
    } else {
      $('files').replaceChildren(...[0, 1, 2, 3].map(() => h('li', { class: 'sk', style: 'height:44px;margin-top:10px', 'aria-hidden': 'true' })));
    }
    try {
      const d = await api('api/title', { key: T.t.key, season }, undefined);
      if (seq !== T.seq) return;
      if (season == null) { T.d = d; renderTitle(); } else { T.d.files = d.files || []; T.season = season; renderFiles(); }
    } catch (e) {
      if (seq !== T.seq || handled(e)) return;
      if (season == null) body.replaceChildren(errorBox(() => loadTitle(null)));
      else $('files').replaceChildren(h('li', null, errorBox(() => loadTitle(season))));
    }
  }
  const runtime = (m) => (m ? (m >= 60 ? `${Math.floor(m / 60)}h ${m % 60 ? (m % 60) + 'm' : ''}`.trim() : `${m}m`) : null);
  function renderTitle() {
    const d = T.d, t = T.t, info = d.info || {};
    const title = info.title || t.title, kind = info.kind || t.kind;
    const rating = info.rating != null ? info.rating : t.rating;
    const p = { title, poster: info.poster || t.poster };
    const meta = [info.year || t.year, kind === 'series' ? null : runtime(info.runtime), kind === 'series' ? 'Series' : 'Movie'].filter(Boolean).join(' · ');
    const plot = info.overview ? h('p', { class: 'plot' }, info.overview) : null;
    const more = plot ? h('button', { class: 'more', type: 'button', hidden: true, 'aria-expanded': 'false' }, 'more') : null;
    if (more) more.addEventListener('click', () => {
      const full = plot.classList.toggle('full');
      more.textContent = full ? 'less' : 'more';
      more.setAttribute('aria-expanded', String(full));
    });
    $('t-body').replaceChildren(
      h('div', { class: 't-head' }, poster(p, 118), h('div', { class: 'info' },
        h('h2', null, title),
        h('div', { class: 't-meta' }, meta),
        rating != null ? h('div', { class: 't-rate' }, h('span', { class: 'star' }, '★ '), Number(rating).toFixed(1), ' ', h('small', null, 'TMDB')) : null,
        info.genres && info.genres.length ? h('div', { class: 'genres' }, info.genres.map((g) => h('span', null, g))) : null)),
      plot, more,
      h('div', { id: 'seasons' }), h('div', { id: 'langs' }),
      h('div', { class: 'tools' }, h('span', { id: 'f-count', class: 'muted' }),
        h('div', null,
          h('button', { class: 'link', type: 'button', onclick: selectAll }, 'Select all'),
          h('button', { class: 'link', type: 'button', onclick: () => { T.sel.clear(); haptic('select'); renderList(); } }, 'Clear'))),
      h('ul', { id: 'files', class: 'files', 'aria-label': 'Files' }));
    if (plot) requestAnimationFrame(() => { more.hidden = plot.scrollHeight <= plot.clientHeight + 1; });
    renderFiles();
  }
  const activeSeason = () => {
    const s = T.d.seasons || [];
    if (!s.length) return null;
    if (T.season != null) return T.season;
    const f = (T.d.files || []).find((x) => x.season != null);
    return f ? f.season : s[0];
  };
  function seasonFiles() {
    const s = activeSeason();
    return (T.d.files || []).filter((f) => s == null || f.season == null || f.season === s);
  }
  function visibleFiles() {
    const list = seasonFiles().filter((f) => !T.lang || f.lang === T.lang || f.subtitle);
    return list.filter((f) => !f.subtitle).concat(list.filter((f) => f.subtitle));
  }
  function renderFiles() {
    const seasons = T.d.seasons || [], cur = activeSeason();
    $('seasons').replaceChildren(...(seasons.length > 0 ? [h('div', { class: 'sec-label' }, 'Season'),
      h('div', { class: 'chips', role: 'group', 'aria-label': 'Seasons' }, seasons.map((s) => h('button', {
        class: 'chip', type: 'button', 'aria-pressed': String(s === cur),
        onclick: () => { if (s !== cur) { T.season = s; T.lang = null; haptic('select'); renderFiles(); loadTitle(s); } },
      }, `S${s}`)))] : []));
    const langs = uniq(seasonFiles().map((f) => f.lang));
    if (T.lang && !langs.includes(T.lang)) T.lang = null;
    const lchip = (v, label) => h('button', {
      class: 'chip', type: 'button', 'aria-pressed': String(T.lang === v),
      onclick: () => { T.lang = v; haptic('select'); renderFiles(); },
    }, label);
    $('langs').replaceChildren(...(langs.length > 1 ? [h('div', { class: 'sec-label' }, 'Language'),
      h('div', { class: 'chips', role: 'group', 'aria-label': 'Languages' }, lchip(null, 'All'), langs.map((l) => lchip(l, l)))] : []));
    renderList();
  }
  function renderList() {
    const files = visibleFiles();
    $('f-count').textContent = one(files.length, 'file');
    $('files').replaceChildren(...(files.length ? files.map(fileRow)
      : [h('li', { class: 'state muted small' }, 'No files for this pick.')]));
    updateDock();
  }
  function fileRow(f) {
    const m = /^\[([^\]]+)\]\s*(.*)$/.exec(f.label || '');
    const size = m ? m[1] : '', name = m ? m[2] : (f.label || 'file');
    const on = T.sel.has(f.id);
    const cb = h('input', { type: 'checkbox', checked: on, 'aria-label': name });
    cb.addEventListener('change', () => toggle(f.id, cb));
    return h('li', null, h('label', { class: 'file' + (f.subtitle ? ' sub' : '') + (on ? ' sel' : '') },
      cb, h('span', { class: 'fl' }, size ? h('span', { class: 'sz' }, `[${size}]`) : null, name),
      T.sent.has(f.id) ? h('span', { class: 'sent' }, 'Sent') : null));
  }
  function toggle(id, cb) {
    if (cb.checked) {
      if (T.sel.size >= MAX_PICK) { cb.checked = false; toast(`Max ${MAX_PICK} files per send`); haptic('warning'); return; }
      T.sel.add(id);
    } else T.sel.delete(id);
    cb.closest('.file').classList.toggle('sel', cb.checked);
    haptic('select');
    updateDock();
  }
  function selectAll() {
    let capped = false;
    for (const f of visibleFiles()) {
      if (f.subtitle || T.sel.has(f.id)) continue; // subtitles: tick by hand
      if (T.sel.size >= MAX_PICK) { capped = true; break; }
      T.sel.add(f.id);
    }
    if (capped) { toast(`Max ${MAX_PICK} files per send · picked the first ${MAX_PICK}`); haptic('warning'); } else haptic('select');
    renderList();
  }
  function updateDock() {
    const n = T.sel.size, btn = $('d-send');
    $('d-count').textContent = `${one(n, 'file')} picked`;
    btn.textContent = T.sending ? 'Sending…' : n ? `🎟️ Send ${n}` : '🎟️ Send';
    btn.disabled = !n || T.sending;
  }
  $('d-send').addEventListener('click', async () => {
    const ids = [...T.sel];
    if (!ids.length || T.sending) return;
    T.sending = true; updateDock();
    try {
      const d = await api('api/send', { ids });
      const min = Math.round((d.delete_after || 0) / 60);
      toast(`${d.message || 'Sent to your chat'}${min ? ` · deletes in ${min} min` : ''}`);
      ids.forEach((i) => T.sent.add(i));
      T.sel.clear();
      haptic('success');
    } catch (e) {
      if (!handled(e) && e.status !== 429) toast("Couldn't send · try again");
      haptic('error');
    } finally {
      T.sending = false;
      if (view === 'title' && T.d) renderList(); else updateDock();
    }
  });

  /* ---------- boot ---------- */
  $('back').addEventListener('click', () => history.back());
  window.addEventListener('offline', () => toast("You're offline"));
  window.addEventListener('online', () => toast('Back online'));
  if (IN_TG) {
    try {
      tg.ready();
      tg.expand();
      if (tg.isVersionAtLeast && tg.isVersionAtLeast('7.7')) tg.disableVerticalSwipes();
      tg.BackButton.onClick(() => history.back());
      tg.onEvent('themeChanged', applyTheme);
    } catch (_) { /* not inside Telegram */ }
  } else if (INIT) {
    postEvent('web_app_ready');
    postEvent('web_app_expand');
  }
  applyTheme();
  history.replaceState({ v: 'home' }, '');
  show('home');
  if (!DEV && !INIT) { diag(tg ? 'no_initdata' : 'sdk_missing'); gate(); return; }
  if (!DEV && !tg) diag('sdk_fallback');
  loadHome();
};

/* Start once telegram-web-app.js has run or failed, or after SDK_WAIT_MS: a
   blocked telegram.org must not leave a blank page (index.html loads it async). */
(() => {
  const SDK_WAIT_MS = 4000;
  let started = false;
  const go = () => { if (!started) { started = true; movieHub(); } };
  if ((window.Telegram && window.Telegram.WebApp) || window.tgSdkFailed) { go(); return; }
  const sdk = document.getElementById('tg-sdk');
  if (!sdk) { go(); return; }
  sdk.addEventListener('load', go);
  sdk.addEventListener('error', go);
  setTimeout(go, SDK_WAIT_MS);
})();
