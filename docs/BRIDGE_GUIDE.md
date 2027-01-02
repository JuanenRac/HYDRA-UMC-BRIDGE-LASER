<!-- =============================================================================
HYDRA-UMC-BRIDGE-LASER - Technical bridge guide
Copyright (C) JuanenRac (Electro Hobby 3D) <electrohobby3d@gmail.com>
GPL-3.0-or-later - see LICENSE
============================================================================= -->

# HYDRA-UMC-BRIDGE-LASER Technical Guide

## Scope and operating model

`LaserSafetySnapshot` requires a literal idle state and three independently reported safeguards: key enabled, enclosure closed and interlock healthy. `observation.py` normalizes saved local evidence and treats every missing, numeric or text-like safeguard as unsafe. `snapshot_from_fresh_mapping()` additionally requires an explicit `observed_at_ms` value to be no older than a caller-supplied bound; stale, future or malformed evidence clears the interlock health signal. The bridge can gate external auxiliary work but cannot configure, arm or fire a laser.

`LaserSafetySnapshot.machine_state()`'s `controller_state` vocabulary: `IDLE` -> `IDLE`; `RUN`/`RUNNING`/`JOG`/`HOME` -> `RUNNING`; `PAUSED`/`HOLD` -> `HOLDING` (a paused job means the beam is not actively cutting/engraving, a real, distinct condition from actively running); `FAULT`/`ALARM`/`ERROR` -> `FAULT`; `DOOR` -> `SAFE_STOP`. GRBL-style tokens carry a numeric substate (`Hold:0`, `Alarm:1`, `Door:1`): it is dropped before matching, the way the CNC bridge does. Any other token stays `OFFLINE`, the same conservative fail-safe default used for every unrecognized signal in this bridge.

`gpio_safety.py`'s `GpioSafetyProbe.read_snapshot()` is this bridge's first real transport: it reads the same 3 independent safeguards (key/enclosure/interlock) from real GPIO lines via libgpiod v2 (`gpiod`, optional `[gpio]` extra, imported lazily inside `open_gpio_safety()`) instead of a saved mapping. It is deliberately controller-neutral - a key switch, door sensor or interlock relay's own feedback contact is universal wiring across laser cutters regardless of brand, so reading it directly over GPIO needs no controller-specific protocol decision. Any failure while reading - an `OSError`, but also the errors libgpiod v2 raises that are not one, such as a released request - fails all 3 safeguards closed, mirroring `observation.py`'s own "missing/invalid means unsafe" rule; the three levels are read in one operation and every reader shares a lock, because libgpiod request objects are not thread-safe. The reading logic is written against a small `GpioLineReader` interface so it is unit-testable with an in-memory fake, with no real GPIO chip required. `open_gpio_safety()` opens the three lines once (`INPUT`, `Edge.BOTH`): the kernel lets a GPIO line belong to one request at a time, so the level readers and the edge watcher are served by that single request. Each line's wiring is declared with a `GpioLineSettings` (`active_low` is required; `bias` defaults to the one that makes a cut wire read as unsafe; `debounce_ms` defaults to 10) - see [WIRING_GUIDE.md](WIRING_GUIDE.md). `watch_for_interlock_edges()` adds real-time monitoring on top of that same on-demand read path - it blocks on libgpiod v2's own kernel edge-event notifications instead of only re-reading levels when an unrelated inbound message happens to ask, and when it fails it reports the failure (the bridge then publishes a fail-closed `state`) and tries again. None of this has run on a real GPIO chip yet; the tests use a fake `gpiod`.

`mqtt_transport.py` reaches this same real logic over `HYDRA-UMC-MQTT-BROKER`, this bridge's second real transport. Unlike the sibling CNC/PRINTER3D bridges it exposes no real actuation command here either - `LaserCellBridge` cannot arm or fire a laser, so `LaserMqttBridge.handle_message()` only routes `hydra/bridges/laser/cmd/{status,job}`: `status` re-reads the 3 GPIO safeguards and publishes `hydra/bridges/laser/state` (retained); `job` accepts a `BridgeJob` in the shared SDK's `job_to_dict()` wire shape and answers with a `GateDecision` on `.../cmd/job/result`, marked `"mode": "gate-only"`: it never acts, so an `ABORT` through it is answered with `"forwarded": false` and the reason says that nothing was stopped - the laser is stopped by its own physical E-STOP and interlocks. A job goes through the shared SDK intake (`JobIntake`): a malformed one is refused, and a repeated `idempotency_key` is answered with the stored answer instead of being evaluated again. Every message is handled without ever raising: a payload over 16 KiB, deeply nested or unreadable JSON and any unexpected failure get a refusal on the result topic. `state` carries `observed_at` (epoch milliseconds), and the bridge publishes `hydra/bridges/laser/availability` (`online` when connected; the broker publishes `offline`, the MQTT Last Will, when the connection is lost). Dispatch is pure enough to unit-test with the same in-memory fake GPIO lines, no real broker or GPIO chip required - `paho-mqtt` (optional `[mqtt]` extra) is only imported, lazily, inside `run_forever()`. `run_forever(edge_watcher=...)` takes the `watcher` of `open_gpio_safety()` and starts a background daemon thread on it, publishing an updated, retained `state` the instant a safeguard line transitions instead of only on the next unrelated `cmd/status`/`cmd/job` poll; omitting it keeps the on-demand-only behavior. The client uses paho-mqtt's version 2 callback API (`paho-mqtt>=2.1,<3`). Answers and events are published at QoS 1; `EventPublish` passes its QoS to the SDK's `MqttPublish` instead of declaring a slot of its own.

