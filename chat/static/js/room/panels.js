/* The side panel (people, search, pinned), profiles, reports and room management. */
import { $, $$, avatar, confirmAction, copyText, dialog, getJson, getSetting, h, icon, openDirect, openMenu, post, roomUrl, setSetting, showError, toast } from "../core.js";
import { pollCard } from "./cards.js";

const DURATIONS = [['600', '10 minute'], ['3600', 'o oră'], ['86400', 'o zi'], ['604800', '7 zile'], ['0', 'fără limită']];
const when = new Intl.DateTimeFormat('ro-RO', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });

export class Panels {
    constructor(room) {
        this.room = room;
        this.panel = $('#sidePanel');
        this.pinned = new Map(room.config.pinned.map((item) => [item.id, item]));
        this.polls = new Map(JSON.parse($('#initial-polls').textContent).map((poll) => [poll.id, poll]));
        $$('[data-panel]').forEach((button) => button.addEventListener('click', () => this.show(button.dataset.panel, button)));
        $('#closePanel').addEventListener('click', () => this.hide());
        this.panel.addEventListener('keydown', (event) => { if (event.key === 'Escape') this.hide(); });
        $('#searchForm').addEventListener('submit', (event) => { event.preventDefault(); this.search(); });
        $('#searchInput').addEventListener('input', () => { clearTimeout(this.searchTimer); this.searchTimer = setTimeout(() => this.search(), 300); });
        for (const [id, key, fallback] of [['#soundToggle', 'sound', true], ['#desktopToggle', 'desktop', false]]) {
            const input = $(id);
            input.checked = getSetting(key, fallback) && (key !== 'desktop' || window.Notification?.permission === 'granted');
            input.addEventListener('change', async () => {
                if (key === 'desktop' && input.checked && await window.Notification?.requestPermission() !== 'granted') {
                    input.checked = false;
                    toast('Browserul nu permite notificări pentru acest site.');
                }
                setSetting(key, input.checked);
            });
        }
        this.setupPoll();
        this.setupReport();
        this.setupSettings();
        this.renderPinned();
        if (matchMedia('(min-width: 1200px)').matches) this.show('people');
    }

    show(name, button) {
        if (!this.panel.hidden && this.current === name && button) { this.hide(); return; }
        this.current = name;
        this.panel.hidden = false;
        $$('[data-section]', this.panel).forEach((section) => { section.hidden = section.dataset.section !== name; });
        $('#panelTitle').textContent = { people: 'Oameni', search: 'Caută', pinned: 'Fixate' }[name];
        $$('[data-panel]').forEach((item) => item.setAttribute('aria-expanded', String(item.dataset.panel === name)));
        if (name === 'search') $('#searchInput').focus();
        else if (button) $('#closePanel').focus({ preventScroll: true });
    }

    hide() {
        this.panel.hidden = true;
        $$('[data-panel]').forEach((item) => item.setAttribute('aria-expanded', 'false'));
    }

    /** On phones the panel covers the conversation. */
    leaveOverlay() { if (matchMedia('(max-width: 1099px)').matches) this.hide(); }

    renderPeople(users) {
        $('#onlineCount').textContent = String(users.length);
        $('#peopleList').replaceChildren(...users.map((name) => h('li', {}, h('button', { type: 'button', class: 'person', on: { click: () => this.profile(name) } },
            avatar(name, this.room.look(name), 'small'), h('span', { class: 'name' }, name), name === this.room.me && h('small', {}, 'tu')))));
    }

    /* Search */
    async search() {
        const query = $('#searchInput').value.trim();
        const list = $('#searchResults');
        if (query.length < 2) { list.replaceChildren(); return; }
        const request = {};
        this.searchRequest = request;
        try {
            const { messages } = await getJson(roomUrl(this.room.name, `search/?q=${encodeURIComponent(query)}`));
            if (this.searchRequest !== request) return;
            list.replaceChildren(...messages.map((message) => this.result(message, message.message, when.format(new Date(message.iso)))));
            if (!messages.length) list.append(h('li', { class: 'empty' }, `Niciun mesaj cu „${query}”.`));
        } catch (error) { showError(error); }
    }

