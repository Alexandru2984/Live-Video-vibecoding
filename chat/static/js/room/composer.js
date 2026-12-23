import { $, h, icon, place, post, roomUrl, showError, toast } from "../core.js";

const EMOJI = '😀 😁 😂 🤣 😊 😍 😘 😎 🤔 🙄 😴 😅 😇 🥳 🤩 😜 🤗 🫡 😬 😢 😭 😡 🤯 😱 🥶 🤒 👋 👍 👎 👏 🙌 🙏 🤝 💪 👀 🧠 ❤️ 🧡 💛 💚 💙 💜 🖤 💔 🔥 ✨ 💯 🎉 🎂 🎁 🍕 🍔 🌮 🍺 🍷 ☕ 🍿 ⚽ 🏀 🎮 🎲 🎸 🎧 📷 🚗 ✈️ 🏠 🌧️ ☀️ 🌙 ⭐ 🌈 🐶 🐱 🦊 🐻 🐸 🐢 🌹 🌲 ✅ ❌ ❓ ❗ 💤 🚀'.split(' ');
const COMMANDS = [
    ['/roll', '/roll 2d6', 'Aruncă zaruri, rezultatul vine de la server'], ['/flip', '/flip', 'Dă cu banul'],
    ['/oracol', '/oracol plouă mâine?', 'Pune o întrebare'], ['/alege', '/alege pizza, burger', 'Alege la întâmplare'],
    ['/me', '/me pune de cafea', 'Descrie ce faci'], ['/sondaj', '/sondaj', 'Pornește un sondaj'],
    ['/xo', '/xo', 'Joacă X și 0'], ['/4', '/4', 'Joacă 4 în linie'], ['/subiect', '/subiect filmul de diseară', 'Schimbă subiectul camerei'],
];
const RESIZE_ABOVE = 1.5 * 1024 * 1024;
const MAX_SIDE = 1600;
const VOICE_LIMIT = 180;

/** Large pictures are reduced here: faster to send, and within what the server decodes. */
async function shrink(file) {
    if (file.type === 'image/gif') return file;
    try {
        const bitmap = await createImageBitmap(file);
        const scale = Math.min(1, MAX_SIDE / Math.max(bitmap.width, bitmap.height));
        if (scale === 1 && file.size <= RESIZE_ABOVE) return file;
        const canvas = h('canvas', { width: Math.round(bitmap.width * scale), height: Math.round(bitmap.height * scale) });
        const context = canvas.getContext('2d');
        context.fillStyle = '#ffffff';
        context.fillRect(0, 0, canvas.width, canvas.height);
        context.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
        return await new Promise((resolve) => canvas.toBlob((blob) => resolve(blob || file), 'image/jpeg', 0.88));
    } catch { return file; }
}

export class Composer {
    constructor(room) {
        this.room = room;
        this.form = $('#composer');
        this.input = $('#messageInput');
        this.context = $('#composeContext');
        this.suggest = $('#suggest');
        this.draftKey = `draft:${room.name}`;
        this.reply = null;
        this.editing = null;
        this.typingAt = 0;
        this.uploading = false;
        this.touch = matchMedia('(pointer: coarse)').matches;
        try { this.input.value = sessionStorage.getItem(this.draftKey) || ''; } catch { /* no drafts */ }
        this.form.addEventListener('submit', (event) => { event.preventDefault(); this.submit(); });
        this.input.addEventListener('input', () => this.onInput());
        this.input.addEventListener('keydown', (event) => this.onKey(event));
        this.input.addEventListener('blur', () => setTimeout(() => { this.suggest.hidden = true; }, 200));
        this.input.addEventListener('paste', (event) => {
            const file = [...event.clipboardData.files].find((item) => item.type.startsWith('image/'));
            if (file) { event.preventDefault(); this.previewImage(file); }
        });
        $('#cancelContext').addEventListener('click', () => this.clearContext());
        $('#imageInput').addEventListener('change', (event) => {
            const [file] = event.target.files;
            event.target.value = '';
            if (file) this.previewImage(file);
        });
        const area = $('.room-main');
        area.addEventListener('dragover', (event) => { if (event.dataTransfer.types.includes('Files')) event.preventDefault(); });
        area.addEventListener('drop', (event) => {
            const file = [...event.dataTransfer.files].find((item) => item.type.startsWith('image/'));
            if (!file) return;
            event.preventDefault();
            this.previewImage(file);
        });
        this.setupEmoji();
        this.setupVoice();
        this.resize();
        if (!this.touch) this.input.focus({ preventScroll: true });
    }

    setupEmoji() {
        const panel = $('#emojiPanel');
        panel.append(...EMOJI.map((emoji) => h('button', { type: 'button', class: 'emoji', 'aria-label': emoji, on: { click: () => this.insertText(emoji) } }, emoji)));
        panel.addEventListener('toggle', (event) => { if (event.newState === 'open') place(panel, $('#emojiBtn')); });
    }