## Reading a GRBL laser controller

`grbl_state.py` gives `LaserMqttBridge` a real `controller_state` instead of a callable the integrator has to write: `GrblLaserState(connection)` sends GRBL's real-time status query `?` over an open serial connection and returns the state word of the report (`Idle`, `Run`, `Hold:0`, `Alarm:1`, `Door:1`...), which `LaserSafetySnapshot.machine_state()` already understands; `open_grbl_laser_state(port_or_usb_id)` opens the port (without asserting DTR, so an Arduino-based board is not reset), finds the same physical device again after a replug and reopens itself. It is read-only on purpose: the only byte it writes is `?` (no feed hold, no reset, no resume, no G-code), because this bridge cannot arm or fire a laser. Like the CNC bridge it uses the shared SDK serial link, which discards what the board sent unasked (banner, `ok`, `[MSG:...]`), reads until the report that answers its own query and treats a board that does not answer as an empty state, which is `OFFLINE` and never lets a job through. When the reader keeps its last report, `state` also carries `laser_power` and `feed_rate` (`FS:` of the report) as information for the operator; they are never a safeguard, which stay the key, the enclosure and the interlock read from GPIO. A GRBL board has one serial port: while LightBurn or LaserGRBL holds it, this reader cannot open it, and LightBurn's UDP command bridge does not give a reliable state, which is why the controller itself is read.

## A job whose first attempt left no answer

A job key is handled once. When a key was claimed but no answer was stored (the bridge stopped between the claim and the answer), the repeat of that key is refused and the job is never evaluated again. With `HYDRA_UMC_LASER_IN_DOUBT_CONSULT=1` (default off) the bridge instead reads the three safeguards and the controller and answers the repeat with `in_doubt: true`, `machine_state`, `controller_state`, the safeguards and `forwarded: false`; the reading is stored under the key, so a further repeat gets the same answer. It is a reading, not a decision: the gate is not asked again and `allowed` stays `false`. A controller that reports nothing leaves the repeat refused. Exercised against simulated lines and a scripted controller only.

The state word of every status report (`Idle`, `Run`, `Hold:0`, `Door:1`, `Alarm`...) is read by the table of the SDK (`hydra_umc_sdk.grbl_status`), shared with the CNC bridge. An unknown word is `OFFLINE`.

## Compatible software

LightBurn and LaserGRBL are NOT supported: nothing here talks to either of them (the controller state is an input the caller supplies, for example the state token of a GRBL-style controller), and the laser is never driven.

No live laser application/controller command path is integrated yet - the bridge is deliberately controller-neutral until a specific machine and documented safety interface are chosen for that. Real GPIO-level interlock reading (above) doesn't need that choice, since it targets the universal safety wiring, not a controller's own protocol. Future command-path compatibility may target controller software that can expose independently certified state, key, enclosure and interlock observations; a generic G-code sender is not a valid laser safety adapter.

## Scripts and verification

| Script | Purpose | Changes version/CHANGELOG? |
|---|---|---|
| `build-test.bat` / `build-test.sh` | Compile and run local safety tests | No |
| `build.bat` / `build.sh` | Validate, then build (never changes the version or the CHANGELOG) | No |
| `tools/inspect_controller_evidence.py` | Normalize a saved JSON capture only | No |

## Adding a new script

Use the standard header, state the non-arming scope, number console steps and add `pause` to `.bat`. Reusable parsing must be tested and compiled by `build-test`. No script may open a laser connection, modify safety configuration, upload a job, arm or fire a source.

## Following the global stop

The server can announce a global stop on `<mqtt prefix>/safety/estop` (a retained `SafetyState` message: `SAFE_STOP`, later `READY`; the contract is `docs/GLOBAL_STOP.md` of HYDRA-UMC-SERVER). This bridge follows it as it comes; `HYDRA_UMC_LASER_GLOBAL_STOP` set to `0`, `false`, `no` or `off` switches that off, and then it does not even subscribe to the topic. The server announces the stop as it comes (`HYDRA_UMC_SAFETY_PUBLISH_STOP=0` turns that off), but only while its MQTT bridge is on (off by default): where nothing is announced nothing is refused, unless the strict switch is on. With the access list of the broker on, the user of this bridge must also be allowed to subscribe to `hydra/swarm/safety/estop`. Not tried with a real machine.