    result(message, text, note, extra) {
        return h('li', {}, h('button', { type: 'button', class: 'result-row', on: { click: () => { this.leaveOverlay(); this.room.timeline.jump(message.id); } } },
            h('strong', {}, message.username), note && h('small', {}, note), h('span', {}, text || 'Mesaj')), extra);
    }

    /* Pinned messages and open polls */
    renderPinned() {
        const polls = [...this.polls.values()].filter((poll) => !poll.is_closed);
        const total = this.pinned.size + polls.length;
        $('#pinnedCount').textContent = String(total);
        $('#pinnedCount').hidden = !total;
        $('#openPolls').replaceChildren(...polls.map((poll) => pollCard(poll, this.room)));
        $('#pinnedList').replaceChildren(...[...this.pinned.values()].map((message) => this.result(message, message.message, '', this.room.config.canPin && h('button', {
            type: 'button', class: 'icon-btn', 'aria-label': 'Anulează fixarea', on: { click: () => this.room.send({ type: 'pin_message', id: message.id }) },
        }, icon('x-lg')))));
        $('#pinnedEmpty').hidden = total > 0;
    }

    onPinned(data) {
        if (data.is_pinned) this.pinned.set(data.id, data); else this.pinned.delete(data.id);
        this.renderPinned();
    }

    onPoll(poll) { this.polls.set(poll.id, poll); this.renderPinned(); }

    onDeleted(id, pollId) {
        this.pinned.delete(id);
        this.polls.delete(pollId);
        this.renderPinned();
    }

    setupPoll() {
        const box = $('#pollDialog');
        const form = $('form', box);
        const options = $('#pollOptions');
        const add = () => {
            const index = options.children.length + 1;
            options.append(h('input', { name: 'option', maxlength: '120', placeholder: `Varianta ${index}`, 'aria-label': `Varianta ${index}`, required: index <= 2, autocomplete: 'off' }));
            $('#addOption').hidden = index >= 6;
        };
        add(); add();
        $('#addOption').addEventListener('click', () => { add(); options.lastElementChild.focus(); });
        form.addEventListener('submit', (event) => {
            event.preventDefault();
            const values = $$('input', options).map((input) => input.value.trim()).filter(Boolean);
            if (new Set(values.map((value) => value.toLowerCase())).size < 2) { showError('Scrie cel puțin două variante diferite.'); return; }
            if (!this.room.send({ type: 'create_poll', question: form.question.value.trim(), options: values })) { showError('Ești deconectat. Reîncearcă imediat.'); return; }
            form.reset();
            box.close();
        });
    }

    /* Reports */
    setupReport() {
        const form = $('#reportDialog form');
        form.addEventListener('submit', async (event) => {
            event.preventDefault();
            try {
                await post(roomUrl(this.room.name, `messages/${this.reporting.id}/report/`), new FormData(form));
                $('#reportDialog').close();
                toast('Raport trimis. Mulțumim.', this.room.timeline.blocked.has(this.reporting.username) ? {} : { action: 'Blochează persoana', onAction: () => this.block(this.reporting.username, true) });
            } catch (error) { showError(error); }
        });
    }

    report(message) {
        this.reporting = message;
        $('#reportDialog form').reset();
        $('#reportDialog').showModal();
    }

    async block(username, blocked) {
        try {
            await post(`/users/${encodeURIComponent(username)}/block/`, { blocked: String(blocked) });
            toast(blocked ? `Nu mai vezi mesajele de la ${username}.` : `Vezi din nou mesajele de la ${username}.`);
        } catch (error) { showError(error); }
    }

