# Node data sources

Everything here was verified by reading the source on 2026-08-04. Line numbers are
against the working copies in `/home/joshp/retina/` at that date — re-check before
relying on an exact line, but the behaviour claims are what matter.

The point of this document is that a fresh session should not have to re-derive any
of it.

---

## 0. The interfaces, in full

Everything this service takes from the rest of the node stack. Nothing pushes to us —
we bind no ports, and there is no event bus. Every one of these is us pulling.

| # | Interface | Mechanism | Yields | §|
|---|---|---|---|---|
| 1 | blah2-api on `127.0.0.1:3000` | HTTP poll, keep-alive | detections, blah2 + ADS-B liveness, CPI overrun, RF status | §1, §5 |
| 2 | `/data/retina-node/config/config.yml` | read-only mount, hashed | all of `NodeConfig`, plus `cpi`, `delayMax`, `fs`, `truth.adsb.enabled` | §4 |
| 3 | `/data/mender/node_id` | read once at boot | identity | §3 |
| 4 | `/data/retina-gui/telemetry-consent.json` | read-only — **not written yet** | whether we may talk to the server at all | §4 |
| 5 | `/data/mender/mender-agent.pem` | read fresh for each registration attempt | the signature on a registration | §3 |

One HTTP client, three file reads, one file still to be defined.

A desktop has no `/data/mender`, so it has neither 3 nor 5: its id and token come from
linking (§3). It also reads retina-gui's `link-request.json`.

Outbound, in the same category: a status document this service writes for retina-gui
to read. We bind no ports, so a file is the
only way three separate failure modes — no identity, a revoked token, a rejected
config — ever reach the operator.

**Not from the stack:** host metrics (`/proc`, `/sys`, `statvfs`), `uptime_s`, `seq`,
`boot_id`, and the bearer token, which is ours. `versions` come from compose env vars
rather than being fetched — see §5.

---

## 1. Detections

### Where they come from

```
blah2 (C++)
  └─ TCP → blah2-api :3002        (network.ports.detection)
       ├─ enriches with ADS-B association
       ├─ serves latest value at GET /api/detection
       └─ forwardToTracker() → retina-tracker :30100   (when enabled)
```

blah2 emits one JSON object per CPI over a raw TCP socket. `blah2-api` accumulates
bytes until the payload ends in `}`, parses, enriches, and stores it in a module-level
variable. There is **no history** — `/api/detection` is a latest-value register.

### Wire shape out of blah2

Built by `Detection::to_json` in `blah2-arm/src/data/Detection.cpp:45`:

```json
{
  "timestamp": 1753900000123,
  "delay":   [12.4, 30.1],
  "doppler": [-118.0, 44.5],
  "snr":     [14.2, 9.8]
}
```

| Field | Unit as sent | Notes |
|---|---|---|
| `timestamp` | **epoch milliseconds**, integer | `time[0]/1000` where `time[0]` is `current_time_us()` |
| `delay` | **kilometres** (bistatic range) | `delay_bin_to_km` applied at `blah2.cpp:315` before the socket write |
| `doppler` | Hz | from the ambiguity map's Doppler axis |
| `snr` | dB | `10*log10(|x|) - noisePower`, `CfarDetector1D.cpp:48` |

All three arrays are quantised to **2 decimal places** — `writer.SetMaxDecimalPlaces(2)`
at `Detection.cpp:76`. For `delay` that is 0.01 km ≈ 10 m ≈ 0.033 µs. Do not emit more
precision than this upstream; it would be fictional.

### Array length is guaranteed equal

`to_json` builds all three arrays from a single loop bounded by `get_nDetections()`,
which returns `delay.size()`. Every producer stage pushes the three vectors in lockstep:

- `src/process/detection/CfarDetector1D.cpp:89-90`
- `src/process/detection/Centroid.cpp:65-67`
- `src/process/detection/Interpolate.cpp:84-86`

**Caveat:** nothing validates this. `Detection`'s constructor accepts three vectors of
any lengths, and `get_nDetections()` trusts `delay.size()`, so a future desync would
read out of bounds silently rather than throw. We assert equal length in
`collect/blah2.py` regardless — a malformed frame must never reach the server, and
checking at the read point keeps it out of the slot entirely.

An empty frame serialises as three empty arrays. That is a normal, meaningful state
(detector running, nothing detected) and the spec wants it sent.

### ADS-B association is added by blah2-api, not blah2

`blah2-arm/api/server.js:328-366`. Only when `truth.adsb.enabled` is true. It adds a
parallel `adsb` array to the object:

```json
"adsb": [ { "hex": "4ca1f2", "lat": …, "lon": …, "alt": …, "gs": …, "track": …,
            "expected_delay": …, "expected_doppler": …,
            "delay_residual": …, "doppler_residual": … }, null ]
```

Ten keys, and `AdsbTag` takes all ten under the same names (`server.js:362-372`).
`gs` and `track` are passed straight through from the aircraft and are absent when it
did not report them. **`alt` is `alt_geom ?? alt_baro`**, so it is geometric altitude
where the aircraft gives one and barometric otherwise. Both are feet. The contract's
own description calls the field barometric, which is not what a node sends whenever
`alt_geom` is present.

Three consequences for us:

1. When ADS-B is disabled there is **no `adsb` key at all**, and the frame then carries
   no association column either. Sending neither is how a node says it matched nothing.
2. Entries are objects, and since contract 1.5.0 the wire wants the whole object rather
   than `.hex` alone: `AdsbTag` carries the position the match was made at, so the
   server can place the detection without a position source of its own. `adsb_hex` is
   deprecated and no longer sent. An entry missing a usable hex *or* a finite
   `lat`/`lon` travels as `null`, which is the one thing the change costs: a match with
   no position used to go as a bare hex, and the server never read those.
3. It is a **tolerance-gated single-best match**, not truth. Both tolerances are
   per-node config (`truth.adsb.delay_tolerance: 2.0`, `doppler_tolerance: 5.0`), so
   association strictness varies node to node, which is why v1.1.1 requires both
   tolerances on the wire.

