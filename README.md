# arya-test

Independent, headless client-contract checks for the **live Penny server**. This
repository owns the tests; hermes-converse's Crow workflow clones it and reports
the result after each successful Penny deployment.

The client uses only the documented WebSocket protocol. It imports no server
modules and mocks no server component. It sends synthesized microphone speech
through real VAD, STT, model execution, and TTS, receives continuously, validates
PCM16/20 ms mono Opus, and reports speaker drain at playback speed. Between
utterances the synthetic microphone supplies room silence throughout an activation.
Each connection pins a chat model with the session-scoped `model` command and
verifies the route in the echoed command’s `current_model` snapshot before
running a user turn. The model is `ARYA_MODEL`, `free` by default: `arya-specs/client.md`
names no model, so a server that does not offer this one keeps its own default
instead of failing the run. Test devices have unique `arya-test-*` names.

## Run

Python 3.11+, `espeak-ng`, `ffmpeg`, and `libopus0` are required.

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install .
python -m playwright install --with-deps --only-shell chromium
export ARYA_URL=wss://penny.z13.org/v1/audio/converse
export ARYA_MODEL=free   # optional; empty leaves the server's own default
# Set ARYA_API_KEY through your secret manager, without committing it.
python -m pytest --junitxml=reports/junit.xml
```

On an operator machine with existing SSH access to Penny:

```sh
python3 scripts/local-live.py --junitxml=reports/junit.xml
```

This reads the API key over SSH into process memory, never printing or saving it.
Missing credentials, models, services, or undocumented codec errors fail the check.
A valid `4503 audio_unavailable` explicitly declines optional Opus; the setup
check passes only for that exact error/close pair or negotiated Opus. Opus-only
packet/playback cases then report explicit skips, while PCM fallback is checked.
A `4404` Opus setup error remains a failure. The local harness
negative controls run without credentials: `python -m pytest tests/test_client.py`.

## Contract and reports

Tests cite the [Arya client protocol](https://github.com/Keryxion/arya-specs/blob/main/client.md)
and the [Hermes Converse admin contract](https://github.com/Keryxion/hermes-converse/blob/main/specs/admin.md)
by section. Keep the assertions aligned with those specifications even when
Penny disagrees. This repository keeps no local snapshot.

Each run writes `reports/summary.md`: the counts, every failure with its reason,
and a link to the log. `ci/run.sh` prints it and `ci/post-report.py` posts it as
one comment on the deployed hermes-converse pull request, replaced on each run.
Posting needs `GITHUB_TOKEN` (pull-request write on hermes-converse) from the Crow
secret `arya_report_github_token`; without a working token the report is only in
the log, and the result of the check is unchanged.

JUnit is written to `reports/junit.xml`. Sanitized per-test frame traces and audio
byte counts are written to `reports/traces/`; no API key, start-auth frame, raw
audio, or provider configuration is recorded. Traces contain only test-owned
conversation output. Traces also retain the peer close code, the final local
close code, and the transport exception type. The new/reset close assertion checks
the received peer code: aiohttp can report local `1006` after receiving `4410`
if writing its close acknowledgement fails. No received close frame still fails
that assertion. Crow logs include test failures and the triggering commit.
Timeouts include a fixed event histogram (`user`/`assistant` transcript roles,
`thinking`, `speaking`, `interrupted`, `turn_done`, `set_wake_word`, `error`).
`events(after)` counts only events after the wait's offset; `events(after,turn)`
also restricts counts to the requested turn without printing its ID. Counts cap
at `999+`; no frame text or custom event names are included. These counts show
observed protocol stages, not the cause of a missing event or raw trace retention.

The hermes-converse check runs on `deployment` events targeting `penny` and
waits for the `alpha` deployment workflow to succeed. A failed deployment does
not run the suite. The workflow clones arya-test from its main branch.
Standalone manual runs test whatever revision Penny is serving.

### Dashboard OAuth

Run `python -m pytest tests/test_dashboard_oauth_live.py` to check both sign-in
flows in headless Chromium. Set `ARYA_DASHBOARD_USERNAME` and
`ARYA_DASHBOARD_PASSWORD` for a dashboard test account. The manual Crow job
uses secrets `arya_dashboard_username` and `arya_dashboard_password`. The
hermes-converse deployment job also needs these environment variables.
The end-to-end flows discover the dashboard path from the device verification URI and
Web authorization redirect. Both must use HTTPS on the host and port from
`ARYA_URL` before the suite enters credentials.
Set `ARYA_WEB_REDIRECT_URI` if the registered Arya Web callback differs
from `https://arya.keryxion.dev/`.

