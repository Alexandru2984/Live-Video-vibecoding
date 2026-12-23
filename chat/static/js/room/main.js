import { $, $$, beep, confirmAction, copyText, desktopNotify, h, icon, liveSocket, openMenu, post, roomUrl, showError, toast } from "../core.js";
import { Board } from "./board.js";
import { Call } from "./call.js";
import { updateGame, updatePoll } from "./cards.js";
import { Composer } from "./composer.js";
import { Panels } from "./panels.js";
import { mentions } from "./text.js";
import { Timeline } from "./timeline.js";

const config = JSON.parse($('#room-config').textContent);
const baseTitle = document.title;
const status = $('#roomStatus');
let users = [];
let profiles = {};
let hiddenCount = 0;
const typing = new Map();

/** What the other modules need from the page. */
const room = {
    config,
    name: config.room,
    me: config.me.name,
    canModerate: config.canModerate,
    peerId: null,
    get connected() { return socket.open && this.peerId !== null; },
    send: (data) => socket.send(data),
    look: (name) => profiles[name] || {},
    openProfile: (name) => room.panels.profile(name),
    knownPeople: () => [...new Set([...users, ...[...room.timeline.items.values()].map((item) => item.data.username)])],
    lastOwnEditable: () => [...room.timeline.items.values()].map((item) => item.data)
        .findLast((item) => item.username === config.me.name && ['text', 'image'].includes(item.kind) && item.message),
    markRead: (id) => post(roomUrl(config.room, 'read/'), { id: String(id) }),
    openActions,
};

function openActions(message, anchor) {
    const own = message.username === room.me;
    const react = h('div', { class: 'reaction-row' }, config.reactions.map((emoji) => h('button', {
        type: 'button', class: 'emoji', 'aria-label': `Reacționează cu ${emoji}`,
        on: { click: () => { room.send({ type: 'react_message', id: message.id, emoji }); react.closest('[popover]').hidePopover(); } },
    }, emoji)));
    openMenu(anchor, [
        react,
        { label: 'Răspunde', icon: 'reply', run: () => room.composer.startReply(message) },
        ...(message.message ? [{ label: 'Copiază textul', icon: 'clipboard', run: () => copyText(message.message) }] : []),
        { label: message.is_saved ? 'Elimină din salvate' : 'Salvează mesajul', icon: message.is_saved ? 'bookmark-fill' : 'bookmark', run: () => save(message) },
        { label: 'Copiază linkul', icon: 'link-45deg', run: () => copyText(`${location.origin}${roomUrl(room.name)}?m=${message.id}`, 'Linkul a fost copiat.') },
        ...(config.canPin ? [{ label: message.is_pinned ? 'Anulează fixarea' : 'Fixează în cameră', icon: 'pin-angle', run: () => room.send({ type: 'pin_message', id: message.id }) }] : []),
        null,
        ...(own && ['text', 'image'].includes(message.kind) ? [{ label: 'Editează', icon: 'pencil', run: () => room.composer.startEdit(message) }] : []),
        ...(own || (config.canModerate && !config.direct) ? [{ label: 'Șterge', icon: 'trash', danger: true, run: async () => {
            if (await confirmAction('Ștergi mesajul?', 'Dispare pentru toată lumea din cameră.', 'Șterge mesajul')) room.send({ type: 'delete_message', id: message.id });
        } }] : []),
        ...(own ? [] : [{ label: 'Raportează', icon: 'flag', danger: true, run: () => room.panels.report(message) }]),
    ], 'Acțiuni pentru mesaj');
}

async function save(message) {
    try {
        const { is_saved: saved } = await post(roomUrl(room.name, `messages/${message.id}/save/`), { saved: String(!message.is_saved) });
        room.timeline.patch(message.id, { is_saved: saved });
        toast(saved ? 'Mesaj salvat.' : 'Mesajul nu mai este salvat.', { timeout: 2500 });
    } catch (error) { showError(error); }
}

