# mic-ctl

CLI-only microphone tuner for PipeWire and DeepFilterNet. It manages a user
PipeWire filter-chain configuration for DeepFilterNet (attenuation limit and
Post Filter Beta), adjusts live input and output gains, switches the default
source, and records test clips with peak/RMS analysis. No GUI, no EasyEffects.

## Requirements

- Linux with PipeWire, WirePlumber, and `systemd --user`
- DeepFilterNet LADSPA plugin (`libdeep_filter_ladspa.so`, label `deep_filter_mono`)
- Python 3.10+ (stdlib only)
- PipeWire tools on `PATH`: `pw-dump`, `pw-record`, `pw-play`
- WirePlumber tool on `PATH`: `wpctl`

When using the Nix flake package, Python, PipeWire, WirePlumber, systemd, and
the DeepFilterNet plugin are provided automatically.

## Running

From the repository directory:

```sh
nix run .
```

Or install into a profile:

```sh
nix profile install .
```

Without Nix, install the Python package and point `MIC_CTL_PLUGIN` at the
DeepFilterNet LADSPA library:

```sh
pip install .
export MIC_CTL_PLUGIN=/path/to/libdeep_filter_ladspa.so
mic-ctl --help
```

The script can also be run directly:

```sh
MIC_CTL_PLUGIN=/path/to/libdeep_filter_ladspa.so python3 mic_ctl.py --help
```

Run `mic-ctl tui` (or bare `mic-ctl` with no subcommand) to launch the
interactive terminal UI.

## Configuration

`mic-ctl` owns the user config file:

```
$XDG_CONFIG_HOME/pipewire/pipewire.conf.d/99-deepfilter.conf
```

When `XDG_CONFIG_HOME` is unset, this defaults to
`~/.config/pipewire/pipewire.conf.d/99-deepfilter.conf`.

It writes strict JSON for a PipeWire `libpipewire-module-filter-chain` with
DeepFilterNet as a mono LADSPA filter, a capture stream targeting the raw
microphone, and a virtual source node named `deepfilter_source`.

The raw microphone target is not hardcoded. `mic-ctl` detects it dynamically
from `pw-dump` as the first `Audio/Source` node that is not `deepfilter_source`
and is not a monitor. Pair with `MIC_CTL_RAW_TARGET` to override detection, for
example when multiple microphones are present:

```sh
MIC_CTL_RAW_TARGET=alsa_input.usb-my_mic-00.mono-fallback mic-ctl input 50
```

Live commands and `mic-ctl init` prefer `MIC_CTL_RAW_TARGET`, then the existing
config capture target, then dynamic detection. Live commands validate that the
resolved raw target is a non-monitor `Audio/Source` node (and not
`deepfilter_source` or `capture.deepfilter_source`) before using it.

`mic-ctl init` creates the config with attenuation `40.0` and Post Filter Beta
`0.0` if missing. If the config already exists, it preserves the attenuation
limit and Post Filter Beta (adding Post Filter Beta `0.0` when absent) and
rewrites the plugin path to the current `MIC_CTL_PLUGIN` value without
restarting PipeWire. Malformed existing configs are backed up to
`<path>.bad-<timestamp>` and recreated with defaults. Use `mic-ctl init
--quiet` for home-manager or other activation scripts.

## Commands

```text
mic-ctl tui
mic-ctl status
mic-ctl suppress <0-100>
mic-ctl postfilter <0-0.05>
mic-ctl gain <-24..+10>
mic-ctl input <0-100>
mic-ctl source filtered|raw
mic-ctl test [seconds] [--raw] [--no-play] [--file PATH] [--lead-in SECONDS]
mic-ctl init [--quiet]
mic-ctl reset
```

Bare `mic-ctl` (no subcommand) also launches the TUI.

### `tui`

Launch the interactive curses terminal UI:

```sh
mic-ctl tui
mic-ctl
```

