import { $, avatar, getJson, h, icon, roomUrl, showError } from "../core.js";
import { gameCard, imageNode, pollCard, voiceNode } from "./cards.js";
import { isEmojiOnly, mentions, richText } from "./text.js";

const GROUP_MS = 5 * 60 * 1000;
const MAX_MESSAGES = 500;
const dayFormat = new Intl.DateTimeFormat('ro-RO', { weekday: 'long', day: 'numeric', month: 'long' });
const dayKey = (iso) => iso.slice(0, 10);

function dayLabel(iso) {
    const today = new Date();
    const yesterday = new Date(today.getFullYear(), today.getMonth(), today.getDate() - 1);
    const local = (date) => `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`;
    if (dayKey(iso) === local(today)) return 'Astăzi';
    if (dayKey(iso) === local(yesterday)) return 'Ieri';
    return dayFormat.format(new Date(iso));
}

/** The message list. `live` is false while an older part of the history is shown. */
export class Timeline {
    constructor(room) {
        this.room = room;
        this.log = $('#chatLog');
        this.scroller = $('#chatScroll');
        this.jumpButton = $('#jumpDown');
        this.items = new Map();
        this.latestId = 0;
        this.readId = room.config.lastRead;
        this.otherRead = room.config.otherRead;
        this.firstUnread = 0;
        this.blocked = new Set(room.config.blocked);
        this.revealed = new Set();
        this.waiting = 0;
        this.busy = false;
        this.recovering = false;
        this.reading = false;
        this.live = true;
        this.reset(room.config.messages, room.config.hasMore, false);
        const unread = room.config.messages.find((message) => message.id > this.readId && message.username !== room.me);
        if (this.readId >= 0 && unread) this.firstUnread = unread.id;
        this.layout();
        this.toBottom();
        this.scroller.addEventListener('scroll', () => this.onScroll(), { passive: true });
        this.jumpButton.addEventListener('click', () => this.goLive());
        document.addEventListener('visibilitychange', () => this.scheduleRead());
        // Images and the keyboard change the height; stay at the bottom if we were there.
        this.sticky = true;
        const observer = new ResizeObserver(() => { if (this.sticky && this.live) this.toBottom(); });
        observer.observe(this.log);
        observer.observe(this.scroller);
    }

    get nearBottom() {
        const { scrollHeight, scrollTop, clientHeight } = this.scroller;
        return scrollHeight - scrollTop - clientHeight < 80;
    }

    toBottom() { this.scroller.scrollTop = this.scroller.scrollHeight; }

    ids() { return [...this.items.keys()]; }

    reset(messages, hasMore, hasNewer) {
        this.items = new Map();
        this.hasMore = hasMore;
        this.live = !hasNewer;
        for (const message of messages) this.items.set(message.id, { data: message, node: this.build(message) });
        if (messages.length && this.live) this.latestId = Math.max(this.latestId, messages.at(-1).id);
        this.log.replaceChildren(...[...this.items.values()].map((item) => item.node));
        this.layout();
    }

    build(data) {
        const { room } = this;
        const own = data.username === room.me;
        const node = h('article', {
            class: `msg${own ? ' own' : ''}${!own && mentions(data.message, room.me) ? ' to-me' : ''}`,
            data: { mid: data.id }, 'aria-label': `${data.username}, ${data.timestamp}`,
        });
        if (this.blocked.has(data.username) && !this.revealed.has(data.id)) {
            node.append(h('p', { class: 'msg-blocked' }, `Mesaj ascuns de la ${data.username}. `, h('button', {
                type: 'button', class: 'link-btn', on: { click: () => { this.revealed.add(data.id); this.rebuild(data.id); } },
            }, 'Arată')));
            return node;
        }
        const face = h('button', { type: 'button', class: 'msg-face', 'aria-label': `Profil: ${data.username}`, on: { click: () => room.openProfile(data.username) } }, avatar(data.username, data));
        const author = h('button', { type: 'button', class: 'msg-author', on: { click: () => room.openProfile(data.username) } }, data.username);
        const body = h('div', { class: 'msg-body' });
        if (data.reply_to) {
            body.append(h('button', { type: 'button', class: 'msg-quote', on: { click: () => this.jump(data.reply_to.id) } },
                h('strong', {}, data.reply_to.username), h('span', {}, data.reply_to.message || 'Mesaj')));
        }
        this.fill(body, data);
        const more = h('button', { type: 'button', class: 'icon-btn msg-more', 'aria-label': 'Acțiuni pentru mesaj', 'aria-haspopup': 'menu', on: { click: (event) => room.openActions(this.items.get(data.id).data, event.currentTarget) } }, icon('three-dots'));
        node.append(face, h('div', { class: 'msg-main' },
            h('div', { class: 'msg-head' }, author),
            h('div', { class: 'msg-line' }, body, more),
            this.reactions(data),
            h('div', { class: 'msg-meta' }, h('time', { datetime: data.iso }, data.timestamp),
                h('span', { class: 'msg-edited' }, data.edited ? 'editat' : ''),
                data.is_pinned && icon('pin-angle-fill'), data.is_saved && icon('bookmark-fill'))));
        return node;
    }

