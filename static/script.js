/* =========================================================
   SoniScript — script.js
   Shared helpers, the Transcribe tab and the Tags tab.
   The Lyrics tab lives in lyrics.js.
   ========================================================= */

// ---------------------------------------------------------------------------
// Tab switching
// ---------------------------------------------------------------------------
function switchTab(name) {
    document.querySelectorAll('.tab').forEach(t => {
        t.classList.remove('active');
        t.setAttribute('aria-selected', 'false');
    });
    document.querySelectorAll('.tab-panel').forEach(p => { p.style.display = 'none'; p.classList.remove('active'); });

    const tab = document.getElementById(`tab-${name}`);
    tab.classList.add('active');
    tab.setAttribute('aria-selected', 'true');
    const panel = document.getElementById(`panel-${name}`);
    panel.style.display = 'flex';
    panel.classList.add('active');

    if (name === 'lyrics' && window.lyricsStudio) window.lyricsStudio.show();
    if (name === 'tags') loadTagMp3List();
}

// ---------------------------------------------------------------------------
// Messages: short notices and yes/no questions inside the page
// ---------------------------------------------------------------------------
function toast(message, type = 'info', milliseconds = 4500) {
    const stack = document.getElementById('toast-stack');
    if (!stack) return;
    const note = document.createElement('div');
    note.className = `toast toast-${type}`;
    note.textContent = message;
    note.addEventListener('click', () => note.remove());
    stack.appendChild(note);
    while (stack.children.length > 4) stack.firstChild.remove();
    setTimeout(() => note.remove(), type === 'error' ? Math.max(milliseconds, 7000) : milliseconds);
}

function askConfirm(message, okLabel = 'OK') {
    const dialog = document.getElementById('confirm-modal');
    const ok = document.getElementById('confirm-ok');
    const cancel = document.getElementById('confirm-cancel');
    document.getElementById('confirm-message').textContent = message;
    ok.textContent = okLabel;
    return new Promise(resolve => {
        const finish = answer => {
            ok.removeEventListener('click', yes);
            cancel.removeEventListener('click', no);
            dialog.removeEventListener('close', closed);
            if (dialog.open) dialog.close();
            resolve(answer);
        };
        const yes = () => finish(true);
        const no = () => finish(false);
        // A dialog reports "closed" a moment after it closes. Ignore a late
        // report from the previous question while this one is on screen.
        const closed = () => { if (!dialog.open) finish(false); };
        ok.addEventListener('click', yes);
        cancel.addEventListener('click', no);
        dialog.addEventListener('close', closed);
        dialog.showModal();
        cancel.focus();
    });
}

// ---------------------------------------------------------------------------
// Tab 1 ...Drop zone and queue
// ---------------------------------------------------------------------------
const dropZone = document.getElementById('drop-zone');
const fileInput = document.getElementById('file-input');
const queueCard = document.getElementById('queue-card');
const fileQueue = document.getElementById('file-queue');
const transcribeBtn = document.getElementById('transcribe-btn');
const queueSummary = document.getElementById('queue-summary');
const queueProgress = document.getElementById('queue-progress');
const queueProgressBar = document.getElementById('queue-progress-bar');

/** Each entry: {id, file, state, problem, duration, result, el} */
let queue = [];
let queueSeq = 0;
let queueRunning = false;
// MP3s picked in this visit, so the Lyrics tab can play them without uploading.
window.sessionAudioFiles = new Map();

function audioFileKey(name) {
    return name.replace(/\.[^.]+$/, '').replace(/_(modified|saved)$/i, '').toLowerCase();
}

function formatFileSize(bytes) {
    return `${(bytes / 1048576).toFixed(1)} MB`;
}

