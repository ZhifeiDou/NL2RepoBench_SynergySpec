#!/usr/bin/env python3
"""Stage an opencode config for smoke tests without printing secrets."""

from __future__ import annotations

import argparse
import copy
import json
import os
from pathlib import Path
import re
import sys
from typing import Any


DEFAULT_AGENT = "build"
DEFAULT_MODEL = "tensorblock/tensorblock/kimi-k2.5"
DEFAULT_FALLBACK_MODEL = "tensorblock/tensorblock/claude-opus-4-6"
GITIGNORE_CONTENT = "*\n!.gitignore\n!opencode.json\n"
ENV_REF_RE = re.compile(r"^\{env:([A-Za-z_][A-Za-z0-9_]*)\}$")
ENV_NAME_RE = re.compile(r"[^A-Za-z0-9]+")


class StageConfigError(Exception):
    """Raised for user-facing staging errors that must not include secrets."""


def default_source() -> Path:
    return Path.home() / ".config" / "opencode" / "opencode.json"


def default_dest() -> Path:
    if os.name == "nt":
        return Path(r"D:\ss_smoke\_opencode_config")
    return Path("/mnt/d/ss_smoke/_opencode_config")


def clean_path(path: Path) -> Path:
    return path.expanduser()


def env_file_for_dest(dest: Path) -> Path:
    return dest.parent / "_opencode_secrets" / "opencode.env"


def provider_env_name(provider: str) -> str:
    normalized = ENV_NAME_RE.sub("_", provider.upper()).strip("_")
    if not normalized:
        raise StageConfigError("provider name cannot produce a Docker env var")
    return f"OPENCODE_{normalized}_API_KEY"


