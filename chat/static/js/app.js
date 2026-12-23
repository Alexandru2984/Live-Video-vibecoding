import { $, $$, avatar, beep, closeOnBackdrop, confirmAction, copyText, desktopNotify, getJson, h, icon, liveSocket, openDirect, place, post, roomUrl, showError, toast } from "./core.js";

const root = document.documentElement;
const me = document.body.dataset.user;
const currentRoom = document.body.dataset.room;

/* Colours chosen by people cannot be inline styles under the content security policy. */
$$('[data-color]').forEach((node) => { node.style.backgroundColor = node.dataset.color; });

/* Theme */
const darkQuery = matchMedia('(prefers-color-scheme: dark)');
const isDark = () => (root.dataset.theme ? root.dataset.theme === 'dark' : darkQuery.matches);
function syncTheme() {
    $$('[data-theme-toggle]').forEach((button) => {
        const label = isDark() ? 'Temă luminoasă' : 'Temă întunecată';
        button.replaceChildren(icon(isDark() ? 'sun' : 'moon'), button.dataset.themeToggle === 'text' ? label : '');
        button.setAttribute('aria-label', label);
    });
}
function toggleTheme() {
    root.dataset.theme = isDark() ? 'light' : 'dark';
    try { localStorage.setItem('theme', root.dataset.theme); } catch { /* not persisted */ }
    syncTheme();
}
syncTheme();
darkQuery.addEventListener('change', syncTheme);

/* Declarative behaviour shared by all pages */
$$('dialog').forEach(closeOnBackdrop);
$$('[popover][data-anchor]').forEach((popover) => popover.addEventListener('toggle', (event) => {
    if (event.newState === 'open') place(popover, $(popover.dataset.anchor));
}));
document.addEventListener('click', (event) => {
    const target = event.target.closest('[data-open], [data-close], [data-copy], [data-theme-toggle], [data-palette]');
    if (!target) return;
    const { open, copy } = target.dataset;
    if (open) $(open).showModal();
    else if ('close' in target.dataset) target.closest('dialog').close();
    else if (copy) copyText($$('li', $(copy)).map((item) => item.textContent).join('\n') || $(copy).textContent.trim());
    else if ('themeToggle' in target.dataset) toggleTheme();
    else openPalette();
});
document.addEventListener('submit', async (event) => {
    const form = event.target;
    if (!form.dataset.confirm || form.dataset.confirmed) return;
    event.preventDefault();
    if (await confirmAction(form.dataset.confirm, form.dataset.confirmText || '', form.dataset.confirmAction || 'Continuă')) {
        form.dataset.confirmed = 'true';
        form.requestSubmit();
    }
});
$$('[data-unblock]').forEach((button) => button.addEventListener('click', async () => {
    try {
        await post(`/users/${encodeURIComponent(button.dataset.unblock)}/block/`, { blocked: 'false' });
        button.closest('li').remove();
    } catch (error) { showError(error); }
}));
if (location.hash === '#camera-noua') $('#createRoom')?.showModal();

function ajaxForm(form, run) {
    form?.addEventListener('submit', async (event) => {
        event.preventDefault();
        const button = $('[type=submit]', form);
        const feedback = $('[role=alert]', form);
        button.disabled = true;
        feedback.hidden = true;
        try { await run(new FormData(form)); } catch (error) {
            feedback.textContent = error.message;
            feedback.hidden = false;
        } finally { button.disabled = false; }
    });
}
ajaxForm($('#createRoomForm'), async (data) => {
    const result = await post('/create/', data);
    location.href = roomUrl(result.room_name);
});
ajaxForm($('#directForm'), (data) => openDirect(data.get('username').trim().replace(/^@/, '')));