/* Header state */
function showStatus(text) {
    if (text) { status.textContent = text; status.classList.add('offline'); return; }
    status.classList.remove('offline');
    if (typing.size) {
        const names = [...typing.keys()];
        status.textContent = names.length === 1 ? `${names[0]} scrie…` : `${names.slice(0, 2).join(', ')}${names.length > 2 ? ' și alții' : ''} scriu…`;
    } else if (config.direct) status.textContent = users.includes(config.title.replace(/^@/, '')) || users.length > 1 ? 'În conversație' : 'Nu este aici acum';
    else status.textContent = `${users.length} ${users.length === 1 ? 'persoană' : 'persoane'} online`;
}
function onTyping({ username, is_typing: active }) {
    clearTimeout(typing.get(username));
    typing.delete(username);
    if (active && !room.timeline.blocked.has(username)) typing.set(username, setTimeout(() => { typing.delete(username); showStatus(); }, 5000));
    showStatus();
}
function setTopic(topic) {
    $('#roomTopic').textContent = topic || '';
    $('#roomTopic').hidden = !topic;
    if ($('#roomForm')) $('#roomForm').topic.value = topic || '';
}
function announce(data) {
    if (data.username === room.me || room.timeline.blocked.has(data.username)) return;
    if (!document.hidden) return;
    hiddenCount += 1;
    document.title = `(${hiddenCount}) ${baseTitle}`;
    const personal = config.direct || mentions(data.message, room.me);
    beep(personal ? 880 : 660);
    if (personal) desktopNotify(config.direct ? data.username : `${data.username} în ${room.name}`, data.message.slice(0, 140) || 'Mesaj nou', room.name, roomUrl(room.name));
}
document.addEventListener('visibilitychange', () => {
    if (!document.hidden) { hiddenCount = 0; document.title = baseTitle; }
});

function leaveRoom(text) {
    socket.stop();
    if (room.call.active) room.call.end();
    toast(text, { timeout: 10000 });
    setTimeout(() => { location.href = '/'; }, 2200);
}

function onEvent(data) {
    const { timeline, panels } = room;
    switch (data.type) {
        case 'welcome':
            room.peerId = data.peer_id;
            room.call.setCount(data.call_count);
            room.call.resume();
            room.board.reopen();
            break;
        case 'message': typing.delete(data.username); timeline.receive(data); announce(data); showStatus(); break;
        case 'message_edited': timeline.patch(data.id, { message: data.message, edited: true, edited_iso: data.edited_iso }); break;
        case 'message_reactions': timeline.patch(data.id, { reactions: data.reactions }); break;
        case 'message_pinned': timeline.patch(data.id, { is_pinned: data.is_pinned }); panels.onPinned(data); break;
        case 'message_deleted': panels.onDeleted(data.id, timeline.items.get(data.id)?.data.poll?.id); timeline.remove(data.id); break;
        case 'poll_update':
            $$(`[data-poll="${data.poll.id}"]`, timeline.log).forEach((card) => updatePoll(card, data.poll, room));
            panels.onPoll(data.poll);
            break;
        case 'game_update': $$(`[data-game="${data.game.id}"]`).forEach((card) => updateGame(card, data.game, room)); break;
        case 'read_receipt': timeline.otherRead = Math.max(timeline.otherRead, data.id); timeline.layout(); break;
        case 'room_topic': setTopic(data.topic); break;
        case 'room_updated':
            setTopic(data.topic);
            $('#roomDescription').textContent = data.description || '';
            break;
        case 'roles_changed': toast('Rolurile din cameră s-au schimbat.', { action: 'Reîncarcă', onAction: () => location.reload(), timeout: 15000 }); break;
        case 'block_changed': timeline.setBlocked(data.username, data.blocked); break;
        case 'presence':
            ({ users, profiles } = data);
            panels.renderPeople(users);
            showStatus();
            break;
        case 'typing': onTyping(data); break;
        case 'member_kicked': leaveRoom(data.error); break;
        case 'room_deleted': leaveRoom('Camera a fost ștearsă.'); break;
        case 'error': showError(data.error); break;
        default:
            if (data.type.startsWith('board')) room.board.handle(data);
            else room.call.handle(data);
    }
}

