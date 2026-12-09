# AI_OS Cockpit Console — Complete Feature Specification

Derived by direct source inspection of /home/mknuteson/AI_OS on 2026-12-04, not from memory.
Source of truth: muthur/ (11 deck packages, 159 registered routes verified via
route_inventory_by_deck()), web/ (10 HTML surfaces + app.js/mainframe.js), aios_cockpit_auth.py,
muthur/core/runtime.py. Coverage check: 159/159 live routes appear in this document.

## 0. What this thing is

Single-process Python HTTP server (stdlib http.server, no framework) serving a retro-futurist
"USCSS Nostromo / MU-TH-UR 6000 / Weyland-Yutani Interface 2037" terminal UI plus a large JSON API.
Human-facing control plane for a dual-Xeon CachyOS build host, organized into DECKS — thematic
module packages that each register their own routes. The deck metaphor is cosmetic; each deck is a
subsystem integration.

- Entry point: aios_cockpit.py -> muthur.core.router.CockpitHandler
- Listen port: 8100 (LAN http://192.168.8.222:8100, tailnet https://cachyos.tail68d22d.ts.net:10000)
- Routing: exact-match dict + longest-prefix list; every route tagged with its owning deck module
- Body limit: 32 MiB (AIOS_COCKPIT_MAX_BODY); shared clipboard capped at 256 KiB
- No ORM, no async framework. Blocking I/O, thread-per-request.

Design intent: one pane of glass for host telemetry, service control, LLM routing, media generation,
MIDI hardware, IoT, and remote sensor nodes — reachable from a phone on the tailnet.

## 1. Trust model and authentication

Implemented in aios_cockpit_auth.py. Trust is decided by TCP peer address ONLY; headers are never
trusted for tier assignment.

Tiers: loopback (127.0.0.1/::1, also what Tailscale Serve connects from), tailnet
(100.64.0.0/10, fd7a:115c:a1e0::/48), lan (everything else).

Rules for every non-public route, in order:
1. A valid "Authorization: Bearer <AIOS_SERVICE_TOKEN>" always passes. Used by the HMI bridge,
   watchdog, and other internal callers.
2. If a PIN is configured, everyone else needs a valid session cookie (PBKDF2 PIN login).
3. If no PIN is configured: loopback and tailnet pass; LAN peers pass only when
   AIOS_COCKPIT_LAN_POLICY=open (default open; set to pin to lock LAN out).

Sessions are SHA-256 hashed, persisted to disk so restarts don't log everyone out, 30-day TTL,
cookie aios_session. Login is rate limited: 5 failures per 300 s window.

Public routes (no auth): the 10 HTML pages, /static/*, /manifest.json, /icon.svg, /health,
/api/auth/status, /api/auth/login, /api/piano/bridge.py, /api/home/tts/*. Everything else needs auth.

## 2. Deck 00 — KERNEL (muthur/core/)

HTTP framework, routing registry, auth, static shell, PWA manifest, health, deck registry.

| Route | Definition |
|---|---|
| GET / | Companion & Visual Studio shell (index.html) |
| GET /ops | Ops console page (ops.html) |
| GET /antigravity | Multi-LLM hub page (antigravity.html) |
| GET /console | Live PTY console page (console.html) |
| GET /hmi | CrowPanel HMI mirror page (hmi.html) |
| GET /eye | Note 4 Eye mobile node page (eye.html) |
| GET /stash | Stash media / vision deck page (stash.html) |
| GET /rea | Reverse-engineering console page (rea.html) |
| GET /piano | Roland KR-177 piano bench page (piano.html) |
| GET /home | IoT / Matter / wireless MIDI page (home.html) |
| GET /static/* | Static asset passthrough from web/ |
| GET /manifest.json | PWA manifest (standalone display, #080705 theme) |
| GET /icon.svg | Generated PWA icon, amber-on-black MU-TH-UR glyph |
| GET /health | Liveness: {ok, service:"nostromo-muthur-6000", ...} |
| GET /ready | Deep readiness — probes the dependencies the mainframe actually needs |
| GET /api/muthur/decks | Deck registry dump (id, deck name, path, summary) |
| GET /api/auth/status | Current trust tier, whether PIN is set, session validity |
| POST /api/auth/login | PIN login -> sets aios_session cookie |
| POST /api/auth/pin | Set or change the PIN (PBKDF2) |

## 3. Deck 01 — BRIDGE OPS (muthur/bridge/)

Host telemetry, service registry, watchdog state, durable memory, FTS5 knowledge search, and the
privileged aios-ctl / Antigravity backchannel control plane.

| Route | Definition |
|---|---|
| GET /api/pulse | Live hardware sample (CPU, RAM, thermals, load) + cumulative telemetry and router-event counters |
| GET /api/network | LAN IP, mDNS host, tailnet host, Tailscale HTTPS URL, service endpoint list |
| GET /api/services | Registered AI_OS service inventory and state |
| GET /api/watchdog | Watchdog state; ?brief=1 for summary form |
| GET /api/memory | Durable mental state: last 10 experiments, 10 journal entries, 12 lessons, 10 active decisions |
| GET /api/search?q= | FTS5 full-text search over os_knowledge.db, top 15 ranked hits |
| GET /v1/models | OpenAI-compatible model list |
| GET /api/ops/access | Login planes / emergency access inventory |
| POST /api/ops/ssh | Toggle host SSH on/off |
| POST /api/ops/rdp-vm | Wake or stop the RDP VM (wake/stop) |
| POST /api/ops/heal | Trigger the self-heal routine |
| POST /api/ops/ctl | Run an allowlisted aios-ctl subcommand (args as list or shell string) |
| GET /api/ops/rollup | Cross-system rollup: release meta, changes log, REA changes, DB changes, goals, mesh nodes, board items, checkpoint, git state, audit tail |
| GET /api/ops/backchannel/state | Antigravity OS backchannel ledger state |
| GET /api/ops/backchannel/history?limit= | Backchannel command history |
| POST /api/ops/backchannel/snapshot | Write a baseline snapshot with reason + caller |
| POST /api/ops/backchannel/exec | Execute through the backchannel with reason, caller, dry-run flag, timeout |

aios-ctl allowlist: version, doctor, telemetry, audit, scx, snapshot, btrfs-maint, rollback-info,
refresh, daemon, service, ssh, usb, flash, tool, udev-install, log.

## 4. Deck 02 — COMMS ARRAY (muthur/comms/)

Antigravity multi-LLM hub proxy, Bulletin Board proxy, and a shared host/VM clipboard bus.

| Route | Definition |
|---|---|
| GET /api/antigravity/status | Unified multi-LLM catalog: Antigravity engines + every keyed aios-router provider, with per-provider health |
| GET /api/antigravity/conversations | List hub conversation threads |
| POST /api/antigravity/conversations | Create a thread (workspace defaults to the AI_OS dir) |
| GET /api/antigravity/conversations/<id>[/live] | Thread detail or live tail |
| POST /api/antigravity/conversations/<id>/chat | SSE-streamed turn through any engine/route (agy, cursor, venice, grok, openai, anthropic, openrouter, local) |
| POST /api/antigravity/conversations/<id>/cancel | Cancel an in-flight turn |
| POST /api/antigravity/conversations/<id>/session/reset | Reset the engine session |
| GET /api/antigravity/hw | Hardware telemetry as seen by the Antigravity console |
| POST /api/antigravity/aios-ctl | aios-ctl execution proxied through the Antigravity console |
| GET /api/board/items | Bulletin Board items (proxied to console :8110 with server-side Bearer auth) |
| POST /api/board/items | Post a board item, auto-tagged source_surface: cockpit |
| GET /api/clipboard | Read the shared clipboard file + SHA-256 + mtime |
| POST /api/clipboard | Atomically write the shared clipboard (tmp + rename), 256 KiB cap |

## 5. Deck 03 — ENGINEERING PTY (muthur/pty_console/)

Interactive shell access via a loopback ttyd on 127.0.0.1:7681, reverse-proxied including WebSocket
upgrade, plus tmux-mediated paste and screen capture.

| Route | Definition |
|---|---|
| GET /ops/console | Console shell page |
| GET/POST /ops/console/* | Reverse proxy to ttyd (HTTP + WS upgrade) |
| POST /api/ops/console/paste | tmux load-buffer + paste-buffer into the ops-console session |
| GET /api/ops/console/capture | tmux capture-pane of the last 200 lines |

## 6. Deck 04 — CARGO ARCHIVE (muthur/cargo_stash/)

Stash media archive integration, Stash MCP tool bridge, and multi-engine vision analysis.

| Route | Definition |
|---|---|
| GET /api/stash/status | Five parallel probes (Stash GraphQL, AI Overhaul, Ollama, model server, Chrome CDP), 3 s cache |
| GET /api/stash/mcp/tools | List Stash MCP tools |
| POST /api/stash/mcp/call | Invoke a Stash MCP tool by name with an arguments object |
| GET /api/stash/search?kind=&q=&tags=&per_page=&page= | Paged Stash search (scenes/images/performers/studios/tags) |
| GET /api/stash/item?kind=&id= | Single Stash item by numeric id |
| POST /api/stash/metadata/update | Write metadata back to a Stash item |
| GET /api/vision/catalog | Available vision engines and presets |
| GET /api/vision/history?limit= | Past vision analyses |
| POST /api/vision/analyze | Run vision analysis on a source with engine(s), preset, prompt; parses returned metadata JSON |

## 7. Deck 05 — SCIENCE LAB / REA (muthur/lab_rea/)

"Reverse Engineer Anything" CLI/MCP runner with history and a target filesystem browser.

| Route | Definition |
|---|---|
| GET /api/rea/status | REA availability; ?refresh=1 forces re-probe |
| GET /api/rea/commands | Available REA commands |
| GET /api/rea/history?limit= | Past runs |
| POST /api/rea/run | Run a command against a target with extra args and timeout; 429 when busy |
| POST /api/rea/browse | Browse a filesystem path as a REA target |

## 8. Deck 06 — ACOUSTIC DECK (muthur/synth_piano/)

Roland KR-177 piano bench: MIDI sequencer, AI composition, and an RTP-MIDI/UDP wireless bridge.

| Route | Definition |
|---|---|
| GET /api/piano/status | Engine and connection status |
| GET /api/piano/library | Piece library |
| GET /api/piano/piece?id= | Load a piece |
| POST /api/piano/connect | Connect the MIDI output |
| POST /api/piano/test | Test note |
| POST /api/piano/panic | All-notes-off |
| POST /api/piano/note | Inject a virtual note (note, velocity, on) |
| POST /api/piano/remote_in | Accept inbound remote MIDI events |
| POST /api/piano/bridge_heartbeat | Remote bridge liveness |
| GET /api/piano/bridge.py | Serve thinkpad_midi_bridge.py (public) |
| POST /api/piano/settings | Update engine settings |
| POST /api/piano/transport | play/pause/stop/next/seek |
| POST /api/piano/queue/add | Enqueue a piece, optional play_now |
| POST /api/piano/queue/remove | Remove queue entry by index |
| POST /api/piano/queue/clear | Clear the queue |
| POST /api/piano/upload | Upload a MIDI file (base64) |
| POST /api/piano/compose | AI-compose a piece from a prompt (bpm, bars), then enqueue or play |
| GET /api/piano/events | Sequencer event stream |
| GET /api/midi/wireless/status | Wireless bridge status, optional discovery |
| GET /api/midi/wireless/discover | Discover RTP-MIDI peers (2 s) |
| POST /api/midi/wireless/start, /stop | Start/stop the bridge |
| POST /api/midi/wireless/connect | Connect an RTP or UDP peer (host, port, name, save) |
| POST /api/midi/wireless/disconnect | Drop a peer by id |
| POST /api/midi/wireless/test | Send a test chord |
| POST /api/midi/wireless/panic | Wireless all-notes-off |

## 9. Deck 07 — HABITAT IOT (muthur/habitat_iot/)

Google Home Cast fabric, Matter controller, scene/trigger orchestration, natural-language control.

| Route | Definition |
|---|---|
| GET /api/home/status | Habitat status |
| GET /api/home/discover | Discover cast targets |
| POST /api/home/cast/status, /volume, /stop | Per-target cast status, volume/mute, stop |
| POST /api/home/cast/speak | TTS-speak text on a target (voice, speed) |
| POST /api/home/cast/media | Play a media URL on a target |
| GET /api/home/tts/* | Serve generated TTS clips (public) |
| POST /api/home/matter/decode | Decode a Matter pairing code |
| POST /api/home/matter/command | Send a Matter cluster command to a node |
| GET/POST /api/home/scenes | List / upsert scenes |
| DELETE /api/home/scenes?id= | Delete a scene |
| POST /api/home/scenes/run | Run a scene with optional overrides |
| GET/POST /api/home/triggers | List / update MIDI triggers |
| POST /api/home/nl | Natural-language orchestration; execute:true to actually run |

## 10. Deck 08 — EXTERNAL SENSORS (muthur/telemetry_hmi/)

CrowPanel 7.0" remote touch HMI mirror and Galaxy Note 4 "Eye" mobile vision node.

| Route | Definition |
|---|---|
| GET /api/hmi/status | HMI node status |
| GET /api/hmi/frame.jpg | Latest HMI framebuffer (live fetch, disk fallback) |
| POST /api/hmi/touch, /brightness, /page, /chat | Inject touch, set brightness, switch page, send chat |
| GET /api/eye/status | Eye node status |
| GET /api/eye/snap.jpg | Live camera snapshot |
| GET /api/eye/ota.apk | Serve the built aios-eye.apk for OTA install |
| POST /api/eye/see | Capture frame + sensors, run multimodal vision via aios-router, optionally speak the result |
| POST /api/eye/cam, /torch, /ir, /speak, /vibrate | Camera control, torch, IR, TTS, haptics |

## 11. Deck 09 — CREW STUDIO (muthur/crew_studio/)

Streaming companion chat, Personal Mind (personas, avatars, Stones archive), and local neural voice.

| Route | Definition |
|---|---|
| GET /api/chat/models | Model picker catalog: auto, venice, venice-rp, venice-code, venice-cloud, grok-build, agy:<engine>, personal:<route> |
| POST /api/chat/stream | SSE token stream from the companion mind; conv_id, model, job_id, max_tokens, extra_refs, use_user_ref |
| POST /api/chat | Non-streaming turn; dispatches to grok-build CLI, Antigravity engine, Personal Mind, or aios-router |
| POST /v1/chat/completions | OpenAI-compatible chat completion shim |
| GET /api/personal/status | Mind service stats |
| GET /api/personal/conversations | Recent conversation list (limit, source) |
| GET /api/personal/conversations/<id> | Message history for one conversation |
| GET /api/personal/personas | List personas + active id |
| GET /api/personal/personas/prompt | Resolved system prompt for a persona (falls back to layered mind) |
| POST /api/personal/personas | Set the active persona |
| POST /api/personal/personas/edit | Create/edit a persona |
| GET /api/personal/avatar | Avatar metadata |
| GET /api/personal/avatar/file | Avatar image bytes |
| POST /api/personal/avatar | Upload an avatar (persona or user slot) |
| DELETE /api/personal/avatar | Clear an avatar |
| GET /api/personal/stones | List Stones, or read one by name |
| POST /api/personal/stones | Write/append a Stone |
| POST /api/personal/stones/sync | Sync Stones (direction: both/in/out) |
| POST /api/personal/search | Semantic-ish history search (query, top, project) |
| GET /api/personal/jobs, /jobs/<id> | Job list / job detail |
| PATCH /api/personal/jobs/<id> | Update a job |
| GET /api/voice/status | Kokoro TTS + Whisper STT availability |
| POST /api/voice/tts | Text -> WAV via Kokoro (voice, speed); returns audio/wav with X-Voice-Id, X-Voice-Ms |
| POST /api/voice/stt | Base64 audio -> transcript via local Whisper |

## 12. Deck 10 — MEDIA FORGE (muthur/media_forge/)

Visual vault favorites, reference uploads, workflow registry, and Venice/Grok media generation.

| Route | Definition |
|---|---|
| GET /api/media/favorites | Favorited media paths |
| POST /api/media/favorites | Toggle a favorite by path |
| GET /api/media/backends | Media backend health (Venice, Grok) |
| GET /api/media/workflows | Workflow registry (txt2img, lustify, qwen_edit, i2v, txt2vid, ...) |
| GET /api/media/jobs | Media job list (job_id, limit) |
| GET /api/media/jobs/<id> | Job detail |
| POST /api/media/jobs/<id>/cancel | Cancel a job |
| GET /api/media/file?path= | Safe media file serve (path-jailed, no-store) |
| POST /api/media/upload_ref | Upload a reference image (base64) into the ref store |
| POST /api/media/generate | Enqueue a generation: prompt, kind (image/video), refs, use_self_ref, use_user_ref, direct_prompt, workflow, backend, negative, seed, aspect_ratio, attach_msg_id |

## 13. Front-end surfaces (web/)

| File | Surface |
|---|---|
| index.html | Companion & Visual Studio: SSE chat, 500 ms Visual Director, inline media timeline with Re-roll/Edit/Animate, Him+You multi-ref casting, 1-tap + photo upload, Whisper mic + Kokoro TTS, swipeable lightbox with ♥ favorites, 4 mood lighting themes, Spark Bar, PBKDF2 PIN gate |
| ops.html | Ops console: live physical pulse, network/Tailscale endpoints, emergency access + SSH toggle + loopback console, PIN lock & LAN policy, router/Grok CLI chat, FTS5 OS knowledge search, durable mental state, recorded experiments, cross-system rollup |
| antigravity.html | Multi-LLM hub: engine catalog, conversation threads, streaming turns, cancel, session reset, hardware panel |
| console.html | ttyd terminal with paste and capture |
| hmi.html | CrowPanel framebuffer mirror + touch injection |
| eye.html | Note 4 camera node: snap, torch, IR, see-and-speak, OTA APK |
| stash.html | Stash search/browse, metadata write-back, vision analysis |
| rea.html | REA command runner and target browser |
| piano.html | Piano bench: library, transport, queue, compose, wireless MIDI |
| home.html | Cast targets, Matter, scenes, triggers, NL control |

## 14. Operational notes

- Every route is registered through muthur.core.router.route(); unknown paths 404, wrong method 405.
- Deck registry is introspectable at GET /api/muthur/decks.
- Health: GET /health (liveness) and GET /ready (dependency readiness).
- Service unit: aios-cockpit; watchdog auto-heals it. Logs via journalctl -u aios-cockpit.