    /* Profile */
    async profile(username) {
        let person;
        try { person = await getJson(`/users/${encodeURIComponent(username)}/profile/`); } catch { toast('Profilul nu este disponibil.'); return; }
        const own = person.username === this.room.me;
        const box = dialog(person.username,
            h('div', { class: 'profile-top' }, avatar(person.username, person, 'large'), h('div', {},
                (person.status_emoji || person.status_text) && h('p', { class: 'profile-status' }, `${person.status_emoji} ${person.status_text}`.trim()),
                h('p', { class: 'field-note' }, `Aici din ${person.joined}, ${person.message_count} ${person.message_count === 1 ? 'mesaj public' : 'mesaje publice'}`))),
            person.bio && h('p', { class: 'profile-bio' }, person.bio),
            own ? h('a', { class: 'btn', href: '/account/profile/' }, 'Editează profilul') : h('div', { class: 'actions' },
                !this.room.config.direct && h('button', { type: 'button', class: 'btn btn-primary', on: { click: () => openDirect(person.username).catch(showError) } }, icon('chat-left-text'), 'Mesaj direct'),
                h('button', { type: 'button', class: 'btn', on: { click: () => { box.close(); this.leaveOverlay(); this.room.composer.mention(person.username); } } }, icon('at'), 'Menționează'),
                h('button', { type: 'button', class: 'btn', on: { click: () => { box.close(); this.block(person.username, !person.is_blocked); } } }, icon('slash-circle'), person.is_blocked ? 'Deblochează' : 'Blochează')));
        if (!own && this.room.config.canModerate && !this.room.config.direct) $('.dialog-body', box).append(this.moderationTools(person.username, box));
    }

    moderationTools(username, box) {
        const { config } = this.room;
        const duration = h('select', { 'aria-label': 'Durata sancțiunii' }, DURATIONS.map(([value, label]) => h('option', { value, selected: value === '3600' }, label)));
        const act = (action, label, danger) => h('button', {
            type: 'button', class: `btn${danger ? ' btn-danger' : ''}`,
            on: { click: async () => { if (await this.moderate(action, username, { duration: duration.value })) box.close(); } },
        }, label);
        return h('section', { class: 'mod-tools' }, h('h3', {}, 'Moderare'),
            h('div', { class: 'actions' }, duration, act('mute', 'Oprește mesajele'), act('ban', 'Blochează accesul', true)),
            config.isOwner && h('div', { class: 'actions' }, act('promote', 'Numește moderator'), act('demote', 'Retrage rolul')));
    }

    async moderate(action, username, fields = {}) {
        try {
            await post(roomUrl(this.room.name, 'moderate/'), { action, username, ...fields });
            toast({ mute: 'Mesajele au fost oprite.', ban: 'Accesul a fost blocat.', promote: `${username} este moderator.`, demote: 'Rolul a fost retras.', transfer: `Camera îi aparține lui ${username}.` }[action] || 'Gata.');
            return true;
        } catch (error) { showError(error); return false; }
    }

    /* Room settings */
    setupSettings() {
        const box = $('#settingsDialog');
        if (!box) return;
        $$('[data-settings]').forEach((button) => button.addEventListener('click', () => { box.showModal(); this.loadModeration(); }));
        const form = $('#roomForm');
        form?.addEventListener('submit', async (event) => {
            event.preventDefault();
            const data = new FormData(form);
            data.set('is_private', String(form.is_private.checked));
            try { await post(roomUrl(this.room.name, 'update/'), data); toast('Setările au fost salvate.'); box.close(); } catch (error) { showError(error); }
        });
        $('#inviteBtn')?.addEventListener('click', async () => {
            try {
                const { invite_url: link, qr } = await post(roomUrl(this.room.name, 'invite/'));
                $('#inviteLink').value = link;
                $('#inviteQr').src = qr;
                $('#inviteResult').hidden = false;
                if (navigator.share && matchMedia('(pointer: coarse)').matches) navigator.share({ title: `Invitație în ${this.room.name}`, url: link }).catch(() => {});
                else copyText(link, 'Linkul a fost copiat.');
            } catch (error) { showError(error); }
        });
        $('#revokeBtn')?.addEventListener('click', async () => {
            if (!await confirmAction('Anulezi invitațiile?', 'Toate linkurile trimise până acum nu vor mai funcționa.', 'Anulează linkurile')) return;
            try { await post(roomUrl(this.room.name, 'invite/revoke/')); $('#inviteResult').hidden = true; toast('Linkurile vechi nu mai funcționează.'); } catch (error) { showError(error); }
        });
        $('#deleteRoomBtn')?.addEventListener('click', async () => {
            if (!await confirmAction(`Ștergi ${this.room.name}?`, 'Toate mesajele și fișierele dispar definitiv, pentru toată lumea.', 'Șterge camera')) return;
            try { await post(roomUrl(this.room.name, 'delete/')); location.href = '/'; } catch (error) { showError(error); }
        });
    }

