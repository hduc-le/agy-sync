"""Direct cross-machine SSH streaming transfer built on portable export/import bundles."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
import threading
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from agy_sync.bundle import BundleError, ImportResult, export_sessions, import_bundle
from agy_sync.models import StoreKind, StorePaths

_SAFE_HOST_RE = re.compile(
    r"^(?:[A-Za-z0-9_][A-Za-z0-9._-]*@)?[A-Za-z0-9][A-Za-z0-9._-]*$"
)


class TransferError(RuntimeError):
    """Raised when a cross-machine SSH transfer fails."""


@dataclass(frozen=True)
class TransferEndpoint:
    """Parsed <host>:<store> endpoint for cross-machine transfer."""

    host: str
    store: StoreKind

    @property
    def is_local(self) -> bool:
        return self.host == "local"

    @property
    def label(self) -> str:
        return f"{self.host}:{self.store.value}"


@dataclass(frozen=True)
class TransferResult:
    """Outcome of a direct transfer operation across any local/remote topology."""

    source: TransferEndpoint
    target: TransferEndpoint
    dry_run: bool
    returncode: int
    stdout: str = ""
    stderr: str = ""
    import_result: ImportResult | None = None
    error: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.returncode == 0 and self.error is None


def discover_ssh_hosts(ssh_config_path: Path | None = None) -> list[str]:
    """Read concrete SSH host aliases from ~/.ssh/config (strictly read-only)."""
    cfg = ssh_config_path if ssh_config_path is not None else (Path.home() / ".ssh" / "config")
    if not cfg.is_file():
        return []
    hosts: list[str] = []
    seen: set[str] = set()
    try:
        text = cfg.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []

    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) < 2 or parts[0].lower() != "host":
            continue
        for token in parts[1:]:
            if any(ch in token for ch in ("*", "?", "!")):
                continue
            if token == "local" or token.startswith("-") or not _SAFE_HOST_RE.match(token):
                continue
            if token not in seen:
                seen.add(token)
                hosts.append(token)
    return hosts


def parse_endpoint(spec: str) -> TransferEndpoint:
    """Parse and validate a <host>:<store> endpoint string.

    Accepts 'local:cli', ':cli', 'h2:cli', 'user@host:desktop', etc.
    Rejects leading '-' in hostnames and shell metacharacters to prevent SSH option injection.
    """
    raw = spec.strip()
    if ":" not in raw:
        raise ValueError(
            f"Invalid endpoint '{spec}': expected <host>:<store> (e.g. local:cli or h2:desktop)"
        )
    host_part, store_part = raw.rsplit(":", 1)
    host = host_part.strip() or "local"
    store_raw = store_part.strip().lower()

    if store_raw not in (StoreKind.CLI.value, StoreKind.DESKTOP.value):
        raise ValueError(
            f"Invalid store '{store_part}' in endpoint '{spec}': expected 'cli' or 'desktop'"
        )

    if host != "local" and (host.startswith("-") or not _SAFE_HOST_RE.match(host)):
        raise ValueError(
            f"Invalid SSH host '{host}' in endpoint '{spec}': "
            "must be 'local' or a valid SSH hostname/alias (cannot start with '-')"
        )

    return TransferEndpoint(host=host, store=StoreKind(store_raw))


def validate_remote_bin(remote_bin: str) -> str:
    """Validate --remote-bin executable name/path."""
    cleaned = remote_bin.strip()
    if not cleaned or "\x00" in cleaned or "\n" in cleaned or "\r" in cleaned:
        raise ValueError(f"Invalid --remote-bin value: {remote_bin!r}")
    return cleaned


def build_remote_export_command(
    store: StoreKind,
    *,
    remote_bin: str = "agy-sync",
    session_ids: Sequence[str] | None = None,
    export_all: bool = False,
    manifest_only: bool = False,
    include_subagents: bool = True,
) -> str:
    """Build a safely shell-quoted remote 'agy-sync export ... -o -' command string."""
    argv: list[str] = [validate_remote_bin(remote_bin), "export", "--from", store.value]
    if export_all:
        argv.append("--all")
    elif session_ids:
        for sid in session_ids:
            argv.extend(["-s", sid])
    if not include_subagents:
        argv.append("--no-subagents")
    if manifest_only:
        argv.append("--manifest-only")
    argv.extend(["-o", "-"])
    return shlex.join(argv)


def build_remote_import_command(
    store: StoreKind,
    *,
    remote_bin: str = "agy-sync",
    project_override: str | None = None,
    workspace_mappings: Sequence[tuple[str, str]] = (),
    as_new: bool = False,
    force: bool = False,
    live_rpc: bool = False,
    allow_live: bool = False,
    no_backup: bool = False,
    apply: bool = False,
    as_json: bool = False,
) -> str:
    """Build a safely shell-quoted remote 'agy-sync import - ...' command string."""
    argv: list[str] = [validate_remote_bin(remote_bin), "import", "-", "--to", store.value]
    if project_override:
        argv.extend(["--project", project_override])
    for old_prefix, new_prefix in workspace_mappings:
        argv.extend(["--map-workspace", f"{old_prefix}={new_prefix}"])
    if as_new:
        argv.append("--as-new")
    if force:
        argv.append("--force")
    if live_rpc:
        argv.append("--live-rpc")
    if allow_live:
        argv.append("--allow-live")
    if no_backup:
        argv.append("--no-backup")
    if apply:
        argv.append("--apply")
    else:
        argv.append("--dry-run")
    if as_json:
        argv.append("--json")
    return shlex.join(argv)


_REMOTE_PATH_PREFIX = (
    'PATH="$HOME/.local/bin:$HOME/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:$PATH" '
)


def build_ssh_argv(host: str, remote_cmd: str) -> list[str]:
    """Build the subprocess argv for ssh with '--' option termination and standard user PATH."""
    return ["ssh", "--", host, f"{_REMOTE_PATH_PREFIX}{remote_cmd}"]


def _looks_like_missing_binary(returncode: int, stderr_text: str, remote_bin: str) -> bool:
    lower = stderr_text.lower()
    if returncode == 127:
        return True
    if "command not found" in lower:
        return True
    return remote_bin.lower() in lower and "no such file or directory" in lower


def _format_remote_error(
    *,
    host: str,
    role: str,
    remote_bin: str,
    returncode: int,
    stderr_text: str,
) -> str:
    if _looks_like_missing_binary(returncode, stderr_text, remote_bin):
        return (
            f"Remote {role} on '{host}' failed: '{remote_bin}' was not found (exit {returncode}). "
            f"Install it on '{host}' with:\n"
            f"  uv tool install git+https://github.com/hduc-le/agy-sync.git\n"
            f"or specify its path with --remote-bin /path/to/agy-sync"
        )
    detail = stderr_text.strip()
    if detail:
        return f"Remote {role} on '{host}' failed (exit {returncode}): {detail}"
    return f"Remote {role} on '{host}' failed with exit code {returncode}"


def _drain_stream(stream: IO[bytes] | None, bucket: list[bytes]) -> None:
    if stream is None:
        return
    try:
        bucket.append(stream.read())
    finally:
        stream.close()


def transfer_sessions(
    source: TransferEndpoint,
    target: TransferEndpoint,
    *,
    paths: StorePaths,
    session_ids: Sequence[str] | None = None,
    export_all: bool = False,
    project_override: str | None = None,
    workspace_mappings: Sequence[tuple[str, str]] = (),
    as_new: bool = False,
    force: bool = False,
    live_rpc: bool = False,
    allow_live: bool = False,
    no_backup: bool = False,
    remote_bin: str = "agy-sync",
    dry_run: bool = True,
    as_json: bool = False,
    include_subagents: bool = True,
) -> TransferResult:
    """Stream conversations directly from source to target across local/SSH endpoints."""
    if export_all and session_ids:
        raise BundleError("Cannot combine --all with -s/--session.")
    if not export_all and not session_ids:
        raise BundleError("Specify at least one -s/--session <uuid> or --all to transfer.")

    validated_bin = validate_remote_bin(remote_bin)
    session_set = set(session_ids) if session_ids else None

    if source.is_local and target.is_local:
        return _transfer_local_to_local(
            source=source,
            target=target,
            paths=paths,
            session_ids=session_set,
            export_all=export_all,
            project_override=project_override,
            workspace_mappings=workspace_mappings,
            as_new=as_new,
            force=force,
            live_rpc=live_rpc,
            allow_live=allow_live,
            no_backup=no_backup,
            dry_run=dry_run,
            include_subagents=include_subagents,
        )

    if source.is_local and not target.is_local:
        return _transfer_local_to_remote(
            source=source,
            target=target,
            paths=paths,
            session_ids=session_set,
            export_all=export_all,
            project_override=project_override,
            workspace_mappings=workspace_mappings,
            as_new=as_new,
            force=force,
            live_rpc=live_rpc,
            allow_live=allow_live,
            no_backup=no_backup,
            remote_bin=validated_bin,
            dry_run=dry_run,
            as_json=as_json,
            include_subagents=include_subagents,
        )

    if not source.is_local and target.is_local:
        return _transfer_remote_to_local(
            source=source,
            target=target,
            paths=paths,
            session_ids=session_ids,
            export_all=export_all,
            project_override=project_override,
            workspace_mappings=workspace_mappings,
            as_new=as_new,
            force=force,
            live_rpc=live_rpc,
            allow_live=allow_live,
            no_backup=no_backup,
            remote_bin=validated_bin,
            dry_run=dry_run,
            as_json=as_json,
            include_subagents=include_subagents,
        )

    return _transfer_remote_to_remote(
        source=source,
        target=target,
        session_ids=session_ids,
        export_all=export_all,
        project_override=project_override,
        workspace_mappings=workspace_mappings,
        as_new=as_new,
        force=force,
        live_rpc=live_rpc,
        allow_live=allow_live,
        no_backup=no_backup,
        remote_bin=validated_bin,
        dry_run=dry_run,
        as_json=as_json,
        include_subagents=include_subagents,
    )


def _transfer_local_to_local(
    *,
    source: TransferEndpoint,
    target: TransferEndpoint,
    paths: StorePaths,
    session_ids: set[str] | None,
    export_all: bool,
    project_override: str | None,
    workspace_mappings: Sequence[tuple[str, str]],
    as_new: bool,
    force: bool,
    live_rpc: bool,
    allow_live: bool,
    no_backup: bool,
    dry_run: bool,
    include_subagents: bool = True,
) -> TransferResult:
    r_fd, w_fd = os.pipe()
    producer_exc: list[BaseException] = []

    def _produce() -> None:
        with os.fdopen(w_fd, "wb") as write_stream:
            try:
                export_sessions(
                    paths,
                    source.store,
                    output_path="-",
                    session_ids=session_ids,
                    export_all=export_all,
                    output_stream=write_stream,
                    manifest_only=dry_run,
                    include_subagents=include_subagents,
                )
            except BaseException as exc:
                producer_exc.append(exc)

    thread = threading.Thread(target=_produce, daemon=True)
    thread.start()

    import_exc: BaseException | None = None
    result: ImportResult | None = None
    with os.fdopen(r_fd, "rb") as read_stream:
        try:
            result = import_bundle(
                "-",
                paths,
                target.store,
                project_override=project_override,
                workspace_mappings=workspace_mappings,
                as_new=as_new,
                force=force,
                dry_run=dry_run,
                live_rpc=live_rpc,
                allow_live=allow_live,
                backup=not no_backup,
                input_stream=read_stream,
            )
        except BaseException as exc:
            import_exc = exc

    thread.join()

    if producer_exc:
        raise producer_exc[0]
    if import_exc is not None:
        raise import_exc
    assert result is not None

    return TransferResult(
        source=source,
        target=target,
        dry_run=dry_run,
        returncode=0 if result.succeeded else 1,
        import_result=result,
    )


def _transfer_local_to_remote(
    *,
    source: TransferEndpoint,
    target: TransferEndpoint,
    paths: StorePaths,
    session_ids: set[str] | None,
    export_all: bool,
    project_override: str | None,
    workspace_mappings: Sequence[tuple[str, str]],
    as_new: bool,
    force: bool,
    live_rpc: bool,
    allow_live: bool,
    no_backup: bool,
    remote_bin: str,
    dry_run: bool,
    as_json: bool,
    include_subagents: bool = True,
) -> TransferResult:
    import_cmd = build_remote_import_command(
        target.store,
        remote_bin=remote_bin,
        project_override=project_override,
        workspace_mappings=workspace_mappings,
        as_new=as_new,
        force=force,
        live_rpc=live_rpc,
        allow_live=allow_live,
        no_backup=no_backup,
        apply=not dry_run,
        as_json=as_json,
    )
    consumer = subprocess.Popen(
        build_ssh_argv(target.host, import_cmd),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    out_bucket: list[bytes] = []
    err_bucket: list[bytes] = []
    t_out = threading.Thread(target=_drain_stream, args=(consumer.stdout, out_bucket), daemon=True)
    t_err = threading.Thread(target=_drain_stream, args=(consumer.stderr, err_bucket), daemon=True)
    t_out.start()
    t_err.start()

    producer_error: BaseException | None = None
    assert consumer.stdin is not None
    try:
        export_sessions(
            paths,
            source.store,
            output_path="-",
            session_ids=session_ids,
            export_all=export_all,
            output_stream=consumer.stdin,
            manifest_only=dry_run,
            include_subagents=include_subagents,
        )
    except BrokenPipeError:
        pass
    except BaseException as exc:
        producer_error = exc
    finally:
        with suppress(OSError):
            consumer.stdin.close()

    if producer_error is not None:
        consumer.terminate()
        consumer.wait()
        t_out.join()
        t_err.join()
        raise producer_error

    rc = consumer.wait()
    t_out.join()
    t_err.join()

    stdout_text = b"".join(out_bucket).decode("utf-8", errors="replace")
    stderr_text = b"".join(err_bucket).decode("utf-8", errors="replace")

    error_msg: str | None = None
    if rc != 0:
        error_msg = _format_remote_error(
            host=target.host,
            role="import",
            remote_bin=remote_bin,
            returncode=rc,
            stderr_text=stderr_text,
        )

    return TransferResult(
        source=source,
        target=target,
        dry_run=dry_run,
        returncode=rc,
        stdout=stdout_text,
        stderr=stderr_text,
        error=error_msg,
    )


def _transfer_remote_to_local(
    *,
    source: TransferEndpoint,
    target: TransferEndpoint,
    paths: StorePaths,
    session_ids: Sequence[str] | None,
    export_all: bool,
    project_override: str | None,
    workspace_mappings: Sequence[tuple[str, str]],
    as_new: bool,
    force: bool,
    live_rpc: bool,
    allow_live: bool,
    no_backup: bool,
    remote_bin: str,
    dry_run: bool,
    as_json: bool = False,
    include_subagents: bool = True,
) -> TransferResult:
    export_cmd = build_remote_export_command(
        source.store,
        remote_bin=remote_bin,
        session_ids=session_ids,
        export_all=export_all,
        manifest_only=dry_run,
        include_subagents=include_subagents,
    )
    progress_out = None if as_json else sys.stderr
    if progress_out is not None:
        progress_out.write(f"Streaming export from {source.label} over SSH...\n")
        progress_out.flush()
    producer = subprocess.Popen(
        build_ssh_argv(source.host, export_cmd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    err_bucket: list[bytes] = []
    t_err = threading.Thread(target=_drain_stream, args=(producer.stderr, err_bucket), daemon=True)
    t_err.start()

    assert producer.stdout is not None
    import_exc: BaseException | None = None
    result: ImportResult | None = None
    try:
        result = import_bundle(
            "-",
            paths,
            target.store,
            project_override=project_override,
            workspace_mappings=workspace_mappings,
            as_new=as_new,
            force=force,
            dry_run=dry_run,
            live_rpc=live_rpc,
            allow_live=allow_live,
            backup=not no_backup,
            input_stream=producer.stdout,
            progress_stream=progress_out,
        )
    except BaseException as exc:
        import_exc = exc
    finally:
        with suppress(OSError):
            producer.stdout.close()

    prod_rc = producer.wait()
    t_err.join()
    stderr_text = b"".join(err_bucket).decode("utf-8", errors="replace")

    if prod_rc != 0:
        err_msg = _format_remote_error(
            host=source.host,
            role="export",
            remote_bin=remote_bin,
            returncode=prod_rc,
            stderr_text=stderr_text,
        )
        return TransferResult(
            source=source,
            target=target,
            dry_run=dry_run,
            returncode=prod_rc,
            stderr=stderr_text,
            error=err_msg,
        )

    if import_exc is not None:
        raise import_exc
    assert result is not None

    return TransferResult(
        source=source,
        target=target,
        dry_run=dry_run,
        returncode=0 if result.succeeded else 1,
        stderr=stderr_text,
        import_result=result,
    )


def _transfer_remote_to_remote(
    *,
    source: TransferEndpoint,
    target: TransferEndpoint,
    session_ids: Sequence[str] | None,
    export_all: bool,
    project_override: str | None,
    workspace_mappings: Sequence[tuple[str, str]],
    as_new: bool,
    force: bool,
    live_rpc: bool,
    allow_live: bool,
    no_backup: bool,
    remote_bin: str,
    dry_run: bool,
    as_json: bool,
    include_subagents: bool = True,
) -> TransferResult:
    export_cmd = build_remote_export_command(
        source.store,
        remote_bin=remote_bin,
        session_ids=session_ids,
        export_all=export_all,
        manifest_only=dry_run,
        include_subagents=include_subagents,
    )
    import_cmd = build_remote_import_command(
        target.store,
        remote_bin=remote_bin,
        project_override=project_override,
        workspace_mappings=workspace_mappings,
        as_new=as_new,
        force=force,
        live_rpc=live_rpc,
        allow_live=allow_live,
        no_backup=no_backup,
        apply=not dry_run,
        as_json=as_json,
    )

    producer = subprocess.Popen(
        build_ssh_argv(source.host, export_cmd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert producer.stdout is not None
    consumer = subprocess.Popen(
        build_ssh_argv(target.host, import_cmd),
        stdin=producer.stdout,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    producer.stdout.close()

    prod_err_bucket: list[bytes] = []
    t_prod_err = threading.Thread(
        target=_drain_stream, args=(producer.stderr, prod_err_bucket), daemon=True
    )
    t_prod_err.start()

    cons_stdout_bytes, cons_stderr_bytes = consumer.communicate()
    prod_rc = producer.wait()
    t_prod_err.join()

    prod_stderr = b"".join(prod_err_bucket).decode("utf-8", errors="replace")
    cons_stdout = cons_stdout_bytes.decode("utf-8", errors="replace")
    cons_stderr = cons_stderr_bytes.decode("utf-8", errors="replace")
    combined_stderr = "\n".join(part for part in (prod_stderr.strip(), cons_stderr.strip()) if part)

    if prod_rc != 0:
        err_msg = _format_remote_error(
            host=source.host,
            role="export",
            remote_bin=remote_bin,
            returncode=prod_rc,
            stderr_text=prod_stderr,
        )
        return TransferResult(
            source=source,
            target=target,
            dry_run=dry_run,
            returncode=prod_rc,
            stdout=cons_stdout,
            stderr=combined_stderr,
            error=err_msg,
        )

    if consumer.returncode != 0:
        err_msg = _format_remote_error(
            host=target.host,
            role="import",
            remote_bin=remote_bin,
            returncode=consumer.returncode,
            stderr_text=cons_stderr,
        )
        return TransferResult(
            source=source,
            target=target,
            dry_run=dry_run,
            returncode=consumer.returncode,
            stdout=cons_stdout,
            stderr=combined_stderr,
            error=err_msg,
        )

    return TransferResult(
        source=source,
        target=target,
        dry_run=dry_run,
        returncode=0,
        stdout=cons_stdout,
        stderr=combined_stderr,
    )
