"""Vulture dead-code whitelist.

Read by tools/check-dead-code.sh. Every name here is one vulture reports as
dead but which must not be deleted — or which nobody has decided about yet.
The distinction matters, so the two live in separate sections.

Add to CONTRACTS only when the name is genuinely referenced by something
vulture cannot see: a framework calling in, a wire format, a config key. Real
dead code should be deleted, not whitelisted.

The UNREVIEWED section is a backlog, not an exemption. Each entry is code that
appears genuinely unreachable and needs a decision — delete it, or wire up
whatever was left unfinished. The gate is green with these listed so that it
starts catching NEW dead code immediately; working through them is separate.
"""
# ruff: noqa: B018, F821
# B018 — bare-name expressions are how vulture whitelists work.
# F821 — these names are defined in other modules; only vulture reads this file.

_ = type("_", (), {})()

# ── Contracts: referenced by something vulture cannot see ─────────────────────

# retina_telemetry/wire/models.py is GENERATED from docs/node-ingest-v1.yml by
# tools/generate-models.sh. Vulture can never usefully analyse it, for two
# reasons that will not change:
#
#   - pydantic reads `model_config` and RootModel's `root` itself, so nothing in
#     our code names them.
#   - the enum members are the spec's vocabulary. A value we deliberately never
#     send — `stopping`, `unknown` — is still part of the contract, and the ones
#     we do send travel as strings, so the attribute is never named either.
#
# Listed without line numbers on purpose. They churn on every regeneration, and
# the stale ones this replaces pointed at unrelated code after the 2026-08-10
# spec revision. If a future revision adds a name, this gate fails and someone
# reads it — which is the right outcome, since a new name in the wire contract
# is worth a glance.
_.model_config
_.root

# NodeState.stopping — never sent; a final beat during shutdown means a network
# call on the way out. See Q17.
stopping
# Blah2.unknown / Adsb.unknown — we distinguish "have not looked" (omit the
# field) from "looked and could not tell", and only the first happens to us.
unknown
# PublicationChoice.public / .private — carried as strings, so the members are
# never named.
public
private
# NodeConfig.delay_tolerance_us — set in wire/config.py, but only ever as a
# keyword argument, because the source attribute is `delay_tolerance_km`. The
# rename across the unit conversion is the point of the naming convention, and
# the cost is that vulture cannot see the wire-side name being used.
delay_tolerance_us
# Track.born_t / Track.avg_snr: the same rename across a conversion, in
# wire/tracks.py. The tracker reports `born_timestamp` in milliseconds and
# `avg_snr` in dB, and stage 1 hands them over as `born_timestamp_ms` and
# `avg_snr_db`, so the wire-side names only ever appear as keywords.
born_t
avg_snr

# NodeConfig's hardware descriptors, optional since contract 1.7.0, and the
# members of the enum behind `antenna_polarisation`. Nothing on a node collects
# them, so none is sent. Listed rather than deleted because models.py is
# generated and is not ours to prune.
sdr_model
gain_reduction_db
lna_state
antenna_model
antenna_gain_dbi
antenna_polarisation
horizontal
vertical
circular
feedline_loss_db
local_adsb_receiver
notch_filters

# DetectionFrame.adsb_hex, deprecated by contract 1.5.0 and no longer sent:
# `adsb` names the aircraft as well as placing it, so sending both put every
# match on the wire twice. The field stays in the generated model because the
# contract still declares it, and it is listed here rather than deleted for
# the same reason everything else in this block is: models.py is generated and
# is not ours to prune.
adsb_hex

# The generated schema classes. Nothing constructs the response types: the
# client validates against them by name, which vulture does not follow.
ConfigResponse
DetectionAck
HeartbeatResponse
RegisterResponse
# `Error` is the item type of HeartbeatRequest.errors; `ErrorBody` is the refusal
# body every 4xx and 5xx under /v1/nodes wears. v1.2.0 renamed the latter from
# `Error`, which ends the collision that used to generate an `Error1` alongside
# it. Both are generated; neither is ours to rename.
Error
ErrorBody
# PUT /v1/nodes/contact, its document and its response. The endpoint arrived in
# v1.2.0 and the document became a named schema with a phone `country` in v1.2.2.
# Nothing here sends one: the owner's contact details have no source on a node,
# and retina-gui would have to collect and persist them first, the way it does
# the consent records. Generated because the endpoint is in the contract, and
# kept so that adopting a later revision still shows what moved.
ContactResponse
updated_at
NodeContact
first_name
last_name
email
phone
country
# The claim endpoints, added in v1.3.0, and the enum v1.4.0 put on the
# heartbeat and contact responses alongside them. Nothing here offers an
# address: a node has no source for the owner's, so `PUT /v1/nodes/claim` has
# no caller until retina-gui collects one. The state itself *is* read, in
# comms/levels.py, but never through these members. It is passed through as
# the string the server sent so that a value this node does not recognise
# still reaches an operator rather than being dropped.
NodeClaimRequest
ClaimResponse
unclaimed
pending
owned
# The three link responses, and the answers a poll can get. comms/link.py reads
# them as the JSON the server sent, so neither the classes nor the members are
# named.
LinkStartResponse
LinkPollResponse
LinkRegisterResponse
slow_down
denied
expired

# read by socketserver.ThreadingMixIn
#   tools/mock_server.py:392
_.daemon_threads
# http.server.BaseHTTPRequestHandler dispatches by method name
#   tools/mock_server.py:193
_.do_GET
# http.server.BaseHTTPRequestHandler dispatches by method name
#   tools/mock_server.py:233
_.do_POST
# http.server.BaseHTTPRequestHandler dispatches by method name
#   tools/mock_server.py:230
_.do_PUT
# read by BaseHTTPRequestHandler to set the HTTP version
#   tools/mock_server.py:142
protocol_version
# read by BaseHTTPRequestHandler after each request, to hang up
_.close_connection

# Identity.linked_at: written to identity.json with the rest of the record, for
# whoever looks at the file. Nothing here reads it back by name.
linked_at

# _Handler dispatches endpoint handlers by name at mock_server.py:438 —
#   getattr(self, f"_{endpoint}")(body)
# so vulture sees a definition per endpoint and no callers. Reviewed 2026-08-14:
# every one of them is reachable, and the UNREVIEWED backlog that used to list
# them said "no reference found anywhere in the estate", which was simply
# untrue. One entry alongside them, probe_report.failures(), *was* dead and is
# deleted rather than whitelisted. `_contact` joined them with spec v1.2.0.
_._config
_._contact
_._detection
_._heartbeat
_._register
# `_claim_read` and `_claim_resend` joined them with spec v1.3.0. `_claim`
# itself is not listed because comms/levels.py has a function of that name and
# vulture matches on the bare name, so listing it would whitelist that too.
_._claim_read
_._claim_resend
# The three that link a desktop.
_._link
_._link_poll
_._link_register