### Tracks come from retina-tracker, through a route added for us

Read from the code on retina-tracker branch `20260925-serve-each-frames-tracks`, and
verified against production on jonathan-node-1 (`ret3773656d`) on 2026-09-25.

**The live run.** Both branches were mounted into the node's own `retina-tracker` and
`retina-telemetry` containers through a compose override passed with `-f`, never placed
in the Mender manifests directory, so any other compose run reverts them. It streamed
to `api.retina.fm` from 14:04:57Z. A read-only monitor on the node paired blah2-api's
current frame with the tracker's `/frame` answer for it, and checked each active track's
`hit` against the detection the tracker's own `events.jsonl` recorded for that track at
that timestamp. Its last reading, at 14:28:14Z:

| | |
|---|---|
| frames paired with the tracker's answer for that exact timestamp | 2,200 of 2,200 |
| track ids | 11 |
| states sent | 279 active, 219 coasting, 9 deleted |
| active hits checked against the tracker's record | 279 correct, 0 wrong |
| telemetry | `streaming`, `errors[]` empty throughout, so production accepted every frame |

One track was ADS-B bound: `260925-000000` to `a92361`, 14:06:32Z to 14:07:39Z, 82
detections, four of them carrying an `AdsbTag`. The tracker's `max_velocity_ms` of 228
matched the aircraft's reported 443.9 kt, and it was sent `deleted` exactly once.

**The node rebooted at about 14:33Z, cause unknown.** `last -x` shows no shutdown
record, the journal is volatile so nothing of the previous boot survives, and no Mender
deployment ran that day. The monitor's last line, at 14:28:14Z, was healthy, which fits
a hang followed by a reset (the node has `bcm2835-wdt`) better than a crash. The test
added nothing measurable in load, but that is an argument, not evidence. The reboot also
ended the test in the way it was designed to: `retina-node.service` brought both
containers back on their stock images.

retina-tracker receives the same bytes blah2-api serves at `/api/detection`:
`forwardToTracker(detection)` sends the very string it just stored
(`blah2-arm/api/server.js`). Forwarding is on by default
(`network.tracker_forward.enabled: true` to `127.0.0.1:30100` in
`retina-node/config/default.yml`), so on a standard node the two sets of arrays are
identical and in identical order, which is what lets a track's index into one name a
detection in the other.

The tracker's older outputs cannot carry a frame's tracks. `events.jsonl` writes nothing
for a coasting track and nothing at all when one is deleted, and names detections by
timestamp rather than by index. So `GET /frame?timestamp=<ms>` was added on its control
port (`127.0.0.1:30101`):

| Field | Meaning |
|---|---|
| `run` | minted once per tracker process, e.g. `20260925T101500Z-3fa9c1`; survives `/reset` |
| `timestamp` | the frame's own, epoch ms |
| `tracks[].state` | `active` if it took a detection this frame, `coasting` if not, `deleted` on the frame it was removed |
| `tracks[].hit` | that detection's index in the arrays **as received**, before any rejection or SNR gate |
| `tracks[].born_timestamp` | epoch ms |
| everything else | the tracker's own counters and fractions, unconverted |

It holds the last 32 frames. A frame it does not hold is a `404` carrying `run` and
`latest`, the newest frame it does hold (`null` when it holds none). Only confirmed
tracks appear; tentative ones have no id.

Three things that are easy to get wrong:

- **Track ids repeat across a restart.** They are `YYMMDD-` plus a hex counter that is
  per process and resets daily, so a restarted tracker reissues ids it already used
  that day. `run` is what separates them, and it changes only on a process restart.
- **`avg_snr` reads high on a young track.** It is `total_snr / n_associated`, and
  `total_snr` includes the detection that started the track while `n_associated` does
  not count it. A steady 15 dB reads 20.0 at three associations. Sent as reported,
  since it is the tracker's figure, and identical to what its `to_dict` has always said.
- **A track can first appear as `coasting`.** M-of-N promotion fires on the frame
  count, so a track can be confirmed on a frame it missed. It then has no hit for that
  frame, and the state follows the hit, not the tracker's internal state.

### Rate

`process.data.cpi: 0.5` sets the **ceiling** at 2 Hz — one frame per CPI is the most a
node can ever emit. It is not the expectation: processing takes longer than a CPI, so
measured rates are roughly half that. See §5b.

### Recommended tap: poll `GET /api/detection`

blah2-api runs on `network_mode: host`, port 3000 (`network.ports.api`).

Polling a latest-value register is normally the wrong shape, but the spec's transport
is explicitly *latest-wins with at most one request in flight*. The API's semantics and
the transport's semantics match exactly, so polling is correct here and costs **zero
changes to blah2 or blah2-api**.

- Poll at ~4 Hz against a producer running at 1 Hz or less, to notice a new frame
  promptly. The poll interval is not a send cadence — we POST once per new frame.
- Dedupe on `timestamp` — a repeat means we polled twice within one CPI.
- Missed frames are acceptable and expected. That is the design.

The lossless alternative is generalising `forwardToTracker` (`api/server.js`) into a
fan-out to N sinks and having the agent be sink #2. Keep that in the back pocket for
v2 if the miss rate turns out to matter; it needs a blah2 release to land.

Do **not** take retina-tracker's TCP ingest port. It accepts one connection at a time
and retina-gui already owns it (see the comment block at the top of
`retina-gui/src/retina_tracker_client.py`).

---

## 2. Timestamp semantics

`time[0] = current_time_us()` is taken at `blah2.cpp:244`, *after* the ring buffer
already holds a full CPI, and immediately before the oldest CPI is popped off the
front. So the samples in a frame were captured over roughly `[t-cpi, t]`:

**`t` is the end of the capture window, not the start and not the middle.**