    async loadModeration() {
        const target = $('#moderationData');
        let data;
        try { data = await getJson(roomUrl(this.room.name, 'moderation/')); } catch (error) { target.replaceChildren(h('p', { class: 'note note-error' }, error.message)); return; }
        const row = (name, note, items) => h('li', {}, h('span', { class: 'row-main' }, h('strong', {}, name), note && h('small', {}, note)),
            items.length > 0 && h('button', { type: 'button', class: 'icon-btn', 'aria-label': `Acțiuni pentru ${name}`, on: { click: (event) => openMenu(event.currentTarget, items, `Acțiuni pentru ${name}`) } }, icon('three-dots')));
        const act = (action, name, label, iconName, danger) => ({ label, icon: iconName, danger, run: async () => { if (await this.moderate(action, name)) this.loadModeration(); } });
        const roles = (name) => (data.is_owner ? [
            data.moderators.includes(name) ? act('demote', name, 'Retrage rolul de moderator', 'shield-check') : act('promote', name, 'Numește moderator', 'shield-check'),
            { label: 'Transferă camera', icon: 'arrow-right', run: async () => { if (await confirmAction(`Transferi camera către ${name}?`, 'Rămâi moderator, dar noul proprietar decide de acum înainte.', 'Transferă') && await this.moderate('transfer', name)) location.reload(); } },
        ] : []);
        const kick = (name) => ({ label: 'Elimină din cameră', icon: 'person-x', danger: true, run: async () => {
            try { await post(roomUrl(this.room.name, 'kick/'), { username: name }); this.loadModeration(); } catch (error) { showError(error); }
        } });
        const team = [data.owner && row(data.owner, 'Proprietar', []), ...data.moderators.map((name) => row(name, 'Moderator', roles(name)))].filter(Boolean);
        const members = data.members.filter((name) => name !== data.owner && !data.moderators.includes(name));
        target.replaceChildren(
            h('h3', {}, 'Echipa'), h('ul', { class: 'rows' }, team),
            ...(members.length ? [h('h3', {}, 'Membri'), h('ul', { class: 'rows' }, members.map((name) => row(name, '', [...roles(name), ...(this.room.config.isOwner ? [kick(name)] : [])])))] : []),
            ...(data.sanctions.length ? [h('h3', {}, 'Sancțiuni active'), h('ul', { class: 'rows' }, data.sanctions.map((item) => row(item.username, `${item.kind === 'ban' ? 'Acces blocat' : 'Mesaje oprite'} ${item.until ? `până la ${when.format(new Date(item.until))}` : 'fără limită'}`,
                [act(item.kind === 'ban' ? 'unban' : 'unmute', item.username, 'Ridică sancțiunea', 'check2')])))] : []),
            ...(data.log.length ? [h('details', {}, h('summary', {}, 'Istoricul moderării'), h('ul', { class: 'mod-log' }, data.log.map((entry) => h('li', {}, `${entry.actor} ${entry.summary}`, h('small', {}, when.format(new Date(entry.at)))))))] : []));
    }
}