/* Quick switcher */
const palette = $('#palette');
let paletteTimer = null;
let paletteRequest = 0;
function openPalette() {
    if (!palette || palette.open) return;
    $('input', palette).value = '';
    palette.showModal();
    fillPalette('');
}
async function fillPalette(query) {
    const request = ++paletteRequest;
    const list = $('ul', palette);
    const text = query.replace(/^@/, '');
    let rooms = [];
    try { ({ rooms } = await getJson(`/quick/?q=${encodeURIComponent(text)}`)); } catch (error) { showError(error); }
    if (request !== paletteRequest) return;
    const pages = [['Activitate', '/activity/', 'bell'], ['Mesaje salvate', '/account/saved/', 'bookmark'],
        ['Profilul meu', '/account/profile/', 'person'], ['Securitate', '/account/security/', 'shield-check']]
        .filter(([label]) => query && label.toLowerCase().includes(query.toLowerCase()));
    const entries = rooms.map((room) => h('a', { class: 'menu-item', href: room.url },
        room.direct ? icon('person') : icon(room.private ? 'lock' : 'hash'), room.title));
    entries.push(...pages.map(([label, href, name]) => h('a', { class: 'menu-item', href }, icon(name), label)));
    if (/^[\w.@+-]{3,150}$/.test(text)) {
        entries.push(h('button', { type: 'button', class: 'menu-item', on: { click: () => openDirect(text).catch(showError) } },
            icon('chat-left-text'), `Mesaj direct către ${text}`));
    }
    list.replaceChildren(...entries.map((entry) => h('li', {}, entry)));
    if (!entries.length) list.replaceChildren(h('li', { class: 'empty' }, 'Nicio potrivire.'));
}
if (palette) {
    const input = $('input', palette);
    input.addEventListener('input', () => {
        clearTimeout(paletteTimer);
        paletteTimer = setTimeout(() => fillPalette(input.value.trim()), 150);
    });
    palette.addEventListener('keydown', (event) => {
        const items = $$('.menu-item', palette);
        if (event.key === 'Enter' && event.target === input && items.length) {
            event.preventDefault();
            items[0].click();
        }
        const step = { ArrowDown: 1, ArrowUp: -1 }[event.key];
        if (!step || !items.length) return;
        event.preventDefault();
        const next = items.indexOf(document.activeElement) + step;
        (next < 0 ? input : items[Math.min(next, items.length - 1)]).focus();
    });
    document.addEventListener('keydown', (event) => {
        if ((event.ctrlKey || event.metaKey) && !event.shiftKey && event.key.toLowerCase() === 'k') {
            event.preventDefault();
            openPalette();
        }
    });
}

/* Account inbox: unread counters, mentions, direct messages and calls */
function bump(node) {
    if (!node) return;
    node.textContent = String((parseInt(node.textContent, 10) || 0) + 1);
    node.hidden = false;
}
function markRoom(data) {
    let link = $(`.side-link[data-room="${CSS.escape(data.room)}"]`);
    if (!link && data.direct) {
        link = h('a', { class: 'side-link', href: roomUrl(data.room), data: { room: data.room } },
            avatar(data.from, data, 'small'), h('span', { class: 'name' }, data.from), h('span', { class: 'count', hidden: true }));
        $('#sideDirect')?.prepend(link);
    }
    if (!link) return;
    if (data.direct && !link.classList.contains('unread')) bump($('#tabUnread'));
    link.classList.add('unread');
    bump($('.count', link));
}
if (me) {
    liveSocket('/ws/inbox/', {
        onEvent(data) {
            const href = roomUrl(data.room);
            const here = data.room === currentRoom;
            if (data.type === 'call') {
                [0, 700, 1400].forEach((delay) => setTimeout(() => beep(880, 0.4), delay));
                desktopNotify(`${data.from} te sună`, 'Apel pe micutu', `call-${data.room}`, `${href}?apel=1`);
                if (!here) toast('Te sună acum.', { title: data.from, href: `${href}?apel=1`, action: 'Răspunde', onAction: () => { location.href = `${href}?apel=1`; }, timeout: 25000 });
                return;
            }
            if (here) return;  // the open room shows and announces its own messages
            markRoom(data);
            const personal = data.direct || data.type !== 'room';
            if (!personal) return;
            if (!data.direct) $$('[data-mentions]').forEach(bump);
            const title = data.direct ? data.from : `${data.from} în ${data.title}`;
            beep(data.direct ? 660 : 880);
            if (document.hidden) desktopNotify(title, data.text, data.room, href);
            else toast(data.text, { title, href });
        },
    });
}

if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(() => {});