| Switch | Default | Meaning |
|---|---|---|
| `HYDRA_UMC_LASER_GLOBAL_STOP` | on | the bridge subscribes to the announcement (QoS 1, again after every reconnect); `0`, `false`, `no` or `off` switches it off |
| `HYDRA_UMC_LASER_GLOBAL_STOP_TOPIC` | `hydra/swarm/safety/estop` | the topic, when the MQTT prefix of the server is not the default one |
| `HYDRA_UMC_LASER_GLOBAL_STOP_STRICT` | off | `1` also refuses before the first announcement has been heard |
| `HYDRA_UMC_LASER_GLOBAL_STOP_KEY_FILE` | not set | the file of the key the server signs the announcement with (at least 32 characters, mode 600): every `SAFE_STOP` is obeyed as before, and only a signed `READY` newer than the last signed announcement ends a stop; the bridge does not start if the file cannot be used |
| `HYDRA_UMC_LASER_GLOBAL_STOP_STATE_FILE` | a file of the service | with the key file, the bridge keeps on disk the newest signed announcement it accepted and the `READY` in force, so an old signed `READY` published again after a restart ends nothing. A file that is damaged, altered or made for another key or topic keeps the bridge still until an operator removes it and restarts; when it cannot be written a `READY` is not believed; a bridge that was stopped starts stopped. Without the variable the file is in `$STATE_DIRECTORY` (systemd), else in `$XDG_STATE_HOME/hydra-umc` or `~/.local/state/hydra-umc`; in a container keep it on a volume |

In the configuration file of the service the same three switches are the table `[global_stop]` (`enabled`, `topic`, `strict`, `ready_key_file` for the key file and `ready_state_file` for the file that remembers the signed release; the example file shows it switched on; a file copied from an earlier example keeps `enabled = false` until it is changed).

While the last announcement says `SAFE_STOP`, says anything but `READY`, or cannot be read, the command handler of the bridge refuses `cmd/job` (an abort job passes) with an answer that gives the reason (`global stop active (SAFE_STOP) - nothing moves until the server announces READY`); `cmd/status` keep working. Only a `READY` message ends it. The announcement is read although it is retained: it is the state, not a replayed command. When the broker is lost the bridge keeps the last state it heard; a bridge that has not heard the topic yet is left as it was, unless `HYDRA_UMC_LASER_GLOBAL_STOP_STRICT` is on. This is a refusal in software: the controller and the machine keep the last word, and the contract adds a stop, it never removes one. Tested against a real broker (`tests/test_global_stop_broker.py`); never run with the real server.

## Publishing the state on a timer

The retained `state` carries `observed_at`, but nothing refreshes it between two commands. With `HYDRA_UMC_LASER_HEARTBEAT_S` set to a number of seconds (1 to 3600; unset, empty, zero, negative or not a number mean off, the default) the bridge reads its state that often and publishes it the same way `cmd/status` does, so a consumer can tell a live bridge from a stale retained message. The reading takes the same lock as a command, so it never interleaves with one. When the safeguards cannot be read, the fail-closed `state` is published (every safeguard unsatisfied), never the last good reading. Simulator and fake-client evidence only.

## Signed commands

Off by default. With `HYDRA_UMC_LASER_SIGNED_COMMANDS=yes` every `cmd/job` (an ABORT too) must carry a signature and an expiry, as `docs/BRIDGE_CONTRACT.md` of HYDRA-UMC-SDK describes; the key is in `HYDRA_UMC_LASER_COMMAND_KEY_FILE` (at least 32 characters, mode 600), and `HYDRA_UMC_LASER_COMMAND_MAX_SKEW_MS` and `HYDRA_UMC_LASER_COMMAND_MAX_EXPIRES_MS` set the limits. Without a usable key the bridge does not start. Whoever sends jobs has to sign them before this is switched on.

## Hardware acceptance gate

Choose the controller and documented interface, validate signals against certified safety hardware, test stale/disconnected behavior, prove independent E-STOP and conduct dry HIL trials without active material. Only then can a separately reviewed controller adapter be considered.

## Safety events

`events.py` publishes what the edge watcher sees, never retained and with QoS 1:

- `hydra/bridges/laser/event/safety`: one JSON record per safeguard that changed (`safeguard`, `from`, `to`, `at_ms`, `sequence`, `machine_state`), the log a data lake keeps for audit and OEE.
- `hydra/bridges/laser/event/interlock_open`: once, when the cell goes from safe to unsafe (`reasons`, `at_ms`, `sequence`). The orchestrator decides what to stop; this bridge cannot stop a laser.

