import { $, $$, avatar, getJson, h, icon, openMenu, showError, toast } from "../core.js";

const VIDEO = { width: { ideal: 960 }, height: { ideal: 540 }, frameRate: { ideal: 24, max: 30 } };
const stopStream = (stream) => stream?.getTracks().forEach((track) => track.stop());

/** Ask for the wanted devices, giving up the camera first and then the microphone. */
async function openDevices(wantVideo, { camera, microphone, facingMode } = {}) {
    if (!navigator.mediaDevices) throw new Error('Browserul nu permite apeluri pe această pagină.');
    const audio = microphone ? { deviceId: { exact: microphone } } : true;
    const video = wantVideo && { ...VIDEO, ...(camera ? { deviceId: { exact: camera } } : {}), ...(facingMode ? { facingMode } : {}) };
    const attempts = wantVideo ? [{ audio, video }, { audio }, { video }] : [{ audio }];
    let refused = null;
    for (const constraints of attempts) {
        try { return await navigator.mediaDevices.getUserMedia(constraints); } catch (error) { refused ||= error; }
    }
    throw refused;
}

function explain(error) {
    if (error.name === 'NotAllowedError') return 'Browserul nu are voie să folosească microfonul sau camera. Schimbă permisiunea din bara de adrese.';
    if (error.name === 'NotFoundError') return 'Nu am găsit niciun microfon sau cameră.';
    if (error.name === 'NotReadableError') return 'Microfonul sau camera sunt folosite de altă aplicație.';
    return error.message;
}

/** Mesh call using the perfect negotiation pattern; the server only relays signals. */
export class Call {
    constructor(room) {
        this.room = room;
        this.stage = $('#callStage');
        this.grid = $('#callGrid');
        this.prejoin = $('#prejoinDialog');
        this.peers = new Map();
        this.states = new Map();  // a state may arrive before the connection exists
        this.active = false;
        this.local = null;
        this.preview = null;
        this.screen = null;
        this.hand = false;
        this.count = 0;
        this.facing = 'user';
        $$('[data-call]').forEach((button) => button.addEventListener('click', () => this.openPrejoin()));
        this.prejoin.addEventListener('close', () => { stopStream(this.preview); this.preview = null; });
        $('form', this.prejoin).addEventListener('submit', (event) => { event.preventDefault(); this.join(); });
        $('#joinVideo').addEventListener('change', () => this.startPreview());
        for (const select of [$('#cameraSelect'), $('#microphoneSelect')]) select.addEventListener('change', () => this.startPreview());
        $('#callMic').addEventListener('click', () => this.toggleMic());
        $('#callCamera').addEventListener('click', () => this.setCamera(!this.videoTrack));
        $('#callFlip').addEventListener('click', () => { this.facing = this.facing === 'user' ? 'environment' : 'user'; this.setCamera(true); });
        const touch = matchMedia('(pointer: coarse)').matches;
        $('#callFlip').hidden = !touch;
        // Phones already show the call over the whole screen.
        $('#callFull').hidden = touch || !document.fullscreenEnabled;
        $('#callScreen').addEventListener('click', () => (this.screen ? this.stopScreen() : this.startScreen()));
        $('#callScreen').hidden = !navigator.mediaDevices?.getDisplayMedia;
        $('#callHand').addEventListener('click', () => { this.hand = !this.hand; room.send({ type: 'call_hand', raised: this.hand }); this.sync(); });
        $('#callReact').addEventListener('click', (event) => this.pickReaction(event.currentTarget));
        $('#callFull').addEventListener('click', () => (document.fullscreenElement ? document.exitFullscreen() : this.stage.requestFullscreen?.())?.catch(() => {}));
        $('#callLeave').addEventListener('click', () => this.leave());
        document.addEventListener('visibilitychange', () => { if (!document.hidden && this.active) this.keepAwake(); });
        window.addEventListener('pagehide', () => { if (this.active) this.leave(); });
    }

    get audioTrack() { return this.local?.getAudioTracks()[0]; }

    get videoTrack() { return this.local?.getVideoTracks()[0]; }

