# WebRTC calls

micutu chat already implements group voice/video calls in its Django Channels room consumer and browser room client. All peers must be authenticated, authorized for the room and joined to the current call before the server forwards their signaling messages.

## Architecture

Each connected browser tab receives an ephemeral peer ID. The server maintains call membership under the room's database identity, enforces `MAX_CALL_PARTICIPANTS` (default 6), and forwards each SDP offer, SDP answer or ICE candidate exclusively to its intended call peer. The client uses WebRTC perfect negotiation to handle concurrent offers. Multiple tabs belonging to the same account have distinct peer IDs.

Media is sent over peer connections. A six-person mesh can require each participant to send five streams, so bandwidth and CPU grow with call size. A larger call product would require an SFU and a different media architecture.

## ICE configuration

`GET /ice-servers/` requires an authenticated session. It supplies the configured STUN servers and, when TURN is enabled, ephemeral credentials based on the coturn REST shared-secret mechanism. Credential issuance is rate-limited per account, and the stable relay identity uses the account ID instead of the public username. The browser requests this configuration before acquiring local media. If the endpoint is unavailable or relay-only mode cannot be satisfied, call setup stops with an error.

For coturn, configure a realm, `use-auth-secret` and the shared secret through the authorized host configuration. Set the corresponding `TURN_URLS` and `TURN_SHARED_SECRET` in the application's private service environment. Restrict TURN relay peers to exclude internal, link-local and metadata-service networks as appropriate, and set bandwidth and allocation limits. The standard Cloudflare HTTP proxy does not relay TURN traffic, so use an authorized DNS-only relay hostname or the dedicated relay’s public IP and appropriate transport configuration. Use a distinct secret and non-overlapping ports for an independently deployed relay.

Set `WEBRTC_FORCE_RELAY=True` only when usable TURN is configured. This avoids direct peer address exposure through ICE and consumes relay bandwidth. The server returns `iceTransportPolicy: relay`; the browser never silently falls back to default STUN when the configuration request fails.

## Production relay operations

The production deployment uses a dedicated `video-turn` coturn container managed by `/opt/video-turn/compose.yml`. Its private configuration is `/opt/video-turn/turnserver.conf`; the application reads the matching secret from `/etc/video/video.env`. The container uses its own TURN realm and credentials, separate from other relay services on the host.

- Clients use the relay's public IPv4 address on port 3479 over UDP or TCP. The relay allocates UDP endpoints in ports 62000–62499. The host firewall permits only these required public relay ports. TURN over TLS is not configured.
- The application issues four-hour credentials and keeps automatic ICE selection enabled.
- Coturn limits allocations to 24 per user and 80 in total, with a per-allocation limit of 500,000 bytes/s and aggregate reservation capacity of 40,000,000 bytes/s. Coturn reserves bandwidth per allocation during ICE gathering, including candidates that are never selected. Size both allocation and bandwidth limits for the mesh topology, multiple candidate transports and reconnects. A TURN 486 error can indicate exhausted allocation or bandwidth capacity.
- The container has a read-only root filesystem, bounded resources, automatic restart and a STUN health check. Aggregate Prometheus metrics are available locally at `http://127.0.0.1:9642/metrics` with no username labels. Examine `turn_total_allocations` when investigating exhausted quotas. The STUN health check alone does not establish that media can traverse the relay.

Use the existing Compose service for maintenance. Before changing its private configuration, back it up with root-only permissions, check the Compose configuration, and verify that no other service owns its ports. Avoid host-wide coturn installation scripts, global configuration replacement and shared-secret rotation outside a coordinated maintenance window.

For a relay reachability check, use separate authenticated browser sessions in a private test room, explicitly select relay-only ICE in those test sessions and verify that both selected candidates are relay candidates, DTLS is connected, and remote media bytes arrive. Test UDP and TCP separately, repeat calls, and check that allocations and room occupancy return to their previous levels after leaving. WebRTC media is protected by DTLS-SRTP; TURN/TLS would add encryption of the client-to-relay transport and can help on networks that restrict other TURN transports.

## Browser workflow

1. Connect to a room and wait for its WebSocket to become authenticated.
2. Press **Apel**, check the camera and microphone in the preview, and join. Without device permission the participant joins to listen.
3. Existing participants exchange targeted signaling with the new peer. The client displays each remote media stream and offers microphone/camera toggles, screen sharing on supported browsers, and fullscreen controls.
4. Leaving the call or losing the socket closes peer connections and stops local media tracks. Authorization changes are checked before relaying future chat or signaling events.

On mobile, use HTTPS and a supported browser. Screen capture and fullscreen support vary by browser. Call membership and presence currently live in the single Daphne process. Redis carries messages but does not make these registries multi-worker-safe.

## Verification

The Channels test suite checks call capacity, membership, targeted signaling, malformed messages and authorization. `scripts/browser_smoke.py` starts an isolated server and two Chromium contexts with synthetic devices and verifies that both peers receive actual remote video, in addition to the chat workflow. Live TURN reachability, mobile hardware permissions and cross-network media traversal require environment-specific testing.
