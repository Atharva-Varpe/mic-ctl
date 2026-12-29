#!/usr/bin/env python3
"""CLI-only microphone tuner for PipeWire + DeepFilterNet."""

import argparse
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import wave
from array import array

CONFIG_SUBPATH = os.path.join(
    "pipewire", "pipewire.conf.d", "99-deepfilter.conf"
)
DEFAULT_ATTENUATION = 40.0
FILTER_NODE = "deepfilter_source"
RESTART_SERVICES = [
    "pipewire.service",
    "pipewire-pulse.service",
    "wireplumber.service",
]
RESTART_WAIT_SECONDS = 8.0
COMMAND_TIMEOUT_SECONDS = 10.0
RESTART_COMMAND_TIMEOUT_SECONDS = 30.0


class MicCtlError(Exception):
    pass


class ConfigMalformedError(MicCtlError):
    pass


def sanitize_text(value):
    result = []
    for char in str(value):
        if char.isprintable():
            result.append(char)
        else:
            code = ord(char)
            if code <= 0xFF:
                result.append(f"\\x{code:02x}")
            elif code <= 0xFFFF:
                result.append(f"\\u{code:04x}")
            else:
                result.append(f"\\U{code:08x}")
    return "".join(result)


def config_path():
    base = os.environ.get("XDG_CONFIG_HOME")
    if base:
        base = os.path.expanduser(base)
    else:
        home = os.environ.get("HOME")
        if not home:
            raise MicCtlError(
                "HOME or XDG_CONFIG_HOME environment variable is not set"
            )
        base = os.path.join(home, ".config")
    return os.path.join(base, CONFIG_SUBPATH)


def require_plugin():
    plugin = os.environ.get("MIC_CTL_PLUGIN")
    if not plugin:
        raise MicCtlError(
            "MIC_CTL_PLUGIN is not set; run mic-ctl via the Nix package or "
            "export MIC_CTL_PLUGIN=/path/to/libdeep_filter_ladspa.so"
        )
    return plugin


def validate_float(value, name="value"):
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise MicCtlError(
            f"invalid {name}: {sanitize_text(value)!r}"
        ) from exc
    if not math.isfinite(number):
        raise MicCtlError(f"{name} must be a finite number")
    return number


def validate_bounded(value, low, high, name="value"):
    number = validate_float(value, name)
    if number < low or number > high:
        raise MicCtlError(f"{name} must be between {low:g} and {high:g}")
    return number


def validate_percent(value, name="value"):
    return validate_bounded(value, 0.0, 100.0, name)


def validate_gain(value):
    return validate_bounded(value, -24.0, 10.0, "gain")


def validate_seconds(value):
    number = validate_float(value, "seconds")
    if number <= 0.0 or number > 60.0:
        raise MicCtlError("seconds must be greater than 0 and at most 60")
    return number


def validate_lead_in(value):
    number = validate_float(value, "lead-in")
    if number < 0.0 or number > 60.0:
        raise MicCtlError("lead-in must be between 0 and 60 seconds")
    return number


def env_raw_target():
    value = os.environ.get("MIC_CTL_RAW_TARGET")
    if value is not None:
        value = value.strip()
        if value:
            return value
    return None


def fmt_atten(value):
    text = f"{value:.2f}".rstrip("0")
    if text.endswith("."):
        text += "0"
    return text


def fmt_volume(value):
    text = f"{value:.6f}".rstrip("0")
    if text.endswith("."):
        text += "0"
    return text


def fmt_db(value):
    if math.isinf(value):
        return "-inf dB"
    return f"{value:+.1f} dB"


def fmt_dbfs(value):
    if math.isinf(value):
        return "-inf"
    return f"{value:.1f}"


def volume_to_db(volume):
    if volume <= 0.0:
        return float("-inf")
    return 60.0 * math.log10(volume)


def format_gain_state(volume, muted):
    state = "muted" if muted else "unmuted"
    return (
        f"{fmt_db(volume_to_db(volume))} "
        f"(wpctl volume {volume:.2f}, {state})"
    )


def reject_json_constant(value):
    raise ValueError(f"invalid JSON constant {value!r}")


def read_file_bytes(path):
    if not os.path.exists(path):
        return None
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except OSError as exc:
        raise MicCtlError(
            f"cannot read config {sanitize_text(path)}: {sanitize_text(exc)}"
        ) from exc


def parse_config_bytes(data, path):
    safe_path = sanitize_text(path)
    try:
        text = data.decode("utf-8")
        doc = json.loads(text, parse_constant=reject_json_constant)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise ConfigMalformedError(
            f"malformed config {safe_path}: {sanitize_text(exc)}"
        ) from exc
    if not isinstance(doc, dict):
        raise ConfigMalformedError(
            f"malformed config {safe_path}: top-level JSON must be an object"
        )
    return doc


def read_config(path):
    data = read_file_bytes(path)
    if data is None:
        return None
    return parse_config_bytes(data, path)


def iter_filter_nodes(doc):
    modules = doc.get("context.modules")
    if not isinstance(modules, list):
        return
    for module in modules:
        if not isinstance(module, dict):
            continue
        args = module.get("args")
        if not isinstance(args, dict):
            continue
        graph = args.get("filter.graph")
        if not isinstance(graph, dict):
            continue
        nodes = graph.get("nodes")
        if not isinstance(nodes, list):
            continue
        for node in nodes:
            if isinstance(node, dict):
                yield args, node


