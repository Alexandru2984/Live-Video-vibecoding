/* Shared helpers. All user text goes through textContent; nothing builds HTML from strings. */

const root = document.documentElement;
const iconsUrl = root.dataset.icons;
const csrfToken = document.querySelector('meta[name="csrf-token"]')?.content || '';
const AVATAR_COLORS = [
    '#b3432b', '#8a5a00', '#4f6b1f', '#1f6f5c', '#1d6a8c', '#3f5bb0', '#7a4aa8', '#a83f78',
];

export const $ = (selector, scope = document) => scope.querySelector(selector);
export const $$ = (selector, scope = document) => [...scope.querySelectorAll(selector)];

/** Create an element. `on` holds listeners and `data` holds dataset entries. */
export function h(tag, attributes = {}, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attributes)) {
        if (value === undefined || value === null || value === false) continue;
        if (key === 'class') node.className = value;
        else if (key === 'on') {
            for (const [event, handler] of Object.entries(value)) node.addEventListener(event, handler);
        } else if (key === 'data') Object.assign(node.dataset, value);
        else if (typeof value !== 'string' && key in node) node[key] = value;
        else node.setAttribute(key, value === true ? '' : value);
    }
    node.append(...children.flat().filter((child) => child !== null && child !== undefined && child !== false));
    return node;
}

export function icon(name) {
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('class', 'icon');
    svg.setAttribute('aria-hidden', 'true');
    const use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
    use.setAttribute('href', `${iconsUrl}#${name}`);
    svg.append(use);
    return svg;
}

/** Same result as default_color() in chat_ui.py. */
export function avatarColor(name) {
    let value = 0;
    for (const char of name) value = (Math.imul(value, 31) + char.codePointAt(0)) >>> 0;
    return AVATAR_COLORS[value % AVATAR_COLORS.length];
}

export function avatar(name, look = {}, size = '') {
    const css = size ? `avatar avatar-${size}` : 'avatar';
    if (look.avatar) return h('img', { class: css, src: look.avatar, alt: '', loading: 'lazy' });
    const node = h('span', { class: css, 'aria-hidden': 'true' }, name.slice(0, 2));
    node.style.backgroundColor = look.color || avatarColor(name);
    return node;
}

export async function getJson(url) {
    const response = await fetch(url, { headers: { 'X-Requested-With': 'XMLHttpRequest' } });
    const result = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(result.error || 'Nu am putut încărca datele.');
    return result;
}

export async function post(url, data = {}) {
    const response = await fetch(url, {
        method: 'POST',
        body: data instanceof FormData ? data : new URLSearchParams(data),
        headers: { 'X-CSRFToken': csrfToken, 'X-Requested-With': 'XMLHttpRequest' },
    });
    const result = await response.json().catch(() => ({}));
    if (!response.ok || result.success === false || result.error) {
        throw new Error(result.error || 'Nu am reușit. Încearcă din nou.');
    }
    return result;
}

/* Preferences of this browser; storage may be unavailable in private modes. */
export function getSetting(key, fallback) {
    try {
        const value = localStorage.getItem(`chat:${key}`);
        return value === null ? fallback : value === '1';
    } catch { return fallback; }
}

export function setSetting(key, value) {
    try { localStorage.setItem(`chat:${key}`, value ? '1' : '0'); } catch { /* not persisted */ }
}

export function toast(text, { title, href, action, onAction, timeout = 5000, className = '' } = {}) {
    const region = $('#toasts');
    const body = h(href ? 'a' : 'p', { href }, title && h('strong', {}, title), text);
    const node = h('div', { class: `toast ${className}` }, body,
        action && h('button', { type: 'button', class: 'btn', on: { click() { node.remove(); onAction(); } } }, action),
        h('button', { type: 'button', class: 'icon-btn', 'aria-label': 'Închide', on: { click: () => node.remove() } }, icon('x-lg')));
    region.append(node);
    // The region is a manual popover, so messages also show above open dialogs.
    if (region.showPopover) {
        if (region.matches(':popover-open')) region.hidePopover();
        region.showPopover();
    }
    while (region.children.length > 4) region.firstElementChild.remove();
    setTimeout(() => {
        node.remove();
        if (!region.children.length && region.matches(':popover-open')) region.hidePopover();
    }, timeout);
    return node;
}

export const showError = (error) => toast(error?.message || String(error));

export function dialog(title, ...content) {
    const node = h('dialog', { 'aria-label': title, on: { close: () => node.remove() } },
        h('div', { class: 'dialog-head' }, h('h2', {}, title),
            h('button', { type: 'button', class: 'icon-btn', 'aria-label': 'Închide', on: { click: () => node.close() } }, icon('x-lg'))),
        h('div', { class: 'dialog-body' }, ...content));
    closeOnBackdrop(node);
    document.body.append(node);
    node.showModal();
    return node;
}

export function closeOnBackdrop(node) {
    node.addEventListener('pointerdown', (event) => { if (event.target === node) node.close(); });
}

export function confirmAction(title, text, action) {
    return new Promise((resolve) => {
        let confirmed = false;
        const node = dialog(title, h('p', {}, text),
            h('div', { class: 'actions' },
                h('button', { type: 'button', class: 'btn btn-danger', on: { click() { confirmed = true; node.close(); } } }, action),
                h('button', { type: 'button', class: 'btn', on: { click: () => node.close() } }, 'Renunță')));
        node.addEventListener('close', () => resolve(confirmed));
    });
}

