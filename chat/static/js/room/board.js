import { $, $$, confirmAction, h } from "../core.js";

const COLORS = { ink: '#2a1724', red: '#d13a22', blue: '#2456a8', green: '#1f7a4d', yellow: '#e0a800', eraser: '#ffffff' };
const LABELS = { ink: 'Negru', red: 'Roșu', blue: 'Albastru', green: 'Verde', yellow: 'Galben', eraser: 'Radieră' };
const RANGE = 1000;
const MAX_POINTS = 120;

/** Shared drawing surface; coordinates are 0-1000 on both axes, whatever the screen size. */
export class Board {
    constructor(room) {
        this.room = room;
        this.dialog = $('#boardDialog');
        this.canvas = $('#board');
        this.context = this.canvas.getContext('2d');
        this.strokes = [];
        this.pending = [];
        this.color = 'ink';
        this.width = 5;
        this.current = null;
        this.setupTools();
        this.dialog.addEventListener('close', () => room.send({ type: 'board_close' }));
        this.canvas.addEventListener('pointerdown', (event) => {
            if (!event.isPrimary || event.button) return;
            this.canvas.setPointerCapture(event.pointerId);
            this.current = { color: this.color, width: this.color === 'eraser' ? 12 : this.width, points: [] };
            this.track(event);
        });
        this.canvas.addEventListener('pointermove', (event) => { if (this.current && event.isPrimary) this.track(event); });
        for (const type of ['pointerup', 'pointercancel']) this.canvas.addEventListener(type, () => this.finish());
        new ResizeObserver(() => this.fit()).observe(this.canvas);
    }

    setupTools() {
        const tools = $('#boardTools');
        const select = (group, chosen) => $$(`[data-${group}]`, tools).forEach((button) => button.setAttribute('aria-pressed', String(button === chosen)));
        for (const [name, value] of Object.entries(COLORS)) {
            const swatch = h('span', { class: 'swatch' });
            swatch.style.backgroundColor = value;
            tools.append(h('button', { type: 'button', class: 'icon-btn', 'aria-label': LABELS[name], title: LABELS[name], 'aria-pressed': String(name === this.color), data: { color: name }, on: { click: (event) => { this.color = name; select('color', event.currentTarget); } } }, swatch));
        }
        for (const [width, label] of [[2, 'Linie subțire'], [5, 'Linie medie'], [12, 'Linie groasă']]) {
            tools.append(h('button', { type: 'button', class: 'icon-btn', 'aria-label': label, 'aria-pressed': String(width === this.width), data: { width }, on: { click: (event) => { this.width = width; select('width', event.currentTarget); } } }, h('span', { class: `line line-${width}` })));
        }
        $('#boardUndo').addEventListener('click', () => this.room.send({ type: 'board_undo' }));
        $('#boardClear').addEventListener('click', async () => {
            if (await confirmAction('Ștergi toată tabla?', 'Desenul dispare pentru toată lumea din cameră.', 'Șterge tabla')) this.room.send({ type: 'board_clear' });
        });
        $('#boardSave').addEventListener('click', () => {
            const link = h('a', { href: this.canvas.toDataURL('image/png'), download: `tabla-${this.room.name}.png` });
            link.click();
        });
    }

    open() {
        this.dialog.showModal();
        this.fit();
        this.room.send({ type: 'board_open' });
    }

    reopen() { if (this.dialog.open) this.room.send({ type: 'board_open' }); }

    track(event) {
        const box = this.canvas.getBoundingClientRect();
        const scale = (value, size) => Math.max(0, Math.min(RANGE, Math.round((value / size) * RANGE)));
        const { points } = this.current;
        for (const sample of event.getCoalescedEvents?.() || [event]) {
            const x = scale(sample.clientX - box.left, box.width);
            const y = scale(sample.clientY - box.top, box.height);
            const length = points.length;
            if (length && Math.hypot(points[length - 2] - x, points[length - 1] - y) < 4) continue;
            points.push(x, y);
            if (points.length >= MAX_POINTS * 2) this.finish([x, y]);
            if (points !== this.current.points) return;
        }
        this.draw();
    }

    finish(next) {
        const stroke = this.current;
        if (!stroke) return;
        // A long line continues as a new stroke from its last point.
        this.current = next ? { ...stroke, points: [...next] } : null;
        if (stroke.points.length === 2) stroke.points.push(...stroke.points);
        if (stroke.points.length >= 4 && this.room.send({ type: 'board_stroke', ...stroke })) {
            this.pending.push(stroke);
            // The server may refuse a stroke; do not keep showing it only here.
            setTimeout(() => { if (this.pending.includes(stroke)) { this.pending.splice(this.pending.indexOf(stroke), 1); this.draw(); } }, 4000);
        }
        this.draw();
    }

    handle(data) {
        if (data.type === 'board') { this.strokes = data.strokes; this.pending = []; }
        else if (data.type === 'board_stroke') {
            this.strokes.push(data);
            if (data.by === this.room.peerId) this.pending.shift();
        } else if (data.type === 'board_undo') this.strokes = this.strokes.filter((stroke) => stroke.id !== data.id);
        else if (data.type === 'board_clear') this.strokes = [];
        this.draw();
    }

    fit() {
        const scale = Math.min(devicePixelRatio || 1, 2);
        const width = Math.round(this.canvas.clientWidth * scale);
        const height = Math.round(this.canvas.clientHeight * scale);
        if (!width || (this.canvas.width === width && this.canvas.height === height)) return;
        this.canvas.width = width;
        this.canvas.height = height;
        this.draw();
    }

    draw() {
        const { context, canvas } = this;
        context.fillStyle = '#ffffff';
        context.fillRect(0, 0, canvas.width, canvas.height);
        context.lineCap = 'round';
        context.lineJoin = 'round';
        for (const { color, width, points } of [...this.strokes, ...this.pending, ...(this.current ? [this.current] : [])]) {
            context.strokeStyle = COLORS[color];
            context.lineWidth = (width * canvas.width) / RANGE * (color === 'eraser' ? 3 : 1);
            context.beginPath();
            for (let index = 0; index < points.length; index += 2) {
                context.lineTo((points[index] * canvas.width) / RANGE, (points[index + 1] * canvas.height) / RANGE);
            }
            context.stroke();
        }
    }
}
