#!/usr/bin/env python3
"""Install a self-contained release and register one harness. No model requests."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import shlex
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
import uuid

ROOT = Path(__file__).resolve().parents[1]
PACKAGE_VERSION = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))["version"]
POLICY = json.loads((ROOT / "config/defaults.json").read_text(encoding="utf-8"))
CONFIG_SCHEMA = 1
OWNER = "contextpruner-installer-v1"
MARKER = ".contextpruner-owner.json"
PAYLOAD = (
    "runtime",
    "opencode",
    "pi",
    "claude",
    "codex",
    "config",
    "package.json",
    "package-lock.json",
    "requirements.txt",
)


def run(args, **kwargs):
    return subprocess.run([str(x) for x in args], check=True, text=True, encoding="utf-8", **kwargs)


def check_cli(executable):
    # Report availability, not a release allowlist. Runtime adapters validate
    # the APIs and data shapes they actually use before changing native output.
    if not run([executable, "--version"], capture_output=True).stdout.strip():
        raise ValueError("Harness CLI returned no version information: " + executable)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix="." + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def owned_prefix(prefix, create=False):
    marker = prefix / MARKER
    if prefix.is_symlink():
        raise ValueError("Installation prefix must not be a symlink")
    if marker.is_file() and not marker.is_symlink():
        value = read_json(marker)
        if value.get("owner") == OWNER and value.get("prefix") == str(prefix):
            return
    if not create or (prefix.exists() and any(prefix.iterdir())):
        raise ValueError("Refusing an unowned or nonempty installation prefix: " + str(prefix))
    prefix.mkdir(parents=True, exist_ok=True, mode=0o700)
    write_json(marker, {"owner": OWNER, "prefix": str(prefix)})


class OpenCode:
    """Only host discovery/registration is harness-specific."""

    @staticmethod
    def config_dir(args, check_host):
        if check_host:
            check_cli(args.opencode)
        if args.config_dir:
            return Path(args.config_dir).expanduser().resolve()
        text = run([args.opencode, "debug", "paths"], capture_output=True).stdout
        for line in text.splitlines():
            parts = line.split(None, 1)
            if len(parts) == 2 and parts[0] == "config":
                return Path(parts[1]).expanduser().resolve()
        raise ValueError("Cannot discover OpenCode config directory; use --config-dir")

    @staticmethod
    def registration(config_dir):
        return config_dir / "plugins" / "contextpruner"

    @staticmethod
    def check_registration(link, prefix):
        if not os.path.lexists(link):
            return None
        if not link.is_symlink():
            raise ValueError("Refusing to overwrite an unowned plugin: " + str(link))
        target = link.resolve()
        try:
            target.relative_to(prefix / "registrations")
            marker = read_json(target / MARKER)
        except (ValueError, OSError):
            raise ValueError("Plugin link is not owned by this installation: " + str(link))
        if marker != {"owner": OWNER, "prefix": str(prefix), "registration": str(link)}:
            raise ValueError("Plugin ownership marker does not match")
        return target

    @staticmethod
    def registration_files(prefix, release):
        return {
            "package.json": json.dumps(
                {
                    "name": "contextpruner-opencode",
                    "private": True,
                    "type": "module",
                    "exports": {"./server": "./server.mjs", "./tui": "./tui.mjs"},
                }
            ),
            "server.mjs": "import {createPlugin} from "
            + json.dumps((release / "opencode/plugin.mjs").as_uri())
            + ";\n"
            "export default createPlugin(" + json.dumps(str(prefix / "config.json")) + ");\n",
            "tui.mjs": "export {default} from "
            + json.dumps((release / "opencode/tui.mjs").as_uri())
            + ";\n",
        }

    @classmethod
    def register(cls, link, prefix, release):
        current = cls.check_registration(link, prefix)
        files = cls.registration_files(prefix, release)
        if current and all(
            (current / name).is_file() and (current / name).read_bytes() == content.encode("utf-8")
            for name, content in files.items()
        ):
            return
        target = prefix / "registrations" / uuid.uuid4().hex
        temporary = link.parent / (".contextpruner-" + uuid.uuid4().hex)
        target.mkdir(parents=True, mode=0o700)
        try:
            for name, content in files.items():
                (target / name).parent.mkdir(parents=True, exist_ok=True)
                (target / name).write_text(content, encoding="utf-8")
            write_json(
                target / MARKER, {"owner": OWNER, "prefix": str(prefix), "registration": str(link)}
            )
            link.parent.mkdir(parents=True, exist_ok=True)
            temporary.symlink_to(target, target_is_directory=True)
            os.replace(temporary, link)
        except BaseException:
            # Only this attempt's unpublished registration is safe to reclaim.
            shutil.rmtree(target)
            raise
        finally:
            if temporary.is_symlink():
                temporary.unlink()

    @staticmethod
    def unregister(link, prefix, old_target):
        link.unlink()
        shutil.rmtree(old_target)


class Pi(OpenCode):
    @staticmethod
    def config_dir(args, check_host):
        if check_host:
            check_cli(args.pi)
        return (
            Path(args.config_dir or os.environ.get("PI_CODING_AGENT_DIR", "~/.pi/agent"))
            .expanduser()
            .resolve()
        )

    @staticmethod
    def registration(config_dir):
        return config_dir / "extensions" / "contextpruner"

    @staticmethod
    def registration_files(prefix, release):
        return {
            "package.json": json.dumps(
                {
                    "name": "contextpruner-pi",
                    "private": True,
                    "type": "module",
                    "pi": {"extensions": ["./index.js"]},
                }
            ),
            "index.js": "import {createPiExtension} from "
            + json.dumps((release / "pi/extension.mjs").as_uri())
            + ";\n"
            "export default createPiExtension(" + json.dumps(str(prefix / "config.json")) + ");\n",
        }


class Claude(OpenCode):
    @staticmethod
    def config_dir(args, check_host):
        if check_host:
            check_cli(args.claude)
        return (
            Path(args.config_dir or os.environ.get("CLAUDE_CONFIG_DIR", "~/.claude"))
            .expanduser()
            .resolve()
        )

    @staticmethod
    def registration(config_dir):
        return config_dir / "skills" / "contextpruner"

    @staticmethod
    def registration_files(prefix, release):
        options = {
            "node": read_json(prefix / "config.json")["node"],
            "bridge": str(release / "claude/bridge.mjs"),
            "configPath": str(prefix / "config.json"),
            "rpcTimeoutMs": bridge_timeout(read_json(prefix / "config.json")),
        }
        return {
            ".claude-plugin/plugin.json": json.dumps(
                {
                    "name": "contextpruner",
                    "version": PACKAGE_VERSION,
                    "description": "Prune existing Read and Bash results; session default OFF",
                    "author": {"name": "ContextPruner"},
                }
            ),
            "hooks/hooks.json": json.dumps({"modules": ["./register.mjs"]}),
            "hooks/register.mjs": (release / "claude/mod.mjs").read_text(encoding="utf-8"),
            "hooks/installation.mjs": "export const installation=" + json.dumps(options) + ";\n",
            "README.md": "# ContextPruner for Claude Code\n\n"
            "This mod prunes source text in existing Read and Bash results. It registers no model tools. "
            "Every session starts with pruning off. Use /prune on, /prune off, or /prune status. "
            "Task and purpose come from the native conversation. Missing purpose, errors, and unsupported outputs are preserved. "
            "Configuration and dependencies are managed by the ContextPruner installer.\n",
        }


class Codex(OpenCode):
    @staticmethod
    def config_dir(args, check_host):
        if check_host:
            check_cli(args.codex)
        return (
            Path(args.config_dir or os.environ.get("CODEX_HOME", "~/.codex")).expanduser().resolve()
        )

    @staticmethod
    def registration(config_dir):
        return config_dir / "hooks.json"

    @staticmethod
    def check_registration(link, prefix):
        if link.is_symlink():
            raise ValueError("Refusing a symlinked Codex hooks.json")
        data = read_json(link) if link.exists() else {"hooks": {}}
        if not isinstance(data, dict) or not isinstance(data.get("hooks", {}), dict):
            raise ValueError("Invalid Codex hooks.json")
        marker = prefix / "codex-registration.json"
        saved = read_json(marker) if marker.exists() else None
        if saved and (saved.get("owner") != OWNER or saved.get("registration") != str(link)):
            raise ValueError("Codex registration ownership mismatch")
        owned = saved["groups"] if saved else {}
        for event, groups in data.get("hooks", {}).items():
            if not isinstance(groups, list):
                raise ValueError("Invalid Codex hook groups")
            for group in groups:
                if any("/codex/hook.mjs" in h.get("command", "") for h in group.get("hooks", [])):
                    if group != owned.get(event):
                        raise ValueError(
                            "Another or modified ContextPruner Codex registration exists"
                        )
        return marker if saved else None

    @classmethod
    def register(cls, link, prefix, release):
        cls.check_registration(link, prefix)
        original = link.read_bytes() if link.exists() else None
        data = read_json(link) if original is not None else {"hooks": {}}
        marker = prefix / "codex-registration.json"
        saved = read_json(marker) if marker.exists() else {"groups": {}}
        command = shlex.join(
            [
                read_json(prefix / "config.json")["node"],
                str(release / "codex/hook.mjs"),
                str(prefix),
            ]
        )
        groups = {}
        for event in [
            "SessionStart",
            "SessionEnd",
            "UserPromptSubmit",
            "PreToolUse",
            "PostToolUse",
            "Interrupt",
            "Stop",
        ]:
            group = {
                "hooks": [
                    {
                        "type": "command",
                        "command": command,
                        "timeout": (
                            3
                            if event in ("SessionEnd", "Interrupt")
                            else (bridge_timeout(read_json(prefix / "config.json")) + 999) // 1000
                        ),
                    }
                ]
            }
            if event in ("PreToolUse", "PostToolUse"):
                group["matcher"] = "^Bash$"
            groups[event] = group
            existing = data.setdefault("hooks", {}).setdefault(event, [])
            old = saved["groups"].get(event)
            existing[:] = [g for g in existing if g != old]
            existing.append(group)
        try:
            write_json(link, data)
            write_json(marker, {"owner": OWNER, "registration": str(link), "groups": groups})
        except BaseException:
            if original is None:
                link.unlink(missing_ok=True)
            else:
                link.write_bytes(original)
            raise

    @classmethod
    def unregister(cls, link, prefix, old_target):
        cls.check_registration(link, prefix)
        saved = read_json(old_target)
        if link.exists():
            data = read_json(link)
            hooks = data.get("hooks", {})
            for event, group in saved["groups"].items():
                if event not in hooks:
                    continue
                hooks[event] = [g for g in hooks[event] if g != group]
                if not hooks[event]:
                    del hooks[event]
            write_json(link, data)
        old_target.unlink()


HARNESSES = {"opencode": OpenCode, "pi": Pi, "claude": Claude, "codex": Codex}


def endpoint(url):
    parts = urlsplit(url)
    if (
        parts.scheme not in ("https", "http")
        or not parts.netloc
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
    ):
        raise ValueError(
            "Model base URL must be HTTP(S), without embedded credentials, query or fragment"
        )
    return url.rstrip("/")


def tokenizer_source():
    return read_json(ROOT / "config/tokenizer-source.json")


def tokenizer_url(url):
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or not parts.netloc
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
    ):
        raise ValueError(
            "Tokenizer download URL must be HTTPS, without credentials, query or fragment"
        )
    return url


def verified_tokenizer(path, source):
    return (
        path.is_file()
        and path.stat().st_size == source["bytes"]
        and hashlib.sha256(path.read_bytes()).hexdigest() == source["sha256"]
    )


def fetch_tokenizer(cache_dir, url=None):
    """Fetch the pinned resource atomically; a cache hit still verifies its hash."""
    source = tokenizer_source()
    url = tokenizer_url(url or source["url"])
    target = cache_dir / ("tokenizer-" + source["sha256"] + ".json")
    if verified_tokenizer(target, source):
        return target
    cache_dir.mkdir(parents=True, exist_ok=True)
    for attempt in range(3):
        fd, name = tempfile.mkstemp(prefix=".tokenizer-download-", dir=cache_dir)
        try:
            with os.fdopen(fd, "wb") as output:
                request = Request(url, headers={"User-Agent": "ContextPruner-installer"})
                with urlopen(request, timeout=30) as response:
                    if urlsplit(response.geturl()).scheme != "https":
                        raise ValueError("Tokenizer download redirected to an insecure URL")
                    count, digest = 0, hashlib.sha256()
                    while True:
                        chunk = response.read(min(65536, source["bytes"] + 1 - count))
                        if not chunk:
                            break
                        count += len(chunk)
                        if count > source["bytes"]:
                            raise ValueError("Tokenizer download exceeds the pinned file size")
                        digest.update(chunk)
                        output.write(chunk)
                if count != source["bytes"] or digest.hexdigest() != source["sha256"]:
                    raise ValueError(
                        "Tokenizer download size or SHA-256 does not match the pinned resource"
                    )
            os.replace(name, target)
            return target
        except OSError as error:
            if attempt == 2:
                raise ValueError(
                    "Cannot download the default tokenizer. Retry with network access, "
                    "set --tokenizer-url to an HTTPS mirror, or use --tokenizer /path/to/tokenizer.json"
                ) from error
        finally:
            Path(name).unlink(missing_ok=True)


def resolve_tokenizer(config, prefix):
    path = Path(config["tokenizer"])
    if config.get("tokenizerSource") == "default":
        # Reuse a verified installed copy before consulting the download cache.
        if verified_tokenizer(path, tokenizer_source()):
            return path
        print("Preparing default tokenizer (verified download/cache).")
        return fetch_tokenizer(prefix / "cache/tokenizers", config.get("tokenizerUrl"))
    return path


def source_digest():
    digest = hashlib.sha256()
    for name in PAYLOAD:
        source = ROOT / name
        files = sorted(source.rglob("*")) if source.is_dir() else [source]
        for path in files:
            if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
                digest.update(str(path.relative_to(ROOT)).encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()


def provision(prefix, args):
    node_version = run([args.node, "--version"], capture_output=True).stdout.strip()
    match = re.fullmatch(
        r"v?(\d+)\.(\d+)\.(\d+)(-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?", node_version
    )
    version = tuple(map(int, match.groups()[:3])) if match else ()
    if not match or version < (22, 19, 0) or (version == (22, 19, 0) and match[4]):
        raise ValueError("Node.js >=22.19.0 is required; found " + node_version)
    release = prefix / "releases" / source_digest()
    ready = release / ".ready.json"
    if ready.is_file():
        return release, release / ".venv/bin/python"
    release.mkdir(parents=True, exist_ok=True)
    for name in PAYLOAD:
        src, dst = ROOT / name, release / name
        if src.is_dir():
            shutil.copytree(
                src, dst, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__", "*.pyc")
            )
        else:
            shutil.copy2(src, dst)
    run(["npm", "ci", "--omit=dev", "--ignore-scripts", "--no-audit", "--no-fund"], cwd=release)
    venv = release / ".venv"
    uv = shutil.which("uv")
    if uv:
        run([uv, "venv", "--clear", "--python", args.python or "3.12", venv])
    else:
        python = args.python or sys.executable
        run(
            [
                python,
                "-c",
                "import sys; assert (3,10) <= sys.version_info[:2] < (3,13), 'Use Python 3.10–3.12 or install uv'",
            ]
        )
        run([python, "-m", "venv", "--clear", venv])
    python = venv / "bin/python"
    run(
        [
            python,
            "-c",
            "import sys; assert (3,10) <= sys.version_info[:2] < (3,13), 'Parser runtime requires Python 3.10–3.12'",
        ]
    )
    if uv:
        run([uv, "pip", "install", "--python", python, "-r", release / "requirements.txt"])
    else:
        run([python, "-m", "pip", "install", "-r", release / "requirements.txt"])
    run(
        [
            python,
            "-c",
            'import networkx, tokenizers; from tree_sitter_languages import get_parser; get_parser("python"); get_parser("c"); get_parser("cpp")',
        ]
    )
    run(
        [
            args.node,
            "--input-type=module",
            "-e",
            "await import('./runtime/configuration.mjs'); await import('./runtime/host-pruning.mjs'); await import('sh-syntax')",
        ],
        cwd=release,
    )
    write_json(ready, {"packageVersion": PACKAGE_VERSION})
    return release, python


def validate_resources(name, supplied):
    if (
        not isinstance(supplied, dict)
        or set(supplied) - set(POLICY[name])
        or any(
            type(value) is not int
            or not 1 <= value <= (3600000 if key.endswith("Ms") else 2147483647)
            for key, value in supplied.items()
        )
    ):
        raise ValueError("Invalid " + name + " resource budget")


def bridge_timeout(config):
    return (
        config.get("timeouts", {}).get("pruningMs", POLICY["timeouts"]["pruningMs"])
        + config.get("mapping", {}).get("timeoutMs", POLICY["mapping"]["timeoutMs"])
        + 10000
    )


def load_install_file(args):
    path = Path(args.config).expanduser() if args.config else ROOT / "contextpruner.local.json"
    if not args.config and not path.exists():
        return {}
    path = path.resolve(strict=True)
    value = read_json(path)
    fields = {
        "harness": "harness",
        "opencode": "opencode",
        "pi": "pi",
        "claude": "claude",
        "codex": "codex",
        "configDir": "config_dir",
        "prefix": "prefix",
        "python": "python",
        "node": "node",
        "tokenizer": "tokenizer",
        "tokenizerUrl": "tokenizer_url",
    }
    if not isinstance(value, dict) or set(value) - set(fields) - {
        "selector",
        "gate",
        "timeouts",
        "mapping",
    }:
        raise ValueError(
            "Unknown installation configuration fields; see contextpruner.example.json"
        )
    for field, dest in fields.items():
        if field not in value:
            continue
        text = value[field]
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Expected a nonempty string for " + field)
        if (
            field in ("prefix", "configDir")
            or (field == "tokenizer" and text != "default")
            or (field in ("python", "node", "opencode", "pi", "claude", "codex") and "/" in text)
        ):
            candidate = Path(text).expanduser()
            text = str(
                candidate
                if candidate.is_absolute()
                else Path(os.path.abspath(path.parent / candidate))
            )
            value[field] = text
        if getattr(args, dest) is None:
            setattr(args, dest, text)
    for name in ("selector", "gate"):
        connection = value.get(name, {})
        if name == "gate" and connection is None:
            continue
        if not isinstance(connection, dict) or set(connection) - {
            "baseUrl",
            "modelId",
            "apiKey",
            "apiKeyEnv",
        }:
            raise ValueError("Invalid " + name + " configuration fields")
        if any(not isinstance(v, str) or not v.strip() for v in connection.values()):
            raise ValueError("Expected nonempty strings in " + name + " configuration")
    return value


def configuration(args, previous, file_config):
    retained = {
        "harness",
        "enabled",
        "selector",
        "gate",
        "tokenizer",
        "tokenizerSource",
        "tokenizerUrl",
        "node",
        "timeouts",
        "mapping",
    }
    config = {key: value for key, value in (previous or {}).items() if key in retained}
    if previous and previous.get("harness", "opencode") != args.harness:
        raise ValueError("This prefix belongs to another harness; use a separate --prefix")
    config.update(schemaVersion=CONFIG_SCHEMA, activation="session-command", harness=args.harness)
    node = shutil.which(os.path.expanduser(args.node or config.get("node") or "node"))
    if node is None:
        raise ValueError("Node executable not found; provide --node /path/to/node")
    # Preserve shim names and stable symlinks; realpath can change argv[0].
    config["node"] = os.path.abspath(node)
    for name in ("timeouts", "mapping"):
        previous = config.get(name, {})
        supplied = file_config.get(name, {})
        validate_resources(name, previous)
        validate_resources(name, supplied)
        if previous or supplied:
            config[name] = {**previous, **supplied}
    if args.tokenizer:
        config["tokenizer"] = (
            "default"
            if args.tokenizer == "default"
            else str(Path(args.tokenizer).expanduser().resolve(strict=True))
        )
        config["tokenizerSource"] = "default" if args.tokenizer == "default" else "custom"
    elif not config.get("tokenizer"):
        config.update(tokenizer="default", tokenizerSource="default")
    if config.get("tokenizerSource") != "default" and not Path(config["tokenizer"]).is_file():
        raise ValueError(
            "Tokenizer file is missing; provide --tokenizer /path/to/tokenizer.json or --tokenizer default"
        )
    if args.tokenizer_url:
        config["tokenizerUrl"] = tokenizer_url(args.tokenizer_url)
    elif config.get("tokenizerUrl"):
        tokenizer_url(config["tokenizerUrl"])

    def connection(name, overrides):
        supplied = file_config.get(name, {})
        value = (
            {}
            if supplied is None or (name == "gate" and args.reset_gate)
            else dict(config.get(name, {}))
        )
        # Apply file and CLI separately so each explicit auth choice replaces the
        # previous layer, while unspecified connection fields remain unchanged.
        for layer in (supplied or {}, {k: v for k, v in overrides if v is not None}):
            if "apiKeyEnv" in layer and "apiKey" not in layer:
                value.pop("apiKey", None)
            if "apiKey" in layer and "apiKeyEnv" not in layer:
                value.pop("apiKeyEnv", None)
            value.update(layer)
        if value.get("baseUrl"):
            value["baseUrl"] = endpoint(value["baseUrl"])
        return value

    config["selector"] = connection(
        "selector",
        [
            ("baseUrl", args.selector_base_url),
            ("modelId", args.selector_model),
            ("apiKey", args.api_key),
            ("apiKeyEnv", args.api_key_env),
        ],
    )
    if not config["selector"].get("baseUrl") or not config["selector"].get("modelId"):
        raise ValueError("First install requires --selector-base-url and --selector-model")
    if "apiKey" not in config["selector"]:
        config["selector"].setdefault("apiKeyEnv", "CONTEXTPRUNER_API_KEY")
    config["gate"] = connection(
        "gate",
        [
            ("baseUrl", args.gate_base_url),
            ("modelId", args.gate_model),
            ("apiKey", args.gate_api_key),
            ("apiKeyEnv", args.gate_api_key_env),
        ],
    )
    for name in ("selector", "gate"):
        variable = config[name].get("apiKeyEnv")
        if variable and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", variable):
            raise ValueError(name + ".apiKeyEnv must be an environment variable NAME")
    return config


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["install", "uninstall"])
    parser.add_argument(
        "--config",
        help="JSON installation config; defaults to checkout/contextpruner.local.json when present",
    )
    parser.add_argument("--harness", choices=HARNESSES)
    parser.add_argument("--opencode", help="OpenCode executable path")
    parser.add_argument("--pi", help="Pi executable path")
    parser.add_argument("--codex", help="Codex CLI executable path")
    parser.add_argument("--claude", help="Claude Code executable path")
    parser.add_argument(
        "--config-dir",
        help="Explicit harness configuration directory (Pi agent directory for --harness pi)",
    )
    parser.add_argument("--prefix")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect only; no dependency installation or registration",
    )
    parser.add_argument("--node", help="Node executable or shim; symbolic links are preserved")
    parser.add_argument(
        "--reset-gate",
        action="store_true",
        help="Clear saved Gate overrides before applying new settings",
    )
    parser.add_argument("--python", help="Python 3.10–3.12 executable; uv defaults to managed 3.12")
    parser.add_argument(
        "--tokenizer",
        help='Custom tokenizer.json file, or "default" to restore the verified download',
    )
    parser.add_argument(
        "--tokenizer-url",
        help="HTTPS mirror for the default tokenizer; pinned size and SHA-256 still required",
    )
    parser.add_argument("--selector-base-url")
    parser.add_argument("--selector-model")
    parser.add_argument(
        "--api-key", help="Selector key saved in the private installed configuration"
    )
    parser.add_argument("--api-key-env", help="Environment variable NAME, never the key itself")
    parser.add_argument("--gate-base-url")
    parser.add_argument("--gate-model")
    parser.add_argument("--gate-api-key")
    parser.add_argument("--gate-api-key-env")
    args = parser.parse_args(argv)
    file_config = load_install_file(args)
    args.harness = args.harness or "opencode"
    if args.harness not in HARNESSES:
        raise ValueError("Unsupported harness in configuration")
    args.opencode = args.opencode or "opencode"
    args.pi = args.pi or "pi"
    args.claude = args.claude or "claude"
    args.codex = args.codex or "codex"
    data_dir = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share")))
    args.prefix = args.prefix or str(
        data_dir
        / ("contextpruner" if args.harness == "opencode" else "contextpruner-" + args.harness)
    )
    prefix = Path(os.path.abspath(os.path.expanduser(args.prefix)))
    harness = HARNESSES[args.harness]
    config_dir = harness.config_dir(args, args.action == "install")
    link = harness.registration(config_dir)
    old_target = harness.check_registration(link, prefix)
    if args.action == "uninstall":
        if old_target:
            owned_prefix(prefix)
            if not args.dry_run:
                harness.unregister(link, prefix, old_target)
            print(("Would remove: " if args.dry_run else "Removed: ") + str(link))
        else:
            print("Already uninstalled: " + str(link))
        print("Retained configuration, dependencies and audit data: " + str(prefix))
        return
    if prefix.exists() and any(prefix.iterdir()):
        owned_prefix(prefix)
    config_path = prefix / "config.json"
    config = configuration(
        args, read_json(config_path) if config_path.is_file() else None, file_config
    )
    if args.dry_run:
        print(
            "Would provision ContextPruner "
            + PACKAGE_VERSION
            + " at "
            + str(prefix)
            + " and register "
            + str(link)
        )
        if config.get("tokenizerSource") == "default":
            print(
                "Would reuse or download the pinned default tokenizer; no network download in dry-run."
            )
        return
    owned_prefix(prefix, create=True)
    # Serialize install/update for this prefix without touching another installation.
    import fcntl

    with (prefix / ".install.lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        harness.check_registration(link, prefix)
        config = configuration(
            args, read_json(config_path) if config_path.is_file() else None, file_config
        )
        args.node = config["node"]
        source_tokenizer = resolve_tokenizer(config, prefix)
        release, python = provision(prefix, args)
        run(
            [
                python,
                "-c",
                "from tokenizers import Tokenizer; import sys; Tokenizer.from_file(sys.argv[1])",
                source_tokenizer,
            ]
        )
        tokenizer = release / (
            "tokenizer-" + hashlib.sha256(source_tokenizer.read_bytes()).hexdigest() + ".json"
        )
        if tokenizer != source_tokenizer:
            shutil.copy2(source_tokenizer, tokenizer)
        config.update(python=str(python), tokenizer=str(tokenizer), auditRoot=str(prefix / "audit"))
        previous = config_path.read_bytes() if config_path.exists() else None
        try:
            write_json(config_path, config)
            harness.register(link, prefix, release)
        except BaseException:
            if previous is None:
                config_path.unlink(missing_ok=True)
            else:
                config_path.write_bytes(previous)
            raise
    print("Installed ContextPruner " + PACKAGE_VERSION + ": " + str(link))
    print("Configuration: " + str(config_path))
    if args.harness == "codex":
        print(
            "Review and trust ContextPruner hooks in /hooks. Use /prune/on, /prune/off, /prune/status in the CLI."
        )
        print(
            "Restart Codex after installation or removal. No model tools or permissions were changed."
        )
        return
    print(
        "Restart "
        + {"opencode": "OpenCode", "pi": "Pi", "claude": "Claude Code", "codex": "Codex"}[
            args.harness
        ]
        + ". Pruning is OFF by default; use /prune on to enable, /prune off to disable, /prune status to check this session."
    )


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        print("ContextPruner: " + str(error), file=sys.stderr)
        sys.exit(1)