Resolution is one CPI (0.5 s) and that is the practical floor — one timestamp per
frame is all blah2 produces. Against the server's 4 s association window, ±0.25 s of
quantisation is ~6% and not worth chasing.

Spec v1.1.1 states the edge explicitly — `t` is the end, and the samples span
`[t - cpi_s, t]` — and requires `cpi_s` in `NodeConfig` so the server knows the width of
the window each `t` closes.

### Capture gaps

`IqData::push_back` (`src/data/IqData.cpp:42`) is a ring that **silently evicts the
oldest sample** when full — no back-pressure, no counter. Buffer capacity is
`tCpi * tBuffer * fs` (`blah2.cpp:103`) = 0.75 s at the current `cpi: 0.5`,
`buffer: 1.5`, `fs: 2e6`. Note `buffer` is a *multiplier on CPI*, not seconds.

With 0.25 s of headroom, a node whose CPI processing time exceeds 0.5 s starts losing
samples immediately. Each extracted CPI is still internally contiguous (the consumer
holds the lock for the whole extraction), so measurements within a frame are valid.
What is lost is temporal *coverage* between frames — a target crossing during the gap
never appears.

`t[n+1] - t[n] > cpi_s` does mean capture was dropped in between, but **it is not a
useful detector and an earlier version of this document was wrong to present it as one.**
Processing exceeds the CPI on every node we have measured, so the condition holds for
every frame — 27 of 27 gaps in a captured run, minimum 0.866 s against a 0.5 s CPI. It
describes the permanent state of the fleet rather than an event. It would only
discriminate once processing fits inside the CPI, at which point there would be nothing
to detect.

What the ratio does give is a magnitude: `cpi_s / (t[n+1] - t[n])` is the fraction of
time actually covered — 56% mean over that run, ranging 46–58%. The server can compute
it now that `cpi_s` is on the wire.

Note the distinction, because the spec conflates them under `seq`:

| Signal | Reveals |
|---|---|
| `seq` gaps | **transport** loss — deliberate and constant under latest-wins |
| `t` spacing vs one CPI | **capture** loss. Currently always present, so the ratio is a magnitude rather than a flag |

---

## 3. Node identity

Script: `owl-os/configuration/mender/identity/mender-device-identity` (Jinja-templated
by the Ansible build). Resolution order:

1. If `/data/mender/node_id` exists and is non-empty → echo `node_id=<cached>`, exit.
2. If `/proc/cpuinfo` matches `Raspberry Pi|BCM` and `Serial` is present and not all
   zeros → `ret` + last 8 hex of serial, persisted atomically, echo `node_id=…`.
3. Otherwise → echo **`mac=<address>`** from `/sys/class/net/{end0|eth0}/address`
   (`end0` on pi4-v3/pi5-v3, `eth0` elsewhere). Exits 1 if that file is missing too.

**The MAC fallback exists but cannot masquerade as a node.** It emits the attribute key
`mac=`, not `node_id=`, and never writes `/data/mender/node_id`. So the spec's
`^ret[0-9a-f]{8}$` pattern holds, and a hard local error on a missing file is both
correct and achievable. Path 3 only fires on non-Pi hardware in practice.

### `board_model` comes from the same directory

`RegisterRequest.board_model` is required, node-reported and diagnostic only. Take it
from **`/data/mender/device_type`**, which sits beside `node_id` — so it costs no new
interface, no new mount, and the same read-once-at-boot lifecycle.

On the Owl node (2026-08-06) it contains:

```
device_type=pi5-v3-arm64
```

Note the format differs from its neighbour: `device_type` is `key=value`, `node_id` is
bare. Strip the prefix.

Why this rather than `/proc/device-tree/model`, which gives
`"Raspberry Pi 5 Model B Rev 1.1"`:

- Mender targets artifacts **by device type**, so this string decides which software the
  board is allowed to receive. "Which build stream is this node on" is a question
  someone will actually ask; "what board revision is it" is not.
- The spec's own example, `"raspberrypi5-4gb"`, is a device-type slug rather than a
  hardware description — so this matches the shape the author had in mind, even though
  the value differs.
- It is stable. The device-tree string carries a board revision that changes without
  meaning anything to us.

Unlike `node_id`, a missing `board_model` is **not** fatal — it is diagnostic only, so
losing it must never stop a node registering. The two readers differ in failure
behaviour on purpose.

### The device key

A node signs its registration with its device key, the Mender client's own private key at
**`/data/mender/mender-agent.pem`**. On the OS image `/var/lib/mender` links to
`/data/mender`, so it is in the directory we already mount. The public half is what the
client sent Mender.

The client version the OS pins (`mender-client4` 5.1.0) generates an Ed25519 key, stored
as unencrypted PKCS#8 PEM, mode `0600` root:root. It keeps a key that already exists, so a
node first enrolled by an older client can hold an RSA key.

The signature and its timestamp travel in two headers, `Retina-Node-Timestamp` and
`Retina-Node-Signature`, as the contract describes under `registerNode`. The timestamp
follows the server's clock, taken from the `Date` of its last answer, and the board's clock
until there is one.

The key is read for each registration attempt and is never logged, copied or sent. Usable
types are Ed25519, ECDSA P-256 and RSA of 2048 to 4096 bits, as unencrypted PEM. With a
missing or unusable key the node registers without the signature headers, and `errors`
says why.

### Two landmines

1. `retina-gui/src/app.py:96` — `get_node_id()` returns the **string `'Unknown'`** when
   the file is missing. It is display-only there. Do not import or imitate it: this
   agent needs its own reader that raises. `"Unknown"` must never reach a registration
   payload.
2. `retina-node/config/default.yml` has `network.node_id: "ret000000000"` — a static
   placeholder, identical on every node, 12 characters, and it fails the spec's
   pattern. Nothing here should read it. Worth deleting upstream.

### A desktop's identity

A desktop has no Mender, so none of the above applies to it. The server creates its id,
`dsk` and eight hex digits, when its owner links it, and `board_model` is the
`DEVICE_TYPE` variable, such as `desktop-macos-arm64`.