    /* Joining */
    async openPrejoin() {
        if (this.active) { this.stage.scrollIntoView(); return; }
        if (!this.room.connected) { toast('Așteaptă reconectarea înainte de apel.'); return; }
        if (!this.prejoin.open) this.prejoin.showModal();
        await this.startPreview();
        const devices = await navigator.mediaDevices?.enumerateDevices().catch(() => []) || [];
        for (const [select, kind] of [[$('#cameraSelect'), 'videoinput'], [$('#microphoneSelect'), 'audioinput']]) {
            const current = select.value;
            const options = devices.filter((device) => device.kind === kind && device.deviceId);
            select.replaceChildren(...options.map((device, index) => h('option', { value: device.deviceId }, device.label || `Dispozitiv ${index + 1}`)));
            if (current) select.value = current;
            select.closest('.field').hidden = options.length < 2;
        }
    }

    startPreview() {
        this.previewReady = this.refreshPreview();
        return this.previewReady;
    }

    async refreshPreview() {
        const status = $('#prejoinStatus');
        const request = {};
        this.previewRequest = request;
        stopStream(this.preview);
        this.preview = null;
        status.textContent = 'Pornim microfonul și camera…';
        try {
            const stream = await openDevices($('#joinVideo').checked, { camera: $('#cameraSelect').value, microphone: $('#microphoneSelect').value });
            if (!this.prejoin.open || this.previewRequest !== request) { stopStream(stream); return; }
            this.preview = stream;
            const missing = [!stream.getAudioTracks().length && 'microfon', $('#joinVideo').checked && !stream.getVideoTracks().length && 'cameră'].filter(Boolean);
            status.textContent = missing.length ? `Intri fără ${missing.join(' și ')}.` : '';
        } catch (error) {
            if (this.previewRequest === request) status.textContent = `${explain(error)} Poți intra doar ca să asculți.`;
        }
        $('#prejoinVideo').srcObject = this.preview;
        $('#prejoinVideo').hidden = !this.preview?.getVideoTracks().length;
    }

    async join() {
        if (this.active || this.joining) return;
        this.joining = true;
        try {
            // Joining before the devices are ready would mean joining without them.
            await Promise.all([this.previewReady, this.loadIce()]);
            if (!this.prejoin.open) return;
            const stream = this.preview || new MediaStream();
            if (!this.room.connected) throw new Error('Conexiunea s-a întrerupt. Reîncearcă.');
            this.preview = null;  // the call owns the devices now
            this.local = stream;
            this.active = true;
            this.hand = false;
            this.prejoin.close();
            this.tile('me', this.room.me, this.room.config.me).video.muted = true;
            this.sync();
            this.watchVoices();
            this.keepAwake();
            this.room.send({ type: 'call_join' });
            this.shareState();
        } catch (error) { showError(error); } finally { this.joining = false; }
    }

    async loadIce() {
        const config = await getJson('/ice-servers/');
        this.ice = { iceServers: config.iceServers };
        if (config.iceTransportPolicy === 'relay') this.ice.iceTransportPolicy = 'relay';
    }

    leave() {
        this.room.send({ type: 'call_leave' });
        this.end();
    }

    end() {
        this.active = false;
        this.dropPeers();
        this.screen?.stop();
        this.screen = null;
        stopStream(this.local);
        this.local = null;
        clearInterval(this.voiceTimer);
        this.audioContext?.close();
        this.audioContext = null;
        this.wakeLock?.release().catch(() => {});
        this.wakeLock = null;
        this.grid.replaceChildren();
        if (document.fullscreenElement === this.stage) document.exitFullscreen().catch(() => {});
        this.sync();
    }

    dropPeers() { for (const id of [...this.peers.keys()]) this.closePeer(id); }

    /** The socket came back with a new peer id: join again with the same devices. */
    async resume() {
        if (!this.active) return;
        this.dropPeers();
        try { await this.loadIce(); } catch { /* the previous credentials may still be valid */ }
        if (!this.active) return;
        this.room.send({ type: 'call_join' });
        this.shareState();
        if (this.hand) this.room.send({ type: 'call_hand', raised: true });
    }

    async keepAwake() {
        try { this.wakeLock = await navigator.wakeLock?.request('screen'); } catch { /* optional */ }
    }