    insertText(text) {
        this.input.setRangeText(text, this.input.selectionStart, this.input.selectionEnd, 'end');
        this.onInput();
        if (!this.touch) this.input.focus();
    }

    mention(username) {
        const before = this.input.value.slice(0, this.input.selectionStart);
        this.insertText(`${before && !/\s$/.test(before) ? ' ' : ''}@${username} `);
        this.input.focus();
    }

    resize() {
        this.input.style.height = 'auto';
        this.input.style.height = `${Math.min(this.input.scrollHeight + 2, 180)}px`;
        this.form.classList.toggle('has-text', Boolean(this.input.value.trim()) || Boolean(this.editing));
    }

    onInput() {
        this.resize();
        if (!this.editing) try { sessionStorage.setItem(this.draftKey, this.input.value); } catch { /* no drafts */ }
        this.updateSuggest();
        const now = Date.now();
        if (this.input.value.trim() && !this.input.value.startsWith('/') && now - this.typingAt > 1500) {
            this.typingAt = now;
            this.room.send({ type: 'typing', is_typing: true });
        }
        clearTimeout(this.typingTimer);
        this.typingTimer = setTimeout(() => this.stopTyping(), 2500);
    }

    stopTyping() {
        clearTimeout(this.typingTimer);
        if (!this.typingAt) return;
        this.typingAt = 0;
        this.room.send({ type: 'typing', is_typing: false });
    }

    updateSuggest() {
        const before = this.input.value.slice(0, this.input.selectionStart);
        const mention = before.match(/(?:^|\s)@([A-Za-z0-9_.-]*)$/);
        const command = !this.editing && this.input.value.match(/^\/\S*$/);
        let options = [];
        if (mention) {
            const typed = mention[1].toLowerCase();
            options = this.room.knownPeople().filter((name) => name !== this.room.me && name.toLowerCase().startsWith(typed)).slice(0, 6)
                .map((name) => [`@${name}`, '', () => { this.input.setRangeText(`@${name} `, before.length - mention[1].length - 1, before.length, 'end'); }]);
        } else if (command) {
            options = COMMANDS.filter(([name]) => name.startsWith(command[0]))
                .map(([name, example, about]) => [example, about, () => { this.input.value = `${name}${example === name ? '' : ' '}`; }]);
        }
        this.suggest.hidden = !options.length;
        this.suggest.replaceChildren(...options.map(([label, about, apply], index) => h('button', {
            type: 'button', class: `menu-item${index ? '' : ' active'}`, tabindex: '-1',
            on: { pointerdown: (event) => event.preventDefault(), click: () => { apply(); this.suggest.hidden = true; this.onInput(); this.input.focus(); } },
        }, h('strong', {}, label), about && h('small', {}, about))));
    }

    onKey(event) {
        if (event.isComposing) return;
        if (!this.suggest.hidden) {
            const items = [...this.suggest.children];
            const active = items.findIndex((item) => item.classList.contains('active'));
            const step = { ArrowDown: 1, ArrowUp: -1 }[event.key];
            if (step) {
                event.preventDefault();
                items[active].classList.remove('active');
                items[(active + step + items.length) % items.length].classList.add('active');
                return;
            }
            const exact = event.key === 'Enter' && this.input.value.startsWith('/')
                && COMMANDS.some(([name, example]) => name === example && name === this.input.value.trim());
            if (event.key === 'Tab' || (event.key === 'Enter' && !event.shiftKey && !exact)) { event.preventDefault(); items[active].click(); return; }
            if (event.key === 'Escape') { event.stopPropagation(); this.suggest.hidden = true; return; }
        }
        if (event.key === 'Enter' && !event.shiftKey && !this.touch) { event.preventDefault(); this.submit(); }
        if (event.key === 'Escape' && (this.reply || this.editing)) this.clearContext();
        if (event.key === 'ArrowUp' && !this.input.value && !this.editing) {
            const last = this.room.lastOwnEditable();
            if (last) { event.preventDefault(); this.startEdit(last); }
        }
    }

    showContext(iconName, label, text) {
        $('#contextIcon').replaceChildren(icon(iconName));
        $('#contextLabel').textContent = label;
        $('#contextText').textContent = text;
        this.context.hidden = false;
        this.input.focus();
    }

    startReply(message) {
        this.clearContext();
        this.reply = message.id;
        this.showContext('reply', `Răspuns pentru ${message.username}`, message.message || (message.kind === 'voice' ? 'Mesaj vocal' : 'Imagine'));
    }

    startEdit(message) {
        this.clearContext();
        this.editing = message.id;
        this.draft = this.input.value;
        this.input.value = message.message;
        this.showContext('pencil', 'Editezi mesajul', message.message);
        this.resize();
    }

