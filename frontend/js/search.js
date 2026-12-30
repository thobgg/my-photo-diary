/* ============================================================
   MPD Search – inline dropdown for index.html
   Keyboard: Ctrl+K / Cmd+K opens, Esc closes,
             ↑↓ navigates, Enter opens album / → search.html
   ============================================================ */

(function () {
    'use strict';

    const API_BASE  = window.location.origin;
    const MIN_CHARS = 2;
    const DEBOUNCE  = 300;   // ms
    const MAX_DROP  = 7;     // hits in the dropdown

    let _debounceTimer = null;
    let _activeIdx     = -1;
    let _currentResults = [];
    let _searchInput   = null;
    let _dropdown      = null;

    /* ── Init ─────────────────────────────────────────────── */

    function init() {
        _searchInput = document.getElementById('mpd-search-input');
        _dropdown    = document.getElementById('mpd-search-dropdown');

        if (!_searchInput || !_dropdown) return;

        _searchInput.addEventListener('input', onInput);
        _searchInput.addEventListener('keydown', onKeydown);
        _searchInput.addEventListener('focus', () => {
            if (_currentResults.length > 0) showDropdown();
        });

        document.addEventListener('click', (e) => {
            if (!_searchInput.closest('.mpd-search-wrap').contains(e.target)) {
                hideDropdown();
            }
        });

        // Ctrl+K / Cmd+K focuses the search field
        document.addEventListener('keydown', (e) => {
            if ((e.ctrlKey || e.metaKey) && e.key === 'k') {
                e.preventDefault();
                _searchInput.focus();
                _searchInput.select();
            }
        });
    }

    /* ── Input / debounce ───────────────────────────────── */

    function onInput() {
        const q = _searchInput.value.trim();
        clearTimeout(_debounceTimer);

        if (q.length < MIN_CHARS) {
            hideDropdown();
            _currentResults = [];
            return;
        }

        _debounceTimer = setTimeout(() => doSearch(q), DEBOUNCE);
    }

    async function doSearch(q) {
        try {
            const url = `${API_BASE}/api/search?q=${encodeURIComponent(q)}&limit=${MAX_DROP + 1}`;
            const res = await fetch(url);

            // Index is being built → wait briefly and retry
            if (res.status === 202) {
                setTimeout(() => { if (_searchInput.value.trim() === q) doSearch(q); }, 1500);
                return;
            }

            if (!res.ok) return;
            const data = await res.json();
            _currentResults = data.results || [];
            renderDropdown(q, _currentResults);
        } catch (e) {
            // On network error: leave dropdown empty
        }
    }

    /* ── Render dropdown ─────────────────────────────────── */

    function renderDropdown(q, results) {
        _activeIdx = -1;
        _dropdown.innerHTML = '';

        const visible = results.slice(0, MAX_DROP);

        if (visible.length === 0) {
            const _noMatch = (window.MPD_I18N
                ? window.MPD_I18N.t('nav.search_no_match', { query: escHtml(q) })
                : `No matches for „${escHtml(q)}"`);
            _dropdown.innerHTML = `<div class="mpd-drop-empty">${_noMatch}</div>`;
            showDropdown();
            return;
        }

        visible.forEach((r, i) => {
            const item = document.createElement('div');
            item.className = 'mpd-drop-item';
            item.dataset.idx = i;

            const thumbUrl = r.context_photo
                ? `${API_BASE}/api/thumbnail/${encodeURIComponent(r.space)}/${encodeURIComponent(r.album)}/${encodeURIComponent(r.context_photo)}?size=sm`
                : '';

            const stylePill = r.style !== 'default' && r.style !== 'description'
                ? `<span class="mpd-drop-style mpd-style-${r.style}">${r.style}</span>`
                : '';

            item.innerHTML = `
                <div class="mpd-drop-thumb">
                    ${thumbUrl ? `<img src="${thumbUrl}" alt="" loading="lazy"${(r.blurhash && window.MPDBlurHash) ? ` style="background-image:url('${window.MPDBlurHash.toDataURL(r.blurhash, 32, 32)}');background-size:cover"` : ''}>` : '<span class="mpd-drop-thumb-placeholder">📷</span>'}
                </div>
                <div class="mpd-drop-body">
                    <div class="mpd-drop-album">${escHtml(r.album_title)} <span class="mpd-drop-year">${r.year}</span>${stylePill}</div>
                    <div class="mpd-drop-snippet">${r.snippet}</div>
                </div>`;

            item.addEventListener('mousedown', (e) => {
                e.preventDefault(); // Prevents blur before click
                openResult(r);
            });
            item.addEventListener('mouseover', () => setActive(i));

            _dropdown.appendChild(item);
        });

        // "Show all results" link
        const footer = document.createElement('div');
        footer.className = 'mpd-drop-footer';
        const total = results.length;
        const extra = total > MAX_DROP ? ` (${total} gesamt)` : '';
        footer.innerHTML = `<a href="/search?q=${encodeURIComponent(q)}" class="mpd-drop-all">Alle Ergebnisse anzeigen${extra} →</a>`;
        _dropdown.appendChild(footer);

        showDropdown();
    }

    function showDropdown() {
        _dropdown.style.display = 'block';
    }

    function hideDropdown() {
        _dropdown.style.display = 'none';
        _activeIdx = -1;
    }

    /* ── Keyboard navigation ─────────────────────────────── */

    function onKeydown(e) {
        const items = _dropdown.querySelectorAll('.mpd-drop-item');

        if (e.key === 'Escape') {
            hideDropdown();
            _searchInput.blur();
            return;
        }

        if (e.key === 'ArrowDown') {
            e.preventDefault();
            setActive(Math.min(_activeIdx + 1, items.length - 1));
            return;
        }

        if (e.key === 'ArrowUp') {
            e.preventDefault();
            setActive(Math.max(_activeIdx - 1, -1));
            return;
        }

        if (e.key === 'Enter') {
            e.preventDefault();
            if (_activeIdx >= 0 && _activeIdx < _currentResults.length) {
                openResult(_currentResults[_activeIdx]);
            } else {
                const q = _searchInput.value.trim();
                if (q.length >= MIN_CHARS) {
                    window.location.href = `/search?q=${encodeURIComponent(q)}`;
                }
            }
        }
    }

    function setActive(idx) {
        const items = _dropdown.querySelectorAll('.mpd-drop-item');
        items.forEach(el => el.classList.remove('active'));
        _activeIdx = idx;
        if (idx >= 0 && idx < items.length) {
            items[idx].classList.add('active');
        }
    }

    /* ── Navigation ──────────────────────────────────────── */

    function openResult(r) {
        hideDropdown();
        let url = `/album.html?space=${encodeURIComponent(r.space)}&name=${encodeURIComponent(r.album)}`;
        if (r.element_id) url += `#element-${r.element_id}`;
        window.location.href = url;
    }

    /* ── Util ─────────────────────────────────────────────── */

    function escHtml(s) {
        return String(s)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;');
    }

    /* ── Start ────────────────────────────────────────────── */

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }

    // Can also be called after loadAlbums() (if the index isn't ready until then)
    window.mpdSearch = { init };
})();