    /* Peers */
    createPeer(id, username) {
        const connection = new RTCPeerConnection(this.ice);
        const peer = { id, username, connection, makingOffer: false, ignoreOffer: false, polite: this.room.peerId < id, videoSender: null, queue: Promise.resolve() };
        this.peers.set(id, peer);
        this.tile(id, username, this.room.look(username));
        if (this.states.has(id)) this.showState(id, this.states.get(id));
        connection.onnegotiationneeded = async () => {
            try {
                peer.makingOffer = true;
                await connection.setLocalDescription();
                this.signal(id, 'offer', connection.localDescription);
            } catch (error) { console.error(error); } finally { peer.makingOffer = false; }
        };
        connection.onicecandidate = ({ candidate }) => { if (candidate) this.signal(id, 'candidate', candidate); };
        connection.ontrack = ({ track, streams }) => {
            const { video } = this.tile(id, username);
            const stream = streams[0] || video.srcObject || new MediaStream();
            if (!stream.getTracks().includes(track)) stream.addTrack(track);
            if (video.srcObject !== stream) video.srcObject = stream;
            video.play().catch(() => this.askForSound());
        };
        connection.onconnectionstatechange = () => {
            this.grid.querySelector(`[data-peer="${id}"]`)?.classList.toggle('connecting', !['connected', 'completed'].includes(connection.connectionState));
            if (connection.connectionState === 'failed') connection.restartIce();
        };
        if (this.audioTrack) connection.addTrack(this.audioTrack, this.local);
        else connection.addTransceiver('audio', { direction: 'recvonly' });
        const outgoing = this.screen || this.videoTrack;
        if (outgoing) peer.videoSender = connection.addTrack(outgoing, this.local);
        return peer;
    }

    signal(to, kind, payload) { this.room.send({ type: 'webrtc_signal', to, kind, payload }); }

    closePeer(id) {
        this.peers.get(id)?.connection.close();
        this.peers.delete(id);
        this.grid.querySelector(`[data-peer="${id}"]`)?.remove();
        this.sizeGrid();
    }

    /** Signals of one peer are applied in order; candidates must follow their description. */
    onSignal(data) {
        if (!this.active) return;
        const peer = this.peers.get(data.from_peer) || this.createPeer(data.from_peer, data.from_user);
        peer.queue = peer.queue.then(() => this.applySignal(peer, data)).catch((error) => console.error(error));
    }

    async applySignal(peer, { kind, payload }) {
        const { connection } = peer;
        if (connection.signalingState === 'closed') return;
        if (kind === 'candidate') {
            try { await connection.addIceCandidate(payload); } catch (error) { if (!peer.ignoreOffer) throw error; }
            return;
        }
        const collision = kind === 'offer' && (peer.makingOffer || connection.signalingState !== 'stable');
        peer.ignoreOffer = !peer.polite && collision;
        if (peer.ignoreOffer || (kind === 'answer' && connection.signalingState !== 'have-local-offer')) return;
        await connection.setRemoteDescription(payload);
        if (kind === 'offer') {
            await connection.setLocalDescription();
            this.signal(peer.id, 'answer', connection.localDescription);
        }
    }

    sendVideo(track) {
        for (const peer of this.peers.values()) {
            if (peer.videoSender) peer.videoSender.replaceTrack(track).catch(console.error);
            else if (track) peer.videoSender = peer.connection.addTrack(track, this.local);
        }
    }

    /* Local devices */
    toggleMic() {
        if (!this.audioTrack) { toast('Nu ai un microfon pornit. Ieși și intră din nou în apel ca să îl alegi.'); return; }
        this.audioTrack.enabled = !this.audioTrack.enabled;
        this.shareState();
    }

    async setCamera(on) {
        if (!this.active || this.switching) return;
        this.switching = true;
        try {
            // Stopping the track also turns off the camera light, unlike disabling it.
            const previous = this.videoTrack;
            if (previous) { previous.stop(); this.local.removeTrack(previous); }
            if (on) {
                const stream = await navigator.mediaDevices.getUserMedia({ video: { ...VIDEO, facingMode: this.facing } });
                if (!this.active) { stopStream(stream); return; }
                this.local.addTrack(stream.getVideoTracks()[0]);
            }
        } catch (error) { showError(explain(error)); } finally { this.switching = false; }
        if (!this.active) return;
        if (!this.screen) this.sendVideo(this.videoTrack || null);
        this.shareState();
    }