Device login opens the advertised `dist/device.html` plugin page. Separate
diagnostics locate that page from the Webapp link on Penny's home page. The form
check needs no device grant. The signed-in API check requests a fresh code,
checks it through the dashboard and lets it expire without approval. Web sign-in
uses S256 PKCE and intercepts the callback before it reaches the hosted app.
It checks state and issuer, redeems the code without cookies, checks replay
rejection and opens a voice connection. Both tests revoke their temporary
credentials. Web approval requires a gateway that returns a reserved
`credential_id` from the dashboard's `login/request` endpoint. This lets the
test revoke its own grant even if the token response is lost. Missing
configuration fails the checks.

## Coverage

| Contract | Executed checks |
| --- | --- |
| §1 authentication | Both auth paths, secret subprotocol not echoed, missing/bad keys, invalid first JSON/binary frames; OAuth Web PKCE and device approval and one-time redemption, issued-token voice/model catalog access, management/API rejection, and revocation with 4401 |
| §2 start and reconnect | Required/forbidden names, PCM and Opus rate matrix, invalid codec/rates, ready identities/timestamps, malformed Opus, 4503 refusal/PCM fallback, name/rate validation, attachment replacement, reconnect identity |
| §3 controls/commands | Typed `endpointing` commit ends an utterance, exact-true commit, `on` applied beside a non-true commit, empty commit, closing the socket keeps the conversation, cancellation during capture and current/stale cancellation, command catalog, invalid/unknown commands, title/new, say/empty say |
| §4 lifecycle/transcripts | Real speech and synthetic outbound speech, turn IDs, optional listen/standby actions and no other value, ordered interruption/audio, text before audio, pacing, carried reconnect counters with an optional text snapshot, approvals suspending the suite's own turn limit for inactivity, opt-in transcripts, closing cursor, history/replay identity, barge-in |
| §5 silence | No wall-clock quiet, quiet from received samples. The quiet threshold and the longer wait after Talk are device behaviour and are not checked |
| §6–7 flow and IDs | Real automatic endpointing and forced endpointing, repeated turns, turn correlation |
| §8 wake | Correlated one-second decisions, exact phrase separation, invalid requests/signals; streaming without a wake claim |
| §9 outbound audio | Idle `say`, no synthetic user/wake event, standby, subsequent output after drain |
| §10 countdowns | Real model-created countdown, fields/sounds, replay on reconnect, model cancellation/extension, test-owned cleanup |
| §11 model | Catalog opt-in and shape, display-only fields, selection of the configured model, current model/effort readback, malformed commands, reset, selection during playback |
| §12 mute and volume | A device's `controls` reports as the admin socket's `muted`/`volume`, a report with no `volume`, both `null` once it detaches; the server's `controls` frame carries only the fields a `set` gave, one frame per `set` |
| `specs/admin.md` | Missing/wrong key refused with 401 before the upgrade, `devices` first, entry fields and types, `device` on first connection/report/detach, `set` answered with the device's own report (applied, changed by the device, unanswered after 2 s), `not_attached`, `unknown_device`, `bad_request`, no answer without a string `request_id`, `announce` to one name in an array or alone, unknown name in `skipped`, no `target` when only test devices are attached |