def extract_attenuation(doc, default=DEFAULT_ATTENUATION):
    if doc is None:
        return default
    for _args, node in iter_filter_nodes(doc):
        control = node.get("control")
        if isinstance(control, dict) and "Attenuation Limit (dB)" in control:
            try:
                return validate_percent(
                    control["Attenuation Limit (dB)"], "attenuation"
                )
            except MicCtlError as exc:
                raise ConfigMalformedError(
                    f"invalid 'Attenuation Limit (dB)' in config: {exc}"
                ) from exc
    return default


def extract_target(doc):
    if doc is None:
        return None
    for args, _node in iter_filter_nodes(doc):
        capture = args.get("capture.props")
        if isinstance(capture, dict):
            target = capture.get("node.target")
            if isinstance(target, str) and target:
                return target
    return None


def build_config(plugin, attenuation, target):
    return {
        "context.modules": [
            {
                "name": "libpipewire-module-filter-chain",
                "flags": ["nofail"],
                "args": {
                    "node.description": "DeepFilterNet Mic",
                    "media.name": "DeepFilterNet Mic",
                    "filter.graph": {
                        "nodes": [
                            {
                                "type": "ladspa",
                                "name": "deepfilter",
                                "plugin": plugin,
                                "label": "deep_filter_mono",
                                "control": {
                                    "Attenuation Limit (dB)": float(attenuation)
                                },
                            }
                        ]
                    },
                    "audio.channels": 1,
                    "audio.position": ["MONO"],
                    "capture.props": {
                        "node.name": "capture.deepfilter_source",
                        "node.passive": True,
                        "node.target": target,
                        "node.dont-fallback": True,
                        "node.linger": True,
                        "audio.rate": 48000,
                    },
                    "playback.props": {
                        "node.name": "deepfilter_source",
                        "node.description": "DeepFilterNet Mic",
                        "media.class": "Audio/Source",
                        "priority.session": 2500,
                        "audio.rate": 48000,
                    },
                },
            }
        ]
    }