    async startScreen() {
        let stream;
        try { stream = await navigator.mediaDevices.getDisplayMedia({ video: { frameRate: { max: 15 } } }); } catch { return; }
        if (!this.active) { stopStream(stream); return; }
        [this.screen] = stream.getVideoTracks();
        this.screen.contentHint = 'detail';
        this.screen.addEventListener('ended', () => this.stopScreen());
        this.sendVideo(this.screen);
        this.shareState();
    }

    stopScreen() {
        if (!this.screen) return;
        this.screen.stop();
        this.screen = null;
        this.sendVideo(this.videoTrack || null);
        this.shareState();
    }

    state() { return { audio: Boolean(this.audioTrack?.enabled), video: Boolean(this.videoTrack), screen: Boolean(this.screen) }; }

    shareState() {
        this.room.send({ type: 'call_state', ...this.state() });
        this.sync();
    }

    /* Interface */
    tile(id, username, look = {}) {
        const existing = this.grid.querySelector(`[data-peer="${id}"]`);
        if (existing) return { node: existing, video: $('video', existing) };
        const video = h('video', { autoplay: true, playsInline: true });
        const node = h('div', { class: `tile no-video${id === 'me' ? ' mine' : ' connecting'}`, data: { peer: id } },
            h('span', { class: 'tile-face' }, avatar(username, look, 'large')), video,
            h('div', { class: 'tile-label' }, h('span', { class: 'tile-hand', hidden: true }, '✋'), h('span', { class: 'tile-muted', hidden: true }, icon('mic-mute-fill')), h('span', {}, id === 'me' ? 'Tu' : username)),
            h('div', { class: 'tile-tools' },
                document.pictureInPictureEnabled && h('button', { type: 'button', class: 'icon-btn', 'aria-label': `Fereastră separată pentru ${username}`, on: { click: () => video.requestPictureInPicture().catch(() => toast('Nu există imagine de afișat.')) } }, icon('pip')),
                h('button', { type: 'button', class: 'icon-btn', 'aria-label': `Mărește ${username}`, on: { click: () => this.focus(node) } }, icon('fullscreen'))));
        this.grid.append(node);
        this.sizeGrid();
        return { node, video };
    }

    focus(node) {
        const on = !node.classList.contains('focused');
        $$('.tile', this.grid).forEach((tile) => tile.classList.remove('focused'));
        node.classList.toggle('focused', on);
        this.grid.classList.toggle('has-focus', on);
    }

    sizeGrid() {
        const tiles = this.grid.children.length;
        this.grid.dataset.count = String(Math.min(tiles, 9));
        if (!$('.focused', this.grid)) this.grid.classList.remove('has-focus');
    }

    showState(id, { audio, video, screen }) {
        const node = this.grid.querySelector(`[data-peer="${id}"]`);
        if (!node) return;
        node.classList.toggle('no-video', !video && !screen);
        node.classList.toggle('sharing', screen);
        $('.tile-muted', node).hidden = audio;
        if (screen && id !== 'me' && !node.classList.contains('focused')) this.focus(node);
    }

    onState(data) {
        if (data.peer === this.room.peerId) return;
        this.states.set(data.peer, data);
        this.showState(data.peer, data);
    }

    onHand(data) {
        const id = data.peer === this.room.peerId ? 'me' : data.peer;
        const node = this.grid.querySelector(`[data-peer="${id}"]`);
        if (node) $('.tile-hand', node).hidden = !data.raised;
        if (this.active && data.raised && id !== 'me') toast('A ridicat mâna.', { title: data.username, timeout: 3000 });
    }

    onReaction(data) {
        const id = data.peer === this.room.peerId ? 'me' : data.peer;
        const node = this.grid.querySelector(`[data-peer="${id}"]`);
        if (!node) return;
        const bubble = h('span', { class: 'tile-reaction', 'aria-hidden': 'true' }, data.emoji);
        bubble.style.left = `${20 + Math.random() * 60}%`;
        node.append(bubble);
        setTimeout(() => bubble.remove(), 2400);
    }

