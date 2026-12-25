/* =========================================================
   SoniScript — lyrics.js
   The Lyrics screen: one place to listen, correct the words
   and fix the timing. A song keeps one file name; its status
   (Draft, Corrected, Synced) says how far it is.
   ========================================================= */
(function () {
    const $ = id => document.getElementById(id);
    const els = {
        panel: $('panel-lyrics'), list: $('lyrics-list'), count: $('file-count-badge'),
        search: $('lrc-search'), importInput: $('lyrics-import-input'),
        main: $('lyrics-main'), empty: $('lyrics-empty'), content: $('lyrics-content'),
        name: $('lyrics-filename'), chip: $('lyrics-status-chip'), dirty: $('lyrics-dirty'),
        revert: $('revert-btn'), del: $('delete-btn'), download: $('download-btn'), save: $('lyrics-save-btn'),
        audio: $('ly-audio'), audioInput: $('ly-audio-input'), audioName: $('ly-audio-name'),
        audioPick: $('ly-audio-pick-label'),
        folderPick: $('ly-folder-pick-label'), folderInput: $('ly-folder-input'),
        folderText: $('ly-folder-pick-text'),
        pasteBtn: $('ly-paste-btn'), shiftMinus: $('ly-shift-minus'), shiftPlus: $('ly-shift-plus'),
        shiftVal: $('ly-shift-val'), undo: $('ly-undo-btn'), addLine: $('ly-add-btn'),
        alignBox: $('auto-align-box'), reference: $('reference-lyrics'),
        alignCancel: $('ly-align-cancel'), alignGo: $('generate-review-btn'),
        review: $('alignment-review'), reviewRows: $('alignment-review-rows'),
        reviewSummary: $('alignment-summary'), reviewCancel: $('ly-review-cancel'),
        reviewApply: $('ly-review-apply'),
        rows: $('ly-rows'), lineInfo: $('ly-line-info'), stamp: $('ly-stamp-btn'), menu: $('ly-menu'),
    };
    if (!els.panel) return;

    const STATUS_LABEL = { draft: 'Draft', corrected: 'Corrected', synced: 'Synced' };
    const state = {
        files: [], current: null, lines: [], header: [], saved: '[]',
        undo: [], target: 0, active: -1, timingChanged: false, shift: 0,
        audioUrl: null, hasAudio: false, menuIndex: -1, opening: false,
    };

    // ----------------------------------------------------------------- helpers
    const round2 = value => Math.round(value * 100) / 100;

    function formatTime(seconds) {
        const total = Math.max(0, Math.round(seconds * 100));
        const minutes = Math.floor(total / 6000);
        const rest = total % 6000;
        return `${String(minutes).padStart(2, '0')}:${String(Math.floor(rest / 100)).padStart(2, '0')}.${String(rest % 100).padStart(2, '0')}`;
    }

    function formatClock(seconds) {
        const total = Math.max(0, Math.floor(seconds || 0));
        return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, '0')}`;
    }

    /** "1:23.45", "[01:23.45]", "83.4" → seconds, or null when unreadable. */
    function parseTime(text) {
        const value = String(text).trim().replace(/^\[|\]$/g, '');
        let match = value.match(/^(\d+):(\d{1,2})(?:[.:](\d+))?$/);
        if (match) {
            const seconds = Number(match[1]) * 60 + Number(match[2]) + (match[3] ? Number(`0.${match[3]}`) : 0);
            return Number(match[2]) < 60 ? round2(seconds) : null;
        }
        match = value.match(/^\d+(?:\.\d+)?$/);
        return match ? round2(Number(value)) : null;
    }

    function downloadName(name) {
        return name.replace(/_(modified|saved)(\.lrc)$/i, '$2');
    }

    async function api(path, options = {}) {
        const init = { ...options };
        if (init.json !== undefined) {
            init.body = JSON.stringify(init.json);
            init.headers = { 'Content-Type': 'application/json' };
            delete init.json;
        }
        const response = await fetch(path, init);
        if (response.status === 204) return null;
        const data = await response.json().catch(() => ({}));
        if (!response.ok) {
            const detail = Array.isArray(data.detail) ? 'The server could not read this request.' : data.detail;
            throw new Error(detail || 'Something went wrong. Please try again.');
        }
        return data;
    }

    const isDirty = () => Boolean(state.current) && JSON.stringify(state.lines) !== state.saved;

    /** True when the line times differ from the saved file (not just the words). */
    function timingDiffers() {
        const saved = JSON.parse(state.saved);
        return saved.length !== state.lines.length
            || saved.some((line, index) => line.seconds !== state.lines[index].seconds);
    }

    // ------------------------------------------------------------ file library
    async function loadList() {
        try {
            const data = await api('/api/lyrics', { cache: 'no-store' });
            state.files = data.files || [];
            renderList();
        } catch (error) {
            els.list.replaceChildren(emptyNote(error.message, true));
            els.count.style.display = 'none';
        }
    }

    function emptyNote(text, isError) {
        const note = document.createElement('p');
        note.className = 'empty-state';
        if (isError) note.style.color = 'var(--red)';
        note.textContent = text;
        return note;
    }

    function renderList() {
        const query = els.search.value.trim().toLowerCase();
        const shown = state.files.filter(file => file.name.toLowerCase().includes(query));
        els.count.textContent = query ? `${shown.length} / ${state.files.length}` : String(state.files.length);
        els.count.style.display = state.files.length ? '' : 'none';
        if (!state.files.length) {
            els.list.replaceChildren(emptyNote('No lyrics yet. Transcribe an MP3 or import an .lrc file.'));
            return;
        }
        if (!shown.length) {
            els.list.replaceChildren(emptyNote('No files match your search.'));
            return;
        }
        const counts = new Map();
        state.files.forEach(file => counts.set(file.name, (counts.get(file.name) || 0) + 1));
        els.list.replaceChildren(...shown.map((file, index) => {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'lrc-file-btn' + (state.current && state.current.id === file.id ? ' selected' : '');
            const number = document.createElement('span');
            number.className = 'lrc-file-num';
            number.textContent = String(index + 1);
            const name = document.createElement('span');
            name.className = 'lrc-file-name';
            name.textContent = file.name;
            if (window.sessionAudioFiles && window.sessionAudioFiles.has(audioKey(file.name))) {
                name.textContent = `♪ ${file.name}`;
                name.title = 'Audio for this song is ready on this device';
            }
            if (counts.get(file.name) > 1 && file.updated_at) {
                const when = document.createElement('small');
                when.className = 'lrc-file-when';
                when.textContent = new Date(file.updated_at).toLocaleString([], {
                    day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
                name.append(document.createElement('br'), when);
            }
            const chip = document.createElement('span');
            chip.className = `status-chip chip-${file.status}`;
            chip.textContent = STATUS_LABEL[file.status] || file.status;
            button.append(number, name, chip);
            button.addEventListener('click', () => openFile(file.id));
            return button;
        }));
    }

    async function openFile(id) {
        if (state.opening) return;
        // Clicking the open file again must not throw away unsaved edits.
        if (state.current && state.current.id === id && isDirty()) return;
        if (state.current && state.current.id !== id && isDirty()) {
            const discard = await askConfirm(
                `Discard your unsaved changes to ${state.current.name}?`, 'Discard changes');
            if (!discard) return;
        }
        state.opening = true;
        try {
            applyFile(await api(`/api/lyrics/${encodeURIComponent(id)}`, { cache: 'no-store' }), true);
        } catch (error) {
            toast(error.message, 'error');
        } finally {
            state.opening = false;
        }
    }

    /** Show a file the server just returned. `fresh` also resets audio and undo. */
    function applyFile(data, fresh) {
        state.current = { id: data.id, name: data.name, status: data.status, hasOriginal: data.has_original };
        state.header = data.header || [];
        state.lines = data.lines.map(line => ({ seconds: line.seconds, text: line.text }));
        state.saved = JSON.stringify(state.lines);
        state.timingChanged = false;
        if (fresh) {
            state.undo = [];
            state.target = 0;
            state.shift = 0;
            closeAlign();
            loadAudioFor(data);
        }
        state.target = Math.min(state.target, state.lines.length);
        els.empty.style.display = 'none';
        els.content.hidden = false;
        els.name.textContent = data.name;
        els.name.title = data.name;
        renderRows();
        refreshChrome();
        const listed = state.files.find(file => file.id === data.id);
        if (listed) listed.status = data.status;
        renderList();
        if (fresh && window.innerWidth <= 800) els.main.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }

    function closeFile() {
        state.current = null;
        state.lines = [];
        state.saved = '[]';
        setAudio(null, '');
        els.content.hidden = true;
        els.empty.style.display = 'flex';
        renderList();
    }

    function refreshChrome() {
        const current = state.current;
        if (!current) return;
        const dirty = isDirty();
        els.chip.className = `status-chip chip-${current.status}`;
        els.chip.textContent = STATUS_LABEL[current.status] || current.status;
        els.dirty.hidden = !dirty;
        els.save.disabled = !dirty;
        els.revert.hidden = !current.hasOriginal;
        els.undo.disabled = !state.undo.length;
        els.shiftVal.textContent = state.shift ? `${state.shift > 0 ? '+' : ''}${state.shift.toFixed(1)}s` : '0.0s';
        refreshStampLabel();
    }

    // ------------------------------------------------------------------- audio
    function audioKey(name) {
        return name.replace(/\.[^.]+$/, '').replace(/_(modified|saved)$/i, '').toLowerCase();
    }

    function setAudio(url, label, isObjectUrl) {
        if (state.audioUrl) URL.revokeObjectURL(state.audioUrl);
        state.audioUrl = isObjectUrl ? url : null;
        state.hasAudio = Boolean(url);
        els.audio.pause();
        if (url) els.audio.src = url; else els.audio.removeAttribute('src');
        els.audio.load();
        els.audioName.textContent = url ? label : 'No audio loaded. Choose the MP3 to listen and stamp.';
        els.audioPick.classList.toggle('btn-primary', !url);
        els.audioPick.classList.toggle('btn-ghost', Boolean(url));
        state.active = -1;
        refreshRowFlags();
    }

    const AUDIO_NAME = /\.(mp3|m4a|wav|ogg|flac|aac)$/i;

    /** The website cannot read the disk, so the visitor points it at their music once. */
    function refreshFolderPick() {
        const cloud = Boolean(window.appConfig && window.appConfig.cloud);
        els.folderPick.hidden = !cloud;      // the desktop version finds the MP3 itself
        const folders = 'webkitdirectory' in els.folderInput;
        if (folders) els.folderInput.setAttribute('webkitdirectory', '');
        else els.folderInput.removeAttribute('webkitdirectory');
        els.folderText.textContent = folders ? 'Choose music folder' : 'Choose several MP3s';
    }

    els.folderInput.addEventListener('change', () => {
        const files = Array.from(els.folderInput.files).filter(file => AUDIO_NAME.test(file.name));
        els.folderInput.value = '';
        if (!files.length) {
            toast('No audio files were found there.', 'error');
            return;
        }
        files.forEach(file => window.sessionAudioFiles.set(audioKey(file.name), file));
        const matched = state.files.filter(file => window.sessionAudioFiles.has(audioKey(file.name))).length;
        toast(`${files.length} audio file${files.length === 1 ? '' : 's'} ready on this device. `
            + `${matched} of your ${state.files.length} lyric file${state.files.length === 1 ? '' : 's'} `
            + `now ${matched === 1 ? 'has' : 'have'} audio. Nothing was uploaded.`, 'success');
        renderList();
        if (state.current && !state.hasAudio) {
            const file = window.sessionAudioFiles.get(audioKey(state.current.name));
            if (file) setAudio(URL.createObjectURL(file), file.name, true);
        }
    });

    function loadAudioFor(data) {
        refreshFolderPick();
        const remembered = window.sessionAudioFiles && window.sessionAudioFiles.get(audioKey(data.name));
        if (remembered) {
            setAudio(URL.createObjectURL(remembered), remembered.name, true);
        } else if (data.audio) {
            setAudio(`/stream_local_audio/${encodeURIComponent(data.audio)}`, `${data.audio} · from your Music folder`);
        } else {
            setAudio(null, '');
        }
    }

    els.audioInput.addEventListener('change', () => {
        const file = els.audioInput.files[0];
        els.audioInput.value = '';
        if (!file) return;
        if (!/\.(mp3|m4a|wav|ogg|flac|aac)$/i.test(file.name) && !file.type.startsWith('audio/')) {
            toast('Please choose an audio file such as an MP3.', 'error');
            return;
        }
        if (window.sessionAudioFiles && state.current) {
            window.sessionAudioFiles.set(audioKey(state.current.name), file);
        }
        setAudio(URL.createObjectURL(file), file.name, true);
    });

    els.audio.addEventListener('error', () => {
        if (!state.hasAudio) return;
        toast('This audio could not be played. Try choosing the MP3 again.', 'error');
        setAudio(null, '');
    });

    function playFrom(index) {
        if (!state.hasAudio) {
            toast('Choose the MP3 first, then you can play from any line.', 'info');
            return;
        }
        els.audio.currentTime = state.lines[index].seconds;
        els.audio.play().catch(() => {});
    }

    function findActive(time) {
        let best = -1;
        let bestSeconds = -1;
        state.lines.forEach((line, index) => {
            if (line.seconds <= time + 0.01 && line.seconds >= bestSeconds) {
                best = index;
                bestSeconds = line.seconds;
            }
        });
        return best;
    }

    function onTime() {
        refreshStampLabel();
        if (!state.hasAudio) return;
        const active = findActive(els.audio.currentTime);
        if (active === state.active) return;
        state.active = active;
        refreshRowFlags();
        const editing = els.rows.contains(document.activeElement) || state.menuIndex >= 0;
        if (active >= 0 && !els.audio.paused && !editing) {
            const row = els.rows.children[active];
            if (row) row.scrollIntoView({ block: 'center', behavior: 'smooth' });
        }
    }
    ['timeupdate', 'seeked', 'play'].forEach(name => els.audio.addEventListener(name, onTime));

    // -------------------------------------------------------------------- rows
    function renderRows() {
        els.rows.replaceChildren(...state.lines.map((line, index) => {
            const row = document.createElement('div');
            row.className = 'ly-row';
            row.dataset.i = String(index);

            const play = document.createElement('button');
            play.type = 'button';
            play.className = 'ly-play';
            play.textContent = '▶';
            play.title = 'Play from this line';
            play.setAttribute('aria-label', `Play from line ${index + 1}`);

            const time = document.createElement('input');
            time.className = 'ly-time';
            time.value = formatTime(line.seconds);
            time.spellcheck = false;
            time.autocomplete = 'off';
            time.setAttribute('aria-label', `Line ${index + 1} time`);
            time.title = 'Click to make this the next line to stamp';

            const text = document.createElement('input');
            text.className = 'ly-text';
            text.value = line.text;
            text.spellcheck = false;
            text.autocomplete = 'off';
            text.placeholder = 'Lyric text';
            text.setAttribute('aria-label', `Line ${index + 1} text`);

            const more = document.createElement('button');
            more.type = 'button';
            more.className = 'ly-more';
            more.textContent = '⋯';
            more.setAttribute('aria-label', `Line ${index + 1} options`);
            more.setAttribute('aria-haspopup', 'menu');

            row.append(play, time, text, more);
            return row;
        }));
        refreshRowFlags();
    }

    function refreshRowFlags() {
        const rows = els.rows.children;
        let previous = -Infinity;
        for (let index = 0; index < rows.length; index++) {
            const line = state.lines[index];
            if (!line) continue;
            const row = rows[index];
            row.classList.toggle('is-active', index === state.active);
            row.classList.toggle('is-target', index === state.target);
            row.classList.toggle('is-out-of-order', line.seconds < previous);
            previous = Math.max(previous, line.seconds);
            const time = row.children[1];
            if (document.activeElement !== time) time.value = formatTime(line.seconds);
        }
        els.lineInfo.textContent = state.lines.length
            ? `${state.lines.length} lines${state.active >= 0 ? ` · playing line ${state.active + 1}` : ''}`
              + (state.target < state.lines.length ? ` · next stamp: line ${state.target + 1}` : '')
            : '';
    }

    function rowIndex(element) {
        const row = element.closest('.ly-row');
        return row ? Number(row.dataset.i) : -1;
    }

    function focusText(index, caret) {
        const row = els.rows.children[index];
        if (!row) return;
        const input = row.children[2];
        input.focus();
        if (typeof caret === 'number') input.setSelectionRange(caret, caret);
        row.scrollIntoView({ block: 'nearest' });
    }

    function setTarget(index) {
        state.target = Math.max(0, Math.min(index, state.lines.length));
        refreshRowFlags();
        refreshStampLabel();
    }

    // -------------------------------------------------------- change tracking
    function pushUndo() {
        state.undo.push(JSON.stringify({ lines: state.lines, target: state.target, shift: state.shift }));
        if (state.undo.length > 200) state.undo.shift();
    }

    function undo() {
        const snapshot = state.undo.pop();
        if (!snapshot) return;
        const previous = JSON.parse(snapshot);
        state.lines = previous.lines;
        state.target = previous.target;
        state.shift = previous.shift;
        state.timingChanged = true;
        closeMenu();
        renderRows();
        refreshChrome();
    }

    /** Run a change to state.lines that can be undone. */
    function change(mutate, { timing = false, structural = false } = {}) {
        pushUndo();
        mutate();
        if (timing) state.timingChanged = true;
        if (structural) renderRows(); else refreshRowFlags();
        refreshChrome();
    }

    let typingRow = -1;
    els.rows.addEventListener('input', event => {
        if (!event.target.classList.contains('ly-text')) return;
        const index = rowIndex(event.target);
        if (typingRow !== index) {       // one undo step per visit to a line
            pushUndo();
            typingRow = index;
        }
        state.lines[index].text = event.target.value;
        refreshChrome();
    });

    els.rows.addEventListener('focusout', event => {
        if (event.target.classList.contains('ly-text')) typingRow = -1;
    });

    els.rows.addEventListener('change', event => {
        if (!event.target.classList.contains('ly-time')) return;
        const index = rowIndex(event.target);
        const seconds = parseTime(event.target.value);
        if (seconds === null) {
            event.target.value = formatTime(state.lines[index].seconds);
            toast('Write the time as minutes:seconds, for example 01:23.45.', 'error');
            return;
        }
        if (seconds !== state.lines[index].seconds) {
            change(() => { state.lines[index].seconds = seconds; }, { timing: true });
        }
        event.target.value = formatTime(seconds);
    });

    els.rows.addEventListener('keydown', event => {
        if (event.key !== 'Enter' || event.ctrlKey || event.metaKey) return;
        const index = rowIndex(event.target);
        if (event.target.classList.contains('ly-text')) {
            event.preventDefault();
            event.stopPropagation();
            if (index + 1 < state.lines.length) focusText(index + 1);
        } else if (event.target.classList.contains('ly-time')) {
            event.preventDefault();
            event.stopPropagation();
            event.target.blur();
        }
    });

    els.rows.addEventListener('click', event => {
        const index = rowIndex(event.target);
        if (index < 0) return;
        if (event.target.classList.contains('ly-time')) {
            // The stamp target is chosen on purpose, by the time box. Clicking
            // a line's words to correct them, or playing from it, leaves it alone.
            if (state.target !== index) setTarget(index);
        } else if (event.target.classList.contains('ly-play')) {
            playFrom(index);
            event.target.blur();      // so Enter stamps instead of pressing Play again
        } else if (event.target.classList.contains('ly-more')) {
            event.stopPropagation();
            if (state.menuIndex === index) closeMenu(); else openMenu(index, event.target);
        }
    });

    // --------------------------------------------------------------- line menu
    function openMenu(index, anchor) {
        state.menuIndex = index;
        const last = index === state.lines.length - 1;
        els.menu.querySelector('[data-act="merge"]').hidden = last;
        els.menu.querySelector('[data-act="delete"]').hidden = state.lines.length < 2;
        els.menu.hidden = false;
        const box = anchor.getBoundingClientRect();
        const height = els.menu.offsetHeight;
        const width = els.menu.offsetWidth;
        const top = box.bottom + height + 8 > window.innerHeight ? Math.max(8, box.top - height - 4) : box.bottom + 4;
        els.menu.style.top = `${top}px`;
        els.menu.style.left = `${Math.max(8, Math.min(box.right - width, window.innerWidth - width - 8))}px`;
        anchor.setAttribute('aria-expanded', 'true');
        els.menu.querySelector('button:not([hidden])').focus();
    }

    function closeMenu() {
        if (state.menuIndex < 0) return;
        const row = els.rows.children[state.menuIndex];
        if (row) row.children[3].removeAttribute('aria-expanded');
        state.menuIndex = -1;
        els.menu.hidden = true;
    }

    function midpoint(before, after, fallback) {
        return round2(after === undefined ? before + fallback : (before + after) / 2);
    }

    function splitLine(index) {
        const line = state.lines[index];
        const input = els.rows.children[index].children[2];
        let at = input.selectionStart;
        if (!(at > 0 && at < line.text.length)) {
            // No useful cursor position: split at the space nearest the middle.
            const middle = Math.floor(line.text.length / 2);
            const after = line.text.indexOf(' ', middle);
            const before = line.text.lastIndexOf(' ', middle);
            at = after < 0 ? before : before < 0 ? after : (after - middle <= middle - before ? after : before);
        }
        if (!(at > 0 && at < line.text.length)) {
            toast('Click inside the line where it should be split, then choose Split again.', 'info');
            return;
        }
        const next = state.lines[index + 1];
        change(() => {
            const second = { seconds: midpoint(line.seconds, next && next.seconds, 2), text: line.text.slice(at).trim() };
            line.text = line.text.slice(0, at).trim();
            state.lines.splice(index + 1, 0, second);
        }, { timing: true, structural: true });
        focusText(index + 1, 0);
    }

    els.menu.addEventListener('click', event => {
        const button = event.target.closest('button[data-act]');
        const index = state.menuIndex;
        if (!button || index < 0) return;
        const action = button.dataset.act;
        const line = state.lines[index];
        if (action === 'minus' || action === 'plus') {        // stays open for repeated taps
            change(() => { line.seconds = round2(Math.max(0, line.seconds + (action === 'plus' ? 0.1 : -0.1))); },
                { timing: true });
            return;
        }
        closeMenu();
        if (action === 'play') {
            playFrom(index);
        } else if (action === 'target') {
            setTarget(index);
        } else if (action === 'above') {
            const previous = state.lines[index - 1];
            const seconds = previous ? midpoint(previous.seconds, line.seconds) : round2(Math.max(0, line.seconds - 2));
            change(() => { state.lines.splice(index, 0, { seconds, text: '' }); }, { timing: true, structural: true });
            setTarget(index);
            focusText(index);
        } else if (action === 'below') {
            const next = state.lines[index + 1];
            change(() => {
                state.lines.splice(index + 1, 0, { seconds: midpoint(line.seconds, next && next.seconds, 3), text: '' });
            }, { timing: true, structural: true });
            setTarget(index + 1);
            focusText(index + 1);
        } else if (action === 'split') {
            splitLine(index);
        } else if (action === 'merge') {
            change(() => {
                line.text = `${line.text} ${state.lines[index + 1].text}`.trim();
                state.lines.splice(index + 1, 1);
            }, { timing: true, structural: true });
            focusText(index);
        } else if (action === 'now') {
            if (!state.hasAudio) return toast('Choose the MP3 first.', 'info');
            change(() => { line.seconds = round2(els.audio.currentTime); }, { timing: true });
        } else if (action === 'delete') {
            change(() => { state.lines.splice(index, 1); }, { timing: true, structural: true });
            setTarget(Math.min(state.target, state.lines.length));
        }
    });

    document.addEventListener('click', event => {
        if (state.menuIndex >= 0 && !els.menu.contains(event.target)) closeMenu();
    });
    els.rows.addEventListener('scroll', closeMenu);
    window.addEventListener('resize', closeMenu);

    // ------------------------------------------------------------ toolbar tools
    function shiftAll(delta) {
        if (!state.lines.length) return;
        change(() => {
            state.lines.forEach(line => { line.seconds = round2(Math.max(0, line.seconds + delta)); });
            state.shift = Math.round((state.shift + delta) * 10) / 10;
        }, { timing: true });
    }
    els.shiftMinus.addEventListener('click', () => shiftAll(-0.1));
    els.shiftPlus.addEventListener('click', () => shiftAll(0.1));
    els.undo.addEventListener('click', undo);

    els.addLine.addEventListener('click', () => {
        const last = state.lines[state.lines.length - 1];
        const seconds = state.hasAudio && els.audio.currentTime > (last ? last.seconds : 0)
            ? round2(els.audio.currentTime) : round2(last ? last.seconds + 3 : 0);
        change(() => { state.lines.push({ seconds, text: '' }); }, { timing: true, structural: true });
        setTarget(state.lines.length - 1);
        focusText(state.lines.length - 1);
    });

    function refreshStampLabel() {
        const index = state.target;
        const clock = state.hasAudio ? ` at ${formatClock(els.audio.currentTime)}` : '';
        els.stamp.textContent = !state.lines.length ? '🎯 Add a line first'
            : index < state.lines.length ? `🎯 Stamp line ${index + 1}${clock}`
            : '🎯 All lines stamped';
    }

    function stamp() {
        if (!state.current) return;
        if (!state.hasAudio) {
            toast('Choose the MP3 first, play it, then stamp each line as it starts.', 'info');
            return;
        }
        const index = state.target;
        if (index >= state.lines.length) {
            toast(state.lines.length ? 'Every line is stamped. Click a line to stamp it again.'
                : 'There are no lines yet. Press Add line, or Paste full lyrics.', 'info');
            return;
        }
        change(() => {
            state.lines[index].seconds = round2(els.audio.currentTime);
            state.target = index + 1;
        }, { timing: true });
        const next = els.rows.children[Math.min(index + 1, state.lines.length - 1)];
        if (next) next.scrollIntoView({ block: 'center', behavior: 'smooth' });
    }
    els.stamp.addEventListener('click', stamp);

    // ------------------------------------------------------- paste full lyrics
    function closeAlign() {
        els.alignBox.hidden = true;
        els.review.hidden = true;
        els.reviewRows.replaceChildren();
    }

    els.pasteBtn.addEventListener('click', () => {
        const show = els.alignBox.hidden;
        closeAlign();
        els.alignBox.hidden = !show;
        if (show) els.reference.focus();
    });
    els.alignCancel.addEventListener('click', closeAlign);
    els.reviewCancel.addEventListener('click', closeAlign);

    els.alignGo.addEventListener('click', async () => {
        if (!els.reference.value.trim()) {
            toast('Paste the complete lyrics first.', 'info');
            els.reference.focus();
            return;
        }
        els.alignGo.disabled = true;
        els.alignGo.textContent = 'Comparing…';
        try {
            const data = await api('/api/lyrics/align', {
                method: 'POST', json: { lines: state.lines, reference: els.reference.value },
            });
            els.reviewSummary.textContent =
                `Overall match: ${data.overall_confidence}% · ${data.lines.length} line times kept`;
            els.reviewRows.replaceChildren(...data.lines.map(line => {
                const level = line.confidence >= 70 ? 'high' : line.confidence >= 40 ? 'medium' : 'low';
                const row = document.createElement('div');
                row.className = `review-row confidence-${level}`;
                const meta = document.createElement('div');
                meta.className = 'review-meta';
                const stampText = document.createElement('span');
                stampText.textContent = line.timestamp_str;
                const pill = document.createElement('span');
                pill.className = 'confidence-pill';
                pill.textContent = `${line.confidence}%`;
                meta.append(stampText, pill);
                const original = document.createElement('div');
                original.className = 'review-original';
                original.textContent = line.original;
                const proposed = document.createElement('textarea');
                proposed.className = 'review-proposed';
                proposed.spellcheck = false;
                proposed.value = line.proposed;
                row.append(meta, original, proposed);
                return row;
            }));
            els.review.dataset.count = String(state.lines.length);
            els.review.hidden = false;
            els.review.scrollIntoView({ behavior: 'smooth', block: 'start' });
        } catch (error) {
            toast(error.message, 'error');
        } finally {
            els.alignGo.disabled = false;
            els.alignGo.textContent = 'Compare & review';
        }
    });

    els.reviewApply.addEventListener('click', () => {
        const proposals = [...els.reviewRows.querySelectorAll('.review-proposed')]
            .map(input => input.value.replace(/\s+/g, ' ').trim());
        if (proposals.length !== state.lines.length) {
            toast('The lines changed since this comparison. Compare again.', 'error');
            return;
        }
        change(() => { state.lines.forEach((line, index) => { line.text = proposals[index]; }); },
            { structural: true });
        closeAlign();
        toast('Lyrics applied. Review them, then press Save.', 'success');
    });

    // ------------------------------------------------- save, revert, download
    async function save() {
        if (!state.current || !isDirty()) return;
        const status = timingDiffers() || state.current.status === 'synced' ? 'synced' : 'corrected';
        els.save.disabled = true;
        els.save.textContent = 'Saving…';
        try {
            const scroll = els.rows.scrollTop;
            const data = await api(`/api/lyrics/${encodeURIComponent(state.current.id)}`, {
                method: 'PUT', json: { lines: state.lines, status },
            });
            applyFile(data, false);
            els.rows.scrollTop = scroll;
            toast(`Saved ${data.name}`, 'success');
        } catch (error) {
            toast(`Not saved: ${error.message}`, 'error');
        } finally {
            els.save.textContent = '💾 Save';
            refreshChrome();
        }
    }
    els.save.addEventListener('click', save);

    els.revert.addEventListener('click', async () => {
        if (!state.current) return;
        const sure = await askConfirm(
            `Go back to the original transcription of ${state.current.name}? ` +
            'Your corrected words and timing will be replaced.', 'Revert to original');
        if (!sure) return;
        try {
            const data = await api(`/api/lyrics/${encodeURIComponent(state.current.id)}/revert`, { method: 'POST' });
            state.target = 0;
            state.shift = 0;
            applyFile(data, false);
            state.undo = [];
            refreshChrome();
            toast('Original transcription restored.', 'success');
        } catch (error) {
            toast(error.message, 'error');
        }
    });

    els.del.addEventListener('click', async () => {
        if (!state.current) return;
        const sure = await askConfirm(
            `Delete ${state.current.name}? This cannot be undone.`, 'Delete');
        if (!sure) return;
        try {
            await api(`/api/lrc/${encodeURIComponent(state.current.id)}`, { method: 'DELETE' });
            toast(`Deleted ${state.current.name}`, 'success');
            closeFile();
            await loadList();
            if (window.loadUsage) window.loadUsage();
        } catch (error) {
            toast(`Not deleted: ${error.message}`, 'error');
        }
    });

    els.download.addEventListener('click', () => {
        if (!state.current) return;
        const body = [...state.header,
            ...state.lines.map(line => `[${formatTime(line.seconds)}] ${line.text.trim()}`.trimEnd())].join('\n');
        const url = URL.createObjectURL(new Blob([body], { type: 'text/plain;charset=utf-8' }));
        const link = document.createElement('a');
        link.href = url;
        link.download = downloadName(state.current.name);
        document.body.appendChild(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
    });

    els.importInput.addEventListener('change', async () => {
        const file = els.importInput.files[0];
        els.importInput.value = '';
        if (!file) return;
        if (!file.name.toLowerCase().endsWith('.lrc')) return toast('Choose a file that ends in .lrc.', 'error');
        if (file.size > 300000) return toast('This LRC file is too large.', 'error');
        try {
            const data = await api('/api/lyrics/import', {
                method: 'POST', json: { name: file.name, content: await file.text() },
            });
            await loadList();
            await openFile(data.id);
        } catch (error) {
            toast(error.message, 'error');
        }
    });

    els.search.addEventListener('input', renderList);
    $('lyrics-refresh-btn').addEventListener('click', loadList);

    // ---------------------------------------------------------------- keyboard
    document.addEventListener('keydown', event => {
        if (event.key === 'Escape' && state.menuIndex >= 0) {
            const row = els.rows.children[state.menuIndex];
            closeMenu();
            if (row) row.children[3].focus();
            return;
        }
        if (!els.panel.classList.contains('active') || !state.current) return;
        if (document.querySelector('dialog[open]')) return;
        const control = event.ctrlKey || event.metaKey;
        if (control && event.key.toLowerCase() === 's') {
            event.preventDefault();
            save();
            return;
        }
        if (control && event.key === 'Enter') {
            event.preventDefault();
            stamp();
            return;
        }
        const tag = event.target.tagName;
        if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || tag === 'BUTTON' || tag === 'A'
            || tag === 'AUDIO' || event.target.isContentEditable) return;
        if (event.key === 'Enter') {
            event.preventDefault();
            stamp();
        } else if (event.key === ' ' && state.hasAudio) {
            event.preventDefault();
            if (els.audio.paused) els.audio.play().catch(() => {}); else els.audio.pause();
        } else if (control && event.key.toLowerCase() === 'z') {
            event.preventDefault();
            undo();
        }
    });

    window.addEventListener('beforeunload', event => {
        if (!isDirty()) return;
        event.preventDefault();
        event.returnValue = '';
    });

    window.addEventListener('soniscript-auth-change', () => {
        if (els.panel.classList.contains('active')) loadList();
    });

    window.lyricsStudio = {
        show: loadList,
        open: async id => { await loadList(); await openFile(id); },
        // For automated checks.
        _state: state, _stamp: stamp, _save: save, _undo: undo,
    };
})();