def write_bytes_atomic(path, data, mode=0o644):
    directory = os.path.dirname(path) or "."
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError as exc:
        raise MicCtlError(
            f"cannot create directory {sanitize_text(directory)}: "
            f"{sanitize_text(exc)}"
        ) from exc
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(
            prefix=f".{os.path.basename(path)}.",
            suffix=".tmp",
            dir=directory,
        )
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
        tmp = None
    except OSError as exc:
        raise MicCtlError(
            f"cannot write {sanitize_text(path)}: {sanitize_text(exc)}"
        ) from exc
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def write_config_atomic(path, doc):
    try:
        text = json.dumps(doc, indent=2, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as exc:
        raise MicCtlError(
            f"cannot serialize config: {sanitize_text(exc)}"
        ) from exc
    write_bytes_atomic(path, (text + "\n").encode("utf-8"), 0o644)


def delete_config(path):
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise MicCtlError(
            f"cannot delete config {sanitize_text(path)}: "
            f"{sanitize_text(exc)}"
        ) from exc


def next_backup_path(path):
    stamp = time.strftime("%Y%m%d-%H%M%S")
    candidate = f"{path}.bad-{stamp}"
    counter = 1
    while os.path.exists(candidate):
        candidate = f"{path}.bad-{stamp}-{counter}"
        counter += 1
    return candidate


def backup_config(path, data):
    backup = next_backup_path(path)
    write_bytes_atomic(backup, data, 0o600)
    return backup


def run_command(command, description=None, timeout=COMMAND_TIMEOUT_SECONDS):
    label = description or " ".join(command)
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise MicCtlError(
            f"command not found: {sanitize_text(command[0])}"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise MicCtlError(
            f"{sanitize_text(label)} timed out after {timeout:g}s"
        ) from exc
    except OSError as exc:
        raise MicCtlError(
            f"failed to run {sanitize_text(command[0])}: "
            f"{sanitize_text(exc)}"
        ) from exc
    if completed.returncode != 0:
        detail = sanitize_text(
            (completed.stderr or completed.stdout or "").strip()
        )
        message = (
            f"{sanitize_text(label)} failed (exit {completed.returncode})"
        )
        if detail:
            message += f": {detail}"
        raise MicCtlError(message)
    return completed


def get_pw_dump():
    completed = run_command(["pw-dump"], description="pw-dump", timeout=5.0)
    try:
        dump = json.loads(completed.stdout)
    except (ValueError, RecursionError) as exc:
        raise MicCtlError(
            f"cannot parse pw-dump output: {sanitize_text(exc)}"
        ) from exc
    if not isinstance(dump, list):
        raise MicCtlError(
            "unexpected pw-dump output: top-level JSON is not a list"
        )
    return dump


def is_monitor_node(name, props):
    lowered = name.lower()
    if ".monitor" in lowered or lowered.endswith("monitor"):
        return True
    for key in ("device.class", "node.description", "node.nick"):
        value = props.get(key)
        if isinstance(value, str) and "monitor" in value.lower():
            return True
    return False


def detect_raw_target(dump):
    candidates = []
    for obj in dump:
        if not isinstance(obj, dict):
            continue
        if obj.get("type") != "PipeWire:Interface:Node":
            continue
        info = obj.get("info")
        if not isinstance(info, dict):
            continue
        props = info.get("props")
        if not isinstance(props, dict):
            continue
        if props.get("media.class") != "Audio/Source":
            continue
        name = props.get("node.name")
        node_id = obj.get("id")
        if not isinstance(name, str) or not name or not isinstance(node_id, int):
            continue
        if name == FILTER_NODE:
            continue
        if is_monitor_node(name, props):
            continue
        candidates.append((node_id, name))
    if not candidates:
        return None
    candidates.sort()
    return candidates[0][1]


def ensure_valid_raw_target_name(target):
    if target in (FILTER_NODE, "capture.deepfilter_source"):
        raise MicCtlError(
            f"raw microphone target cannot be '{sanitize_text(target)}'"
        )
    return target


def target_from_env_or_config(existing_doc):
    override = env_raw_target()
    if override:
        return ensure_valid_raw_target_name(override)
    configured = extract_target(existing_doc)
    if configured:
        return ensure_valid_raw_target_name(configured)
    return None


def resolve_live_target(dump, doc):
    target = target_from_env_or_config(doc)
    if target is not None:
        return target
    detected = detect_raw_target(dump)
    if detected:
        return detected
    return None


def resolve_init_target(existing_doc):
    target = target_from_env_or_config(existing_doc)
    if target is not None:
        return target
    try:
        dump = get_pw_dump()
    except MicCtlError as exc:
        raise MicCtlError(
            f"cannot detect raw microphone target: {sanitize_text(exc)}. "
            "Set MIC_CTL_RAW_TARGET to the raw input node name."
        ) from exc
    detected = detect_raw_target(dump)
    if detected:
        return detected
    raise MicCtlError(
        "cannot determine raw microphone target: no non-deepfilter Audio/Source "
        "node found in pw-dump. Set MIC_CTL_RAW_TARGET to the raw input node name."
    )


def select_target_for_write(existing_doc, dump):
    target = target_from_env_or_config(existing_doc)
    if target is not None:
        return target
    detected = detect_raw_target(dump)
    if detected is not None:
        return detected
    return None


def nodes_by_name(dump):
    nodes = {}
    for obj in dump:
        if not isinstance(obj, dict):
            continue
        if obj.get("type") != "PipeWire:Interface:Node":
            continue
        info = obj.get("info")
        if not isinstance(info, dict):
            continue
        props = info.get("props")
        if not isinstance(props, dict):
            continue
        name = props.get("node.name")
        node_id = obj.get("id")
        if not isinstance(name, str) or not name or not isinstance(node_id, int):
            continue
        if name not in nodes or node_id < nodes[name]:
            nodes[name] = node_id
    return nodes


def name_for_id(nodes, node_id):
    for name, existing_id in nodes.items():
        if existing_id == node_id:
            return name
    return None


def node_props_by_name(dump, target_name):
    best_id = None
    best_props = None
    for obj in dump:
        if not isinstance(obj, dict):
            continue
        if obj.get("type") != "PipeWire:Interface:Node":
            continue
        info = obj.get("info")
        if not isinstance(info, dict):
            continue
        props = info.get("props")
        if not isinstance(props, dict):
            continue
        if props.get("node.name") != target_name:
            continue
        node_id = obj.get("id")
        if not isinstance(node_id, int):
            continue
        if best_id is None or node_id < best_id:
            best_id = node_id
            best_props = props
    return best_id, best_props


def validate_raw_target_node(dump, target):
    if target in (FILTER_NODE, "capture.deepfilter_source"):
        raise MicCtlError(
            f"raw microphone target cannot be '{sanitize_text(target)}'"
        )
    node_id, props = node_props_by_name(dump, target)
    if node_id is None or props is None:
        raise MicCtlError(
            f"raw microphone target '{sanitize_text(target)}' not found in "
            "PipeWire pw-dump; set MIC_CTL_RAW_TARGET or check the device"
        )
    media_class = props.get("media.class")
    if media_class != "Audio/Source":
        raise MicCtlError(
            f"raw microphone target '{sanitize_text(target)}' is not an "
            f"Audio/Source (media.class={sanitize_text(media_class)!r})"
        )
    if is_monitor_node(target, props):
        raise MicCtlError(
            f"raw microphone target '{sanitize_text(target)}' is a monitor "
            "source, not an input microphone"
        )
    return node_id, props


def parse_default_source_value(value, nodes, depth=0):
    if depth > 10:
        raise MicCtlError(
            "cannot parse default source metadata: nesting too deep"
        )
    if isinstance(value, dict):
        name = value.get("name")
        if isinstance(name, str) and name:
            return name
        node_id = value.get("id")
        if isinstance(node_id, int):
            return name_for_id(nodes, node_id)
        return None
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except RecursionError as exc:
            raise MicCtlError(
                "cannot parse default source metadata: nesting too deep"
            ) from exc
        except ValueError:
            return value
        if isinstance(parsed, str):
            return parsed
        return parse_default_source_value(parsed, nodes, depth + 1)
    if isinstance(value, int):
        return name_for_id(nodes, value)
    return None


def default_source_name(dump, nodes):
    for obj in dump:
        if not isinstance(obj, dict):
            continue
        if obj.get("type") != "PipeWire:Interface:Metadata":
            continue
        props = obj.get("props")
        if not isinstance(props, dict) or props.get("metadata.name") != "default":
            continue
        entries = obj.get("metadata")
        if not isinstance(entries, list):
            continue
        for entry in reversed(entries):
            if not isinstance(entry, dict):
                continue
            if entry.get("key") != "default.audio.source":
                continue
            try:
                name = parse_default_source_value(entry.get("value"), nodes)
            except RecursionError as exc:
                raise MicCtlError(
                    "cannot parse default source metadata: nesting too deep"
                ) from exc
            if name:
                return name
    return None


def wpctl_get_volume(node_id):
    completed = run_command(
        ["wpctl", "get-volume", str(node_id)],
        description=f"wpctl get-volume {node_id}",
        timeout=COMMAND_TIMEOUT_SECONDS,
    )
    text = (completed.stdout or "").strip()
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("Volume:"):
            continue
        fields = stripped.split(":", 1)[1].strip().split()
        if fields:
            try:
                volume = float(fields[0])
            except ValueError:
                break
            if not math.isfinite(volume):
                break
            muted = "[MUTED]" in stripped
            return volume, muted
    raise MicCtlError(
        f"cannot parse wpctl get-volume output for node id {node_id}: "
        f"{sanitize_text(text)!r}"
    )


def wpctl_set_volume(node_id, volume):
    value = fmt_volume(volume)
    run_command(
        ["wpctl", "set-volume", str(node_id), value],
        description=f"wpctl set-volume {node_id} {value}",
        timeout=COMMAND_TIMEOUT_SECONDS,
    )


def wpctl_unmute(node_id):
    run_command(
        ["wpctl", "set-mute", str(node_id), "0"],
        description=f"wpctl set-mute {node_id} 0",
        timeout=COMMAND_TIMEOUT_SECONDS,
    )


def cmd_status():
    path = config_path()
    doc = read_config(path)
    if doc is None:
        attenuation_text = "missing"
    else:
        attenuation_text = f"{fmt_atten(extract_attenuation(doc))} dB"

    dump = get_pw_dump()
    nodes = nodes_by_name(dump)
    default_source = default_source_name(dump, nodes) or "(unknown)"
    target = resolve_live_target(dump, doc)

    if target is None:
        raw_text = "unavailable (no raw Audio/Source node found)"
    else:
        raw_node_id, _raw_props = validate_raw_target_node(dump, target)
        try:
            raw_volume, raw_muted = wpctl_get_volume(raw_node_id)
            raw_text = format_gain_state(raw_volume, raw_muted)
        except MicCtlError as exc:
            raw_text = f"unavailable ({sanitize_text(exc)})"

    filter_id = nodes.get(FILTER_NODE)
    if filter_id is None:
        filter_text = "unavailable (node not found)"
    else:
        try:
            filter_volume, filter_muted = wpctl_get_volume(filter_id)
            filter_text = format_gain_state(filter_volume, filter_muted)
        except MicCtlError as exc:
            filter_text = f"unavailable ({sanitize_text(exc)})"

    print(f"Config: {sanitize_text(path)}")
    print(f"Attenuation: {attenuation_text}")
    print(
        "Raw target: "
        + (sanitize_text(target) if target else "(none)")
    )
    print(f"Raw mic gain: {raw_text}")
    print(f"Filtered output gain: {filter_text}")
    print(f"Default source: {sanitize_text(default_source)}")
    if filter_id is None:
        print(f"{FILTER_NODE} present: no")
    else:
        print(f"{FILTER_NODE} present: yes (id {filter_id})")


def wait_for_suppressed_nodes(target, timeout=RESTART_WAIT_SECONDS):
    deadline = time.monotonic() + timeout
    last_error = None
    while True:
        try:
            dump = get_pw_dump()
            nodes = nodes_by_name(dump)
            if FILTER_NODE in nodes:
                try:
                    validate_raw_target_node(dump, target)
                except MicCtlError as exc:
                    last_error = exc
                else:
                    return
            else:
                last_error = MicCtlError(
                    f"node '{FILTER_NODE}' not found"
                )
        except MicCtlError as exc:
            last_error = exc
        if time.monotonic() >= deadline:
            detail = (
                f" ({sanitize_text(last_error)})"
                if last_error is not None
                else ""
            )
            raise MicCtlError(
                f"timed out after {timeout:g}s waiting for PipeWire node "
                f"'{FILTER_NODE}' and valid raw Audio/Source target "
                f"'{sanitize_text(target)}'{detail}"
            )
        time.sleep(0.25)


def rollback_config(path, old_bytes, restart_command):
    notes = []
    try:
        if old_bytes is None:
            delete_config(path)
            notes.append("removed new config")
        else:
            write_bytes_atomic(path, old_bytes, 0o644)
            notes.append("restored previous config")
    except MicCtlError as exc:
        notes.append(f"rollback config failed: {sanitize_text(exc)}")
    try:
        run_command(
            restart_command,
            description="systemctl --user restart PipeWire services",
            timeout=RESTART_COMMAND_TIMEOUT_SECONDS,
        )
        notes.append("restarted PipeWire with previous config")
    except MicCtlError as exc:
        notes.append(f"rollback restart failed: {sanitize_text(exc)}")
    return "; ".join(notes)


def apply_suppress(value):
    attenuation = validate_percent(value, "attenuation")
    plugin = require_plugin()
    path = config_path()
    old_bytes = read_file_bytes(path)
    existing = (
        parse_config_bytes(old_bytes, path)
        if old_bytes is not None
        else None
    )
    try:
        dump = get_pw_dump()
    except MicCtlError as exc:
        raise MicCtlError(
            f"cannot verify raw microphone target; PipeWire is unavailable: "
            f"{sanitize_text(exc)}"
        ) from exc
    target = select_target_for_write(existing, dump)
    if target is None:
        raise MicCtlError(
            "cannot determine raw microphone target from config or pw-dump; "
            "set MIC_CTL_RAW_TARGET"
        )
    validate_raw_target_node(dump, target)
    doc = build_config(plugin, attenuation, target)
    write_config_atomic(path, doc)
    print(
        f"Updated {sanitize_text(path)}: "
        f"Attenuation Limit (dB) = {fmt_atten(attenuation)} "
        "(lower = less suppression)."
    )
    print(
        "Restarting user PipeWire services; audio will briefly interrupt...",
        flush=True,
    )
    restart_command = ["systemctl", "--user", "restart", *RESTART_SERVICES]
    primary_error = None
    try:
        run_command(
            restart_command,
            description="systemctl --user restart PipeWire services",
            timeout=RESTART_COMMAND_TIMEOUT_SECONDS,
        )
        wait_for_suppressed_nodes(target)
    except MicCtlError as exc:
        primary_error = exc
    if primary_error is not None:
        rollback_notes = rollback_config(path, old_bytes, restart_command)
        raise MicCtlError(
            f"failed to apply attenuation {fmt_atten(attenuation)} dB: "
            f"{sanitize_text(primary_error)}; rollback: "
            f"{sanitize_text(rollback_notes)}"
        ) from primary_error
    print(
        f"{FILTER_NODE} is active with raw target {sanitize_text(target)} "
        f"(attenuation {fmt_atten(attenuation)} dB)."
    )


def apply_gain(value):
    db = validate_gain(value)
    nodes = nodes_by_name(get_pw_dump())
    node_id = nodes.get(FILTER_NODE)
    if node_id is None:
        raise MicCtlError(
            f"node '{FILTER_NODE}' not found in PipeWire; run "
            "'mic-ctl suppress 40' to reload the DeepFilterNet filter-chain."
        )
    volume = 10.0 ** (db / 60.0)
    try:
        wpctl_set_volume(node_id, volume)
        wpctl_unmute(node_id)
    except MicCtlError as exc:
        raise MicCtlError(
            f"failed to set output gain on {FILTER_NODE}: "
            f"{sanitize_text(exc)}"
        ) from exc
    actual_volume, actual_muted = wpctl_get_volume(node_id)
    actual_db = volume_to_db(actual_volume)
    print(
        f"Output gain on {FILTER_NODE}: "
        f"{format_gain_state(actual_volume, actual_muted)}"
    )
    if math.isfinite(actual_db) and abs(actual_db - db) > 0.05:
        print(
            f"Warning: requested {fmt_db(db)} but PipeWire applied "
            f"{fmt_db(actual_db)}.",
            file=sys.stderr,
        )


def apply_input(value):
    percent = validate_percent(value, "input percentage")
    path = config_path()
    doc = read_config(path)
    dump = get_pw_dump()
    target = resolve_live_target(dump, doc)
    if target is None:
        raise MicCtlError(
            "cannot determine raw microphone target; set MIC_CTL_RAW_TARGET"
        )
    node_id, _raw_props = validate_raw_target_node(dump, target)
    volume = percent / 100.0
    try:
        wpctl_set_volume(node_id, volume)
        wpctl_unmute(node_id)
    except MicCtlError as exc:
        raise MicCtlError(
            f"failed to set input volume on '{sanitize_text(target)}': "
            f"{sanitize_text(exc)}"
        ) from exc
    actual_volume, actual_muted = wpctl_get_volume(node_id)
    print(
        f"Raw input '{sanitize_text(target)}': {percent:g}% "
        f"(wpctl volume {fmt_volume(actual_volume)}, "
        f"{'muted' if actual_muted else 'unmuted'})"
    )
    if percent > 65.0:
        print(
            "Warning: input above 65% can clip "
            "(clipping risk observed around 0.65).",
            file=sys.stderr,
        )


def apply_source(kind):
    path = config_path()
    dump = get_pw_dump()
    if kind == "filtered":
        name = FILTER_NODE
        nodes = nodes_by_name(dump)
        node_id = nodes.get(name)
        if node_id is None:
            raise MicCtlError(
                f"source node '{sanitize_text(name)}' not found in PipeWire"
            )
    elif kind == "raw":
        doc = read_config(path)
        name = resolve_live_target(dump, doc)
        if name is None:
            raise MicCtlError(
                "cannot determine raw microphone target; set MIC_CTL_RAW_TARGET"
            )
        node_id, _raw_props = validate_raw_target_node(dump, name)
    else:
        raise MicCtlError("source must be 'filtered' or 'raw'")
    run_command(
        ["wpctl", "set-default", str(node_id)],
        description=f"wpctl set-default {node_id}",
        timeout=COMMAND_TIMEOUT_SECONDS,
    )
    print(
        f"Default source set to {sanitize_text(name)} (id {node_id})."
    )


def analyze_wav(path):
    try:
        wav = wave.open(path, "rb")
    except (OSError, wave.Error, EOFError, ValueError) as exc:
        raise MicCtlError(
            f"cannot read recorded WAV {sanitize_text(path)}: "
            f"{sanitize_text(exc)}"
        ) from exc
    try:
        width = wav.getsampwidth()
        frames = wav.readframes(wav.getnframes())
    except (OSError, wave.Error, EOFError, ValueError) as exc:
        raise MicCtlError(
            f"cannot read recorded WAV {sanitize_text(path)}: "
            f"{sanitize_text(exc)}"
        ) from exc
    finally:
        wav.close()
    if width != 2:
        raise MicCtlError(
            f"recorded WAV has unsupported sample width {width * 8} bits "
            "(expected 16)"
        )
    if len(frames) % 2:
        raise MicCtlError(
            "recorded WAV has an odd byte count for 16-bit samples"
        )
    samples = array("h")
    samples.frombytes(frames)
    if sys.byteorder == "big":
        samples.byteswap()
    if not samples:
        raise MicCtlError("recorded WAV contains no samples")
    peak_abs = max(max(samples), -min(samples))
    if peak_abs > 0:
        peak_db = 20.0 * math.log10(peak_abs / 32768.0)
    else:
        peak_db = float("-inf")
    total = 0.0
    for sample in samples:
        total += sample * sample
    rms = math.sqrt(total / len(samples))
    if rms > 0.0:
        rms_db = 20.0 * math.log10(rms / 32768.0)
    else:
        rms_db = float("-inf")
    return peak_db, rms_db


def stop_recorder(process):
    if process is None or process.poll() is not None:
        return
    for sig, wait_seconds in ((signal.SIGINT, 2.0), (signal.SIGTERM, 1.0)):
        if process.poll() is not None:
            return
        try:
            process.send_signal(sig)
        except OSError:
            return
        try:
            process.wait(timeout=wait_seconds)
            return
        except subprocess.TimeoutExpired:
            continue
        except OSError:
            return
    if process.poll() is None:
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.wait(timeout=1.0)
        except (OSError, subprocess.TimeoutExpired):
            pass


def read_log_text(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read().strip()
    except OSError as exc:
        return (
            f"cannot read pw-record stderr "
            f"{sanitize_text(path)}: {sanitize_text(exc)}"
        )


def prepare_output_path(file_path):
    if file_path == "":
        raise MicCtlError("output file path is empty")
    try:
        target_path = os.path.expanduser(file_path)
    except (OSError, RuntimeError) as exc:
        raise MicCtlError(
            f"cannot resolve output path: {sanitize_text(exc)}"
        ) from exc
    if not target_path:
        raise MicCtlError("output file path is empty")
    altsep = os.altsep
    if target_path.endswith(os.sep) or (
        altsep and target_path.endswith(altsep)
    ):
        raise MicCtlError(
            f"output file path {sanitize_text(target_path)} must not end "
            "with a path separator"
        )
    basename = os.path.basename(target_path)
    if basename in ("", ".", ".."):
        raise MicCtlError(
            f"output file path {sanitize_text(target_path)} must name a file "
            f"(invalid basename {sanitize_text(basename)!r})"
        )
    if os.path.lexists(target_path) and (
        os.path.islink(target_path) or not os.path.isfile(target_path)
    ):
        raise MicCtlError(
            f"output path {sanitize_text(target_path)} exists but is not a "
            "regular file (symlinks, directories, and special files are rejected)"
        )
    parent = os.path.dirname(target_path)
    if parent:
        try:
            os.makedirs(parent, exist_ok=True)
        except OSError as exc:
            raise MicCtlError(
                f"cannot create output directory {sanitize_text(parent)}: "
                f"{sanitize_text(exc)}"
            ) from exc
    return target_path


def install_file_atomic(source_path, target_path):
    directory = os.path.dirname(target_path) or "."
    tmp = None
    fd = None
    try:
        with open(source_path, "rb") as source:
            fd, tmp = tempfile.mkstemp(
                prefix=f".{os.path.basename(target_path)}.",
                suffix=".tmp",
                dir=directory,
            )
            with os.fdopen(fd, "wb") as destination:
                fd = None
                shutil.copyfileobj(source, destination)
                destination.flush()
                os.fsync(destination.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, target_path)
        tmp = None
    except OSError as exc:
        raise MicCtlError(
            f"cannot save recording to {sanitize_text(target_path)}: "
            f"{sanitize_text(exc)}"
        ) from exc
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def cmd_test(seconds, raw, no_play, file_path, lead_in):
    seconds = validate_seconds(seconds)
    lead_in = validate_lead_in(lead_in)

    path = config_path()
    dump = get_pw_dump()
    nodes = nodes_by_name(dump)
    if raw:
        doc = read_config(path)
        source = resolve_live_target(dump, doc)
        if source is None:
            raise MicCtlError(
                "cannot determine raw microphone target; set MIC_CTL_RAW_TARGET"
            )
        validate_raw_target_node(dump, source)
    else:
        source = FILTER_NODE
        if source not in nodes:
            raise MicCtlError(
                f"recording source node '{sanitize_text(source)}' not found "
                "in PipeWire"
            )

    keep_file = file_path is not None
    target_path = None
    if keep_file:
        target_path = prepare_output_path(file_path)

    try:
        work_dir = tempfile.mkdtemp(prefix="mic-ctl-")
    except OSError as exc:
        raise MicCtlError(
            f"cannot create temporary directory: {sanitize_text(exc)}"
        ) from exc
    try:
        os.chmod(work_dir, 0o700)
    except OSError as exc:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise MicCtlError(
            f"cannot secure temporary directory {sanitize_text(work_dir)}: "
            f"{sanitize_text(exc)}"
        ) from exc

    recording_path = os.path.join(work_dir, "recording.wav")
    stderr_log_path = os.path.join(work_dir, "pw-record.stderr")

    process = None
    stderr_log = None
    try:
        print(
            f"Recording {seconds:g} seconds from {sanitize_text(source)} "
            "— speak now",
            flush=True,
        )
        if lead_in > 0.0:
            time.sleep(lead_in)

        command = [
            "pw-record",
            "--target",
            source,
            "--rate",
            "48000",
            "--channels",
            "1",
            "--format",
            "s16",
            recording_path,
        ]
        try:
            stderr_log = open(stderr_log_path, "wb")
            process = subprocess.Popen(command, stderr=stderr_log)
        except OSError as exc:
            raise MicCtlError(
                f"failed to start pw-record: {sanitize_text(exc)}"
            ) from exc

        deadline = time.monotonic() + seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                break
            if process.poll() is not None:
                break
            time.sleep(min(0.1, remaining))

        # pw-record (PipeWire 1.6.6) exits 1 after finalizing the WAV on
        # SIGINT/SIGTERM. Allow that only when we stopped a still-running
        # recorder; analyze_wav below validates the file.
        stopped_by_us = process.poll() is None
        stop_recorder(process)
        if stderr_log is not None:
            try:
                stderr_log.close()
            except OSError:
                pass
            stderr_log = None
        stderr_text = read_log_text(stderr_log_path)

        returncode = process.returncode
        accepted = {
            0,
            -signal.SIGINT,
            -signal.SIGTERM,
            128 + signal.SIGINT,
            128 + signal.SIGTERM,
        }
        if returncode not in accepted and not (
            stopped_by_us and returncode == 1
        ):
            detail = f": {sanitize_text(stderr_text)}" if stderr_text else ""
            raise MicCtlError(f"pw-record failed (exit {returncode}){detail}")
        if not os.path.exists(recording_path):
            raise MicCtlError(
                f"pw-record did not create {sanitize_text(recording_path)}"
            )
        peak_db, rms_db = analyze_wav(recording_path)
        if keep_file:
            install_file_atomic(recording_path, target_path)

        print(
            f"Peak: {fmt_dbfs(peak_db)} dBFS, RMS: {fmt_dbfs(rms_db)} dBFS"
        )
        if peak_db >= -1.0:
            print(
                "Warning: peak is at or above -1 dBFS (clipping risk).",
                file=sys.stderr,
            )
        if rms_db < -35.0:
            if raw:
                print(
                    "Warning: recording is quiet (RMS below -35 dBFS); "
                    "try 'mic-ctl input <N>' to raise raw input level "
                    "(keep <= 65).",
                    file=sys.stderr,
                )
            else:
                print(
                    "Warning: recording is quiet (RMS below -35 dBFS); "
                    "try 'mic-ctl gain +6'.",
                    file=sys.stderr,
                )
        if not no_play:
            play_timeout = min(seconds + 30.0, 120.0)
            playback_path = target_path if keep_file else recording_path
            try:
                playback = subprocess.run(
                    ["pw-play", playback_path], timeout=play_timeout
                )
            except subprocess.TimeoutExpired as exc:
                raise MicCtlError(
                    f"pw-play timed out after {play_timeout:g}s"
                ) from exc
            except OSError as exc:
                raise MicCtlError(
                    f"failed to start pw-play: {sanitize_text(exc)}"
                ) from exc
            if playback.returncode != 0:
                raise MicCtlError(
                    f"pw-play failed (exit {playback.returncode})"
                )
            print("Playback finished (exit 0).")
    finally:
        stop_recorder(process)
        if stderr_log is not None:
            try:
                stderr_log.close()
            except OSError:
                pass
        try:
            shutil.rmtree(work_dir)
        except OSError as exc:
            print(
                f"Warning: could not remove temp directory "
                f"{sanitize_text(work_dir)}: {sanitize_text(exc)}",
                file=sys.stderr,
            )


def cmd_init(quiet=False):
    plugin = require_plugin()
    path = config_path()
    old_bytes = read_file_bytes(path)
    existing = None
    attenuation = DEFAULT_ATTENUATION
    recreated = False
    if old_bytes is not None:
        try:
            existing = parse_config_bytes(old_bytes, path)
            attenuation = extract_attenuation(existing)
        except ConfigMalformedError as exc:
            try:
                backup = backup_config(path, old_bytes)
            except MicCtlError as backup_exc:
                raise MicCtlError(
                    f"{sanitize_text(exc)}; also failed to back up malformed "
                    f"config: {sanitize_text(backup_exc)}"
                ) from exc
            if not quiet:
                print(
                    f"Warning: malformed config {sanitize_text(path)} backed up "
                    f"to {sanitize_text(backup)}; recreating defaults.",
                    file=sys.stderr,
                )
            existing = None
            attenuation = DEFAULT_ATTENUATION
            recreated = True
    target = resolve_init_target(existing)
    doc = build_config(plugin, attenuation, target)
    if existing is not None and existing == doc:
        if not quiet:
            print(
                f"Config OK: {sanitize_text(path)} "
                f"(attenuation {fmt_atten(attenuation)} dB)."
            )
        return
    write_config_atomic(path, doc)
    if not quiet:
        if recreated:
            verb = "Recreated"
        elif existing is not None:
            verb = "Updated"
        else:
            verb = "Created"
        print(
            f"{verb} {sanitize_text(path)} "
            f"(attenuation {fmt_atten(attenuation)} dB)."
        )


def cmd_reset():
    apply_suppress(DEFAULT_ATTENUATION)
    apply_gain(0.0)
    print(
        "Reset complete: attenuation 40.0 dB, output gain +0.0 dB "
        "(PipeWire was restarted)."
    )


def bounded_arg(value, low, high, name):
    try:
        return validate_bounded(value, low, high, name)
    except MicCtlError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def percentage_arg(value):
    return bounded_arg(value, 0.0, 100.0, "value")


def gain_arg(value):
    return bounded_arg(value, -24.0, 10.0, "gain")


def seconds_arg(value):
    try:
        return validate_seconds(value)
    except MicCtlError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def lead_in_arg(value):
    try:
        return validate_lead_in(value)
    except MicCtlError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def build_parser():
    parser = argparse.ArgumentParser(
        prog="mic-ctl",
        description="CLI-only microphone tuner for PipeWire and DeepFilterNet.",
    )
    subparsers = parser.add_subparsers(
        dest="command", metavar="COMMAND", required=True
    )

    status_parser = subparsers.add_parser(
        "status", help="show config and live PipeWire state"
    )
    status_parser.set_defaults(func=lambda _args: cmd_status())

    suppress_parser = subparsers.add_parser(
        "suppress",
        help="set DeepFilterNet attenuation limit (0-100 dB) and restart PipeWire",
    )
    suppress_parser.add_argument(
        "db",
        type=percentage_arg,
        metavar="0-100",
        help="Attenuation Limit in dB; lower = less suppression",
    )
    suppress_parser.set_defaults(func=lambda args: apply_suppress(args.db))

    gain_parser = subparsers.add_parser(
        "gain", help="set live post-filter output gain (-24 to +10 dB)"
    )
    gain_parser.add_argument(
        "db",
        type=gain_arg,
        metavar="-24..+10",
        help="output gain in dB",
    )
    gain_parser.set_defaults(func=lambda args: apply_gain(args.db))

    input_parser = subparsers.add_parser(
        "input", help="set raw microphone input volume (0-100 percent)"
    )
    input_parser.add_argument(
        "percent",
        type=percentage_arg,
        metavar="0-100",
        help="raw input volume in percent",
    )
    input_parser.set_defaults(func=lambda args: apply_input(args.percent))

    source_parser = subparsers.add_parser(
        "source", help="set default audio source"
    )
    source_parser.add_argument(
        "kind",
        choices=["filtered", "raw"],
        help="source to make the default",
    )
    source_parser.set_defaults(func=lambda args: apply_source(args.kind))

    test_parser = subparsers.add_parser(
        "test", help="record, analyze, and play back a test clip"
    )
    test_parser.add_argument(
        "seconds",
        nargs="?",
        type=seconds_arg,
        default=5.0,
        metavar="SECONDS",
        help="recording length in seconds (default: 5, max: 60)",
    )
    test_parser.add_argument(
        "--raw",
        action="store_true",
        help="record raw microphone instead of filtered source",
    )
    test_parser.add_argument(
        "--no-play",
        action="store_true",
        help="skip playback",
    )
    test_parser.add_argument(
        "--file",
        default=None,
        metavar="PATH",
        help="keep WAV at PATH instead of deleting the temporary file",
    )
    test_parser.add_argument(
        "--lead-in",
        type=lead_in_arg,
        default=1.0,
        metavar="SECONDS",
        help="seconds to wait before recording (default: 1, max: 60)",
    )
    test_parser.set_defaults(
        func=lambda args: cmd_test(
            args.seconds, args.raw, args.no_play, args.file, args.lead_in
        )
    )

    init_parser = subparsers.add_parser(
        "init", help="create or update user config without restarting PipeWire"
    )
    init_parser.add_argument(
        "--quiet",
        action="store_true",
        help="print nothing on success",
    )
    init_parser.set_defaults(func=lambda args: cmd_init(args.quiet))

    reset_parser = subparsers.add_parser(
        "reset",
        help="reset attenuation to 40 dB and output gain to 0 dB",
    )
    reset_parser.set_defaults(func=lambda _args: cmd_reset())

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.func(args)
    except MicCtlError as exc:
        print(f"mic-ctl: error: {sanitize_text(exc)}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("mic-ctl: interrupted", file=sys.stderr)
        return 130
    except OSError as exc:
        print(f"mic-ctl: error: {sanitize_text(exc)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