def require_json_object(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise StageConfigError(f"source config not found: {path}") from exc
    except OSError as exc:
        raise StageConfigError(f"could not read source config: {path}: {exc}") from exc

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise StageConfigError(
            f"source config is not valid JSON: {path}: line {exc.lineno}, column {exc.colno}"
        ) from exc

    if not isinstance(data, dict):
        raise StageConfigError("source config must be a JSON object")
    return data


def string_value(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def resolve_api_key(provider: str, value: Any) -> str:
    if not isinstance(value, str):
        raise StageConfigError(f"provider {provider!r} options.apiKey must be a string")
    if not value:
        raise StageConfigError(f"provider {provider!r} options.apiKey is empty")
    if "\n" in value or "\r" in value or "\x00" in value:
        raise StageConfigError(
            f"provider {provider!r} options.apiKey cannot be written to a Docker env-file"
        )

    env_ref = ENV_REF_RE.match(value)
    if not env_ref:
        return value

    source_env_name = env_ref.group(1)
    resolved = os.environ.get(source_env_name)
    if not resolved:
        raise StageConfigError(
            f"provider {provider!r} references missing environment variable {source_env_name!r}"
        )
    if "\n" in resolved or "\r" in resolved or "\x00" in resolved:
        raise StageConfigError(
            f"provider {provider!r} environment variable cannot be written to a Docker env-file"
        )
    return resolved


def redact_provider_api_keys(config: dict[str, Any]) -> tuple[dict[str, str], list[str]]:
    provider_config = config.get("provider")
    if not isinstance(provider_config, dict):
        return {}, []

    secrets: dict[str, str] = {}
    staged_providers: list[str] = []
    env_to_provider: dict[str, str] = {}

    for raw_provider, provider_entry in provider_config.items():
        provider = str(raw_provider)
        if not isinstance(provider_entry, dict):
            continue
        options = provider_entry.get("options")
        if not isinstance(options, dict) or "apiKey" not in options:
            continue

        env_name = provider_env_name(provider)
        if env_name in env_to_provider:
            raise StageConfigError(
                f"providers {env_to_provider[env_name]!r} and {provider!r} map to the same env var"
            )
        env_to_provider[env_name] = provider

        secrets[env_name] = resolve_api_key(provider, options["apiKey"])
        options["apiKey"] = f"{{env:{env_name}}}"
        staged_providers.append(provider)

    return secrets, staged_providers


def prepare_config(
    source_config: dict[str, Any], model: str | None, fallback_model: str | None
) -> tuple[dict[str, Any], dict[str, str], list[str], str, str]:
    staged_config = copy.deepcopy(source_config)
    original_model = string_value(source_config.get("model"))
    original_small_model = string_value(source_config.get("small_model"))

    pinned_model = model or original_model or original_small_model
    if not pinned_model:
        raise StageConfigError("no model to pin; pass --model or add top-level model to source")

    recorded_fallback = fallback_model or original_model or original_small_model or pinned_model
    staged_config["model"] = pinned_model
    staged_config["small_model"] = pinned_model
    staged_config["default_agent"] = DEFAULT_AGENT

    secrets, staged_providers = redact_provider_api_keys(staged_config)
    return staged_config, secrets, staged_providers, pinned_model, recorded_fallback


def ensure_not_overwriting_source(source: Path, dest: Path) -> None:
    try:
        source_resolved = source.resolve(strict=False)
        staged_resolved = (dest / "opencode.json").resolve(strict=False)
    except OSError:
        return
    if source_resolved == staged_resolved:
        raise StageConfigError("destination opencode.json would overwrite the source config")


def write_staged_files(dest: Path, env_file: Path, config: dict[str, Any], secrets: dict[str, str]) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    env_file.parent.mkdir(parents=True, exist_ok=True)

    (dest / "opencode.json").write_text(
        json.dumps(config, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (dest / ".gitignore").write_text(GITIGNORE_CONTENT, encoding="utf-8")
    env_file.write_text("".join(f"{name}={value}\n" for name, value in secrets.items()), encoding="utf-8")

    if os.name != "nt":
        try:
            env_file.chmod(0o600)
        except OSError:
            pass


def format_provider_summary(providers: list[str]) -> str:
    return ", ".join(providers) if providers else "none"


def print_summary(
    *,
    dry_run: bool,
    source: Path,
    dest: Path,
    env_file: Path,
    providers: list[str],
    pinned_model: str,
    fallback_model: str,
) -> None:
    verb = "Would stage" if dry_run else "Staged"
    print(f"{verb} opencode smoke config")
    print(f"source: {source}")
    print(f"dest: {dest}")
    print(f"env-file: {env_file}")
    print(f"providers with staged apiKey: {format_provider_summary(providers)}")
    print(f"model: {pinned_model}")
    print(f"small_model: {pinned_model}")
    print(f"default_agent: {DEFAULT_AGENT}")
    print(f"fallback_model: {fallback_model}")
    if dry_run:
        print("dry-run: no files written")


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Stage a redacted opencode config and Docker env-file for smoke tests."
    )
    parser.add_argument(
        "--source",
        type=Path,
        default=default_source(),
        help="source opencode.json path",
    )
    parser.add_argument(
        "--dest",
        type=Path,
        default=default_dest(),
        help="destination staged config directory",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        help="Docker --env-file path; defaults to sibling _opencode_secrets/opencode.env",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"model to pin as top-level model and small_model; default: {DEFAULT_MODEL}",
    )
    parser.add_argument(
        "--fallback-model",
        default=DEFAULT_FALLBACK_MODEL,
        help=f"fallback model to report for the smoke run; default: {DEFAULT_FALLBACK_MODEL}",
    )
    parser.add_argument("--dry-run", action="store_true", help="show paths and redactions without writing")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    source = clean_path(args.source)
    dest = clean_path(args.dest)
    env_file = clean_path(args.env_file) if args.env_file else clean_path(env_file_for_dest(dest))

    try:
        ensure_not_overwriting_source(source, dest)
        source_config = require_json_object(source)
        staged_config, secrets, providers, pinned_model, fallback_model = prepare_config(
            source_config,
            args.model,
            args.fallback_model,
        )
        if not args.dry_run:
            write_staged_files(dest, env_file, staged_config, secrets)
        print_summary(
            dry_run=args.dry_run,
            source=source,
            dest=dest,
            env_file=env_file,
            providers=providers,
            pinned_model=pinned_model,
            fallback_model=fallback_model,
        )
    except StageConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