**The machine identity** tells one computer from another. It arrives as
`RETINA_MACHINE_ID`: the lowercase hex SHA-256 of the UTF-8 text
`retina-desktop-machine:v1:` followed by the computer's own id, trimmed and lowercased.

| System | The computer's own id |
|---|---|
| macOS | `IOPlatformUUID` |
| Windows | `HKLM\SOFTWARE\Microsoft\Cryptography\MachineGuid`, 64-bit view |
| Linux | `/etc/machine-id` |

It is hashed on the host, so the raw value never arrives here. The RETINA Node app
computes it again at every start of the node. By hand on Linux:

```
printf 'retina-desktop-machine:v1:%s' "$(tr -d '\n' < /etc/machine-id)" | sha256sum | cut -d' ' -f1
```

Test vector: `01234567-89AB-CDEF-0123-456789ABCDEF` gives
`384bc1ca60a026a5d35fe0384b6b071c7f93c4c6e13565799838c71a652b773d`.

Anything but 64 lowercase hex characters counts as no identity, and then nothing is
requested at all.

**The ask** is `/data/retina-gui/link-request.json`, written by retina-gui when the owner
asks for a code:

```json
{ "requested_at": "2026-12-29T11:59:00.123Z" }
```

A text not handled before starts a new request. It is compared as text, not as a time.

**The identity** is `/data/retina-telemetry/identity.json`, mode `0600`, replaced
atomically:

```json
{ "node_id": "dsk1a2b3c4d", "token": "…", "node_ref": "nde…",
  "machine_id": "<64 hex>", "linked_at": "2026-12-29T12:00:00Z", "revoked": false }
```

The id is also written alone to `node_id` beside it, mode `0644`. An old `token` file is
never read. A file that is corrupt, incomplete or off pattern counts as no identity.

**A copied data folder** brings `identity.json` to a computer whose `RETINA_MACHINE_ID`
differs from the one in it. That computer sends nothing with it, leaves it as it is and
reports `other_computer` until its owner links it. The original carries on.

---

## 4. Configuration

Source of truth on the node: `/data/retina-node/config/config.yml`, produced by
`config-merger` from `defaults` + `user.yml` at stack start. Mount it read-only.

### Mapping to the spec's `NodeConfig`

| Spec field | Node source | Conversion |
|---|---|---|
| `rx_lat` | `location.rx.latitude` | none; required and nullable, `null` when unsited |
| `rx_lon` | `location.rx.longitude` | none; required and nullable, `null` when unsited |
| `rx_alt_ft` | `location.rx.altitude` | **metres → feet**, × 3.28084; `null` when unsited |
| `tx_lat` | `location.tx.latitude` | none; required and nullable, `null` when unsited |
| `tx_lon` | `location.tx.longitude` | none; required and nullable, `null` when unsited |
| `tx_alt_ft` | `location.tx.altitude` | **metres → feet**, × 3.28084; `null` when unsited |
| `tx_callsign` | `location.tx.name` | free-text display name, not a regulatory callsign; required and nullable, `null` when unsited |
| `fc_hz` | `capture.fc` | — |
| `fs_hz` | `capture.fs` | — |
| `max_range_km` | `process.ambiguity.delayMax` | `delayMax × c / fs / 1000` = 60 km at 400 bins / 2 MHz |
| `beam_width_deg` | `location.rx.beam_width` — **not written, and not planned** | required and nullable; explicit `null` when unset |
| `beam_azimuth_deg` | `location.rx.beam_azimuth` — **not written, and not planned** | required and nullable; explicit `null` when unset |

### An unsited node: null geometry, and it still registers

**`location.*` ships null.** retina-node's `default.yml` has carried
`latitude`, `longitude`, `altitude` and `name` as `null` for both ends since
`3fd4208` (2026-08-27). Before that it shipped Greenwich Observatory and
Crystal Palace, and nothing downstream could tell an unconfigured node from a
configured one, so nodes registered claiming to sit in south-east London.

The keys stay, with null values, rather than being removed. Consumers need to
tell "unset" from "absent because this configuration is malformed", and
retina-gui's config form renders from these keys.

**Read them with `_optional`, not `_require`.** An unset geometry is the
ordinary state of a node whose owner has not reached the tower step, not a
malformed configuration. A wrongly *typed* coordinate still raises: optional
means "may be absent", not "may be anything". Zero is a real coordinate
throughout, so every test is against `None` rather than for truthiness: an
owner on the equator keeps their position.

**`is_located` is all-or-nothing over the six coordinates.** The bistatic
solution needs every one of them, and a missing value becomes NaN downstream
rather than an error, so a partial set would look like a working node that
silently associates nothing. `tx_name` is excluded because a name is a label,
not a position.

It no longer gates registration. Spec v1.2.0 made the six coordinates
required-and-nullable so that an unsited node registers, streams and is counted,
placing nothing on the map until a position arrives; under v1.1.1 the wire could
not carry a null, registration was held, and the fleet had no sight of a node
nobody had configured. `is_located` now feeds only the status document, which is
the sole thing telling an operator why a node that looks entirely healthy
contributes nothing.

**The server pairs a latitude with its longitude.** From the schema's own
description: "A latitude and its longitude are given together or both null."
Half a pair is a `400 invalid_config` naming the null half. Altitude is not
paired with anything, and a degenerate baseline (receiver and illuminator at
the same point) is only checked once both ends have a position.

**`tx_callsign` is nullable too, and that took two revisions.** v1.2.0 made only the
six coordinates nullable and left `tx_callsign` at `minLength: 1`. That did not reach
the case it was made for: a tower's name and its position are set at the same wizard
step, so a node with no position has no name for one either and still could not build a
`NodeConfig` at all. v1.2.2 fixed it, and the schema says why: "a node that cannot name
its illuminator sends null, which is the only way to say so". The empty string is
deliberately not a second way, and the server refuses it.