/** Keep a popover next to its button and inside the viewport. */
export function place(popover, anchor) {
    const button = anchor.getBoundingClientRect();
    const box = popover.getBoundingClientRect();
    const below = button.bottom + 6 + box.height <= innerHeight - 8;
    const top = below ? button.bottom + 6 : button.top - box.height - 6;
    popover.style.top = `${Math.max(8, Math.min(top, innerHeight - box.height - 8))}px`;
    popover.style.left = `${Math.max(12, Math.min(button.right - box.width, innerWidth - box.width - 12))}px`;
}

function moveFocus(event) {
    const step = { ArrowDown: 1, ArrowUp: -1 }[event.key];
    if (!step) return;
    event.preventDefault();
    const items = $$('.menu-item', event.currentTarget);
    items[(items.indexOf(document.activeElement) + step + items.length) % items.length]?.focus();
}

/** Open a menu; items are {icon, label, run, href, danger}, null for a divider, or a node. */
export function openMenu(anchor, items, label) {
    const node = h('div', { popover: 'auto', 'aria-label': label, on: { keydown: moveFocus } },
        items.map((item) => {
            if (item === null) return h('hr', { class: 'menu-divider' });
            if (item instanceof Node) return item;
            return h(item.href ? 'a' : 'button', {
                class: `menu-item${item.danger ? ' danger' : ''}`,
                href: item.href, type: item.href ? undefined : 'button',
                on: { click() { node.hidePopover(); item.run?.(); } },
            }, icon(item.icon), item.label);
        }));
    // Menus opened from a dialog must live inside it, otherwise they are inert.
    (anchor.closest('dialog') || document.body).append(node);
    node.addEventListener('toggle', (event) => {
        if (event.newState === 'closed') { node.remove(); anchor.setAttribute('aria-expanded', 'false'); }
    });
    node.showPopover();
    place(node, anchor);
    anchor.setAttribute('aria-expanded', 'true');
    $('.menu-item', node)?.focus({ preventScroll: true });
    return node;
}

export async function copyText(text, done = 'Copiat.') {
    try {
        await navigator.clipboard.writeText(text);
        toast(done, { timeout: 2000 });
    } catch { toast('Browserul nu a permis copierea.'); }
}

let audio = null;
export function beep(frequency = 660, length = 0.18) {
    if (!getSetting('sound', true)) return;
    try {
        audio ||= new AudioContext();
        const tone = audio.createOscillator();
        const volume = audio.createGain();
        tone.frequency.value = frequency;
        volume.gain.setValueAtTime(0.06, audio.currentTime);
        volume.gain.exponentialRampToValueAtTime(0.0001, audio.currentTime + length);
        tone.connect(volume).connect(audio.destination);
        tone.start();
        tone.stop(audio.currentTime + length);
    } catch { /* sound is optional */ }
}

export function desktopNotify(title, body, tag, href) {
    if (!getSetting('desktop', false) || !('Notification' in window) || Notification.permission !== 'granted') return;
    try {
        const notice = new Notification(title, { body, tag, icon: root.dataset.appIcon });
        notice.onclick = () => { window.focus(); if (href) location.href = href; notice.close(); };
    } catch { /* Android only allows notifications from a service worker */ }
}

export const roomUrl = (name, suffix = '') => `/room/${encodeURIComponent(name)}/${suffix}`;

export async function openDirect(username) {
    const result = await post('/dm/', { username });
    location.href = roomUrl(result.room_name);
}

/** Reconnecting socket for JSON events. */
export function liveSocket(path, { onOpen, onEvent, onClose }) {
    const state = { socket: null, stopped: false, delay: 1000, timer: null };
    function connect() {
        clearTimeout(state.timer);
        const scheme = location.protocol === 'https:' ? 'wss:' : 'ws:';
        const socket = new WebSocket(`${scheme}//${location.host}${path}`);
        state.socket = socket;
        socket.onopen = () => { state.delay = 1000; onOpen?.(socket); };
        socket.onmessage = (event) => {
            let data;
            try { data = JSON.parse(event.data); } catch { return; }
            onEvent(data);
        };
        socket.onclose = (event) => {
            if (state.socket !== socket) return;
            const final = state.stopped || [4401, 4403, 4404].includes(event.code);
            onClose?.(event.code, final);
            if (final) return;
            // Spread reconnections so a restart is not followed by a burst.
            const wait = (event.code === 4429 ? 30000 : state.delay) * (0.7 + Math.random() * 0.6);
            state.timer = setTimeout(connect, wait);
            state.delay = Math.min(state.delay * 2, 20000);
        };
    }
    connect();
    window.addEventListener('online', () => {
        if (!state.stopped && state.socket.readyState > 1) { state.delay = 1000; connect(); }
    });
    // A page restored from the back/forward cache has a dead socket.
    window.addEventListener('pageshow', (event) => { if (event.persisted) location.reload(); });
    return {
        send(data) {
            if (state.socket.readyState !== WebSocket.OPEN) return false;
            state.socket.send(JSON.stringify(data));
            return true;
        },
        stop() { state.stopped = true; state.socket.close(); },
        get open() { return state.socket.readyState === WebSocket.OPEN; },
        get socket() { return state.socket; },
    };
}