function formatClock(seconds) {
    const total = Math.max(0, Math.round(seconds || 0));
    return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, '0')}`;
}

function readAudioDuration(file) {
    return new Promise(resolve => {
        const url = URL.createObjectURL(file);
        const probe = new Audio();
        const done = value => { URL.revokeObjectURL(url); resolve(value); };
        const timer = setTimeout(() => done(null), 8000);
        probe.preload = 'metadata';
        probe.onloadedmetadata = () => { clearTimeout(timer); done(Number.isFinite(probe.duration) ? probe.duration : null); };
        probe.onerror = () => { clearTimeout(timer); done(null); };
        probe.src = url;
    });
}

/** Upload limits that apply on the website; null on the desktop version. */
function queueLimits() {
    const config = window.appConfig;
    if (!config?.cloud) return null;
    const usage = window.lastUsage;
    const tier = config.limits?.[usage && usage.account_type !== 'guest' ? 'registered' : 'guest'] || {};
    return {
        maxBytes: (config.limits?.max_file_mb || 25) * 1048576,
        maxSeconds: usage?.max_audio_seconds || (tier.max_minutes || 10) * 60,
        remaining: usage ? usage.remaining : null,
    };
}

function checkQueueItem(item) {
    const limits = queueLimits();
    item.problem = null;
    if (!limits) return;
    if (item.file.size > limits.maxBytes) {
        item.problem = ['Too large', `${formatFileSize(item.file.size)} · the maximum is ${formatFileSize(limits.maxBytes)}`];
    } else if (item.duration && item.duration > limits.maxSeconds + 1) {
        item.problem = ['Too long', `${formatClock(item.duration)} · the maximum is ${formatClock(limits.maxSeconds)}`];
    }
}

dropZone.addEventListener('dragover', e => { e.preventDefault(); dropZone.classList.add('dragover'); });
dropZone.addEventListener('dragleave', () => dropZone.classList.remove('dragover'));
dropZone.addEventListener('drop', e => {
    e.preventDefault();
    dropZone.classList.remove('dragover');
    addFiles([...e.dataTransfer.files]);
});
dropZone.addEventListener('click', () => fileInput.click());
fileInput.addEventListener('change', e => addFiles([...e.target.files]));

function addFiles(files) {
    const mp3s = files.filter(f => f.name.toLowerCase().endsWith('.mp3'));
    fileInput.value = '';
    if (!mp3s.length) { toast('Please choose MP3 files.', 'error'); return; }

    mp3s.forEach(file => {
        if (queue.find(q => q.file.name === file.name && q.file.size === file.size)) return; // skip duplicates
        const item = { id: ++queueSeq, file, state: 'waiting', problem: null, duration: null, result: null, el: null };
        queue.push(item);
        window.sessionAudioFiles.set(audioFileKey(file.name), file);
        renderQueueItem(item);
        readAudioDuration(file).then(duration => {
            item.duration = duration;
            refreshQueueItem(item);
            updateQueueSummary();
        });
    });

    queueCard.style.display = 'block';
    updateQueueSummary();
}

function renderQueueItem(item) {
    const row = document.createElement('div');
    row.className = 'queue-item';
    const icon = document.createElement('span');
    icon.className = 'queue-item-icon';
    icon.textContent = '🎵';
    const text = document.createElement('div');
    text.className = 'queue-item-text';
    const name = document.createElement('span');
    name.className = 'queue-item-name';
    name.textContent = item.file.name;
    name.title = item.file.name;
    const note = document.createElement('span');
    note.className = 'queue-item-note';
    text.append(name, note);
    const badge = document.createElement('span');
    badge.className = 'status-badge';
    const open = document.createElement('button');
    open.type = 'button';
    open.className = 'btn btn-primary queue-open-btn';
    open.textContent = 'Open';
    open.hidden = true;
    open.addEventListener('click', () => openQueueResult(item));
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'btn btn-ghost icon-btn queue-remove-btn';
    remove.textContent = '✕';
    remove.title = 'Remove from the queue';
    remove.setAttribute('aria-label', `Remove ${item.file.name}`);
    remove.addEventListener('click', () => removeQueueItem(item));
    row.append(icon, text, badge, open, remove);
    item.el = { row, note, badge, open, remove };
    fileQueue.appendChild(row);
    refreshQueueItem(item);
}

function refreshQueueItem(item, message) {
    if (!item.el) return;
    if (item.state === 'waiting') checkQueueItem(item);
    const details = [formatFileSize(item.file.size)];
    if (item.duration) details.push(formatClock(item.duration));
    let badge = 'Waiting', cls = 'status-waiting', note = details.join(' · '), bad = false;
    if (item.state === 'waiting' && item.problem) {
        [badge, note] = item.problem; cls = 'status-error'; bad = true;
    } else if (item.state === 'running') {
        badge = 'Transcribing…'; cls = 'status-running';
    } else if (item.state === 'done') {
        badge = 'Done'; cls = 'status-done'; note = message || item.el.note.textContent;
    } else if (item.state === 'error') {
        badge = 'Error'; cls = 'status-error'; note = message || item.el.note.textContent; bad = true;
    } else if (item.state === 'skipped') {
        badge = 'Skipped'; cls = 'status-waiting'; note = message || item.el.note.textContent;
    }
    item.el.badge.className = `status-badge ${cls}`;
    item.el.badge.textContent = badge;
    item.el.note.textContent = note;
    item.el.note.classList.toggle('is-error', bad);
    item.el.open.hidden = item.state !== 'done';
    item.el.remove.disabled = item.state === 'running';
}

function isQueueItemReady(item) {
    return !item.problem && (item.state === 'waiting' || item.state === 'error' || item.state === 'skipped');
}

function updateQueueSummary(running) {
    if (!queueSummary) return;
    const ready = queue.filter(isQueueItemReady).length;
    const limits = queueLimits();
    transcribeBtn.disabled = queueRunning || !ready;
    if (running) { queueSummary.textContent = running; return; }
    const parts = [`${queue.length} file${queue.length === 1 ? '' : 's'}`];
    const blocked = queue.filter(item => item.state === 'waiting' && item.problem).length;
    if (blocked) parts.push(`${blocked} cannot be uploaded`);
    if (limits && limits.remaining !== null) {
        parts.push(`${limits.remaining} transcription${limits.remaining === 1 ? '' : 's'} left today`);
        if (ready > limits.remaining) {
            parts.push(limits.remaining
                ? `only the first ${limits.remaining} will run today`
                : 'nothing more can run until the daily reset');
        }
    }
    queueSummary.textContent = parts.join(' · ');
}

function removeQueueItem(item) {
    if (item.state === 'running') return;
    queue = queue.filter(other => other !== item);
    item.el.row.remove();
    if (!queue.length) queueCard.style.display = 'none';
    updateQueueSummary();
}

function openQueueResult(item) {
    if (!item.result) return;
    switchTab('lyrics');
    window.lyricsStudio.open(item.result.id || item.result.filename);
}

let usageRequest = null;

function formatUsageDuration(seconds) {
    const total = Math.max(0, Number(seconds) || 0);
    if (total < 60) return `${total}s`;
    const minutes = Math.floor(total / 60);
    const remainder = total % 60;
    return remainder ? `${minutes}m ${remainder}s` : `${minutes}m`;
}

function formatResetCountdown(resetAt) {
    const milliseconds = new Date(resetAt).getTime() - Date.now();
    if (milliseconds <= 0) return 'Resetting now';
    const totalMinutes = Math.ceil(milliseconds / 60000);
    const hours = Math.floor(totalMinutes / 60);
    const minutes = totalMinutes % 60;
    return `Resets in ${hours}h ${minutes}m (${new Date(resetAt).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })})`;
}

function renderUsage(data) {
    window.lastUsage = data;
    const usedPercent = data.limit ? Math.min(100, Math.round(data.used / data.limit * 100)) : 0;
    document.getElementById('usage-account-label').textContent = data.account_type === 'guest'
        ? 'Guest allowance · private to this browser session'
        : 'Signed-in allowance · private to your account';
    document.getElementById('usage-remaining').textContent = `${data.remaining} of ${data.limit}`;
    document.getElementById('usage-used').textContent = `${data.used} of ${data.limit}`;
    document.getElementById('usage-audio').textContent = formatUsageDuration(data.audio_seconds_today);
    document.getElementById('usage-max').textContent = formatUsageDuration(data.max_audio_seconds);
    document.getElementById('usage-progress-bar').style.width = `${usedPercent}%`;
    document.getElementById('usage-progress').setAttribute('aria-valuenow', String(usedPercent));
    document.getElementById('usage-reset').textContent = formatResetCountdown(data.reset_at);
    document.getElementById('usage-files').textContent = String(data.saved_files);
    document.getElementById('usage-storage').textContent = data.retention_days
        ? `Expires after ${data.retention_days} days`
        : 'Private · kept until deleted';
    if (data.next_expiry_at) {
        document.getElementById('usage-storage').textContent += ` · next ${new Date(data.next_expiry_at).toLocaleDateString()}`;
    }

    const shared = data.shared_service;
    const status = document.getElementById('usage-service-status');
    status.textContent = shared.status;
    status.className = `service-status ${shared.status === 'Busy' ? 'busy' : shared.status === 'Limit reached' ? 'limited' : ''}`;
    document.getElementById('usage-hour').textContent = `${shared.hourly_percent}%`;
    document.getElementById('usage-day').textContent = `${shared.daily_percent}%`;
    document.getElementById('usage-hour-bar').style.width = `${shared.hourly_percent}%`;
    document.getElementById('usage-day-bar').style.width = `${shared.daily_percent}%`;
    document.getElementById('usage-loading').hidden = true;
    document.getElementById('usage-error').hidden = true;
    document.getElementById('usage-content').hidden = false;
}

async function loadUsage() {
    // Quotas only exist where there are accounts; the desktop version has none.
    if (!window.appConfig?.accounts_enabled) {
        document.getElementById('usage-card').hidden = true;
        return;
    }
    if (usageRequest) return usageRequest;
    const refresh = document.getElementById('usage-refresh');
    const error = document.getElementById('usage-error');
    if (refresh) refresh.disabled = true;
    usageRequest = (async () => {
        try {
            const response = await fetch('/api/usage', { cache: 'no-store' });
            const data = await response.json().catch(() => ({}));
            if (!response.ok) throw new Error(data.detail || 'Usage information is unavailable.');
            renderUsage(data);
            if (typeof updateQueueSummary === 'function') { queue.forEach(item => refreshQueueItem(item)); updateQueueSummary(); }
        } catch (problem) {
            document.getElementById('usage-loading').hidden = true;
            error.textContent = problem.message;
            error.hidden = false;
        } finally {
            usageRequest = null;
            if (refresh) refresh.disabled = false;
        }
    })();
    return usageRequest;
}

window.loadUsage = loadUsage;
window.addEventListener('soniscript-auth-change', loadUsage);
// Hide the controls that only work in the other mode (cloud vs desktop).
function applyModeUi() {
    const cloud = Boolean(window.appConfig?.cloud);
    document.querySelectorAll('.tag-upload-button, .tag-upload-hint, #tags-download-btn')
        .forEach(element => { element.hidden = !cloud; });
    const hint = document.getElementById('queue-hint');
    if (hint && cloud) hint.textContent += ' Files are saved privately to your account; download important ones as a backup.';
}
if (window.authReady) window.authReady.then(() => { applyModeUi(); loadUsage(); });

function clearQueue() {
    if (queueRunning) return;
    queue = [];
    fileQueue.innerHTML = '';
    queueCard.style.display = 'none';
}

// ---------------------------------------------------------------------------
// Tab 1 ...Transcription loop
// ---------------------------------------------------------------------------
async function transcribeAll() {
    if (queueRunning) return;
    let todo = queue.filter(isQueueItemReady);
    if (!todo.length) return;

    // Website: nothing left today, so do not upload anything just to be refused.
    if (window.appConfig?.cloud && window.lastUsage?.remaining === 0) {
        toast('Today’s transcriptions are used up. Your files stay in the list; try again after the daily reset.', 'info');
        return;
    }

    // Desktop: a song keeps one LRC file, so transcribing it again would
    // replace words and timing the user already fixed. Ask first.
    if (!window.appConfig?.cloud) {
        let existing = [];
        try {
            existing = (await (await fetch('/api/lyrics', { cache: 'no-store' })).json()).files || [];
        } catch (problem) { /* the server refuses below if it matters */ }
        const worked = new Map(existing.filter(f => f.status !== 'draft').map(f => [f.name.toLowerCase(), f]));
        const clash = todo.filter(item => worked.has(item.file.name.replace(/\.mp3$/i, '.lrc').toLowerCase()));
        if (clash.length) {
            const names = clash.slice(0, 3).map(item => item.file.name.replace(/\.mp3$/i, '.lrc')).join(', ');
            const replace = await askConfirm(
                `${clash.length === 1 ? 'This song already has' : `${clash.length} songs already have`} ` +
                `lyrics you corrected (${names}${clash.length > 3 ? '…' : ''}). ` +
                'Transcribing again replaces them with a new draft.', 'Replace them');
            clash.forEach(item => {
                item.replace = replace;
                if (!replace) {
                    item.state = 'skipped';
                    refreshQueueItem(item, 'Not sent: your corrected lyrics were kept.');
                }
            });
            if (!replace) todo = todo.filter(item => !clash.includes(item));
            if (!todo.length) { updateQueueSummary(); return; }
        }
    }

    queueRunning = true;
    transcribeBtn.disabled = true;
    document.getElementById('clear-queue-btn').disabled = true;
    queueProgress.hidden = false;
    let finished = 0;
    let stopReason = '';

    for (const item of todo) {
        if (!queue.includes(item)) { finished++; continue; }   // removed while waiting
        if (stopReason) {
            item.state = 'skipped';
            refreshQueueItem(item, stopReason);
            finished++;
            continue;
        }
        item.state = 'running';
        refreshQueueItem(item);
        updateQueueSummary(`Transcribing ${finished + 1} of ${todo.length}…`);
        queueProgressBar.style.width = `${Math.round(finished / todo.length * 100)}%`;

        try {
            const formData = new FormData();
            formData.append('audio_file', item.file);
            if (item.replace) formData.append('replace', '1');

            const res = await fetch('/transcribe', { method: 'POST', body: formData });
            if (!res.ok) {
                const err = await res.json().catch(() => ({ detail: 'Unknown error' }));
                throw new Error(err.detail || 'Server error');
            }
            item.result = await res.json();
            item.state = 'done';
            const count = item.result.lines_count;
            refreshQueueItem(item, `Saved as ${item.result.filename} · ${count} line${count === 1 ? '' : 's'}`);
            // That was the last one for today: keep the rest instead of sending them to be refused.
            if (item.result.usage?.remaining === 0) stopReason = 'Not sent: today’s limit was reached.';
        } catch (err) {
            console.error(err);
            item.state = 'error';
            // Guests also share an allowance per network, which the usage card cannot show.
            const shared = /limit reached for this network/i.test(err.message);
            refreshQueueItem(item, shared
                ? 'Guests on this network have used today’s shared allowance. Sign in for your own, or try again after the daily reset.'
                : err.message);
            // No point sending the rest once today's allowance is used up.
            if (/limit reached/i.test(err.message)) stopReason = 'Not sent: today’s limit was reached.';
        }
        finished++;
        queueProgressBar.style.width = `${Math.round(finished / todo.length * 100)}%`;
    }

    queueRunning = false;
    document.getElementById('clear-queue-btn').disabled = false;
    queueProgress.hidden = true;
    queueProgressBar.style.width = '0%';
    await loadUsage();
    updateQueueSummary();
    const done = todo.filter(item => item.state === 'done').length;
    toast(`${done} of ${todo.length} file${todo.length === 1 ? '' : 's'} transcribed.`, done === todo.length ? 'success' : 'info');
}

// ---------------------------------------------------------------------------
// Utility
// ---------------------------------------------------------------------------
function escHtml(str) {
    return String(str).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

/** On a phone the editor sits below the file list, so bring it into view. */
function revealMobileWorkspace(element) {
    if (!element || !window.matchMedia('(max-width: 800px)').matches) return;
    window.requestAnimationFrame(() => {
        element.scrollIntoView({ behavior: 'smooth', block: 'start' });
    });
}

// ---------------------------------------------------------------------------
// Sidebar resize
// ---------------------------------------------------------------------------
(function setupSidebarResize() {
    const resizer = document.getElementById('sidebar-resizer');
    const sidebar = document.getElementById('editor-sidebar');
    if (!resizer || !sidebar) return;

    let startX, startW;

    resizer.addEventListener('mousedown', e => {
        e.preventDefault();
        startX = e.clientX;
        startW = sidebar.getBoundingClientRect().width;
        resizer.classList.add('dragging');
        document.body.style.cursor = 'col-resize';
        document.body.style.userSelect = 'none';

        function onMove(e) {
            const delta = e.clientX - startX;
            const newW = Math.max(300, Math.min(520, startW + delta));
            sidebar.style.flex = `0 0 ${newW}px`;
        }

        function onUp() {
            resizer.classList.remove('dragging');
            document.body.style.cursor = '';
            document.body.style.userSelect = '';
            document.removeEventListener('mousemove', onMove);
            document.removeEventListener('mouseup', onUp);
        }

        document.addEventListener('mousemove', onMove);
        document.addEventListener('mouseup', onUp);
    });
})();

// ===========================================================================
// Tab 4 ...Tag Manager
// ===========================================================================

// --- State ---
let tagCurrentFile = null;    // filename currently loaded
let tagCurrentToken = null;   // private temporary cloud upload token
let tagDownloadName = null;
let tagUploadedData = null;
let tagCoverData   = '';      // base64 data-URL or '' if no new cover
let tagCoverRemoved = false;  // true if user clicked Remove
/** @type {Array<{filename,title,artist,album}>} */
let allTagFiles = [];

// --- DOM ---
const tagsMp3List    = document.getElementById('tags-mp3-list');
const tagsCountBadge = document.getElementById('tags-count-badge');
const tagsSearch     = document.getElementById('tags-search');
const tagsEmpty      = document.getElementById('tags-empty');
const tagsContent    = document.getElementById('tags-content');
const tagsFilename   = document.getElementById('tags-filename');
const tagsSaveBtn    = document.getElementById('tags-save-btn');
const tagsRenameBtn  = document.getElementById('tags-rename-btn');
const tagsStatus     = document.getElementById('tags-status');
const tagTitle       = document.getElementById('tag-title');
const tagArtist      = document.getElementById('tag-artist');
const tagAlbum       = document.getElementById('tag-album');
const tagYear        = document.getElementById('tag-year');
const tagGenre       = document.getElementById('tag-genre');
const coverArtImg    = document.getElementById('cover-art-img');
const coverPlaceholder = document.getElementById('cover-placeholder');
const coverRemoveBtn = document.getElementById('cover-remove-btn');
const coverFileInput = document.getElementById('cover-file-input');
const metaSearchInput = document.getElementById('meta-search-input');
const metaResults    = document.getElementById('meta-results');
const ytUrlInput     = document.getElementById('yt-url-input');
const ytStatus       = document.getElementById('yt-status');
const metaSearchBtn  = document.getElementById('meta-search-btn');
const ytFetchBtn     = document.getElementById('yt-fetch-btn');

// --- Load MP3 list ---
async function loadTagMp3List() {
    if (window.appConfig?.cloud) {
        if (!tagCurrentToken) {
            tagsMp3List.innerHTML = '<p class="empty-state">Choose an MP3 from your device above.</p>';
            tagsCountBadge.style.display = 'none';
        }
        return;
    }
    tagsMp3List.innerHTML = '<p class="empty-state">Loading</p>';
    tagsCountBadge.style.display = 'none';
    try {
        const res  = await fetch('/list_all_mp3');
        const data = await res.json();
        allTagFiles = data.files || [];
        renderTagMp3List(allTagFiles);
    } catch (e) {
        tagsMp3List.innerHTML = '<p class="empty-state" style="color:var(--red)">Failed to load MP3s.</p>';
    }
}

async function uploadTagMp3(input) {
    const file = input.files[0];
    if (!file) return;
    if (!file.name.toLowerCase().endsWith('.mp3')) {
        input.value = '';
        return toast('Please choose an MP3 file.', 'error');
    }
    tagsMp3List.innerHTML = '<p class="empty-state">Uploading MP3...</p>';
    const formData = new FormData();
    formData.append('audio_file', file);
    try {
        const response = await fetch('/api/tag/upload', { method: 'POST', body: formData });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(data.detail || 'Upload failed.');
        tagCurrentToken = data.token;
        tagCurrentFile = data.filename;
        tagDownloadName = data.filename;
        tagUploadedData = data;
        allTagFiles = [{ filename: data.filename, title: data.title || '', artist: data.artist || '', album: data.album || '' }];
        renderTagMp3List(allTagFiles);
        const button = tagsMp3List.querySelector('.tag-mp3-btn');
        applyTagData(data, button);
    } catch (error) {
        tagsMp3List.innerHTML = `<p class="empty-state" style="color:var(--red)">${escHtml(error.message)}</p>`;
    } finally {
        input.value = '';
    }
}

function renderTagMp3List(files) {
    tagsMp3List.innerHTML = '';
    // Preserved search field in renderTagMp3List
    if (!files.length) {
        tagsCountBadge.style.display = 'none';
        tagsMp3List.innerHTML = '<p class="empty-state">No MP3 files found in Music folder.</p>';
        return;
    }
    tagsCountBadge.textContent = `${files.length} file${files.length !== 1 ? 's' : ''}`;
    tagsCountBadge.style.display = '';
    files.forEach((item, idx) => {
        const btn = makeTagMp3Btn(item, idx + 1);
        if (tagCurrentFile === item.filename) { btn.classList.add('selected'); }
        tagsMp3List.appendChild(btn);
    });
    if (tagsSearch && tagsSearch.value.trim()) { filterTagList(tagsSearch.value); }
}

function makeTagMp3Btn(item, num) {
    const btn = document.createElement('button');
    btn.className = 'lrc-file-btn tag-mp3-btn';
    btn.dataset.filename = item.filename;
    btn.title = item.filename;
    const displayTitle  = item.title  || item.filename.replace(/\.mp3$/i, '');
    const displayArtist = item.artist || '';
    btn.innerHTML = `
        <span class="lrc-file-num">${num}</span>
        <span class="lrc-file-name">
            <span class="tag-btn-title">${escHtml(displayTitle)}</span>
            ${displayArtist ? `<span class="tag-btn-artist">${escHtml(displayArtist)}</span>` : ''}
        </span>`;
    btn.onclick = () => tagCurrentToken && tagUploadedData
        ? applyTagData(tagUploadedData, btn)
        : openTagFile(item.filename, btn);
    return btn;
}

function filterTagList(query) {
    const q = query.trim().toLowerCase();
    let visible = 0;
    tagsMp3List.querySelectorAll('.tag-mp3-btn').forEach(btn => {
        const match = !q || btn.dataset.filename.toLowerCase().includes(q) ||
                      btn.textContent.toLowerCase().includes(q);
        btn.style.display = match ? '' : 'none';
        if (match) visible++;
    });
    if (allTagFiles.length) {
        tagsCountBadge.textContent = q
            ? `${visible} / ${allTagFiles.length}`
            : `${allTagFiles.length} file${allTagFiles.length !== 1 ? 's' : ''}`;
    }
}

// --- Open & load a single file's tags ---
async function openTagFile(filename, btnEl) {
    document.querySelectorAll('.tag-mp3-btn').forEach(b => b.classList.remove('selected'));
    if (btnEl) btnEl.classList.add('selected');
    tagCurrentFile = filename;

    tagsEmpty.style.display   = 'none';
    tagsContent.style.display = 'flex';
    tagsFilename.textContent  = filename;
    setTagsStatus('Loading tags...', '');

    // Reset cover state
    tagCoverData    = '';
    tagCoverRemoved = false;
    resetCoverDisplay();

    try {
        const res  = await fetch(`/get_tags/${encodeURIComponent(filename)}`);
        if (!res.ok) throw new Error('Could not load tags.');
        const data = await res.json();

        tagTitle.value  = data.title  || '';
        tagArtist.value = data.artist || '';
        tagAlbum.value  = data.album  || '';
        tagYear.value   = data.year   || '';
        tagGenre.value  = data.genre  || '';

        if (data.cover_data) {
            showCover(data.cover_data);
        }

        // Pre-fill metadata search with artist + title
        const autoQ = [data.artist, data.title].filter(Boolean).join(' ');
        if (metaSearchInput && autoQ) metaSearchInput.value = autoQ;
        metaResults.innerHTML = '';
        setTagsStatus('', '');
        revealMobileWorkspace(document.getElementById('tags-main'));
    } catch (e) {
        setTagsStatus(`Error: ${e.message}`, 'error');
    }
}

function applyTagData(data, btnEl) {
    document.querySelectorAll('.tag-mp3-btn').forEach(button => button.classList.remove('selected'));
    if (btnEl) btnEl.classList.add('selected');
    tagsEmpty.style.display = 'none';
    tagsContent.style.display = 'flex';
    tagsFilename.textContent = data.filename;
    tagTitle.value = data.title || '';
    tagArtist.value = data.artist || '';
    tagAlbum.value = data.album || '';
    tagYear.value = data.year || '';
    tagGenre.value = data.genre || '';
    tagCoverData = '';
    tagCoverRemoved = false;
    resetCoverDisplay();
    if (data.cover_data) showCover(data.cover_data);
    const autoQuery = [data.artist, data.title].filter(Boolean).join(' ');
    if (metaSearchInput && autoQuery) metaSearchInput.value = autoQuery;
    metaResults.innerHTML = '';
    setTagsStatus('Ready to edit. Download the MP3 when finished.', 'success');
    revealMobileWorkspace(document.getElementById('tags-main'));
}

// --- Cover art helpers ---
function showCover(src) {
    coverArtImg.src     = src;
    coverArtImg.style.display  = '';
    coverPlaceholder.style.display = 'none';
    coverRemoveBtn.style.display   = '';
}

function resetCoverDisplay() {
    coverArtImg.src    = '';
    coverArtImg.style.display  = 'none';
    coverPlaceholder.style.display = '';
    coverRemoveBtn.style.display   = 'none';
    if (coverFileInput) coverFileInput.value = '';
}

function onCoverPicked(input) {
    const file = input.files[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = (e) => {
        const img = new Image();
        img.onload = () => {
            const canvas = document.createElement('canvas');
            canvas.width = img.width;
            canvas.height = img.height;
            const ctx = canvas.getContext('2d');
            ctx.drawImage(img, 0, 0);
            
            // Forcibly transcode any image format (AVIF, WebP, PNG) to extremely compatible JPEG
            tagCoverData = canvas.toDataURL('image/jpeg', 0.9);
            tagCoverRemoved = false;
            showCover(tagCoverData);
        };
        img.src = e.target.result;
    };
    reader.readAsDataURL(file);
}

function removeCover() {
    tagCoverData    = '';
    tagCoverRemoved = true;
    resetCoverDisplay();
}

// --- Save Tags ---
/** Saves the tag fields. Resolves true when they were saved. */
async function saveTags() {
    if (!tagCurrentFile) return false;
    let saved = false;
    tagsSaveBtn.disabled = true;
    tagsSaveBtn.textContent = '💾 Saving...';
    setTagsStatus('', '');
    try {
        const formData = new FormData();
        formData.append('filename', tagCurrentFile);
        formData.append('title',    tagTitle.value.trim());
        formData.append('artist',   tagArtist.value.trim());
        formData.append('album',    tagAlbum.value.trim());
        formData.append('year',     tagYear.value.trim());
        formData.append('genre',    tagGenre.value.trim());
        // Send cover data only if user explicitly changed it
        if (tagCoverData) {
            formData.append('cover_data', tagCoverData);
        }
        // If user removed cover, send special sentinel
        // (backend currently keeps existing cover if no cover_data provided)
        // so we send empty string to clear
        if (tagCoverRemoved) {
            formData.append('cover_data', '');
        }

        const endpoint = tagCurrentToken ? `/api/tag/${encodeURIComponent(tagCurrentToken)}` : '/update_tags';
        const res = await fetch(endpoint, { method: 'POST', body: formData });
        if (!res.ok) {
            const err = await res.json().catch(() => ({ detail: 'Unknown error' }));
            throw new Error(err.detail);
        }
        setTagsStatus('✓ Tags saved successfully!', 'success');
        saved = true;
        if (tagCurrentToken && tagUploadedData) {
            Object.assign(tagUploadedData, {
                filename: tagCurrentFile,
                title: tagTitle.value.trim(), artist: tagArtist.value.trim(),
                album: tagAlbum.value.trim(), year: tagYear.value.trim(), genre: tagGenre.value.trim()
            });
        }
        // Refresh sidebar to reflect new title/artist
        if (!tagCurrentToken) loadTagMp3List();
    } catch (e) {
        setTagsStatus(`Error: ${e.message}`, 'error');
    } finally {
        tagsSaveBtn.disabled = false;
        tagsSaveBtn.textContent = '💾 Save Tags';
    }
    return saved;
}

// --- Rename File ---
async function renameTagFile() {
    if (!tagCurrentFile) return;
    const title = tagTitle.value.trim();
    if (!title) {
        setTagsStatus('Title is required for rename.', 'error');
        return;
    }

    // New name is just the title
    let newName = `${title}.mp3`;

    // Sanitize: remove characters illegal in Windows filenames
    newName = newName.replace(/[<>:"/\\|?*]/g, '_');

    if (!(await askConfirm(`Rename this file to "${newName}"?`, 'Rename'))) return;

    if (tagCurrentToken) {
        tagDownloadName = newName;
        tagCurrentFile = newName;
        if (tagUploadedData) tagUploadedData.filename = newName;
        tagsFilename.textContent = newName;
        setTagsStatus(`Download filename changed to "${newName}".`, 'success');
        return;
    }

    tagsRenameBtn.disabled = true;
    try {
        const formData = new FormData();
        formData.append('filename', tagCurrentFile);
        formData.append('new_name', newName);
        const res = await fetch('/rename_mp3', { method: 'POST', body: formData });
        if (!res.ok) {
            const err = await res.json().catch(() => ({ detail: 'Rename failed' }));
            throw new Error(err.detail);
        }
        const data = await res.json();
        setTagsStatus(`\u2713 Renamed to "${data.new_name}"`, 'success');
        tagCurrentFile = data.new_name;
        tagsFilename.textContent = data.new_name;
        loadTagMp3List();
    } catch (e) {
        setTagsStatus(`Error: ${e.message}`, 'error');
    } finally {
        tagsRenameBtn.disabled = false;
    }
}

async function downloadTaggedMp3() {
    if (!tagCurrentToken) {
        return toast('Choose an MP3 from your device first.', 'info');
    }
    // The download must carry what is on screen, even if Save was not pressed.
    if (!(await saveTags())) return;
    const button = document.getElementById('tags-download-btn');
    button.disabled = true;
    try {
        const filename = tagDownloadName || tagCurrentFile || 'tagged.mp3';
        const response = await fetch(`/api/tag/${encodeURIComponent(tagCurrentToken)}/download?filename=${encodeURIComponent(filename)}`);
        if (!response.ok) {
            const error = await response.json().catch(() => ({}));
            throw new Error(error.detail || 'Download failed.');
        }
        const url = URL.createObjectURL(await response.blob());
        const link = document.createElement('a');
        link.href = url;
        link.download = filename;
        link.hidden = true;
        document.body.appendChild(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (error) {
        toast(`Download failed: ${error.message}`, 'error');
    } finally {
        button.disabled = false;
    }
}

// --- Metadata Search ---
async function searchTagMetadata() {
    const q = metaSearchInput.value.trim();
    if (!q) return;
    metaSearchBtn.disabled = true;
    metaSearchBtn.textContent = 'Searching...';
    metaResults.innerHTML = '<p class="empty-state" style="padding:0.75rem 0">Searching iTunes</p>';
    try {
        const res  = await fetch(`/search_metadata?q=${encodeURIComponent(q)}`);
        if (!res.ok) {
            const err = await res.json().catch(() => ({ detail: 'Search failed' }));
            throw new Error(err.detail);
        }
        const data = await res.json();
        renderMetaResults(data.results || []);
    } catch (e) {
        metaResults.innerHTML = `<p class="empty-state" style="color:var(--red)">${escHtml(e.message)}</p>`;
    } finally {
        metaSearchBtn.disabled = false;
        metaSearchBtn.textContent = 'Search';
    }
}

function renderMetaResults(results) {
    metaResults.innerHTML = '';
    if (!results.length) {
        metaResults.innerHTML = '<p class="empty-state" style="padding:0.75rem 0">No results found. Try a different search.</p>';
        return;
    }
    results.forEach(track => {
        const card = document.createElement('div');
        card.className = 'meta-result-card';
        card.innerHTML = `
            ${track.artwork_url
                ? `<img class="meta-thumb" src="${escHtml(track.artwork_url)}" alt="Cover" loading="lazy">`
                : `<div class="meta-thumb-placeholder">🎵</div>`}
            <div class="meta-info">
                <div class="meta-track">${escHtml(track.title)}</div>
                <div class="meta-artist">${escHtml(track.artist)}</div>
                <div class="meta-album">${escHtml(track.album)}${track.year ? ` · ${escHtml(track.year)}` : ''}</div>
            </div>
            <button class="btn btn-ghost meta-apply-btn">Apply</button>`;
        card.querySelector('.meta-apply-btn').onclick = () => applyMetaCandidate(track, card);
        metaResults.appendChild(card);
    });
}

async function applyMetaCandidate(track, cardEl) {
    // Highlight selected card
    document.querySelectorAll('.meta-result-card').forEach(c => c.classList.remove('selected'));
    cardEl.classList.add('selected');

    tagTitle.value  = track.title  || tagTitle.value;
    tagArtist.value = track.artist || tagArtist.value;
    tagAlbum.value  = track.album  || tagAlbum.value;
    if (track.year) tagYear.value = track.year;

    // Fetch the artwork and store as cover
    if (track.artwork_url) {
        try {
            const imgRes  = await fetch(track.artwork_url);
            const blob    = await imgRes.blob();
            const dataUrl = await blobToDataURL(blob);
            tagCoverData    = dataUrl;
            tagCoverRemoved = false;
            showCover(dataUrl);
        } catch (_) {
            // Artwork fetch failed ...skip silently
        }
    }

    setTagsStatus('✓ Metadata applied. Review and click Save Tags.', 'success');
}

function blobToDataURL(blob) {
    return new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = e => resolve(e.target.result);
        reader.onerror = reject;
        reader.readAsDataURL(blob);
    });
}

// --- YouTube metadata ---
async function fetchYoutubeMeta() {
    const url = ytUrlInput.value.trim();
    if (!url) return;
    ytFetchBtn.disabled = true;
    ytFetchBtn.textContent = 'Fetching...';
    setYtStatus('Fetching video metadata...', '');
    try {
        const formData = new FormData();
        formData.append('url', url);
        const res = await fetch('/fetch_youtube_meta', { method: 'POST', body: formData });
        if (!res.ok) {
            const err = await res.json().catch(() => ({ detail: 'Fetch failed' }));
            throw new Error(err.detail);
        }
        const data = await res.json();
        // Apply what we got
        if (data.title)  tagTitle.value  = data.title;
        if (data.artist) tagArtist.value = data.artist;
        if (data.album)  tagAlbum.value  = data.album;
        // Bilibili covers are fetched by our server to satisfy CDN referrer rules.
        let coverWarning = data.cover_warning || '';
        if (data.cover_data) {
            tagCoverData = data.cover_data;
            tagCoverRemoved = false;
            showCover(data.cover_data);
        } else if (data.thumbnail && !coverWarning) {
            try {
                const imgRes  = await fetch(data.thumbnail);
                if (!imgRes.ok) throw new Error('Cover request failed');
                const blob    = await imgRes.blob();
                if (!blob.type.startsWith('image/')) throw new Error('Invalid cover image');
                const dataUrl = await blobToDataURL(blob);
                tagCoverData    = dataUrl;
                tagCoverRemoved = false;
                showCover(dataUrl);
            } catch (_) {
                coverWarning = 'Cover could not be loaded. Try Fetch again or upload a cover.';
            }
        }
        const siteName = data.extractor || 'video';
        const channelInfo = data.channel ? ` (${data.channel})` : '';
        setYtStatus(`\u2713 Metadata fetched from ${siteName}${channelInfo}. ${coverWarning ? coverWarning + ' ' : ''}Review and click Save Tags.`, coverWarning ? '' : 'success');
    } catch (e) {
        setYtStatus(`Error: ${e.message}`, 'error');
    } finally {
        ytFetchBtn.disabled = false;
        ytFetchBtn.textContent = 'Fetch';
    }
}

// --- Utility ---
function setTagsStatus(msg, type) {
    if (!tagsStatus) return;
    tagsStatus.textContent = msg;
    tagsStatus.className   = 'tester-status' + (type ? ` ${type}` : '');
}

function setYtStatus(msg, type) {
    if (!ytStatus) return;
    ytStatus.textContent = msg;
    ytStatus.className   = 'tester-status' + (type ? ` ${type}` : '');
}

// Setup resize for Tags sidebar
(function setupTagsSidebarResize() {
    const resizer = document.getElementById('tags-sidebar-resizer');
    const sidebar = document.getElementById('tags-sidebar');
    if (!resizer || !sidebar) return;
    let startX, startW;
    resizer.addEventListener('mousedown', e => {
        e.preventDefault();
        startX = e.clientX;
        startW = sidebar.getBoundingClientRect().width;
        resizer.classList.add('dragging');
        document.body.style.cursor = 'col-resize';
        document.body.style.userSelect = 'none';
        function onMove(e) {
            const delta = e.clientX - startX;
            const newW = Math.max(260, Math.min(520, startW + delta));
            sidebar.style.flex = `0 0 ${newW}px`;
        }
        function onUp() {
            resizer.classList.remove('dragging');
            document.body.style.cursor = '';
            document.body.style.userSelect = '';
            document.removeEventListener('mousemove', onMove);
            document.removeEventListener('mouseup', onUp);
        }
        document.addEventListener('mousemove', onMove);
        document.addEventListener('mouseup', onUp);
    });
})();

// Bind Tab 4 Events
if (tagsSearch) { tagsSearch.addEventListener('input', e => filterTagList(e.target.value)); }
if (metaSearchInput) { metaSearchInput.addEventListener('keydown', e => { if (e.key === 'Enter') searchTagMetadata(); }); }
if (ytUrlInput) { ytUrlInput.addEventListener('keydown', e => { if (e.key === 'Enter') fetchYoutubeMeta(); }); }
