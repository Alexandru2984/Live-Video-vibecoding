/* Interactive content inside messages: polls, games, images and voice messages. */
import { $$, dialog, h, icon, showError } from "../core.js";

export function pollCard(poll, room) {
    const card = h('div', { class: 'card poll', data: { poll: poll.id } });
    updatePoll(card, poll, room);
    return card;
}

export function updatePoll(card, poll, { me, canModerate, send }) {
    const focused = card.contains(document.activeElement) ? document.activeElement.dataset.option : null;
    card.replaceChildren(
        h('strong', { class: 'card-title' }, poll.question),
        ...poll.options.map((option) => {
            const mine = option.voters.includes(me);
            const share = poll.total_votes ? Math.round((option.count / poll.total_votes) * 100) : 0;
            const bar = h('span', { class: 'poll-bar' });
            bar.style.width = `${share}%`;
            return h('button', {
                type: 'button', class: 'poll-option', 'aria-pressed': String(mine), disabled: poll.is_closed,
                title: option.voters.join(', '), data: { option: option.id },
                on: { click: () => send({ type: 'vote_poll', poll_id: poll.id, option_id: option.id }) },
            }, bar, h('span', { class: 'poll-text' }, mine && icon('check2'), option.text), h('span', { class: 'poll-share' }, `${share}%`));
        }),
        h('p', { class: 'card-foot' }, `${poll.total_votes} ${poll.total_votes === 1 ? 'vot' : 'voturi'}${poll.is_closed ? ', închis' : ''}`,
            !poll.is_closed && (poll.creator === me || canModerate) && h('button', {
                type: 'button', class: 'link-btn', on: { click: () => send({ type: 'close_poll', poll_id: poll.id }) },
            }, 'Închide sondajul')),
    );
    if (focused) $$('[data-option]', card).find((node) => node.dataset.option === focused)?.focus();
}

export function gameCard(game, room) {
    const card = h('div', { class: `card game game-${game.kind}`, data: { game: game.id } });
    updateGame(card, game, room);
    return card;
}

function gameStatus(game, me) {
    const names = { 1: game.host, 2: game.guest };
    if (game.result === 3) return 'Remiză!';
    if (game.result) return names[game.result] === me ? 'Ai câștigat!' : `A câștigat ${names[game.result]}.`;
    if (names[game.turn] === me) return 'E rândul tău.';
    if (!names[game.turn]) return game.host === me ? 'Aștepți un adversar.' : 'Mută și joci tu.';
    return `La mutare: ${names[game.turn]}`;
}

export function updateGame(card, game, { me, send }) {
    const names = { 1: game.host, 2: game.guest };
    const mayPlay = !game.result && (names[game.turn] === me || (!game.guest && game.host !== me));
    const joining = !game.guest && game.host !== me && game.turn !== 2;
    const signs = game.kind === 'xo' ? { 1: '×', 2: '○' } : { 1: '', 2: '' };
    const board = h('div', { class: 'game-board' }, [...game.board].map((piece, cell) => h('button', {
        type: 'button', class: `game-cell p${piece === '.' ? 0 : piece}${game.line.includes(cell) ? ' win' : ''}`,
        disabled: !mayPlay || joining || (game.kind === 'xo' ? piece !== '.' : game.board[cell % game.columns] !== '.'),
        'aria-label': `Rândul ${Math.floor(cell / game.columns) + 1}, coloana ${(cell % game.columns) + 1}: ${piece === '.' ? 'liber' : names[piece]}`,
        on: { click: () => send({ type: 'play_game', id: game.id, cell }) },
    }, signs[piece] || '')));
    card.replaceChildren(
        h('strong', { class: 'card-title' }, game.title),
        h('p', { class: 'game-players' }, h('span', { class: 'p1' }, game.host), ' contra ', h('span', { class: 'p2' }, game.guest || '…')),
        board,
        h('p', { class: 'card-foot', role: 'status' }, gameStatus(game, me),
            joining && h('button', { type: 'button', class: 'btn btn-primary', on: { click: () => send({ type: 'play_game', id: game.id, cell: null }) } }, 'Intră în joc'),
            game.result > 0 && [game.host, game.guest].includes(me) && h('button', { type: 'button', class: 'link-btn', on: { click: () => send({ type: 'create_game', kind: game.kind }) } }, 'Încă o partidă')),
    );
}

export function imageNode(attachment, caption) {
    const picture = h('img', { src: attachment.url, alt: caption || 'Imagine trimisă în conversație', loading: 'lazy', width: attachment.width, height: attachment.height });
    return h('button', { type: 'button', class: 'photo', 'aria-label': 'Mărește imaginea', on: { click: () => dialog('Imagine',
        h('img', { class: 'photo-full', src: attachment.url, alt: caption || '', width: attachment.width, height: attachment.height }),
        h('p', {}, h('a', { class: 'btn', href: attachment.url, download: 'micutu.webp' }, icon('download'), 'Descarcă'))).classList.add('dialog-wide') } }, picture);
}

const clock = (seconds) => `${Math.floor(seconds / 60)}:${String(Math.floor(seconds % 60)).padStart(2, '0')}`;
let playing = null;

export function voiceNode(attachment) {
    let audio = null;
    const total = attachment.duration || 1;
    const time = h('span', { class: 'voice-time' }, clock(total));
    const track = h('input', { type: 'range', min: '0', max: String(total), step: '0.1', value: '0', 'aria-label': 'Poziția în mesajul vocal' });
    const button = h('button', { type: 'button', class: 'icon-btn voice-play', 'aria-label': 'Redă mesajul vocal' }, icon('play-fill'));
    const show = (active) => {
        button.replaceChildren(icon(active ? 'pause-fill' : 'play-fill'));
        button.setAttribute('aria-label', active ? 'Pune pauză' : 'Redă mesajul vocal');
    };
    async function load() {
        // Fetching the whole file avoids range requests, which Safari needs for <audio src>.
        const response = await fetch(attachment.url);
        if (!response.ok) throw new Error('Mesajul vocal nu mai este disponibil.');
        audio = new Audio(URL.createObjectURL(await response.blob()));
        audio.ontimeupdate = () => { track.value = String(audio.currentTime); time.textContent = clock(audio.currentTime); };
        audio.onpause = () => show(false);
        audio.onplay = () => show(true);
        audio.onended = () => { track.value = '0'; time.textContent = clock(total); };
    }
    button.addEventListener('click', async () => {
        try {
            if (!audio) { button.disabled = true; await load(); }
            if (audio.paused) {
                if (playing !== audio) playing?.pause();
                playing = audio;
                await audio.play();
            } else audio.pause();
        } catch (error) { showError(error.name === 'NotSupportedError' ? 'Browserul tău nu poate reda acest format.' : error); } finally { button.disabled = false; }
    });
    track.addEventListener('input', () => { if (audio) audio.currentTime = Number(track.value); });
    return h('div', { class: 'voice' }, button, track, time);
}
