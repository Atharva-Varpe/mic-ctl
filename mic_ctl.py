#!/usr/bin/env python3
"""CLI-only microphone tuner for PipeWire + DeepFilterNet."""

import argparse
import contextlib
import curses
import io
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
POSTFILTER_CONTROL = "Post Filter Beta"
DEFAULT_POSTFILTER = 0.0
POSTFILTER_MAX = 0.05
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
    except (TypeError, ValueError, OverflowError) as exc:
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


def validate_postfilter(value, name="post-filter beta"):
    return validate_bounded(value, 0.0, POSTFILTER_MAX, name)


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


def fmt_beta(value):
    return f"{float(value):g}"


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


def extract_postfilter(doc, default=DEFAULT_POSTFILTER):
    if doc is None:
        return default
    for _args, node in iter_filter_nodes(doc):
        control = node.get("control")
        if isinstance(control, dict) and POSTFILTER_CONTROL in control:
            raw_value = control[POSTFILTER_CONTROL]
            if type(raw_value) not in (int, float):
                raise ConfigMalformedError(
                    f"invalid '{POSTFILTER_CONTROL}' in config: "
                    "expected a JSON number"
                )
            try:
                return validate_postfilter(raw_value)
            except MicCtlError as exc:
                raise ConfigMalformedError(
                    f"invalid '{POSTFILTER_CONTROL}' in config: {exc}"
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


def build_config(plugin, attenuation, target, postfilter=DEFAULT_POSTFILTER):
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
                                    "Attenuation Limit (dB)": float(attenuation),
                                    POSTFILTER_CONTROL: float(postfilter),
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
        postfilter_text = "missing"
    else:
        attenuation_text = f"{fmt_atten(extract_attenuation(doc))} dB"
        postfilter_text = fmt_beta(extract_postfilter(doc))

    dump = get_pw_dump()
    nodes = nodes_by_name(dump)
    default_source = default_source_name(dump, nodes) or "(unknown)"
    target_error = None
    try:
        target = resolve_live_target(dump, doc)
    except MicCtlError as exc:
        target = None
        target_error = str(exc)

    if target is None:
        if target_error is not None:
            raw_text = f"unavailable ({sanitize_text(target_error)})"
        else:
            raw_text = "unavailable (no raw Audio/Source node found)"
    else:
        try:
            raw_node_id, _raw_props = validate_raw_target_node(dump, target)
        except MicCtlError as exc:
            raw_text = f"unavailable ({sanitize_text(exc)})"
        else:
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
    print(f"Post filter beta: {postfilter_text}")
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


def apply_filter_settings(attenuation, postfilter):
    attenuation = validate_percent(attenuation, "attenuation")
    postfilter = validate_postfilter(postfilter)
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
    doc = build_config(plugin, attenuation, target, postfilter)
    write_config_atomic(path, doc)
    print(
        f"Updated {sanitize_text(path)}: "
        f"Attenuation Limit (dB) = {fmt_atten(attenuation)} "
        "(lower = less suppression), "
        f"{POSTFILTER_CONTROL} = {fmt_beta(postfilter)} "
        "(0 = off, higher = more residual noise suppression)."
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
            f"failed to apply attenuation {fmt_atten(attenuation)} dB and "
            f"{POSTFILTER_CONTROL} {fmt_beta(postfilter)}: "
            f"{sanitize_text(primary_error)}; rollback: "
            f"{sanitize_text(rollback_notes)}"
        ) from primary_error
    print(
        f"{FILTER_NODE} is active with raw target {sanitize_text(target)} "
        f"(attenuation {fmt_atten(attenuation)} dB, "
        f"{POSTFILTER_CONTROL} {fmt_beta(postfilter)})."
    )


def apply_suppress(value):
    attenuation = validate_percent(value, "attenuation")
    path = config_path()
    old_bytes = read_file_bytes(path)
    existing = (
        parse_config_bytes(old_bytes, path)
        if old_bytes is not None
        else None
    )
    apply_filter_settings(attenuation, extract_postfilter(existing))


def apply_postfilter(value):
    postfilter = validate_postfilter(value)
    path = config_path()
    old_bytes = read_file_bytes(path)
    existing = (
        parse_config_bytes(old_bytes, path)
        if old_bytes is not None
        else None
    )
    apply_filter_settings(extract_attenuation(existing), postfilter)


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


def test_warnings(peak_db, rms_db, raw):
    warnings = []
    if peak_db >= -1.0:
        warnings.append(
            "Warning: peak is at or above -1 dBFS (clipping risk)."
        )
    if rms_db < -35.0:
        if raw:
            warnings.append(
                "Warning: recording is quiet (RMS below -35 dBFS); "
                "try 'mic-ctl input <N>' to raise raw input level "
                "(keep <= 65)."
            )
        else:
            warnings.append(
                "Warning: recording is quiet (RMS below -35 dBFS); "
                "try 'mic-ctl gain +6'."
            )
    return warnings


def run_test_clip(
    seconds,
    raw,
    no_play,
    file_path,
    lead_in,
    progress=None,
    countdown=None,
    quiet_subprocess=False,
    on_analysis=None,
):
    seconds = validate_seconds(seconds)
    lead_in = validate_lead_in(lead_in)
    emit = progress if progress is not None else (
        lambda message: print(message, flush=True)
    )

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
        emit(
            f"Recording {seconds:g} seconds from {sanitize_text(source)} "
            "— speak now"
        )
        if lead_in > 0.0:
            if countdown is None:
                time.sleep(lead_in)
            else:
                lead_deadline = time.monotonic() + lead_in
                while True:
                    remaining = lead_deadline - time.monotonic()
                    if remaining <= 0.0:
                        break
                    countdown("lead-in", remaining)
                    time.sleep(min(0.1, remaining))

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
        popen_kwargs = {"stderr": None}
        try:
            stderr_log = open(stderr_log_path, "wb")
            popen_kwargs["stderr"] = stderr_log
            if quiet_subprocess:
                popen_kwargs["stdout"] = subprocess.DEVNULL
            process = subprocess.Popen(command, **popen_kwargs)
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
            if countdown is not None:
                countdown("recording", remaining)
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
        if on_analysis is not None:
            on_analysis(peak_db, rms_db)

        if not no_play:
            if progress is not None:
                progress("Playing back recording...")
            play_timeout = min(seconds + 30.0, 120.0)
            playback_path = target_path if keep_file else recording_path
            run_kwargs = {"timeout": play_timeout}
            if quiet_subprocess:
                run_kwargs["stdout"] = subprocess.DEVNULL
                run_kwargs["stderr"] = subprocess.PIPE
                run_kwargs["text"] = True
            try:
                playback = subprocess.run(
                    ["pw-play", playback_path], **run_kwargs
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
                detail = ""
                if quiet_subprocess and playback.stderr:
                    stderr_detail = sanitize_text(playback.stderr.strip())
                    if stderr_detail:
                        detail = f": {stderr_detail}"
                raise MicCtlError(
                    f"pw-play failed (exit {playback.returncode}){detail}"
                )
            emit("Playback finished (exit 0).")
        return peak_db, rms_db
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


def cmd_test(seconds, raw, no_play, file_path, lead_in):
    def report(peak_db, rms_db):
        print(
            f"Peak: {fmt_dbfs(peak_db)} dBFS, RMS: {fmt_dbfs(rms_db)} dBFS"
        )
        for warning in test_warnings(peak_db, rms_db, raw):
            print(warning, file=sys.stderr)

    run_test_clip(
        seconds,
        raw,
        no_play,
        file_path,
        lead_in,
        on_analysis=report,
    )


def cmd_init(quiet=False):
    plugin = require_plugin()
    path = config_path()
    old_bytes = read_file_bytes(path)
    existing = None
    attenuation = DEFAULT_ATTENUATION
    postfilter = DEFAULT_POSTFILTER
    recreated = False
    if old_bytes is not None:
        try:
            existing = parse_config_bytes(old_bytes, path)
            attenuation = extract_attenuation(existing)
            postfilter = extract_postfilter(existing)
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
            postfilter = DEFAULT_POSTFILTER
            recreated = True
    target = resolve_init_target(existing)
    doc = build_config(plugin, attenuation, target, postfilter)
    if existing is not None and existing == doc:
        if not quiet:
            print(
                f"Config OK: {sanitize_text(path)} "
                f"(attenuation {fmt_atten(attenuation)} dB, "
                f"{POSTFILTER_CONTROL} {fmt_beta(postfilter)})."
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
            f"(attenuation {fmt_atten(attenuation)} dB, "
            f"{POSTFILTER_CONTROL} {fmt_beta(postfilter)})."
        )


def cmd_reset():
    apply_filter_settings(DEFAULT_ATTENUATION, DEFAULT_POSTFILTER)
    apply_gain(0.0)
    print(
        "Reset complete: attenuation 40.0 dB, Post Filter Beta 0, "
        "output gain +0.0 dB (PipeWire was restarted)."
    )


TUI_TEST_SECONDS = 3.0
TUI_TEST_LEAD_IN = 1.0
TUI_ROW_COUNT = 5


def fmt_ui_number(value):
    number = float(value)
    if math.isfinite(number):
        return f"{number:g}"
    return str(number)


def fmt_ui_db(value):
    if value is None:
        return "?"
    number = float(value)
    if math.isinf(number):
        return "-inf dB"
    if not math.isfinite(number):
        return "? dB"
    text = f"{number + 0.0:+.1f}"
    if text.endswith(".0"):
        text = text[:-2]
    return f"{text} dB"


def tui_addstr(window, y, x, text, attr=0):
    try:
        height, width = window.getmaxyx()
    except curses.error:
        return
    if y < 0 or y >= height or x < 0 or x >= width:
        return
    available = width - x
    if available <= 0:
        return
    clean = sanitize_text(text)
    if len(clean) > available:
        if available == 1:
            clean = clean[:1]
        else:
            clean = clean[: available - 1] + "…"
    try:
        window.addstr(y, x, clean, attr)
    except curses.error:
        pass


def collect_tui_state():
    state = {
        "config_path": "",
        "attenuation": None,
        "postfilter": None,
        "raw_target": None,
        "raw_valid": False,
        "raw_error": None,
        "raw_percent": None,
        "raw_muted": None,
        "default_source": None,
        "filter_present": False,
        "filter_gain_db": None,
        "filter_muted": None,
    }
    errors = []
    doc = None
    try:
        path = config_path()
        state["config_path"] = path
        doc = read_config(path)
        if doc is not None:
            state["attenuation"] = extract_attenuation(doc)
            state["postfilter"] = extract_postfilter(doc)
    except MicCtlError as exc:
        errors.append(sanitize_text(exc))

    try:
        dump = get_pw_dump()
    except MicCtlError as exc:
        errors.append(sanitize_text(exc))
        return state, errors

    nodes = nodes_by_name(dump)
    try:
        default_source = default_source_name(dump, nodes)
    except MicCtlError as exc:
        errors.append(sanitize_text(exc))
        default_source = None
    state["default_source"] = default_source
    state["filter_present"] = FILTER_NODE in nodes

    try:
        raw_target = resolve_live_target(dump, doc)
    except MicCtlError as exc:
        errors.append(sanitize_text(exc))
        raw_target = None
    state["raw_target"] = raw_target

    raw_id = None
    if raw_target is not None:
        try:
            raw_id, _raw_props = validate_raw_target_node(dump, raw_target)
            state["raw_valid"] = True
        except MicCtlError as exc:
            state["raw_error"] = sanitize_text(exc)
            errors.append(state["raw_error"])
    if raw_id is not None:
        try:
            raw_volume, raw_muted = wpctl_get_volume(raw_id)
            state["raw_percent"] = raw_volume * 100.0
            state["raw_muted"] = raw_muted
        except MicCtlError as exc:
            errors.append(sanitize_text(exc))

    if state["filter_present"]:
        try:
            filter_volume, filter_muted = wpctl_get_volume(nodes[FILTER_NODE])
            state["filter_gain_db"] = volume_to_db(filter_volume)
            state["filter_muted"] = filter_muted
        except MicCtlError as exc:
            errors.append(sanitize_text(exc))
    return state, errors


def call_captured(func):
    out = io.StringIO()
    err = io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result = func()
    except (MicCtlError, OSError, ValueError) as exc:
        return False, sanitize_text(exc), None
    lines = []
    for stream in (out, err):
        for line in stream.getvalue().splitlines():
            line = line.strip()
            if line:
                lines.append(sanitize_text(line))
    return True, "\n".join(lines), result


def extract_warning_lines(detail):
    return [
        line.strip()
        for line in str(detail).splitlines()
        if line.strip().startswith("Warning:")
    ]


class MicCtlTui:
    def __init__(self, window):
        self.window = window
        self.selected = 0
        self.pending_attenuation = None
        self.pending_postfilter = None
        self.last_test = None
        self.help_overlay = False
        self.help_offset = 0
        self.message = "Loading..."
        self.state = {}
        self.refresh()

    def refresh(self, message=None):
        state, errors = collect_tui_state()
        self.state = state
        if errors:
            error_text = sanitize_text("; ".join(errors))
            if message is not None:
                self.message = sanitize_text(
                    f"{sanitize_text(message)} | {error_text}"
                )
            else:
                self.message = error_text
        elif message is not None:
            self.message = sanitize_text(message)
        elif self.message == "Loading...":
            self.message = "Ready"

    def _status_lines(self):
        raw_target = self.state.get("raw_target")
        if raw_target is None:
            raw_display = "(none)"
        elif self.state.get("raw_valid"):
            raw_display = sanitize_text(raw_target)
        else:
            raw_display = f"{sanitize_text(raw_target)} (invalid)"
        default_source = self.state.get("default_source") or "(unknown)"
        node_mark = "✓" if self.state.get("filter_present") else "✗"
        status_line = (
            f" Status: node {node_mark} | "
            f"default: {sanitize_text(default_source)}"
        )
        raw_line = f" Raw target: {raw_display}"
        config_value = self.state.get("config_path") or "(unavailable)"
        config_line = f" Config: {sanitize_text(config_value)}"

        attenuation = self.state.get("attenuation")
        atten_text = (
            "?" if attenuation is None
            else f"{fmt_ui_number(attenuation)} dB"
        )
        raw_percent = self.state.get("raw_percent")
        input_text = (
            "?" if raw_percent is None
            else f"{fmt_ui_number(raw_percent)} %"
        )
        if self.state.get("filter_present"):
            gain_text = fmt_ui_db(self.state.get("filter_gain_db"))
        else:
            gain_text = "?"
        summary_line = (
            f" Attenuation: {atten_text} | Raw input: {input_text} | "
            f"Output gain: {gain_text}"
        )
        return status_line, raw_line, config_line, summary_line

    def _attenuation_display(self):
        attenuation = self.state.get("attenuation")
        base = (
            "?" if attenuation is None
            else f"{fmt_ui_number(attenuation)} dB"
        )
        if self.pending_attenuation is not None:
            return (
                f"{base} (pending "
                f"{fmt_ui_number(self.pending_attenuation)})"
            )
        return base

    def _postfilter_display(self):
        postfilter = self.state.get("postfilter")
        base = "?" if postfilter is None else fmt_ui_number(postfilter)
        if self.pending_postfilter is not None:
            return (
                f"{base} (pending "
                f"{fmt_ui_number(self.pending_postfilter)})"
            )
        return base

    def _gain_display(self):
        if not self.state.get("filter_present"):
            return "?"
        text = fmt_ui_db(self.state.get("filter_gain_db"))
        if self.state.get("filter_muted"):
            text += " (muted)"
        return text

    def _input_display(self):
        percent = self.state.get("raw_percent")
        if percent is None:
            return "?"
        text = f"{fmt_ui_number(percent)} %"
        if self.state.get("raw_muted"):
            text += " (muted)"
        return text

    def _source_display(self):
        default = self.state.get("default_source")
        raw_target = self.state.get("raw_target")
        if default == FILTER_NODE:
            return "filtered"
        if raw_target and default == raw_target:
            return "raw"
        if default:
            return sanitize_text(default)
        return "unknown"

    def _rows(self):
        return [
            f" [1] Suppression    ◀ {self._attenuation_display()} ▶",
            f" [2] Output gain    ◀ {self._gain_display()} ▶",
            f" [3] Raw input      ◀ {self._input_display()} ▶",
            f" [4] Default source ◀ {self._source_display()} ▶",
            f" [5] Post filter β  ◀ {self._postfilter_display()} ▶",
        ]

    def _last_test_line(self):
        if self.last_test is None:
            return " Last test: (none)"
        peak_db, rms_db, raw, _warnings = self.last_test
        label = "raw" if raw else "filtered"
        return (
            f" Last test ({label}): Peak {fmt_dbfs(peak_db)} dBFS  "
            f"RMS {fmt_dbfs(rms_db)} dBFS"
        )

    def _hint_line(self, width=None):
        full = (
            " Hint: ← less suppression (more room noise) · "
            "→ more (quieter); Enter applies",
            " Hint: ← quieter for others (-1 dB) · "
            "→ louder (+1 dB), applied live",
            " Hint: ← quieter raw mic (-5%) · "
            "→ louder (+5%) live; >65% may clip",
            " Hint: ←/→ or Enter toggles default mic: "
            "filtered (clean) ↔ raw",
            " Hint: ← less residual filtering · "
            "→ more (cleaner); Enter applies",
        )
        narrow = (
            " ← less · → more",
            " ← quiet · → loud",
            " ← quiet · → loud",
            " ←/→ filtered/raw",
            " ← less · → more",
        )
        hints = full if width is None or width >= 78 else narrow
        return hints[self.selected % len(hints)]

    def _refresh_window(self):
        try:
            self.window.refresh()
        except curses.error:
            pass

    def _draw_help(self, height, width):
        lines = [
            (" mic-ctl — Help", curses.A_BOLD),
            ("─" * max(1, width - 1), 0),
            (" Up / Down / Tab    Select control row", 0),
            (" Left / Right       Adjust or toggle selected control", 0),
            (
                " Enter              Apply staged attenuation/post filter "
                "or toggle source",
                0,
            ),
            (" t                  Record 3s filtered and play back", 0),
            (" T                  Record 3s raw and play back", 0),
            (" r                  Refresh status", 0),
            (" ?                  Close this help overlay", 0),
            (" q                  Quit", 0),
            ("", 0),
            (
                " Suppression: ← less cut (more noise); "
                "→ more (cleaner, quieter).",
                0,
            ),
            (
                " Suppression stages; Enter applies "
                "(restarts PipeWire).",
                0,
            ),
            (
                " Post filter: ← less residual filtering, → cleaner; "
                "0 = off, max 0.05.",
                0,
            ),
            (
                " Post filter stages with suppression; Enter applies "
                "(restarts PipeWire).",
                0,
            ),
            (
                " Output gain: ← quieter, → louder, applied live.",
                0,
            ),
            (
                " Raw input: ← quieter, → louder, live; "
                ">65% may clip.",
                0,
            ),
            (
                " Default source: filtered (denoised) ↔ raw.",
                0,
            ),
            (
                " Tests use a 1s lead-in then record 3s; "
                "peak/RMS shown below.",
                0,
            ),
        ]
        total = len(lines)
        if total > height:
            max_body = max(1, height - 1)
            max_offset = max(0, total - max_body)
            self.help_offset = max(
                0, min(self.help_offset, max_offset)
            )
            body = lines[self.help_offset:self.help_offset + max_body]
            footer = (
                f" {self.help_offset + 1}-"
                f"{self.help_offset + len(body)}/{total}  "
                "[↑↓/PgUp/PgDn] scroll  [?] close  [q] quit"
            )
        else:
            self.help_offset = 0
            body = lines
            footer = None
        for idx, (line, attr) in enumerate(body):
            if idx >= height:
                break
            tui_addstr(self.window, idx, 0, line, attr)
        if footer is not None and height > 0:
            tui_addstr(self.window, height - 1, 0, footer)

    def draw(self):
        try:
            self.window.erase()
            height, width = self.window.getmaxyx()
        except curses.error:
            return
        if height <= 0 or width <= 0:
            return
        if height < 10 or width < 20:
            tui_addstr(self.window, 0, 0, "mic-ctl", curses.A_BOLD)
            if height > 1:
                tui_addstr(self.window, 1, 0, "Too small")
            if height > 2:
                tui_addstr(
                    self.window,
                    2,
                    0,
                    f"need 20x10, now {width}x{height}",
                )
            self._refresh_window()
            return
        if self.help_overlay:
            self._draw_help(height, width)
            self._refresh_window()
            return

        status_line, raw_line, config_line, summary_line = (
            self._status_lines()
        )
        rows = self._rows()
        last_line = self._last_test_line()
        message_line = f" Message: {self.message}"
        hint_line = self._hint_line(width)
        help_line = (
            " [↑↓] select [←→] adjust [Enter] apply [t/T] test "
            "[r] refresh [?] help [q] quit"
        )
        rule = "─" * max(1, width - 1)

        if height >= 16:
            y = 0
            tui_addstr(
                self.window,
                y,
                0,
                " mic-ctl — DeepFilterNet Mic",
                curses.A_BOLD,
            )
            y += 1
            tui_addstr(self.window, y, 0, rule)
            y += 1
            tui_addstr(self.window, y, 0, status_line)
            y += 1
            tui_addstr(self.window, y, 0, raw_line)
            y += 1
            tui_addstr(self.window, y, 0, config_line)
            y += 1
            if height >= 17:
                tui_addstr(self.window, y, 0, summary_line)
                y += 1
            tui_addstr(self.window, y, 0, rule)
            y += 1
            for idx, row in enumerate(rows):
                attr = curses.A_REVERSE if idx == self.selected else 0
                tui_addstr(self.window, y, 0, row, attr)
                y += 1
            tui_addstr(self.window, y, 0, rule)
            y += 1
            tui_addstr(self.window, y, 0, hint_line)
            y += 1
            tui_addstr(self.window, y, 0, last_line)
            y += 1
            tui_addstr(self.window, y, 0, message_line, curses.A_BOLD)
            y += 1
            tui_addstr(self.window, height - 1, 0, help_line)
        else:
            y = 0
            tui_addstr(
                self.window,
                y,
                0,
                " mic-ctl — DeepFilterNet Mic",
                curses.A_BOLD,
            )
            y += 1
            if height >= 11:
                tui_addstr(self.window, y, 0, status_line)
                y += 1
            if height >= 12:
                tui_addstr(self.window, y, 0, raw_line)
                y += 1
            if height >= 13:
                tui_addstr(self.window, y, 0, config_line)
                y += 1
            if height >= 14:
                tui_addstr(self.window, y, 0, summary_line)
                y += 1
            for idx, row in enumerate(rows):
                if y >= height - 4:
                    break
                attr = curses.A_REVERSE if idx == self.selected else 0
                tui_addstr(self.window, y, 0, row, attr)
                y += 1
            tui_addstr(self.window, height - 4, 0, hint_line)
            tui_addstr(self.window, height - 3, 0, last_line)
            tui_addstr(
                self.window, height - 2, 0, message_line, curses.A_BOLD
            )
            tui_addstr(self.window, height - 1, 0, help_line)
        self._refresh_window()

    def _apply_filter_settings(self):
        previous_attenuation = self.state.get("attenuation")
        previous_postfilter = self.state.get("postfilter")
        attenuation = self.pending_attenuation
        if attenuation is None:
            attenuation = previous_attenuation
        postfilter = self.pending_postfilter
        if postfilter is None:
            postfilter = previous_postfilter
        if attenuation is None:
            self.message = "Attenuation unavailable; cannot apply"
            return
        if postfilter is None:
            self.message = "Post filter unavailable; cannot apply"
            return
        self.message = (
            f"Restarting... applying attenuation "
            f"{fmt_ui_number(attenuation)} dB and post filter "
            f"{fmt_ui_number(postfilter)}"
        )
        self.draw()
        ok, detail, _result = call_captured(
            lambda: apply_filter_settings(attenuation, postfilter)
        )
        if ok:
            self.pending_attenuation = None
            self.pending_postfilter = None
            effects = []
            if previous_attenuation is not None:
                if attenuation > previous_attenuation:
                    effects.append("more suppression")
                elif attenuation < previous_attenuation:
                    effects.append("less suppression")
            if previous_postfilter is not None:
                if postfilter > previous_postfilter:
                    effects.append("more residual filtering")
                elif postfilter < previous_postfilter:
                    effects.append("less residual filtering")
            effect = f" ({', '.join(effects)})" if effects else ""
            self.refresh(
                message=(
                    f"Attenuation {fmt_ui_number(attenuation)} dB, "
                    f"post filter {fmt_ui_number(postfilter)} applied"
                    f"{effect}"
                )
            )
        else:
            self.message = sanitize_text(f"Error: {detail}")

    def _adjust_gain(self, delta):
        if not self.state.get("filter_present"):
            self.message = "deepfilter_source is not present"
            return
        current = self.state.get("filter_gain_db")
        if current is None or math.isnan(current):
            base = 0.0
            base_known = False
        elif math.isinf(current):
            base = current
            base_known = True
        else:
            base = current
            base_known = True
        new_value = max(-24.0, min(10.0, base + delta))
        self.message = f"Setting output gain to {fmt_ui_db(new_value)}..."
        self.draw()
        ok, detail, _result = call_captured(
            lambda: apply_gain(new_value)
        )
        if ok:
            if base_known and base == float("-inf"):
                message = (
                    f"Output gain set to {fmt_ui_db(new_value)} "
                    "(from zero volume, live)"
                )
            elif base_known:
                step = new_value - base
                eps = 0.05 if delta > 0 else 0.15
                at_max = (
                    delta > 0
                    and new_value >= 10.0 - 1e-9
                    and abs(step) <= eps
                )
                at_min = (
                    delta < 0
                    and new_value <= -24.0 + 1e-9
                    and abs(step) <= eps
                )
                if at_max:
                    message = (
                        f"Output gain already at {fmt_ui_db(10.0)} "
                        "(max, live)"
                    )
                elif at_min:
                    message = (
                        f"Output gain already at {fmt_ui_db(-24.0)} "
                        "(min, live)"
                    )
                elif (
                    delta > 0
                    and new_value >= 10.0 - 1e-9
                    and step < 0
                ):
                    message = (
                        f"Output gain set to {fmt_ui_db(10.0)} "
                        "(quieter; clamped to max, live)"
                    )
                elif (
                    delta < 0
                    and new_value <= -24.0 + 1e-9
                    and step > 0
                ):
                    message = (
                        f"Output gain set to {fmt_ui_db(-24.0)} "
                        "(louder; clamped to min, live)"
                    )
                else:
                    direction = "louder" if step > 0 else "quieter"
                    message = (
                        f"Output gain set to {fmt_ui_db(new_value)} "
                        f"({direction}, live)"
                    )
            else:
                message = (
                    f"Output gain set to {fmt_ui_db(new_value)} (live)"
                )
            warnings = extract_warning_lines(detail)
            if warnings:
                message = f"{message} {' '.join(warnings)}"
            self.refresh(message=message)
        else:
            self.message = sanitize_text(f"Error: {detail}")

    def _adjust_input(self, delta):
        current = self.state.get("raw_percent")
        if current is None:
            self.message = (
                self.state.get("raw_error") or "Raw input unavailable"
            )
            return
        new_value = max(0.0, min(100.0, current + delta * 5.0))
        self.message = f"Setting raw input to {fmt_ui_number(new_value)}%..."
        self.draw()
        ok, detail, _result = call_captured(
            lambda: apply_input(new_value)
        )
        if ok:
            if abs(new_value - current) < 1e-6:
                direction = "max" if delta > 0 else "min"
                message = (
                    f"Raw input already at {fmt_ui_number(new_value)}% "
                    f"({direction}, live)"
                )
            else:
                direction = "louder" if new_value > current else "quieter"
                message = (
                    f"Raw input set to {fmt_ui_number(new_value)}% "
                    f"({direction}, live)"
                )
            warnings = extract_warning_lines(detail)
            if warnings:
                message = f"{message} {' '.join(warnings)}"
            self.refresh(message=message)
        else:
            self.message = sanitize_text(f"Error: {detail}")

    def _toggle_source(self):
        default_source = self.state.get("default_source")
        if default_source == FILTER_NODE:
            target = "raw"
        else:
            target = "filtered"
        self.message = f"Setting default source to {target}..."
        self.draw()
        ok, detail, _result = call_captured(
            lambda: apply_source(target)
        )
        if ok:
            effect = "denoised" if target == "filtered" else "unfiltered"
            self.refresh(
                message=f"Default source set to {target} ({effect})"
            )
        else:
            self.message = sanitize_text(f"Error: {detail}")

    def adjust(self, delta):
        if self.selected == 0:
            attenuation = self.state.get("attenuation")
            if attenuation is None:
                self.message = (
                    "Attenuation unavailable (config missing or malformed)"
                )
                return
            base = (
                self.pending_attenuation
                if self.pending_attenuation is not None
                else attenuation
            )
            new_value = max(0.0, min(100.0, base + delta * 5.0))
            if abs(new_value - attenuation) < 1e-9:
                self.pending_attenuation = None
                self.message = (
                    f"Attenuation unchanged at "
                    f"{fmt_ui_number(attenuation)} dB"
                )
            else:
                self.pending_attenuation = new_value
                if new_value > attenuation:
                    effect = "more suppression: cleaner/quieter"
                else:
                    effect = "less suppression: more room noise"
                self.message = sanitize_text(
                    f"Staged {fmt_ui_number(new_value)} dB ({effect}); "
                    "Enter applies"
                )
        elif self.selected == 1:
            self._adjust_gain(delta)
        elif self.selected == 2:
            self._adjust_input(delta)
        elif self.selected == 3:
            self._toggle_source()
        elif self.selected == 4:
            postfilter = self.state.get("postfilter")
            if postfilter is None:
                self.message = (
                    "Post filter unavailable (config missing or malformed)"
                )
                return
            base = (
                self.pending_postfilter
                if self.pending_postfilter is not None
                else postfilter
            )
            new_value = round(
                max(0.0, min(POSTFILTER_MAX, base + delta * 0.01)), 5
            )
            if abs(new_value - postfilter) < 1e-9:
                self.pending_postfilter = None
                self.message = (
                    f"Post filter unchanged at "
                    f"{fmt_ui_number(postfilter)}"
                )
            else:
                self.pending_postfilter = new_value
                if new_value > postfilter:
                    effect = (
                        "more post-filter: residual suppression/cleaner"
                    )
                else:
                    effect = "less post-filter: more residual noise"
                self.message = sanitize_text(
                    f"Staged post filter {fmt_ui_number(new_value)} "
                    f"({effect}); Enter applies"
                )

    def activate(self):
        if self.selected == 0 or self.selected == 4:
            self._apply_filter_settings()
        elif self.selected == 3:
            self._toggle_source()
        elif self.selected == 1:
            self.message = (
                "Output gain is applied live with Left/Right "
                "(← quieter, → louder)"
            )
        elif self.selected == 2:
            self.message = (
                "Raw input is applied live with Left/Right "
                "(← quieter, → louder)"
            )

    def run_test(self, raw):
        label = "raw" if raw else "filtered"
        base_message = f"Recording {TUI_TEST_SECONDS:g}s — speak now"
        self.message = base_message
        self.draw()
        analysis_done = False

        def countdown(phase, remaining):
            seconds_left = max(0, int(math.ceil(remaining)))
            if phase == "lead-in":
                text = f"{base_message} (starting in {seconds_left}s)"
            else:
                text = f"{base_message} ({seconds_left}s left)"
            if text != self.message:
                self.message = text
                self.draw()

        def progress(message):
            if message.startswith("Recording "):
                return
            if message != self.message:
                self.message = message
                self.draw()

        def on_analysis(peak_db, rms_db):
            nonlocal analysis_done
            analysis_done = True
            warnings = test_warnings(peak_db, rms_db, bool(raw))
            self.last_test = (peak_db, rms_db, bool(raw), warnings)
            if warnings:
                self.message = sanitize_text(" ".join(warnings))
            else:
                self.message = sanitize_text(
                    f"Test complete ({label}): "
                    f"Peak {fmt_dbfs(peak_db)} dBFS, "
                    f"RMS {fmt_dbfs(rms_db)} dBFS"
                )
            self.draw()

        def work():
            return run_test_clip(
                TUI_TEST_SECONDS,
                raw,
                False,
                None,
                TUI_TEST_LEAD_IN,
                progress=progress,
                countdown=countdown,
                on_analysis=on_analysis,
                quiet_subprocess=True,
            )

        ok, detail, result = call_captured(work)
        if not ok:
            if analysis_done:
                message = f"Playback failed: {detail}"
                warnings = self.last_test[3] if self.last_test else []
                if warnings:
                    message = f"{message} — {' '.join(warnings)}"
                self.message = sanitize_text(message)
            else:
                self.message = sanitize_text(f"Test failed: {detail}")
            self.draw()
            return
        if not analysis_done:
            peak_db, rms_db = result
            warnings = test_warnings(peak_db, rms_db, bool(raw))
            self.last_test = (peak_db, rms_db, bool(raw), warnings)
        peak_db, rms_db, _raw_flag, warnings = self.last_test
        if warnings:
            self.message = sanitize_text(" ".join(warnings))
        else:
            self.message = sanitize_text(
                f"Test complete ({label}): Peak {fmt_dbfs(peak_db)} dBFS, "
                f"RMS {fmt_dbfs(rms_db)} dBFS"
            )
        self.draw()

    def run(self):
        resize_key = getattr(curses, "KEY_RESIZE", -1)
        enter_keys = {10, 13, getattr(curses, "KEY_ENTER", -1)}
        backtab_key = getattr(curses, "KEY_BTAB", -1)
        while True:
            self.draw()
            try:
                key = self.window.getch()
            except KeyboardInterrupt:
                return
            except curses.error:
                return
            if key == -1:
                # Blocking curses getch() returns -1 on EOF or a hung-up
                # terminal; exit instead of busy-redrawing forever.
                return
            if key == resize_key:
                continue
            if self.help_overlay:
                if key == ord("?"):
                    self.help_overlay = False
                elif key == ord("q"):
                    return
                elif key == curses.KEY_UP:
                    self.help_offset = max(0, self.help_offset - 1)
                elif key == curses.KEY_DOWN:
                    self.help_offset += 1
                elif key in (
                    getattr(curses, "KEY_PPAGE", -1),
                    getattr(curses, "KEY_NPAGE", -1),
                ):
                    try:
                        help_height, _help_width = (
                            self.window.getmaxyx()
                        )
                    except curses.error:
                        help_height = 10
                    step = max(1, help_height - 2)
                    if key == getattr(curses, "KEY_PPAGE", -1):
                        self.help_offset = max(0, self.help_offset - step)
                    else:
                        self.help_offset += step
                continue
            if key == ord("q"):
                return
            if key == ord("?"):
                self.help_overlay = True
                self.help_offset = 0
                continue
            if key == ord("r"):
                self.refresh(message="Refreshed")
                continue
            if key == ord("t"):
                self.run_test(False)
                continue
            if key == ord("T"):
                self.run_test(True)
                continue
            if key == curses.KEY_UP:
                self.selected = (self.selected - 1) % TUI_ROW_COUNT
                continue
            if key == curses.KEY_DOWN:
                self.selected = (self.selected + 1) % TUI_ROW_COUNT
                continue
            if key == ord("\t"):
                self.selected = (self.selected + 1) % TUI_ROW_COUNT
                continue
            if key == backtab_key:
                self.selected = (self.selected - 1) % TUI_ROW_COUNT
                continue
            if key == curses.KEY_LEFT:
                self.adjust(-1)
                continue
            if key == curses.KEY_RIGHT:
                self.adjust(1)
                continue
            if key in enter_keys:
                self.activate()
                continue


def _tui_main(window):
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    try:
        window.keypad(True)
    except curses.error:
        pass
    MicCtlTui(window).run()


def cmd_tui():
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise MicCtlError(
            "tui requires an interactive terminal "
            "(stdin and stdout must be TTYs)"
        )
    try:
        curses.wrapper(_tui_main)
    except curses.error as exc:
        raise MicCtlError(
            f"cannot start tui: {sanitize_text(exc)}"
        ) from exc


def bounded_arg(value, low, high, name):
    try:
        return validate_bounded(value, low, high, name)
    except MicCtlError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def percentage_arg(value):
    return bounded_arg(value, 0.0, 100.0, "value")


def postfilter_arg(value):
    return bounded_arg(value, 0.0, POSTFILTER_MAX, "post-filter beta")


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
        epilog="Run without a command to launch the interactive TUI.",
    )
    subparsers = parser.add_subparsers(dest="command", metavar="COMMAND")
    parser.set_defaults(func=lambda _args: cmd_tui())

    tui_parser = subparsers.add_parser(
        "tui", help="launch the interactive terminal UI"
    )
    tui_parser.set_defaults(func=lambda _args: cmd_tui())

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

    postfilter_parser = subparsers.add_parser(
        "postfilter",
        help=(
            "set DeepFilterNet Post Filter Beta (0-0.05) and restart "
            "PipeWire"
        ),
    )
    postfilter_parser.add_argument(
        "beta",
        type=postfilter_arg,
        metavar="0-0.05",
        help=(
            "Post Filter Beta; 0 disables, higher = more residual noise "
            "suppression"
        ),
    )
    postfilter_parser.set_defaults(
        func=lambda args: apply_postfilter(args.beta)
    )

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
        help=(
            "reset attenuation to 40 dB, Post Filter Beta to 0, "
            "and output gain to 0 dB"
        ),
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