Both stdin and stdout must be TTYs; when either is redirected, `mic-ctl` prints
an error and exits `1` instead of hanging. The UI shows the config path, raw
microphone target, default source, `deepfilter_source` presence, attenuation
limit, Post Filter Beta, raw input percent, output gain dB, last test peak/RMS,
and a transient message line. It is resize-safe, requires at least a `20x10`
terminal (all five control rows, hint, last-test, message, and help stay
visible at `20x10`; status headers appear from 11 rows up), and shows a
small-terminal message otherwise. The selected control row has a contextual
hint explaining what `Left`/`Right` do and whether the change is staged
(`Enter`) or live. On narrow terminals the hint switches to a short form (for
example `← less · → more`); the full text remains available in the help
overlay.

Controls:

- `Up`/`Down` or `Tab`: select a control row (wraps)
- `Left`/`Right`: adjust selected row
  - Suppression: `-5`/`+5 dB` clamped to `0..100`, staged as pending (e.g.
    `40 dB (pending 35)`) without restarting audio. `←` reduces suppression
    (more room noise, fuller voice); `→` increases it (cleaner, quieter). The
    message states which effect the staged value gives.
  - Post filter β: `-0.01`/`+0.01` clamped to `0..0.05`, staged as pending
    (e.g. `0.02 (pending 0.03)`) without restarting audio. `←` reduces residual
    filtering (more residual noise); `→` increases it (cleaner, more residual
    suppression). `0` is off. The message states which effect the staged
    value gives.
  - Output gain: `-1`/`+1 dB` clamped to `-24..+10`, applied live and unmuted.
    `←` is quieter for others, `→` is louder; messages state the direction.
  - Raw input: `-5`/`+5 %` clamped to `0..100`, applied live and unmuted.
    `←` is quieter, `→` is louder; messages state the direction and warn above
    `65%` about clipping.
  - Default source: toggle `filtered` (denoised) / `raw` (unfiltered) and
    apply live
- `Enter`: apply staged suppression and Post Filter Beta via the filter
  settings path (restarts PipeWire, briefly interrupting audio) or toggle the
  default source
- `t`: record 3 seconds from filtered `deepfilter_source` and play it back
- `T`: record 3 seconds from the raw microphone and play it back
- `r`: refresh status
- `?`: toggle the help overlay. While open, `Up`/`Down` and
  `PgUp`/`PgDn` scroll when needed; other controls are ignored except
  resize, `?`, and `q`.
- `q`: quit

The contextual hint line updates when you select a row. After applying or
adjusting, the message line reports the value and direction/effect
(`louder`/`quieter`, `more`/`less suppression`, or `more`/`less residual
filtering`). Output-gain boundary
messages account for PipeWire's two-decimal volume readback (for example
`+10 dB` can read back as `+10.04 dB`), so repeated outward presses report
`max`/`min` instead of a misleading direction.

Test recording uses a 1-second lead-in, shows a recording state/countdown in
the UI, captures/redirects child output so curses is not corrupted, and reports
peak/RMS dBFS with clipping/quiet warnings. Test keys work regardless of the
selected row.

### `status`

Print the config path, configured attenuation limit and Post Filter Beta, raw
microphone target and gain (including muted/unmuted state), filtered output
gain, default source, and whether `deepfilter_source` is present.

```sh
mic-ctl status
```

Example output excerpt:

```text
Config: /home/user/.config/pipewire/pipewire.conf.d/99-deepfilter.conf
Attenuation: 40 dB
Post filter beta: 0.02
```

### `suppress <0-100>`

Set DeepFilterNet `Attenuation Limit (dB)` in the user config, atomically
rewrite the file, then restart the user PipeWire services:

```sh
systemctl --user restart pipewire.service pipewire-pulse.service wireplumber.service
```

Lower values mean less suppression. The command preserves the existing Post
Filter Beta (default `0.0` when no config exists). Before writing, it verifies
that the resolved raw microphone target exists in the current `pw-dump`, and
fails clearly if PipeWire is unavailable. **This restarts PipeWire and briefly
interrupts audio.** It waits up to about 8 seconds for both `deepfilter_source`
and the raw target to reappear. If the restart fails or either node is missing,
the previous config is restored atomically (or removed if none existed),
PipeWire is restarted again on a best-effort basis, and the command exits
nonzero with a clear error.

```sh
mic-ctl suppress 40
```