Between the two revisions this repo briefly substituted `"unknown"`, a decision taken on
2026-09-11 over holding registration. It never shipped, and nothing substitutes anything
now.

### Beam geometry: scaffolded, optional, and absent everywhere

Both are required by the spec and neither exists on a node. Re-verified 2026-08-06:
one hit across all four repos, `boresight: 0.0` in
`blah2-arm/config/sdr-variants/config-kraken.yml` — the KrakenSDR variant, a 5-channel
coherent array where boresight is meaningful because there is real array geometry. It is
referenced nowhere in retina-node or retina-gui and no node in this fleet runs it.

That is the shape of the problem: this fleet is a two-channel SDR with whatever antenna
the operator physically attached, and nothing in the stack has ever needed its beam
pattern. blah2 does not use it for the bistatic solve. So it is new config keys, a
retina-gui form, probably a wizard step, and an operator who knows their antenna.

`collect/node_config.py` carries the seam: `BEAM_WIDTH_KEY` and `BEAM_AZIMUTH_KEY` name
the expected paths under `location.rx` (the antenna is a receiver property and there is
no antenna section), both read as optional, and landing the retina-gui work should be a
config change rather than a code change. If retina-gui puts them elsewhere, those two
constants are the only edit.

**Both are required and nullable, and null is the normal case.** The 2026-08-11 revision
briefly made them optional; v1.1.1 put them back in `NodeConfig.required` as nullable,
with the server author's agreement, and v1.2.0 keeps them that way. retina-gui is not
collecting the geometry from owners for the foreseeable future, so every node in the
fleet sends two explicit nulls, and that is the steady state rather than a gap awaiting
cleanup. The key is always present: `null` says "not characterised" where an absent key
would say nothing at all, which is why payloads go out through `wire.to_wire`.

Nothing is substituted for a missing value — no value the node did not give us reaches
the server, the same discipline as the consent records. That holds without exception
across the whole of stage 2.

Two superseded designs, recorded so they are not re-derived. The first raised, on the
grounds that a guessed beam width is worse than a node that will not register; correct
while the field was mandatory. The second defaulted an unset width to 360, on the grounds
that refusing traded a silent misreport for a silent node; still a claim the node had not
made. Both are moot now the fields are nullable.

**One distinction the spec draws that we cannot express.** An absent `beam_azimuth_deg`
means "not characterised"; an explicit `null` means "characterised, and
broadside/omnidirectional". An unset config key reads as `None`, so we can only ever
produce the first. If retina-gui ever grows an explicit omnidirectional choice, the
second becomes expressible with no change to `collect/` or `wire/`.

`beam_width_deg` and `beam_azimuth_deg` returned zero hits across owl-os, retina-node,
retina-gui and blah2-arm. These are new config fields plus GUI plumbing, not a mapping.

### The owner's contact details

`/data/retina-gui/telemetry-contact.json`, written by retina-gui since 2026-09-16 and
read-only to us. Five fields, mirroring the wire's `NodeContact` one-for-one:

| Spec field | Node source | Notes |
|---|---|---|
| `first_name` / `last_name` | the contact step, or the Configuration page | optional |
| `email` | as above | optional |
| `phone` | as above | optional |
| `country` | as above | ISO 3166-1 alpha-2, and it belongs to the **phone number** rather than to the owner |

`country` is easy to get wrong. The server added it as "record which country a contact's
phone number is in", so it is dialling context. Asking an owner where they live and
storing the answer here would put a wrong country against a real person.

**Absent is the ordinary state, not a gap.** Every field is optional and so is the whole
document. The spec says a node with nothing to report never calls the contact endpoint
at all, so a missing file is a complete answer: the owner skipped the step, or cleared
their details, and those mean the same thing. Nothing about it blocks registration,
streaming or the heartbeat, and nothing ever should.

**Sent on local change only.** Nothing on the server asks for it and no response marks it
stale, so a change in the file is the only thing that sends it. Change detection is
frozen-dataclass equality, the same mechanism as `NodeConfigRaw`.

**An empty document is not the same as no document.** Empty is a valid payload that
*clears* what the server holds, because the endpoint replaces wholesale. That is right
for an owner who deleted their details and wrong for one who never gave any, so the two
are told apart by whether anything has been sent this process.

**A refusal goes to `errors[]` and never to the status document's `detail`.** Unlike a
refused registration, a rejected contact document breaks nothing: the node registers,
streams and beats exactly as before, and the only loss is a way to ring the owner.

Nothing is ever substituted, the same discipline as the consent records and the beam
geometry. These reach a person.

### The claim address

`/data/retina-gui/telemetry-claim.json`, written by retina-gui's Node claim section and
read-only to us. Two keys, both optional, and so is the file:

| Key | Meaning | What it makes us do |
|---|---|---|
| `email` | the address that owns this node | a **change** is offered with `PUT /nodes/claim`, which is the call that mails a link |
| `send_requested_at` | when the owner last pressed Send link | a **fresh** one with an unchanged address triggers `POST /nodes/claim/resend`, or `PUT` again if the server holds no address |