    fill(body, data) {
        const { room } = this;
        let text = data.message;
        if (data.kind === 'poll' && data.poll) { body.classList.add('bare'); body.append(pollCard(data.poll, room)); return; }
        if (data.kind === 'game' && data.game) { body.classList.add('bare'); body.append(gameCard(data.game, room)); return; }
        if (data.kind === 'image' && data.attachment) { body.classList.add('has-photo'); body.append(imageNode(data.attachment, text)); }
        if (data.kind === 'voice' && data.attachment) body.append(voiceNode(data.attachment));
        if (!text) return;
        const content = h('div', { class: 'msg-text' });
        if (data.kind === 'roll') { body.classList.add('result'); content.textContent = text; body.append(content); return; }
        if (text.startsWith('/me ')) { content.classList.add('msg-action'); text = text.slice(4); content.append(`${data.username} `); }
        if (data.kind === 'text' && !data.reply_to && isEmojiOnly(text)) body.classList.add('bare', 'big-emoji');
        content.append(...richText(text, room));
        body.append(content);
    }

    reactions(data) {
        const { room } = this;
        return h('div', { class: 'msg-reactions', hidden: !data.reactions.length }, data.reactions.map((reaction) => h('button', {
            type: 'button', class: 'reaction', 'aria-pressed': String(reaction.users.includes(room.me)), title: reaction.users.join(', '),
            'aria-label': `${reaction.emoji}, ${reaction.count}: ${reaction.users.join(', ')}`,
            on: { click: () => room.send({ type: 'react_message', id: data.id, emoji: reaction.emoji }) },
        }, reaction.emoji, h('span', {}, String(reaction.count)))));
    }

    rebuild(id) {
        const item = this.items.get(id);
        if (!item) return;
        const node = this.build(item.data);
        item.node.replaceWith(node);
        item.node = node;
        this.layout();
    }

    /** Merge new fields into a message and draw it again. */
    patch(id, fields) {
        const item = this.items.get(id);
        if (!item) return;
        Object.assign(item.data, fields);
        this.rebuild(id);
    }

    remove(id) {
        this.items.get(id)?.node.remove();
        this.items.delete(id);
        for (const { data } of [...this.items.values()]) if (data.reply_to?.id === id) this.patch(data.id, { reply_to: null });
        this.layout();
    }

    setBlocked(username, blocked) {
        if (blocked) this.blocked.add(username); else this.blocked.delete(username);
        for (const [id, item] of this.items) if (item.data.username === username) this.rebuild(id);
    }

    /** Day separators, grouping of consecutive messages, unread marker and read receipt. */
    layout() {
        this.log.querySelectorAll('.day, .unread-line, .seen').forEach((node) => node.remove());
        let previous = null;
        let seen = null;
        for (const { data, node } of this.items.values()) {
            const newDay = !previous || dayKey(previous.iso) !== dayKey(data.iso);
            const grouped = !newDay && data.id !== this.firstUnread && previous.username === data.username
                && !data.reply_to && new Date(data.iso) - new Date(previous.iso) < GROUP_MS;
            node.classList.toggle('grouped', grouped);
            if (newDay) node.before(h('div', { class: 'day' }, dayLabel(data.iso)));
            if (data.id === this.firstUnread) node.before(h('div', { class: 'unread-line' }, 'Mesaje noi'));
            if (data.username === this.room.me && data.id <= this.otherRead) seen = node;
            previous = data;
        }
        if (this.room.config.direct && seen) seen.after(h('p', { class: 'seen' }, icon('check2-all'), 'Văzut'));
        $('#emptyLog').hidden = this.items.size > 0;
        $('#historyStart').hidden = this.hasMore || !this.items.size;
    }

    /** Insert in id order; catch-up and live events may arrive interleaved. */
    insert(data) {
        if (this.items.has(data.id)) return false;
        const node = this.build(data);
        const newest = this.items.size ? this.ids().at(-1) : 0;
        this.items.set(data.id, { data, node });
        if (data.id > newest) this.log.append(node);
        else {
            this.items = new Map([...this.items].sort(([a], [b]) => a - b));
            const ids = this.ids();
            this.items.get(ids[ids.indexOf(data.id) + 1]).node.before(node);
        }
        return true;
    }