room.timeline = new Timeline(room);
room.panels = new Panels(room);
room.composer = new Composer(room);
room.board = new Board(room);
room.call = new Call(room);

const CLOSED = { 4401: 'Sesiunea s-a încheiat', 4403: 'Nu mai ai acces', 4404: 'Camera nu mai există' };
const socket = liveSocket(`/ws/chat/${encodeURIComponent(room.name)}/`, {
    onOpen(connection) { showStatus(); room.timeline.catchUp(connection); },
    onEvent,
    onClose(code, final) {
        room.peerId = null;
        room.call.dropPeers();
        showStatus(final ? CLOSED[code] || 'Deconectat' : 'Se reconectează…');
        if (final && room.call.active) room.call.end();
        if (code === 4401) location.href = `/login/?next=${encodeURIComponent(roomUrl(room.name))}`;
    },
});

/* Buttons around the conversation */
$('#plusBtn').addEventListener('click', (event) => openMenu(event.currentTarget, [
    { label: 'Trimite o imagine', icon: 'image', run: () => $('#imageInput').click() },
    { label: 'Pornește un sondaj', icon: 'bar-chart', run: () => $('#pollDialog').showModal() },
    { label: 'Joacă X și 0', icon: 'x-lg', run: () => room.send({ type: 'create_game', kind: 'xo' }) },
    { label: 'Joacă 4 în linie', icon: 'controller', run: () => room.send({ type: 'create_game', kind: 'four' }) },
    { label: 'Aruncă un zar', icon: 'dice-5', run: () => room.send({ type: 'message', message: '/roll' }) },
    { label: 'Deschide tabla de desen', icon: 'brush', run: () => room.board.open() },
], 'Adaugă în conversație'));

$('#favoriteBtn').addEventListener('click', async (event) => {
    const button = event.currentTarget;
    const favorite = button.getAttribute('aria-pressed') !== 'true';
    try {
        await post(roomUrl(room.name, 'favorite/'), { favorite: String(favorite) });
        button.setAttribute('aria-pressed', String(favorite));
        button.setAttribute('aria-label', favorite ? 'Elimină din favorite' : 'Adaugă la favorite');
        button.replaceChildren(icon(favorite ? 'star-fill' : 'star'));
    } catch (error) { showError(error); }
});

/* Swipe a message to the right to answer it. */
let swipe = null;
room.timeline.log.addEventListener('touchstart', (event) => {
    const node = event.target.closest('.msg');
    if (node && event.touches.length === 1 && !event.target.closest('input')) swipe = { node, x: event.touches[0].clientX, y: event.touches[0].clientY, shift: 0 };
}, { passive: true });
room.timeline.log.addEventListener('touchmove', (event) => {
    if (!swipe) return;
    const x = event.touches[0].clientX - swipe.x;
    if (Math.abs(event.touches[0].clientY - swipe.y) > 24 && swipe.shift < 24) { swipe.node.style.transform = ''; swipe = null; return; }
    swipe.shift = Math.max(0, Math.min(x, 72));
    swipe.node.style.transform = swipe.shift > 10 ? `translateX(${swipe.shift}px)` : '';
}, { passive: true });
for (const type of ['touchend', 'touchcancel']) {
    room.timeline.log.addEventListener(type, () => {
        if (!swipe) return;
        swipe.node.style.transform = '';
        const item = swipe.shift > 56 && room.timeline.items.get(Number(swipe.node.dataset.mid));
        swipe = null;
        if (item) room.composer.startReply(item.data);
    });
}

/* Links to one message, and answering a call from a notification */
const params = new URLSearchParams(location.search);
if (/^\d+$/.test(params.get('m') || '')) room.timeline.jump(Number(params.get('m')));
if (params.has('apel')) room.call.openPrejoinSoon = setInterval(() => {
    if (!room.connected) return;
    clearInterval(room.call.openPrejoinSoon);
    room.call.openPrejoin();
}, 200);
if (params.size) history.replaceState(null, '', location.pathname);