    clearContext() {
        if (this.editing) this.input.value = this.draft || '';
        this.reply = null;
        this.editing = null;
        this.context.hidden = true;
        this.resize();
    }

    submit() {
        const text = this.input.value.trim();
        const { room } = this;
        if (!text) return;
        const [command, ...rest] = text.split(' ');
        let sent = true;
        if (this.editing) sent = room.send({ type: 'edit_message', id: this.editing, message: text });
        else if (command === '/sondaj') $('#pollDialog').showModal();
        else if (command === '/xo') sent = room.send({ type: 'create_game', kind: 'xo' });
        else if (command === '/4') sent = room.send({ type: 'create_game', kind: 'four' });
        else if (command === '/subiect') sent = room.send({ type: 'set_topic', topic: rest.join(' ') });
        else sent = room.send({ type: 'message', message: text, reply_to: this.reply });
        if (!sent) { toast('Ești deconectat. Mesajul rămâne aici până revine conexiunea.'); return; }
        this.stopTyping();
        const wasEditing = this.editing;
        this.clearContext();
        if (!wasEditing) this.input.value = '';
        try { sessionStorage.setItem(this.draftKey, this.input.value); } catch { /* no drafts */ }
        this.suggest.hidden = true;
        this.resize();
    }

    previewImage(file) {
        const dialog = $('#imageDialog');
        const form = $('form', dialog);
        const preview = $('img', dialog);
        const url = URL.createObjectURL(file);
        preview.src = url;
        form.reset();
        form.caption.value = this.input.value.startsWith('/') || this.editing ? '' : this.input.value.trim();
        const usedDraft = Boolean(form.caption.value);
        form.onsubmit = async (event) => {
            event.preventDefault();
            const button = $('[type=submit]', form);
            button.disabled = true;
            if (await this.upload('image', await shrink(file), { caption: form.caption.value.trim() })) {
                if (usedDraft) { this.input.value = ''; this.onInput(); }
                dialog.close();
            }
            button.disabled = false;
        };
        dialog.addEventListener('close', () => URL.revokeObjectURL(url), { once: true });
        dialog.showModal();
    }

    async upload(kind, file, fields) {
        if (this.uploading) return false;
        this.uploading = true;
        this.form.classList.add('busy');
        const data = new FormData();
        data.append('kind', kind);
        for (const [key, value] of Object.entries(fields)) data.append(key, value);
        if (this.reply) data.append('reply_to', this.reply);
        data.append('file', file, kind);
        try {
            await post(roomUrl(this.room.name, 'upload/'), data);
            if (this.reply) this.clearContext();
            return true;
        } catch (error) { showError(error); return false; } finally {
            this.uploading = false;
            this.form.classList.remove('busy');
        }
    }

    setupVoice() {
        const button = $('#voiceBtn');
        const bar = $('#voiceBar');
        let recorder = null;
        let started = 0;
        let ticker = null;
        const seconds = () => Math.round((Date.now() - started) / 1000);
        const finish = (send) => { if (recorder?.state === 'recording') { recorder.send = send; recorder.stop(); } };
        if (!window.MediaRecorder || !navigator.mediaDevices) { button.hidden = true; return; }
        button.addEventListener('click', async () => {
            if (recorder) return;
            let stream;
            try { stream = await navigator.mediaDevices.getUserMedia({ audio: true }); } catch {
                toast('Nu am acces la microfon. Verifică permisiunea din browser.');
                return;
            }
            const type = ['audio/webm;codecs=opus', 'audio/ogg;codecs=opus', 'audio/mp4'].find((name) => MediaRecorder.isTypeSupported(name));
            const chunks = [];
            recorder = new MediaRecorder(stream, { mimeType: type, audioBitsPerSecond: 48000 });
            recorder.ondataavailable = (event) => chunks.push(event.data);
            recorder.onstop = async () => {
                const { send } = recorder;
                const duration = Math.max(1, Math.min(seconds(), VOICE_LIMIT));
                recorder = null;
                clearInterval(ticker);
                stream.getTracks().forEach((track) => track.stop());
                bar.hidden = true;
                this.form.classList.remove('recording');
                if (send && chunks.length) await this.upload('voice', new Blob(chunks), { duration });
            };
            recorder.start(1000);
            started = Date.now();
            bar.hidden = false;
            this.form.classList.add('recording');
            const tick = () => {
                $('#voiceTimer').textContent = `${Math.floor(seconds() / 60)}:${String(seconds() % 60).padStart(2, '0')}`;
                if (seconds() >= VOICE_LIMIT) finish(true);
            };
            tick();
            ticker = setInterval(tick, 500);
            $('#voiceSend').focus();
        });
        $('#voiceSend').addEventListener('click', () => finish(true));
        $('#voiceCancel').addEventListener('click', () => finish(false));
    }
}
