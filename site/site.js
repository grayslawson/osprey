/* Osprey Pages — shared navigation, theme toggle, tabs, copy buttons, reveals, and Ctrl+K search. */
(function () {
  'use strict';

  const THEME_KEY = 'osprey-pages-theme';
  const root = document.documentElement;

  function applyTheme(theme) {
    if (theme === 'light') {
      root.setAttribute('data-theme', 'light');
    } else {
      root.removeAttribute('data-theme');
    }
    document.querySelectorAll('[data-theme-toggle]').forEach(btn => {
      const isLight = theme === 'light';
      btn.setAttribute('aria-label', isLight ? 'Switch to dark theme' : 'Switch to light theme');
      btn.innerHTML = isLight
        ? '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>'
        : '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M4.93 19.07l1.41-1.41M17.66 6.34l1.41-1.41"/></svg>';
    });
  }

  let savedTheme = 'dark';
  try {
    savedTheme = localStorage.getItem(THEME_KEY) || 'dark';
  } catch (_) {}
  applyTheme(savedTheme);

  document.addEventListener('click', e => {
    const toggle = e.target.closest('[data-theme-toggle]');
    if (toggle) {
      const next = root.getAttribute('data-theme') === 'light' ? 'dark' : 'light';
      applyTheme(next);
      try { localStorage.setItem(THEME_KEY, next); } catch (_) {}
    }
  });

  // Mobile hamburger drawer
  const menuBtn = document.querySelector('.menu-btn');
  const drawer = document.querySelector('.mobile-drawer');
  if (menuBtn && drawer) {
    menuBtn.addEventListener('click', () => {
      const open = menuBtn.getAttribute('aria-expanded') === 'true';
      menuBtn.setAttribute('aria-expanded', String(!open));
      drawer.classList.toggle('open', !open);
      document.body.style.overflow = !open ? 'hidden' : '';
    });
    drawer.querySelectorAll('a').forEach(link => {
      link.addEventListener('click', () => {
        menuBtn.setAttribute('aria-expanded', 'false');
        drawer.classList.remove('open');
        document.body.style.overflow = '';
      });
    });
  }

  // Tab switchers (Demo video chapters + Install methods)
  document.querySelectorAll('[data-tabs]').forEach(group => {
    const name = group.getAttribute('data-tabs');
    const buttons = group.querySelectorAll('[data-tab]');
    const panels = document.querySelectorAll(`[data-tab-panel="${name}"]`);
    buttons.forEach(btn => {
      btn.addEventListener('click', () => {
        const target = btn.getAttribute('data-tab');
        buttons.forEach(b => {
          const active = b === btn;
          b.classList.toggle('active', active);
          b.setAttribute('aria-selected', String(active));
        });
        panels.forEach(p => {
          const show = p.getAttribute('data-tab-value') === target;
          p.classList.toggle('active', show);
          const video = p.querySelector('video');
          if (video) {
            if (show) { video.play().catch(() => {}); } else { video.pause(); }
          }
        });
      });
    });
  });

  // Architecture SVG interactive node inspector
  const archDetailTitle = document.getElementById('archDetailTitle');
  const archDetailBody = document.getElementById('archDetailBody');
  document.querySelectorAll('.arch-node').forEach(node => {
    const update = () => {
      if (archDetailTitle && archDetailBody) {
        archDetailTitle.textContent = node.getAttribute('data-title') || '';
        archDetailBody.textContent = node.getAttribute('data-desc') || '';
      }
    };
    node.addEventListener('click', update);
    node.addEventListener('mouseenter', update);
    node.addEventListener('keydown', e => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); update(); }
    });
  });

  // Copy buttons for install commands & doc code blocks
  function attachCopyButton(pre) {
    if (pre.querySelector('.copy-btn')) return;
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'copy-btn';
    btn.textContent = 'Copy';
    btn.addEventListener('click', async () => {
      const code = pre.querySelector('code');
      const text = (code ? code.textContent : pre.textContent) || '';
      try {
        await navigator.clipboard.writeText(text.trim());
        btn.textContent = 'Copied';
      } catch (_) {
        btn.textContent = 'Press Ctrl+C';
      }
      setTimeout(() => { btn.textContent = 'Copy'; }, 1600);
    });
    pre.appendChild(btn);
  }
  document.querySelectorAll('.code-box').forEach(attachCopyButton);
  document.querySelectorAll('.doc-article pre').forEach(attachCopyButton);

  // Live subtle hero telemetry readout (simulated pulse, zero network)
  const hudRtt = document.getElementById('hudRtt');
  const hudBitrate = document.getElementById('hudBitrate');
  const hudPan = document.getElementById('hudPan');
  if (hudRtt && hudBitrate && hudPan) {
    const prefersReduced = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    if (!prefersReduced) {
      let tick = 0;
      setInterval(() => {
        tick += 1;
        const rtt = Math.round(14 + Math.sin(tick * 0.7) * 3);
        const br = Math.round(4120 + Math.cos(tick * 0.45) * 280);
        const pan = (Math.sin(tick * 0.18) * 14.2).toFixed(1);
        hudRtt.textContent = rtt + ' ms';
        hudBitrate.textContent = (br / 1000).toFixed(2) + ' Mbps';
        hudPan.textContent = (Number(pan) >= 0 ? '+' : '') + pan + '°';
      }, 1100);
    }
  }

  // IntersectionObserver scroll reveals
  const reveals = document.querySelectorAll('.reveal');
  if ('IntersectionObserver' in window) {
    const io = new IntersectionObserver(entries => {
      entries.forEach(entry => {
        if (entry.isIntersecting) {
          entry.target.classList.add('in');
          io.unobserve(entry.target);
        }
      });
    }, { threshold: 0.12 });
    reveals.forEach(el => io.observe(el));
  } else {
    reveals.forEach(el => el.classList.add('in'));
  }

  // Hide fallback CSS artwork cleanly once bespoke PNG finishes loading
  document.querySelectorAll('img[data-hide-fallback]').forEach(img => {
    const done = () => {
      if (img.naturalWidth > 0) {
        const fb = img.parentElement && img.parentElement.querySelector('.optics-fallback');
        if (fb) fb.style.display = 'none';
      } else {
        img.style.display = 'none';
      }
    };
    if (img.complete) done();
    else {
      img.addEventListener('load', done);
      img.addEventListener('error', () => { img.style.display = 'none'; });
    }
  });

  // Instant Search Modal (Ctrl+K or /)
  const basePrefix = root.getAttribute('data-base') || '';
  let searchIndex = null;
  let searchBackdrop = document.getElementById('searchBackdrop');

  function ensureSearchModal() {
    if (searchBackdrop) return searchBackdrop;
    searchBackdrop = document.createElement('div');
    searchBackdrop.id = 'searchBackdrop';
    searchBackdrop.className = 'search-backdrop';
    searchBackdrop.setAttribute('role', 'dialog');
    searchBackdrop.setAttribute('aria-modal', 'true');
    searchBackdrop.setAttribute('aria-label', 'Search documentation and wiki');
    searchBackdrop.innerHTML = `
      <div class="search-dialog">
        <div class="search-input-row">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>
          <input id="searchInput" type="search" placeholder="Search docs, wiki, changelog…" autocomplete="off" />
          <span class="kbd">ESC</span>
        </div>
        <div class="search-results" id="searchResults">
          <div class="search-empty">Type to search Osprey Docs, Wiki, and Changelog.</div>
        </div>
      </div>`;
    document.body.appendChild(searchBackdrop);

    searchBackdrop.addEventListener('click', e => {
      if (e.target === searchBackdrop) closeSearch();
    });
    const input = searchBackdrop.querySelector('#searchInput');
    input.addEventListener('input', () => renderResults(input.value));
    return searchBackdrop;
  }

  async function loadIndex() {
    if (searchIndex) return searchIndex;
    try {
      const res = await fetch(basePrefix + 'search-index.json');
      if (!res.ok) throw new Error('missing');
      searchIndex = await res.json();
    } catch (_) {
      searchIndex = [];
    }
    return searchIndex;
  }

  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, ch => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    }[ch]));
  }

  function renderResults(rawQuery) {
    const out = document.getElementById('searchResults');
    if (!out) return;
    const q = rawQuery.trim().toLowerCase();
    const list = searchIndex || [];
    if (!q) {
      const top = list.slice(0, 8);
      if (!top.length) {
        out.innerHTML = '<div class="search-empty">Search index not loaded yet. Run <code>python3 scripts/build-pages.py</code>.</div>';
        return;
      }
      out.innerHTML = top.map(hitHtml).join('');
      return;
    }
    const terms = q.split(/\s+/).filter(Boolean);
    const scored = [];
    for (const item of list) {
      const hay = (item.title + ' ' + item.section + ' ' + (item.headings || '') + ' ' + item.excerpt).toLowerCase();
      let score = 0;
      let matched = true;
      for (const t of terms) {
        if (!hay.includes(t)) { matched = false; break; }
        if (item.title.toLowerCase().includes(t)) score += 6;
        if ((item.headings || '').toLowerCase().includes(t)) score += 3;
        score += 1;
      }
      if (matched) scored.push({ item, score });
    }
    scored.sort((a, b) => b.score - a.score);
    if (!scored.length) {
      out.innerHTML = `<div class="search-empty">No matches for <strong>${escapeHtml(rawQuery)}</strong>.</div>`;
      return;
    }
    out.innerHTML = scored.slice(0, 12).map(x => hitHtml(x.item)).join('');
  }

  function hitHtml(item) {
    const badgeClass = item.section === 'Wiki' ? 'badge-info' : (item.section === 'Changelog' ? 'badge-warn' : 'badge-ok');
    return `<a class="search-hit" href="${escapeHtml(basePrefix + item.url)}">
      <div class="search-hit-top">
        <strong>${escapeHtml(item.title)}</strong>
        <span class="badge ${badgeClass}">${escapeHtml(item.section)}</span>
      </div>
      <p>${escapeHtml(item.excerpt)}</p>
    </a>`;
  }

  async function openSearch() {
    const modal = ensureSearchModal();
    modal.classList.add('open');
    const input = modal.querySelector('#searchInput');
    await loadIndex();
    renderResults(input.value);
    setTimeout(() => input.focus(), 10);
  }

  function closeSearch() {
    if (searchBackdrop) searchBackdrop.classList.remove('open');
  }

  document.addEventListener('click', e => {
    if (e.target.closest('[data-open-search]')) {
      e.preventDefault();
      openSearch();
    }
  });

  document.addEventListener('keydown', e => {
    const tag = (e.target && e.target.tagName) || '';
    const typing = tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT';
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
      e.preventDefault();
      openSearch();
    } else if (!typing && e.key === '/') {
      e.preventDefault();
      openSearch();
    } else if (e.key === 'Escape') {
      closeSearch();
    }
  });
})();