    pickReaction(anchor) {
        const row = h('div', { class: 'reaction-row' }, this.room.config.reactions.map((emoji) => h('button', {
            type: 'button', class: 'emoji', 'aria-label': emoji, on: { click: () => this.room.send({ type: 'call_reaction', emoji }) },
        }, emoji)));
        openMenu(anchor, [row], 'Reacții în apel');
    }

    setCount(count) {
        if (typeof count !== 'number') return;
        this.count = count;
        this.sync();
    }

    askForSound() {
        if (this.soundToast?.isConnected) return;
        this.soundToast = toast('Browserul a oprit sunetul apelului.', { action: 'Pornește sunetul', onAction: () => $$('video', this.grid).forEach((video) => video.play().catch(() => {})), timeout: 30000 });
    }

    sync() {
        this.stage.hidden = !this.active;
        document.body.classList.toggle('in-call', this.active);
        $('#callBar').hidden = this.active || !this.count;
        $('#callBarText').textContent = `Apel în curs, ${this.count} ${this.count === 1 ? 'persoană' : 'persoane'}`;
        $('#callCount').textContent = String(this.count);
        $$('.room-head [data-call]').forEach((button) => button.classList.toggle('btn-live', this.count > 0));
        if (!this.active) return;
        const { audio, video, screen } = this.state();
        const { node, video: element } = this.tile('me', this.room.me, this.room.config.me);
        const shown = this.screen ? new MediaStream([this.screen]) : this.local;
        if (this.shown !== (this.screen || this.videoTrack || null)) { element.srcObject = shown; this.shown = this.screen || this.videoTrack || null; }
        this.showState('me', { audio, video, screen });
        $('.tile-hand', node).hidden = !this.hand;
        const set = (selector, on, name, label) => {
            const button = $(selector);
            button.replaceChildren(icon(name));
            button.setAttribute('aria-label', label);
            button.title = label;
            button.classList.toggle('off', !on);
        };
        set('#callMic', audio, audio ? 'mic-fill' : 'mic-mute-fill', audio ? 'Oprește microfonul' : 'Pornește microfonul');
        set('#callCamera', video, video ? 'camera-video' : 'camera-video-off', video ? 'Oprește camera' : 'Pornește camera');
        $('#callScreen').setAttribute('aria-pressed', String(screen));
        $('#callHand').setAttribute('aria-pressed', String(this.hand));
    }

    /** Outline the tiles of people who are talking. */
    watchVoices() {
        try { this.audioContext = new AudioContext(); } catch { return; }
        const meters = new Map();
        this.voiceTimer = setInterval(() => {
            for (const node of $$('.tile', this.grid)) {
                const stream = node.dataset.peer === 'me' ? this.local : $('video', node).srcObject;
                const track = stream?.getAudioTracks()[0];
                let meter = meters.get(node);
                if (track && meter?.track !== track) {
                    const analyser = this.audioContext.createAnalyser();
                    analyser.fftSize = 512;
                    this.audioContext.createMediaStreamSource(new MediaStream([track])).connect(analyser);
                    meter = { track, analyser, samples: new Uint8Array(analyser.fftSize) };
                    meters.set(node, meter);
                }
                if (!track || !meter) continue;
                meter.analyser.getByteTimeDomainData(meter.samples);
                node.classList.toggle('speaking', track.enabled && Math.max(...meter.samples) > 140);
            }
            for (const node of meters.keys()) if (!node.isConnected) meters.delete(node);
        }, 250);
    }

    handle(data) {
        switch (data.type) {
            case 'call_joined': this.setCount(data.call_count); break;
            case 'call_denied': showError(data.error); this.end(); this.setCount(data.call_count); break;
            case 'call_join':
                this.setCount(data.call_count);
                if (this.active) {
                    this.room.send({ type: 'call_present', to: data.peer });
                    this.shareState();
                    if (this.hand) this.room.send({ type: 'call_hand', raised: true });
                }
                break;
            case 'call_present': if (this.active && !this.peers.has(data.peer)) this.createPeer(data.peer, data.username); break;
            case 'call_leave': this.closePeer(data.peer); this.states.delete(data.peer); this.setCount(data.call_count); break;
            case 'call_state': this.onState(data); break;
            case 'call_hand': this.onHand(data); break;
            case 'call_reaction': this.onReaction(data); break;
            case 'webrtc_signal': this.onSignal(data); break;
            default: break;
        }
    }
}
