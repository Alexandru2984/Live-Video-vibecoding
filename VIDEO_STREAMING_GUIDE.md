# WebRTC calls

micutu chat already implements group voice/video calls in its Django Channels room consumer and browser room client. All peers must be authenticated, authorized for the room and joined to the current call before the server forwards their signaling messages.

## Architecture

Each connected browser tab receives an ephemeral peer ID. The server maintains call membership under the room's database identity, enforces `MAX_CALL_PARTICIPANTS` (default 6), and forwards each SDP offer, SDP answer or ICE candidate exclusively to its intended call peer. The client uses WebRTC perfect negotiation to handle concurrent offers. Multiple tabs belonging to the same account have distinct peer IDs.

Media is sent over peer connections. A six-person mesh can require each participant to send five streams, so bandwidth and CPU grow with call size. A larger call product would require an SFU and a different media architecture.

## ICE configuration

`GET /ice-servers/` requires an authenticated session. It supplies the configured STUN servers and, when TURN is enabled, ephemeral credentials based on the coturn REST shared-secret mechanism. Credential issuance is rate-limited per account, and the stable relay identity uses the account ID instead of the public username. The browser requests this configuration before acquiring local media. If the endpoint is unavailable or relay-only mode cannot be satisfied, call setup stops with an error.

For coturn, configure a realm, `use-auth-secret` and the shared secret through the authorized host configuration. Set the corresponding `TURN_URLS` and `TURN_SHARED_SECRET` in the application's private service environment. Restrict TURN relay peers to exclude internal, link-local and metadata-service networks as appropriate, and set bandwidth and allocation limits. The standard Cloudflare HTTP proxy does not relay TURN traffic, so use an authorized DNS-only relay hostname or the dedicated relay’s public IP and appropriate transport configuration. Use a distinct secret and non-overlapping ports for an independently deployed relay.

Set `WEBRTC_FORCE_RELAY=True` only when usable TURN is configured. This avoids direct peer address exposure through ICE and consumes relay bandwidth. The server returns `iceTransportPolicy: relay`; the browser never silently falls back to default STUN when the configuration request fails.

## Browser workflow

1. Connect to a room and wait for its WebSocket to become authenticated.
2. Select **Join call** or **Voice only** and grant the browser permission for the chosen media.
3. Existing participants exchange targeted signaling with the new peer. The client displays each remote media stream and offers microphone/camera toggles, screen sharing on supported browsers, and fullscreen controls.
4. Leaving the call or losing the socket closes peer connections and stops local media tracks. Authorization changes are checked before relaying future chat or signaling events.

On mobile, use HTTPS and a supported browser. Screen capture and fullscreen support vary by browser. Call membership and presence currently live in the single Daphne process. Redis carries messages but does not make these registries multi-worker-safe.

## Verification

The Channels test suite checks call capacity, membership, targeted signaling, malformed messages and authorization. `scripts/browser_smoke.py` starts an isolated server and two Chromium contexts with synthetic devices and verifies that both peers receive actual remote video, in addition to the chat workflow. Live TURN reachability, mobile hardware permissions and cross-network media traversal require environment-specific testing.