    receive(data) {
        this.latestId = Math.max(this.latestId, data.id);
        const own = data.username === this.room.me;
        if (!this.live) {
            if (own) this.goLive(); else this.setWaiting(this.waiting + 1);
            return;
        }
        const follow = this.sticky || own;
        if (!this.insert(data)) return;
        if (this.items.size > MAX_MESSAGES && follow) {
            for (const id of this.ids().slice(0, this.items.size - MAX_MESSAGES)) { this.items.get(id).node.remove(); this.items.delete(id); }
            this.hasMore = true;
        }
        if (own) this.firstUnread = 0;
        this.layout();
        if (follow) { this.toBottom(); this.scheduleRead(); } else if (!own) this.setWaiting(this.waiting + 1);
    }

    setWaiting(count) {
        this.waiting = count;
        this.jumpButton.querySelector('span').textContent = count ? `${count} ${count === 1 ? 'mesaj nou' : 'mesaje noi'}` : '';
        this.jumpButton.classList.toggle('has-new', count > 0);
    }

    onScroll() {
        this.sticky = this.nearBottom;
        this.jumpButton.hidden = this.sticky && this.live;
        if (this.sticky && this.live) { this.setWaiting(0); this.scheduleRead(); }
        if (this.scroller.scrollTop < 200 && this.hasMore) this.loadOlder();
        if (this.sticky && !this.live) this.loadNewer();
    }

    fetch(query) { return getJson(roomUrl(this.room.name, `messages/?${query}`)); }

    async guarded(run) {
        if (this.busy) return;
        this.busy = true;
        try { await run(); } catch (error) { showError(error); } finally { this.busy = false; }
    }

    loadOlder() {
        return this.guarded(async () => {
            const { messages, has_more: hasMore } = await this.fetch(`before=${this.ids()[0]}`);
            const height = this.scroller.scrollHeight;
            const top = this.scroller.scrollTop;
            messages.forEach((message) => this.insert(message));
            this.hasMore = hasMore;
            this.layout();
            this.scroller.scrollTop = top + this.scroller.scrollHeight - height;
        });
    }

    loadNewer() {
        return this.guarded(async () => {
            const { messages, has_more: hasMore } = await this.fetch(`after=${this.ids().at(-1) || 0}`);
            messages.forEach((message) => this.insert(message));
            if (!hasMore) { this.live = true; this.latestId = Math.max(this.latestId, this.ids().at(-1) || 0); }
            this.layout();
        });
    }

    /** Return to the newest messages. */
    goLive() {
        if (this.live) { this.toBottom(); return; }
        this.guarded(async () => {
            const { messages, has_more: hasMore } = await this.fetch('');
            this.reset(messages, hasMore, false);
            this.setWaiting(0);
            this.toBottom();
        });
    }

    async jump(id) {
        if (!this.items.has(id)) {
            await this.guarded(async () => {
                const page = await this.fetch(`around=${id}`);
                if (!page.messages.some((message) => message.id === id)) throw new Error('Mesajul nu mai există.');
                this.sticky = false;
                this.reset(page.messages, page.has_more, page.has_newer);
            });
        }
        const node = this.items.get(id)?.node;
        if (!node) return;
        this.sticky = false;
        node.scrollIntoView({ block: 'center' });
        node.classList.add('flash');
        setTimeout(() => node.classList.remove('flash'), 1800);
        this.jumpButton.hidden = this.nearBottom && this.live;
    }

    /** Fetch what was sent while the socket was closed; retried until complete. */
    async catchUp(socket) {
        if (this.recovering || !this.live) return;
        this.recovering = true;
        try {
            let cursor = this.latestId;
            for (;;) {
                const { messages, has_more: hasMore } = await this.fetch(`after=${cursor}`);
                messages.forEach((message) => this.insert(message));
                if (messages.length) cursor = messages.at(-1).id;
                this.latestId = Math.max(this.latestId, cursor);
                if (!hasMore) break;
            }
            this.layout();
            if (this.sticky) this.toBottom();
        } catch {
            setTimeout(() => { if (socket.readyState === WebSocket.OPEN) this.catchUp(socket); }, 3000);
        } finally {
            this.recovering = false;
            this.scheduleRead();
        }
    }

    scheduleRead() {
        const ready = () => !document.hidden && this.sticky && this.live && !this.recovering && this.latestId > this.readId;
        if (this.reading || !ready()) return;
        this.reading = true;
        setTimeout(async () => {
            const target = this.latestId;
            try {
                if (ready()) { await this.room.markRead(target); this.readId = target; }
            } catch { /* a later message or reconnection retries */ } finally {
                this.reading = false;
                if (this.latestId > target) this.scheduleRead();
            }
        }, 500);
    }
}