### `postfilter <0-0.05>`

Set DeepFilterNet `Post Filter Beta` in the user config while preserving the
configured attenuation limit (default `40.0` when no config exists). `0`
disables post filtering; higher values apply more residual noise suppression.
It atomically rewrites the config, verifies the raw microphone target, restarts
the user PipeWire services, waits for `deepfilter_source` and the raw target to
reappear, and rolls back on failure like `suppress`. **This restarts PipeWire
and briefly interrupts audio.**

```sh
mic-ctl postfilter 0.02
mic-ctl postfilter 0
```

### `gain <-24..+10>`

Set live output gain on the virtual `deepfilter_source` node in dB via
`wpctl set-volume`. The gain is applied through the node volume: `wpctl` volume
`v` maps to amplitude `v^3`, so the conversion is:

```
dB = 60 * log10(v)
v  = 10 ** (dB / 60)
```

For example, `+6 dB` uses volume `~1.259`; `0 dB` uses `1.0`. Setting gain
also unmutes `deepfilter_source` with `wpctl set-mute <id> 0` and reports the
resulting mute state. This does not restart PipeWire.

```sh
mic-ctl gain +6
mic-ctl gain 0
```

### `input <0-100>`

Set the raw microphone input volume as a percentage:

```sh
mic-ctl input 40
```

`input 40` sets `wpctl` volume `0.40` on the raw target node and unmutes it with
`wpctl set-mute <id> 0`, reporting the resulting mute state. Values above `65`
print a clipping warning (clipping risk has been observed around `0.65`).

### `source filtered|raw`

Set the default audio source to either the filtered `deepfilter_source` node or
the raw microphone target.

```sh
mic-ctl source filtered
mic-ctl source raw
```

### `test [seconds]`

Record a test clip, analyze peak and RMS level in dBFS, and play it back.
Defaults to 5 seconds, maximum 60 seconds, and a 1-second lead-in.

```sh
mic-ctl test
mic-ctl test 10
mic-ctl test 5 --raw --no-play
mic-ctl test 8 --lead-in 2 --file "$HOME/recordings/test.wav"
```

Options:

- `--raw` — record the raw microphone instead of `deepfilter_source`
- `--no-play` — skip playback with `pw-play`
- `--file PATH` — record in a private temporary directory, then on success
  atomically copy the WAV to `PATH` (mode `0600`; parent directories are
  created; existing symlinks, directories, and other non-regular files are
  rejected). Without `--file`, the temporary directory is removed.
- `--lead-in SECONDS` — delay before recording (default `1`, max `60`)

Recording always happens inside a private `0700` temporary directory (with
`pw-record` stderr logged to a file there, never an undrained pipe), stops with
SIGINT so the WAV header finalizes, and falls back to SIGTERM/SIGKILL if needed.
With `--file`, the finished WAV is copied through a temporary file in the
destination directory (fsync, chmod `0600`, then atomic rename). Playback
through `pw-play` has a bounded timeout. The command warns when peak is
`>= -1 dBFS` (clipping risk) or RMS is below `-35 dBFS`; quiet filtered
recordings suggest `mic-ctl gain +6`, while quiet `--raw` recordings suggest
raising the raw input with `mic-ctl input <N>`.

### `init [--quiet]`

Create or update the user config without restarting PipeWire. Existing
attenuation and Post Filter Beta values are preserved (defaults `40.0` and
`0.0`). `--quiet` suppresses output on success. Requires `MIC_CTL_PLUGIN`.

```sh
mic-ctl init
mic-ctl init --quiet
```

### `reset`

Set attenuation back to `40.0 dB`, Post Filter Beta back to `0`, and output
gain to `0 dB` (equivalent to `suppress 40`, `postfilter 0`, and `gain 0`,
except both filter values are written in one restart). This restarts PipeWire,
briefly interrupting audio.

```sh
mic-ctl reset
```

## Errors and exit codes

Invalid values, missing PipeWire nodes, missing `MIC_CTL_PLUGIN`, failed service
restarts, and recording/playback failures print a clear message to stderr and
exit nonzero. No command requires `sudo` or writes to `/etc`.