The first reading only sets the baseline. A watcher that fails is reported as the loss of every safeguard.

## Auxiliary safeguards

`auxiliary.py` reads optional extra conditions (fume extraction, assist air, CO2 tube temperature with a `max_celsius` limit). Pass `AuxiliarySupervisor([AuxiliaryCheck(...)])` as `LaserMqttBridge(auxiliary=...)`: `cmd/job` refuses any job except ABORT while a check is not satisfied and names it, and `state` carries an `auxiliary` map. A reading that fails, is not a real number or is not a bool where a level is expected counts as not satisfied.

## Running as a service

`python -m hydra_umc_bridge_laser --config /etc/hydra-umc-bridge-laser/bridge-laser.toml` (the path can also come from `HYDRA_UMC_BRIDGE_LASER_CONFIG`) starts the bridge. Nothing that depends on the machine is in the code: the file `deploy/bridge-laser.example.toml` shows every key.

- `[gpio]`: the chip, whether to watch edges, and one table per safeguard (`key`, `enclosure`, `interlock`) with its `line`, `active_low`, `bias` and `debounce_ms`. The polarity (`active_low`) has no default: the safe level depends on the wiring. The three lines must differ.
- `[controller]`: the serial `device` (a port name or a stable USB serial number), `baud` and `timeout_seconds`. Without the section the controller state is empty and the bridge reads OFFLINE.
- `[cell_state]`: `source = "fixed"` (the default, `INHIBITED`, so nothing gets work) or `"file"`: the first word of `path`. A file that is missing, unknown or older than `max_age_seconds` is `SAFE_STOP`, so whoever coordinates the cell has to keep writing it.
- `[[auxiliary]]`: optional extra conditions, each read from a small file (`1` is satisfied; with `max_celsius` the file holds a temperature). A file older than its `max_age_seconds` (default 30) is not satisfied.
- `[mqtt]` and `[idempotency]`: the broker and, optionally, a file that keeps the idempotency keys across restarts. The MQTT user, password and TLS are not in the file: they come from `HYDRA_MQTT_*` in the environment of the service.

A key the service does not know is refused and `--check` validates the file without starting anything. `deploy/hydra-umc-bridge-laser.service` is the systemd unit: it checks the file before starting, restarts on failure and allows only the GPIO chip and the serial devices. The service has run against simulated GPIO and a simulated controller; it has not run on a real cell.

**Where the configuration file lives.** The service runs as its own account, which cannot enter the shared `/etc/hydra-umc` (mode 0750, group of the agent), so the unit asks systemd for a directory of its own, `/etc/hydra-umc-bridge-laser` (`ConfigurationDirectory=`, mode 0750), and reads `bridge-laser.toml` from there. A file of the earlier place (`/etc/hydra-umc/bridge-laser.toml`) is copied there once, as root, by `--prepare-config` (the first `ExecStartPre`; it also sets the directory to mode 0750 with the group of the service, whichever way systemd made it; it never overwrites and never deletes the old file, and exits 0 whether it copied, kept or found nothing). The second `ExecStartPre` is `--check-access`, run as the service account: it opens the file and, when it cannot, prints the first directory the account cannot enter or the file it cannot read and exits 2, so the service does not start and the reason is in the journal; an installer runs the same command before it stops a running service (`runuser -u hydra-umc-bridge-laser -- python3 -m hydra_umc_bridge_laser --check-access --config /etc/hydra-umc-bridge-laser/bridge-laser.toml`) and ends without touching the program in use when it fails. The shared `/etc/hydra-umc` is never changed. The environment file (`HYDRA_MQTT_*`) is read by systemd as root and can stay in `/etc/hydra-umc` or go to the new directory.

### Where the values of the auxiliary safeguards come from

An `[[auxiliary]]` entry reads a file by default (`1` or `0`, or a temperature when `max_celsius` is given; a stale file is not satisfied). With `[auxiliary_readers] enabled = true` (off by default) it can also have:

| `source` | Fields | Notes |
|---|---|---|
| `w1` | `device` (`28-` plus 12 hexadecimal digits), `max_celsius` | reads `/sys/bus/w1/devices/<device>/w1_slave`; the CRC must be YES; 85 C and -127 C are not measurements |
| `gpio` | `chip`, `line`, `active_low` (no default), `bias` (`as-is`) | one input line read with libgpiod; it must not be one of the three safeguard lines |
| `simulated` | `value` (true/false, or a number with `max_celsius`) | a fixed value for a dry run without hardware |

A reader that cannot read counts as not satisfied, like every other check. The `w1` and `gpio` readers have been run against files and a fake libgpiod only.
