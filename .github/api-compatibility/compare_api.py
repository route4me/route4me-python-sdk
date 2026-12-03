"""CI-only, offline comparison of the public surface of two installed wheels.

Run snapshot in separate virtual environments, outside the source checkout.
Only imports and signature binding occur: no client or API method is invoked.
Comparison findings are reports, not a compatibility verdict or a merge gate.
"""

import argparse
import email
import hashlib
import importlib
import importlib.metadata
import inspect
import json
import pkgutil
import socket
import sys
import zipfile
from pathlib import Path


EMPTY = inspect.Parameter.empty
POSITIONAL = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
KEYWORD = (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)


def block_network():
    """Fail closed if package import tries to connect to a provider."""
    def denied(*args, **kwargs):
        raise RuntimeError("Network access is disabled during API compatibility snapshots")

    socket.socket.connect = denied
    socket.socket.connect_ex = denied
    socket.socket.sendto = denied
    socket.create_connection = denied
    socket.getaddrinfo = denied


def stable_default(value):
    """Describe defaults without process-specific addresses or invoking code."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return {"type": type(value).__name__, "value": repr(value)}
    if isinstance(value, (tuple, list)):
        return {"type": type(value).__name__, "items": [stable_default(item) for item in value]}
    if isinstance(value, dict):
        pairs = [(stable_default(key), stable_default(item)) for key, item in value.items()]
        return {"type": "dict", "items": sorted(pairs, key=lambda pair: json.dumps(pair[0], sort_keys=True))}
    if isinstance(value, (set, frozenset)):
        return {"type": type(value).__name__, "items": sorted(
            [stable_default(item) for item in value], key=lambda item: json.dumps(item, sort_keys=True)
        )}
    return {"type": f"{type(value).__module__}.{type(value).__qualname__}", "opaque": True}


def signature_record(value, drop_receiver=False):
    """Store parameter kinds/defaults; annotations are deliberately not compared."""
    try:
        signature = inspect.signature(value)
        parameters = list(signature.parameters.values())
        if drop_receiver and parameters and parameters[0].kind in POSITIONAL:
            parameters = parameters[1:]
        return {"parameters": [
            {
                "name": parameter.name,
                "kind": parameter.kind.name,
                "required": parameter.default is EMPTY and parameter.kind not in (
                    inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD
                ),
                "default": None if parameter.default is EMPTY else stable_default(parameter.default),
            }
            for parameter in parameters
        ]}
    except (TypeError, ValueError) as exc:
        return {"signature_error": str(exc)}


def public_names(module):
    """Include explicit exports, package-owned callables and public data exports."""
    explicit = getattr(module, "__all__", None)
    if explicit is not None:
        return sorted(set(explicit))
    names = []
    for name, value in vars(module).items():
        if name.startswith("_") or inspect.ismodule(value):
            continue
        if inspect.isclass(value) or inspect.isroutine(value):
            origin = getattr(value, "__module__", "") or ""
            if origin != "route4me" and not origin.startswith("route4me."):
                continue
        names.append(name)
    return sorted(names)


def callable_record(value, kind, drop_receiver=False):
    return {
        "kind": kind,
        "identity": f"{getattr(value, '__module__', '')}.{getattr(value, '__qualname__', '')}",
        **signature_record(value, drop_receiver),
    }


def collect_class(symbol, value, symbols):
    """Include inherited public methods without constructing a client."""
    symbols[symbol] = callable_record(value, "class")
    for name in sorted(dir(value)):
        if name.startswith("_"):
            continue
        path = f"{symbol}.{name}"
        member = inspect.getattr_static(value, name)
        if isinstance(member, staticmethod):
            symbols[path] = callable_record(member.__func__, "staticmethod")
        elif isinstance(member, classmethod):
            symbols[path] = callable_record(member.__func__, "classmethod", drop_receiver=True)
        elif f"{type(member).__module__}.{type(member).__qualname__}" == "route4me._fields.ValidatedField":
            # This SDK descriptor returns a setter closure without reading or
            # mutating the instance. Bind only; never invoke the returned setter.
            bound = member.__get__(object(), value)
            symbols[path] = callable_record(bound, "method")
        elif inspect.isfunction(member) or inspect.ismethoddescriptor(member):
            symbols[path] = callable_record(member, "method", drop_receiver=True)
        elif isinstance(member, property):
            symbols[path] = {"kind": "property"}
        else:
            symbols[path] = {"kind": "attribute"}


def collect_modules(module_names, importer=importlib.import_module):
    """Collect import failures instead of silently dropping removed modules."""
    symbols = {}
    errors = {}
    objects = {}
    for module_name in sorted(module_names):
        try:
            module = importer(module_name)
            symbols[module_name] = {"kind": "module"}
            for name in public_names(module):
                path = f"{module_name}.{name}"
                try:
                    value = getattr(module, name)
                    if inspect.isclass(value):
                        collect_class(path, value, symbols)
                        objects.setdefault(id(value), []).append(path)
                    elif inspect.isroutine(value):
                        symbols[path] = callable_record(value, "function")
                        objects.setdefault(id(value), []).append(path)
                    else:
                        symbols[path] = {"kind": "export"}
                except Exception as exc:  # report an inaccessible public export
                    errors[path] = f"{type(exc).__name__}: {exc}"
        except Exception as exc:  # a removed or broken import is a reportable result
            errors[module_name] = f"{type(exc).__name__}: {exc}"
    aliases = sorted(sorted(paths) for paths in objects.values() if len(paths) > 1)
    return {"modules": sorted(module_names), "symbols": symbols, "aliases": aliases, "errors": errors}


def artifact_identity(path):
    with zipfile.ZipFile(path) as wheel:
        metadata_files = [name for name in wheel.namelist() if name.endswith(".dist-info/METADATA")]
        if len(metadata_files) != 1:
            raise ValueError("Expected exactly one wheel METADATA file")
        metadata = email.message_from_bytes(wheel.read(metadata_files[0]))
    if metadata["Name"].lower().replace("_", "-") != "route4me":
        raise ValueError("Expected a route4me wheel")
    return {"filename": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "distribution": metadata["Name"], "version": metadata["Version"]}


def verify_pin(identity, pin):
    for field in ("filename", "distribution", "version", "sha256"):
        if identity[field] != pin[field]:
            raise ValueError(f"Baseline artifact {field} does not match the recorded pin")


def snapshot(artifact, baseline=None, pin=None):
    identity = artifact_identity(artifact)
    if pin is not None:
        verify_pin(identity, pin)
    if importlib.metadata.version("route4me") != identity["version"]:
        raise ValueError("Installed distribution version does not match the wheel")
    block_network()
    if baseline is not None:
        # Keep using baseline module paths even when candidate package import fails.
        module_names = baseline["modules"]
    else:
        package = importlib.import_module("route4me")
        module_names = ["route4me"] + [
            item.name for item in pkgutil.walk_packages(package.__path__, "route4me.")
            if not any(part.startswith("_") for part in item.name.split(".")[1:])
        ]
    # The checkout must never supply the imported candidate or baseline package.
    spec = importlib.util.find_spec("route4me")
    if spec is not None and spec.origin is not None:
        try:
            Path(spec.origin).resolve().relative_to(Path(sys.prefix).resolve())
        except ValueError as exc:
            raise ValueError("Package resolved outside the virtual environment; run outside the checkout") from exc
    result = collect_modules(module_names)
    if baseline is None and result["errors"]:
        raise ValueError(f"Cannot establish baseline: {result['errors']}")
    return {"schema_version": 1, "artifact": identity, **result}


def restore_signature(record):
    parameters = []
    for parameter in record["parameters"]:
        kind = getattr(inspect.Parameter, parameter["kind"])
        default = EMPTY
        if not parameter["required"] and kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            default = None
        parameters.append(inspect.Parameter(parameter["name"], kind, default=default))
    return inspect.Signature(parameters)


def call_shapes(old, new):
    """Generate valid old calls at each positional boundary and keyword boundary.

    Binding accepts/rejects based on positional counts, required names, and
    duplicate/unknown names. Check minimal and full keywords plus each optional
    keyword individually at each positional count; arbitrary value combinations
    do not affect binding. Values are never passed to executable SDK code.
    """
    parameters = list(old.parameters.values())
    positional = [parameter for parameter in parameters if parameter.kind in POSITIONAL]
    varargs = any(parameter.kind == inspect.Parameter.VAR_POSITIONAL for parameter in parameters)
    maximum = len(positional)
    if varargs:
        maximum = max(maximum, sum(parameter.kind in POSITIONAL for parameter in new.parameters.values())) + 1
    seen = set()
    for count in range(maximum + 1):
        supplied = {parameter.name for parameter in positional[:count]}
        remaining = [parameter for parameter in parameters if parameter.kind in KEYWORD and parameter.name not in supplied]
        required = {parameter.name: None for parameter in remaining if parameter.default is EMPTY}
        optional = [parameter.name for parameter in remaining if parameter.default is not EMPTY]
        options = [required, {**required, **dict.fromkeys(optional)}]
        options.extend({**required, name: None} for name in optional)
        if any(parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters):
            extra = "compatibility_extra_keyword"
            while extra in old.parameters or extra in new.parameters:
                extra += "_"
            options += [{**option, extra: None} for option in options]
            for parameter in parameters:
                if parameter.kind == inspect.Parameter.POSITIONAL_ONLY:
                    options.append({**required, parameter.name: None})
            # A newly declared candidate keyword can collide with an old **kwargs
            # call when it receives a positional value in the candidate.
            for name, parameter in new.parameters.items():
                if name not in old.parameters and parameter.kind in KEYWORD:
                    options += [{**required, name: None}]
        for keywords in options:
            marker = (count, tuple(sorted(keywords)))
            if marker in seen:
                continue
            seen.add(marker)
            args = (None,) * count
            try:
                old.bind(*args, **keywords)
            except TypeError:
                continue
            yield args, keywords


def finding(symbol, category, change, detail):
    return {"symbol": symbol, "category": category, "change": change, "detail": detail}


def compare_callable(symbol, old, new):
    findings = []
    if "parameters" not in old or "parameters" not in new:
        error = new.get("signature_error", old.get("signature_error", "signature unavailable"))
        return [finding(symbol, "review", "signature_unavailable", error)]
    old_signature = restore_signature(old)
    new_signature = restore_signature(new)
    for args, keywords in call_shapes(old_signature, new_signature):
        try:
            new_signature.bind(*args, **keywords)
        except TypeError as exc:
            call = f"{len(args)} positional argument(s), keywords {sorted(keywords)}"
            findings.append(finding(symbol, "incompatible", "rejected_call", f"Previously accepted {call}: {exc}"))
            # One exact counterexample per symbol is sufficient and keeps reports readable.
            break
    new_parameters = {parameter["name"]: parameter for parameter in new["parameters"]}
    for parameter in old["parameters"]:
        replacement = new_parameters.get(parameter["name"])
        if parameter["kind"] in ("POSITIONAL_OR_KEYWORD", "KEYWORD_ONLY") and replacement is None:
            findings.append(finding(symbol, "review", "public_keyword_removed_or_renamed",
                                    f"Explicit public keyword {parameter['name']!r} is no longer declared"))
        if replacement is None:
            continue
        if not parameter["required"] and replacement["required"]:
            findings.append(finding(symbol, "incompatible", "optional_became_required",
                                    f"Parameter {parameter['name']!r} was optional and is now required"))
        elif parameter["default"] is not None and replacement["default"] is not None:
            if parameter["default"] != replacement["default"]:
                findings.append(finding(symbol, "default", "default_changed",
                    f"Parameter {parameter['name']!r}: {parameter['default']} -> {replacement['default']}"))
            elif parameter["default"].get("opaque"):
                findings.append(finding(symbol, "review", "opaque_default",
                                        f"Parameter {parameter['name']!r} has an opaque object default"))
    old_positions = [parameter for parameter in old["parameters"] if parameter["kind"] in (
        "POSITIONAL_ONLY", "POSITIONAL_OR_KEYWORD")]
    new_positions = [parameter for parameter in new["parameters"] if parameter["kind"] in (
        "POSITIONAL_ONLY", "POSITIONAL_OR_KEYWORD")]
    for index, (before, after) in enumerate(zip(old_positions, new_positions)):
        if before["name"] != after["name"] and before["kind"] == "POSITIONAL_OR_KEYWORD":
            # Renames are separately reviewable even when **kwargs still accepts
            # the old name, or a changed order still accepts the positional call.
            findings.append(finding(symbol, "review", "positional_parameter_changed",
                                    f"Position {index + 1}: {before['name']!r} -> {after['name']!r}"))
    return findings


def compare(baseline, candidate):
    if baseline.get("schema_version") != 1 or candidate.get("schema_version") != 1:
        raise ValueError("Unsupported snapshot schema")
    findings = []
    for symbol, old in sorted(baseline["symbols"].items()):
        new = candidate["symbols"].get(symbol)
        if new is None:
            error = next((message for path, message in candidate["errors"].items()
                          if symbol == path or symbol.startswith(path + ".")), None)
            findings.append(finding(symbol, "incompatible", "import_failed" if error else "removed_export",
                                    error or "Public symbol is no longer exported"))
        elif old["kind"] != new["kind"]:
            findings.append(finding(symbol, "review", "symbol_kind_changed",
                                    f"{old['kind']} -> {new['kind']}"))
        elif "parameters" in old or "signature_error" in old:
            findings.extend(compare_callable(symbol, old, new))
    candidate_aliases = {path: index for index, paths in enumerate(candidate["aliases"]) for path in paths}
    for paths in baseline["aliases"]:
        existing = [path for path in paths if path in candidate["symbols"]]
        if len(existing) > 1:
            anchor = existing[0]
            for path in existing[1:]:
                if anchor not in candidate_aliases or candidate_aliases.get(path) != candidate_aliases[anchor]:
                    findings.append(finding(path, "review", "alias_rebound",
                                            f"No longer refers to the same object as {anchor}"))
    return {
        "schema_version": 1,
        "mode": "reporting",
        "baseline": baseline["artifact"],
        "candidate": candidate["artifact"],
        "baseline_symbol_count": len(baseline["symbols"]),
        "candidate_symbol_count": len(candidate["symbols"]),
        "findings": findings,
        "limitations": [
            "Signatures do not validate API payloads, return types, or runtime behavior.",
            "Opaque defaults and dynamic/uninspectable signatures require maintainer review.",
            "Public means __all__ exports, package-owned public callables and public data in non-private modules.",
            "Candidate discovery follows the baseline surface; additive symbols are compatible and not enumerated.",
        ],
    }


def markdown(report):
    lines = ["# Released API compatibility report", "", "Reporting mode: findings require maintainer review.", ""]
    for label in ("baseline", "candidate"):
        artifact = report[label]
        lines += [f"- **{label.title()}**: `{artifact['distribution']} {artifact['version']}`, "
                  f"`{artifact['filename']}`, SHA-256 `{artifact['sha256']}`"]
    lines += ["", f"Compared {report['baseline_symbol_count']} baseline symbols.", ""]
    for category, title in (("incompatible", "Rejected calls and missing symbols"),
                            ("default", "Changed defaults"), ("review", "Other changes to review")):
        items = [item for item in report["findings"] if item["category"] == category]
        lines += [f"## {title} ({len(items)})", ""]
        if not items:
            lines += ["None reported.", ""]
        else:
            for item in items[:100]:
                detail = item["detail"].replace("\n", " ").replace("`", "'")
                lines += [f"- `{item['symbol']}` — **{item['change']}**: {detail}"]
            if len(items) > 100:
                lines += [f"- {len(items) - 100} additional findings are in the full JSON artifact."]
            lines += [""]
    lines += ["## Scope and limitations", ""] + [f"- {item}" for item in report["limitations"]]
    return "\n".join(lines) + "\n"


def write_json(path, content):
    path.write_text(json.dumps(content, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    capture = commands.add_parser("snapshot")
    capture.add_argument("--artifact", required=True, type=Path)
    capture.add_argument("--output", required=True, type=Path)
    capture.add_argument("--baseline", type=Path)
    capture.add_argument("--pin", type=Path)
    comparison = commands.add_parser("compare")
    comparison.add_argument("baseline", type=Path)
    comparison.add_argument("candidate", type=Path)
    comparison.add_argument("--output", required=True, type=Path)
    comparison.add_argument("--summary", required=True, type=Path)
    arguments = parser.parse_args()
    if arguments.command == "snapshot":
        baseline = json.loads(arguments.baseline.read_text(encoding="utf-8")) if arguments.baseline else None
        pin = json.loads(arguments.pin.read_text(encoding="utf-8")) if arguments.pin else None
        write_json(arguments.output, snapshot(arguments.artifact, baseline, pin))
    else:
        report = compare(json.loads(arguments.baseline.read_text(encoding="utf-8")),
                         json.loads(arguments.candidate.read_text(encoding="utf-8")))
        write_json(arguments.output, report)
        arguments.summary.write_text(markdown(report), encoding="utf-8")
        print(f"Reporting mode: {len(report['findings'])} finding(s); see {arguments.summary}")


if __name__ == "__main__":
    main()