The section has one button, Send link, and **every press writes both keys** (retina-gui
#96). One press is one email. It used to have Save and Send again, and Save was a trap:
saving an address the node already held wrote an identical file, so the press could not
be seen and nothing was mailed. A file with an address and no stamp is still valid, since
an older retina-gui and a hand edit both produce one.

**A release clears the address.** Releasing a node from the dashboard leaves it
`unclaimed` with `claim_email: null`, unlike a declined link, which keeps the address.
A resend then has nothing on file to mail, so a fresh ask on a node the server holds no
address for is answered with `PUT` instead. Nothing is sent on a release by itself: the
owner may have released the node to hand it on. Found on jonathan-node-1 on 2026-09-23.

**A server that cannot send mail** answers either call with `503` `mail_unavailable`,
handled here like any other server error. Offering a changed address is tried three times,
honouring `Retry-After`, and again on a later config pass. A resend is sent once and waits
for the owner to ask again. Each failure is recorded in `errors`.

`email` is state and `send_requested_at` is an event, and keeping them apart is what
lets retina-gui stay ignorant of the wire: it records what the owner wants, and
`collect/claim.py` plus the config loop decide which of the two calls achieves it. The
rule below is why that decision cannot live on the retina-gui side.

**A stale ask is ignored**, past `CLAIM_ASK_FRESH_FOR_S` (five minutes). Nothing durable
records that we acted on one, so without an age bound every restart of this container
would re-read whatever the file last held and mail the owner another link, for ever.
Somebody is looking at a page when they press that button, so an ask we were not running
to see is one they will make again.

**The contact email is not the claim address, however convenient that looks.** They are
different questions with different consequences:

| | `telemetry-contact.json` `email` | the claim address |
|---|---|---|
| Asks | whom to ring about this node | who *owns* this node |
| If wrong | a support call goes astray | a stranger is mailed a link that hands them the node |
| Optional | yes, entirely | there is no claim without one |

An owner may well give the same address for both. That is their answer to two questions,
not a licence for us to infer the second from the first, and reusing the contact email
would claim ownership on behalf of whoever happened to be listed. The same discipline as
the consent records: nothing that reaches a person is ever synthesised here. The two
live in separate files and neither is ever read as a fallback for the other.

**Offering an address the node already holds does nothing at all.** Not "nothing
visible": the server accepts it, writes nothing and mails nothing, and the state it
reports is unchanged. That matters because of what a declined link leaves behind,
verified against production on 2026-09-22: declining returns the node to `unclaimed`
*but leaves the address on file*, so a node can sit unclaimed with an address against it
and no number of offers will ever move it. `POST /nodes/claim/resend` is the only way
out. This is the single most surprising thing about the claim and the reason the resend
trigger exists at all.

**What a node *is* told, since v1.4.0**, is where its claim stands: `claim_state`,
`claim_email` and `claim_undeliverable`, restated on every heartbeat and contact
response. Those three are read (`comms/levels.py`) and written to the status document,
which is the only way they reach an owner. None of them gates anything: an unclaimed
node registers, streams and beats exactly as an owned one does.

`claim_state` is `unclaimed`, `pending` or `owned`. **`pending` is not durable.** A
claim link declined while a second is outstanding can leave a node reading `pending`
against a link nobody can redeem, until the challenge expires about fifteen minutes
later and it reads `unclaimed` again. That is a known server-side race, tracked there.
Nothing here should wait on `pending` or treat reaching it as progress.

### The agreements, and the publication choice

`RegisterRequest.agreements` requires three records. Today:

- The setup wizard has an `agreements` step (`retina-gui/src/device_state.py:382`).
- `templates/eula.html` is explicitly *"Placeholder - to be replaced with actual terms."*
- `templates/setup/_agreements.html` has a checkbox that only enables the Continue
  button. **Nothing persists an acceptance record anywhere.**

So registration cannot be populated today. This is the one thing blocking a real
deployment, and it is retina-gui's work.

**Three records, not one.** The 2026-08-10 spec revision replaced the single
`agreement` with an `agreements` object carrying three separately versioned entries,
"because they are withdrawn separately: withdrawing the publication choice must not
terminate the licence or stop the node".

It lives at **`/data/retina-gui/telemetry-consent.json`**, alongside retina-gui's other
device state. `DATA_DIR` is `/data/retina-gui` in production and `<repo>/dev_data` under
`DEV_MODE` (`retina-gui/src/services.py:49-51`), and `DeviceState` hangs `install.lock`,
`setup-wizard.json`, `mender-update.status` and the rest off it
(`retina-gui/src/device_state.py:41-53`).

```json
{
  "licence":           { "version": "2026-07-01", "accepted_at": "2026-07-31T09:12:00Z" },
  "remote_management": { "version": "2026-07-01", "accepted_at": "2026-07-31T09:12:00Z" },
  "publication":       { "version": "2026-07-01", "accepted_at": "2026-07-31T09:12:00Z",
                         "choice": "public" }
}
```

The shape mirrors the wire's `Agreements` object one-for-one, so there is no translation
to get wrong between what the owner was shown and what the server is told.

| Record | What it gates |
|---|---|
| `licence` | **streaming detections** — the spec is specific that only this one does |
| `remote_management` | nothing directly; required for registration |
| `publication` | nothing directly; required for registration |

All three are required by `Agreements`, so registration needs all of them, and streaming
needs registration. `licence` being the narrower gate matters only if the others are
later made optional.

**A desktop's record has no `remote_management`**, because nothing manages a desktop
remotely. Its registration takes `licence` and `publication` alone.

### Nothing here is ever synthesised

A missing record means the owner was not shown that text. The spec notes that a node
arriving without a recorded publication choice is *treated as* `public` server-side —
that is the server's decision about its own defaults, not licence for us to manufacture
an acceptance record with a version and timestamp nobody generated.

It matters most for `publication`, which governs whether a dwelling's position ends up
in a public archive. The spec is blunt about the stakes: publication is irreversible in
the sense that matters, and "the receiver's position is recoverable from the
measurements whether or not the coordinate columns are published". The disclosure
version records which wording the owner actually saw.

Two things not to inherit from the neighbouring `cloud-services-disabled`: it is an
**empty file with negative sense**, which cannot carry a version or a timestamp, and
`not exists` is indistinguishable from "the wizard never ran". Follow
`setup-wizard.json` instead — JSON with content, positive sense.

A missing file means nothing was accepted. That is a normal state — it is the state of
every node in the fleet today — so `consent.py` is complete and testable before
retina-gui writes anything.

An opted-out node still runs this container: it reads the flag, idles without
registering, and keeps its status document fresh. Removing it from compose instead
would make an opt-out require a stack restart, and would lose the ability to say why
nothing is being sent.

### "Cloud services" in retina-gui is the Mender toggle, not this

Easy to misread. `device_state.is_cloud_services_enabled()`
(`retina-gui/src/device_state.py:123-125`) is `not exists(<data>/cloud-services-disabled)`,
and `set_cloud_services` backs up and restores `mender.conf`
(`retina-gui/src/services.py:101`). It governs Mender OTA and nothing else. There is no
existing signal anywhere in the stack that means "the user wants telemetry on" — hence
the new record above.

It is still worth **reading**, because the dependency runs the other way: the spec
requires Mender enrolment and acceptance before registration can succeed. Cloud services
disabled means no Mender, which means registration sits in the opaque `403`
indefinitely. Reading the flag is the difference between "stuck in 403, cause unknown"
and "stuck in 403 because the operator turned Mender off."

### `board_model`

Not a config field. It comes from `/data/mender/device_type` — see §3, where it sits
beside `node_id`.

---

## 5. Health inputs

Health needs **no interface beyond those in §0.** An earlier draft of this document
had container state coming from the docker socket and `versions` from `docker inspect`;
neither is necessary, and dropping the socket removes a mount from the one container on
the node that talks to the internet.

| Field | Source |
|---|---|
| `cpu_pct`, `temp_c`, `disk_free_mb` | host `/proc`, `/sys/class/thermal`, `statvfs` |
| `blah2` | derived from the detection poll we already run — see below |
| `adsb` | `truth.adsb.enabled` from config, plus whether the `adsb` key appears on polled frames |
| `queue_depth` | removed from the spec in v1.1.1: meaningless under latest-wins |
| `versions.*` | compose env vars, injected into our container |
| `state` | ours to define — see below |

### blah2 liveness is better derived than inspected

The spec's own `NodeHealth` description concedes the weakness: `blah2: "up"` and
`queue_depth: 0` "read identically on a wedged node and a working one." Container state
from the docker socket has exactly that problem — a wedged blah2 has a perfectly healthy
container.

The detection poll answers it for free. A blah2 that is up but wedged returns a
`timestamp` that stops advancing, which we see because we are already polling at ~4 Hz
and deduping on that field. Three distinguishable states, no new interface:

| Observation | Means |
|---|---|
| poll fails / connection refused | blah2-api down |
| poll succeeds, `timestamp` advancing | working |
| poll succeeds, `timestamp` stale | wedged — the case the socket cannot see |

Same trick for ADS-B: `truth.adsb.enabled` says whether it is meant to be on, and the
presence of the `adsb` key on returned frames says whether it is actually working. That
distinguishes "off by configuration" from "enabled but broken" without reaching for
tar1090 or adsb2dd directly.

### versions: all three live in Mender's provides database

`NodeVersions` is optional and so is every field in it, so none of this blocks anything.
Verified on Owl, 2026-08-06 — `mender-update show-provides` returns:

```
rootfs-image.owl-os-pi5.version          = v0.11.1-dev
data-docker.mender-docker-compose.retina-node.version = retina-node-v0.4.1.4-dev
artifact_name                            = owl-os-pi5-v0.11.1-dev
device_type                              = pi5-v3-arm64
```

So `owl_os` and `retina_node` both come from there, and it confirms `device_type` (§3).

**But it is a binary, not a file.** `/usr/share/mender/inventory/mender-inventory-provides`
just shells out to `/usr/bin/mender-update show-provides`. The backing store is LMDB at
`/data/mender/mender-store`, mode `0600` root-only. A container runs as root and already
mounts that directory, so it is *reachable* — but parsing Mender's internal LMDB schema
would need an `lmdb` C extension and would break whenever they change their key layout.
Not worth it.

**Proposal: have owl-os publish a snapshot.** The identity script already writes
`/data/mender/node_id`; writing `mender-update show-provides` output to
`/data/mender/provides` on deployment is the same pattern, the same directory we already
mount, and gives all three versions as a plain `key=value` file with no new mount and no
new dependency.

Until that exists:

| Field | Interim |
|---|---|
| `blah2_image` | `BLAH2_V` compose env var — the compose file already pins every image through one (`BLAH2_V`, `TAR1090_V`, `ADSB2DD_V`, `CONFIG_MERGER_V`, `RETINA_TRACKER_V`), so passing them in is a few lines and needs no privilege |
| `owl_os` | `/etc/mender/artifact_info` is a plain `artifact_name=…` file, but in `/etc` rather than `/data`, so it costs a fifth mount |
| `retina_node` | Nothing readable. The compose deployment dir carries `project_name`, `image_ids` and a log, but no version |

Omit what we cannot read. An absent optional field is more honest than a fabricated one.

### `state` has a vocabulary clash

`HeartbeatRequest.state` is required. The spec's example value is `"streaming"`.
retina-gui's `device_state.get_state()` (`retina-gui/src/device_state.py:57-64`) returns
`'idle'`, `'updating_gui'` or `'updating_server'`.

Those are two different axes — one is "am I sending data", the other is "is an update in
progress" — so this is not a mapping. The `updating_*` values are worth folding in, since
a node that goes quiet mid-update is explained by them, but the vocabulary should be
ours. Not done, and not currently needed: the spec has no field for it.

### Available and deliberately not collected

The spec is the scope. Anything it does not ask for is not gathered, however easy it
would be — otherwise the payload accretes fields nobody agreed to and the node ends up
with mounts and dependencies it cannot justify.

| Available | Why it is not collected |
|---|---|
| `GET /api/timing` | The `cpi` total over `cpi × 1000` ms is the only view of ring-buffer loss (§2, §5b), but there is no field for it. Would be a spec proposal, not a collection change |
| `/capture/overload-status`, `/capture/rf-status` | Not in the spec. Relevant to the RF overload incident on Owl, but that is a local diagnosis problem |
| Pi throttle flags | No field. `vcgencmd get_throttled` works but needs `/dev/vcio` mounted plus the Pi userland binary in the image; `/sys/class/hwmon/*/name == rpi_volt` exposes `in0_lcrit_alarm` for free, but with nowhere to send it that is moot |
| ~~`truth.adsb.delay_tolerance`, `doppler_tolerance`~~ | **No longer excluded.** Required by v1.1.1 as `delay_tolerance_us` / `doppler_tolerance_hz`, so the server knows what thresholds two nodes' associations were formed under |
| `NodeConfig`'s nine hardware descriptors (`sdr_model`, `gain_reduction_db`, `lna_state`, `antenna_model`, `antenna_gain_dbi`, `antenna_polarisation`, `feedline_loss_db`, `local_adsb_receiver`, `notch_filters`) | Optional since contract 1.7.0, and absent means unknown. No source on a node is agreed for them |
| `truth.adsb.enabled` | Redundant. `api/server.js:328` gates the whole enrichment on it, so the `adsb` key is present on a polled frame if and only if the flag is set — key presence *is* the flag |
| ~~`process.data.cpi`~~ | **No longer excluded.** Required by v1.1.1 as `cpi_s`: it is the width of the window every `DetectionFrame.t` closes |

If any of these become genuinely necessary, the route is an open question to the server
author, not a field we invent.

### `NodeHealth.blah2` is `up` or `down`, nothing else

Deferred, not rejected: a third value for a blah2 that answers but whose timestamp has
stopped advancing. Three things argued against it for now.

- It feeds **one optional free-text field** whose own description says the server does
  not use it to decide whether a node is working — the server derives wedged-ness from
  its own record of frame arrivals.
- **The fleet already detects and fixes it.** `/etc/cron.d/blah2-rspduo-watchdog` runs
  `blah2_rspduo_restart.bash` every five minutes and restarts the stack when
  `/api/map`'s timestamp is more than 60 s old. Acting on the condition beats describing
  it a minute later.
- Doing it correctly needs more than a timer: the same script guards against three
  states where blah2 is *deliberately* stopped — `/data/retina-gui/mode.txt` set to
  `spectrum` or `sdrconnect`, an active `calibrate.lock` (Auto-Calibrate owns the SDR),
  and `restart.lock` during a config apply.

If it comes back, measure age against a **monotonic** clock since the last observed
timestamp change, not wall clock — the spec is explicit that the node clock is the
timestamp source and is not otherwise trusted. Note also that `mode.txt` matters more
for `HeartbeatRequest.state` than for this field: a node claiming `streaming` while no
frames arrive is what the server flags.

---

## 5b. What actually runs on a node

Verified on the Owl node, 2026-08-06. Worth having written down because two reasonable
assumptions about it are wrong.

| Layer | What |
|---|---|
| systemd, host | `mender-authd`, `mender-connect`, `mender-updated`, `retina-gui.service`, `retina-node.service` (oneshot) |
| compose project `retina-node` | blah2, blah2-api, blah2-web, blah2-host, tar1090, adsb2dd, retina-tracker |

**retina-gui is not a container.** It is a systemd unit running
`/opt/retina-gui/src/app.py` directly on the host. That is how it escapes the
project-wide `--force-recreate` it issues when applying configuration — by being outside
Docker, not by being a second compose project. There is exactly one compose project on
the node.

**Observed CPI behaviour is processing-bound, and this is expected.** Configured
`cpi: 0.5`, but frames arrive every **886 ms** (lifetime average over two days;
p50 886, p90 907, max 1047 over a 90 s sample). `/api/timing` reports 927 ms of
processing per CPI, 602 ms of which is `clutter_filter`. So the node emits at ~1.13 Hz
rather than the spec's assumed 2 Hz, and since processing exceeds the 0.75 s ring buffer
(`cpi × buffer`), capture is being dropped continuously.

Two consequences for us:

1. **A staleness window must derive from the observed frame period, not `cpi_s`.** The
   configured value is not what the node honours, and is out by 1.8× here.
2. The server sees
   1.13 Hz against a spec that promises "2 Hz, fixed", and since we POST once per frame
   with no cadence of our own, the arrival rate *is* the radar's frame rate. That is
   worth telling them plainly. It does not follow that they need `cpi_s` to make sense
   of it — the coverage loss it would quantify is ours to fix, not theirs to weigh.

Expanding the ring buffer is the fix and is separate work — there is RAM headroom. This
is recorded as expected behaviour, not a defect.

---

## 6. Container conventions

From `retina-node/docker-compose.yml`, which this service must slot into:

- Image `ghcr.io/offworldlabs/retina-telemetry:${TELEMETRY_V:-v0.1.0}`, tag pinned by
  an env var with a default, same as every other service.
- Config mounted read-only from `${CONFIG_DIR:-/data/retina-node/config}`.
- `restart: always`.
- **No `depends_on` gated on blah2 health.** The most valuable telemetry moment is
  when blah2 is crash-looping; a container that waits for blah2 to be healthy is dead
  exactly when it is most needed.
- `network_mode: host` so `127.0.0.1:3000` reaches blah2-api. Bind no listening ports.
- Token lives under `/data` so it survives an OS update — mount a path there
  read-write, mode 0600 on the file.
- **No docker socket.** Nothing needs it: liveness is derived from the detection poll
  and versions come from env (§5).
- Pass the image-tag env vars already used for pinning — `BLAH2_V`, `TAR1090_V`,
  `ADSB2DD_V` and friends — into this container so it can report `versions`.

## 7. Reference implementations worth borrowing

- `retina-gui/src/retina_tracker_client.py` — JSONL tailer that already handles the
  truncate-on-restart case, and a best-effort TCP sender with lazy reconnect. Track
  events are out of scope by decision rather than oversight, so this is a pointer
  for whoever reopens it, not a plan.
- `retina-gui/src/config_manager.py` — how the GUI reads and writes node config.
- `retina-gui/src/device_state.py` — install locks and Mender status, for the
  heartbeat `state` field.