Frame validation also checks approval requests/resolutions whenever emitted. A
confirm, error or approval tone is reply audio and is not told apart from
speech. The suite does **not yet force** approval expiry/reconnect, provider
failure/stall, deletion of a conversation from Hermes, scheduled outbound work,
countdown snooze/multiple ringing. Ranked wake tie-breaks are checked when
Penny enables selection; disabled selection is checked for grants instead. These
remain coverage gaps, not passing evidence for those requirements. Model/STT
semantic assertions can fail because the live model or transcription failed;
the trace distinguishes that from a protocol failure. No retry converts a failure
to a pass.

## Crow

`.crow.yaml` allows standalone manual runs of this repository's tests.
`ci/run.sh` is the check entry point. The hermes-converse workflow clones this
repository's `main` on every Penny deployment, so a merged change to the suite is
what the next deployment runs. The `arya_penny_api_key` secret is needed on each
Crow repository, limited to `deployment` on hermes-converse and `manual` on arya-test.

Useful operator commands:

```sh
crow --disable-update-check lint .crow.yaml
crow --disable-update-check pipeline create Keryxion/arya-test --branch main
```

## Contract update #173

The assertions target hermes-converse `76e1f3c` (merged #173).
Normal completions may omit `next_action`; errors/interruption must omit it.
The headless client preserves its activation across absent actions, honors
explicit listen/standby.
User transcripts require stored IDs and thinking before them. `say` has no
transcripts; persisted server replies require closing cursors. Reconnect text
snapshots are display-only, without cursors; resumed state precedes thinking,
and counters carry over. Text must precede reply audio when transcripts are on.

Penny's revision is recorded with live results. A server that has not deployed
this contract is still checked against it, with deployment lag stated separately
from harness failures. See `docs/contract-173-validation.md` for measured results.

## Wake-word contract update #132

The assertions target hermes-converse
`c28f7997bbce51d149bdf62e4c0624a3f80ad1f8` ([server PR #132](https://github.com/Keryxion/hermes-converse/pull/132)).
The harness validates `ready.wake_word` when present and every `set_wake_word`
frame, including phrase, engine names, model URLs and full SHA256 descriptors.
When `ready` advertises bundled `Hey Arya` with an empty model map, the
download-only checks explicitly skip: no download or later `set_wake_word` is
required. Ready-frame validation still runs, but a skip is a gap in live download
coverage. A target offering models is needed to exercise that coverage.
For offered models, the suite rejects missing/incorrect HTTP credentials,
verifies the advertised manifest/ONNX bytes,
and fetches the manifest-relative TFLite file with the same key. The contract
hash covers the manifest; it does not advertise a separate TFLite hash.

Live result checks send all four documented error values and confirm the socket
remains usable. A speech test asks the configured model to change the test-owned
device's phrase to a different one, checks the automatic acknowledgement, and
reconnects to verify the selection. The jig simulates wake detections with
`Client.wake(pre_roll)` and accepts microphone samples with `Client.capture(pcm)`.
Grant and timeout both release the buffered prefix, followed by room silence
until another utterance or the end of the activation.

The simulated detector caches verified model fixtures by SHA-256 and persists
the active phrase and model per device. Hardware inference and acoustic wake
accuracy require physical-client tests.

Measured results and remaining failures: [wake-word validation](docs/wake-word-132-validation.md).

## Default wake phrase update #196

The assertions target hermes-converse
`9db7a097e78145cb9421e4f86a4d316578ef145a` ([server PR #196](https://github.com/Keryxion/hermes-converse/pull/196)).
Devices ship a bundled `Hey Arya` model, which is the phrase before any switch;
the spec's switching examples use `Hey Sakura`. The live switch test therefore
asks for `Hey Sakura` unless that is already configured. No wire format changed.

## Contract update #199

The assertions target hermes-converse
`33a2e8258391c51b7aa04528b42736d9f6b327bc` ([server PR #199](https://github.com/Keryxion/hermes-converse/pull/199)).
Every control frame the harness sends has a `type`. It commits with
`{"type":"endpointing","commit":true}` and ends a session by closing the socket,
without `cancel`, so a turn still running is left to finish.

Live checks: with endpointing off, two seconds of silence do not end an
utterance and the typed commit alone does; a commit that is not `true` does not
commit, and a boolean `on` beside it still applies; a typed commit with nothing
said is ignored; after the socket closes, the device's conversation, history and
replay cursor remain; a turn running when the socket closes finishes with nothing
connected and is replayed whole, with its cursor and without being spoken, on a
reconnect 30 seconds later; a reconnect while the turn is still running resumes
it under its turn ID.

Not checked: the bare `{"commit": true}` and `{"stop": true}` frames. The server
accepts them until 2026-12-20, so the suite neither sends them nor asserts that
they are refused. The 5-second default quiet threshold, the four-times wait after
manual Talk, and the labelling and behaviour of a stop-listening control belong
to a device; the server enforces none of them, and this headless harness has no
Talk control. Physical clients must verify them separately. No check sends
`cancel` and then closes the socket to confirm the turn is stopped.

## Contract update #229

The assertions target hermes-converse
`b8f0ae87c2f1b29ad7818c5ce0505911b67ed2a1` ([server PR #229](https://github.com/Keryxion/hermes-converse/pull/229)).
`tests/test_admin.py` opens the admin socket at `/v1/audio/admin` on the host of
`ARYA_URL`, with the same API key, while the suite's client plays the device.

Live checks: a missing or wrong key gets 401 and no socket; the first frame is
`devices`; a device's `controls` reports reach the admin connection, and `muted`
and `volume` are `null` before it reports and after it detaches; a `set` sends the
device one `controls` frame with exactly the fields given and is answered with what
the device reported, whether it applied the change, chose another value, or did
not answer within 2 s; `not_attached`, `unknown_device` and `bad_request`; a
frame without a string `request_id` gets no result; an announcement to a named
device plays there as speech with no `transcript` and no wake event, plays on no
other device, and lists an unknown name in `skipped`.

An announcement with no `target` speaks on every attached device, and the suite
runs against servers with real devices in rooms. That check sends it only when
every attached device is an `arya-test-*` one, and otherwise reports a skip, which
is a gap in coverage. Every other announcement names its test device.

Not checked: the announcement tone at the start of the audio, which would need the
suite to render [Arya tones](https://github.com/Keryxion/arya-specs/blob/main/tones.md) itself; an announcement waiting behind a reply; removal
after 30 days and `device_removed`, which cannot be driven from outside the server;
`address`, beyond being a string or `null`; the agent's `announce` tool; that a
change reaches every admin connection, since each test opens one.

How a device answers a `controls` frame is device behaviour, and the jig has two
modes for it. A default device (`auto_controls=True`) is a conforming §12 client:
it reports after `ready`, applies the valid fields of every server `controls`
frame and reports again. Its reports carry only `muted`, because the jig has
no volume of its own.
`test_a_device_reports_mute_after_ready_and_applies_a_set` checks that side.

The admin `set` tests attach their device with `auto_controls=False`. The jig
still applies a valid `muted` change, but it sends no report of its own accord;
the test sends every `controls` frame by hand. That is what makes the three
answers to a `set` tellable apart: the device reports the applied value, reports
a value it chose instead, or sends nothing and is shown unchanged after 2 s.
An automatic report would race the report the test chose: it could answer a
`set` that was meant to go unanswered, or reach the admin socket before the
deliberately different value.

## Contract update #275

The assertions target [server PR #275](https://github.com/Keryxion/hermes-converse/pull/275),
which removes `turn_done.next_action: "mute"`. The values are `listen` and
`standby`; a server that sends `mute` fails the `invalid next_action` assertion,
and the headless client treats it as absent. Muting by the device's own control
or a `controls` frame is unchanged.
