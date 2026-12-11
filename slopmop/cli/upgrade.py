"""Upgrade the installed slop-mop package and validate the result."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, distribution, version
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, TypedDict, cast

from slopmop.checks.timeouts import HEAVY_TASK_TIMEOUT, SLOW_TOOL_TIMEOUT
from slopmop.core.config import config_file_path, state_dir_path
from slopmop.migrations import (
    planned_upgrade_migrations,
    stamp_config_version,
)
from slopmop.utils.proc import bounded_run

PACKAGE_NAME = "slopmop"
PYPI_URL = f"https://pypi.org/pypi/{PACKAGE_NAME}/json"
BACKUP_DIR_NAME = "backups"
VALIDATION_VERB = "swab"
NO_MIGRATIONS = "none"
SOURCE_CHECKOUT_UPGRADE_ERROR = (
    "sm upgrade must be run from an installed slopmop package, not from a "
    "source checkout."
)
UNSUPPORTED_INSTALL_ERROR = (
    "sm upgrade currently supports pipx installs or pip installs inside an "
    "active virtual environment."
)
STATE_BACKUP_FILES = (
    "cache.json",
    "timings.json",
    "current_pr.json",
    "last_swab.json",
    "last_scour.json",
    "baseline_snapshot.json",
)


class UpgradeError(RuntimeError):
    """Raised when the upgrade command cannot proceed safely."""


class DirectUrlDirInfo(TypedDict, total=False):
    editable: bool


class DirectUrlPayload(TypedDict, total=False):
    dir_info: DirectUrlDirInfo


class PypiInfo(TypedDict):
    version: str


class PypiResponse(TypedDict):
    info: PypiInfo


def _module_root() -> Path:
    import slopmop

    return Path(slopmop.__file__).resolve().parent.parent


def running_from_source_checkout() -> bool:
    root = _module_root()
    return (root / "pyproject.toml").exists() and (root / ".git").exists()


def _installed_version() -> str:
    try:
        return version(PACKAGE_NAME)
    except PackageNotFoundError as exc:
        raise UpgradeError(
            "slopmop is not installed in this Python environment."
        ) from exc


def _installed_version_fresh() -> str:
    """Read installed package metadata in a fresh Python process."""
    command = [
        sys.executable,
        "-c",
        (
            "from importlib.metadata import version; "
            f"print(version({PACKAGE_NAME!r}))"
        ),
    ]
    completed = bounded_run(command, capture_output=True, text=True)
    if completed.returncode != 0:
        details = (
            completed.stderr.strip()
            or completed.stdout.strip()
            or "unable to read installed package metadata"
        )
        raise UpgradeError(f"Failed to read upgraded {PACKAGE_NAME} version: {details}")
    installed = completed.stdout.strip()
    if not installed:
        raise UpgradeError(f"Failed to read upgraded {PACKAGE_NAME} version.")
    return installed


def _distribution_direct_url() -> Optional[DirectUrlPayload]:
    try:
        dist = distribution(PACKAGE_NAME)
    except PackageNotFoundError:
        return None
    raw = dist.read_text("direct_url.json")
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    return cast(DirectUrlPayload, parsed)


def _is_editable_install(direct_url: Optional[DirectUrlPayload] = None) -> bool:
    payload = direct_url if direct_url is not None else _distribution_direct_url()
    if not payload:
        return False
    dir_info = payload.get("dir_info")
    if isinstance(dir_info, dict) and bool(dir_info.get("editable", False)):
        return True
    return False


InstallMode = Literal["pipx", "venv", "editable", "system", "unknown"]


def classify_install(
    *,
    executable: Optional[str] = None,
    prefix: Optional[str] = None,
    base_prefix: Optional[str] = None,
    virtual_env: Optional[str] = None,
    direct_url: Optional[DirectUrlPayload] = None,
) -> InstallMode:
    """Classify how slopmop was installed, never raising.

    ``sm upgrade`` needs to refuse certain modes, but ``sm doctor`` just
    wants to *report* the mode.  This is the non-raising core; the
    upgrade path calls ``_detect_install_type()`` which wraps this and
    raises on unsupported modes.
    """
    exe = (executable or sys.executable or "").replace("\\", "/")
    prefix_val = prefix or sys.prefix
    base_prefix_val = base_prefix or getattr(sys, "base_prefix", prefix_val)
    virtual_env_val = (
        virtual_env if virtual_env is not None else os.environ.get("VIRTUAL_ENV")
    )

    if _is_editable_install(direct_url):
        return "editable"

    if "/pipx/venvs/" in exe:
        return "pipx"

    if virtual_env_val or prefix_val != base_prefix_val:
        return "venv"

    if exe:
        return "system"

    return "unknown"


def _detect_install_type(
    *,
    executable: Optional[str] = None,
    prefix: Optional[str] = None,
    base_prefix: Optional[str] = None,
    virtual_env: Optional[str] = None,
    direct_url: Optional[DirectUrlPayload] = None,
) -> str:
    # VIRTUAL_ENV is the standard environment variable exported by Python venv
    # and virtualenv activation scripts. We use it only as a fallback signal for
    # an already-active environment; project-local venv discovery is stricter.
    mode = classify_install(
        executable=executable,
        prefix=prefix,
        base_prefix=base_prefix,
        virtual_env=virtual_env,
        direct_url=direct_url,
    )

    if mode == "editable":
        raise UpgradeError(
            "sm upgrade does not support editable/source-checkout installs yet. "
            "Use pipx or a non-editable virtualenv install."
        )

    if mode in ("pipx", "venv"):
        return mode

    raise UpgradeError(UNSUPPORTED_INSTALL_ERROR)


def _validated_pypi_url() -> str:
    parsed = urllib.parse.urlparse(PYPI_URL)
    if parsed.scheme != "https" or parsed.netloc != "pypi.org":
        raise UpgradeError(f"Refusing to query unexpected PyPI URL: {PYPI_URL}")
    return parsed.geturl()


def _fetch_latest_pypi_version() -> str:
    try:
        safe_url = _validated_pypi_url()
        # The rule flags a non-literal URL because urllib would honour
        # file://. safe_url comes from _validated_pypi_url(), which raises
        # unless the scheme is https and the host is pypi.org.
        # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected
        with urllib.request.urlopen(safe_url, timeout=5) as response:  # nosec B310
            payload = cast(PypiResponse, json.load(response))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise UpgradeError(
            f"Failed to fetch the latest {PACKAGE_NAME} version from PyPI."
        ) from exc

    latest = payload.get("info", {}).get("version")
    if not latest:
        raise UpgradeError(
            f"PyPI did not return a valid latest version for {PACKAGE_NAME}."
        )
    return latest


def _resolve_target_version(requested_version: Optional[str]) -> str:
    return requested_version or _fetch_latest_pypi_version()


def _validate_target_version(current_version: str, target_version: str) -> None:
    version_class = _packaging_version_class()
    invalid_version_class = _packaging_invalid_version_class()
    try:
        current = version_class(current_version)
        target = version_class(target_version)
    except invalid_version_class as exc:
        raise UpgradeError(f"Invalid version value: {exc}") from exc
    if target < current:
        raise UpgradeError(
            f"Refusing to downgrade from {current_version} to {target_version}."
        )


def _timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")


def _backup_dir(project_root: Path, stamp: Optional[str] = None) -> Path:
    return (
        state_dir_path(project_root)
        / BACKUP_DIR_NAME
        / f"upgrade_{stamp or _timestamp()}"
    )


def _backup_upgrade_state(
    project_root: Path,
    *,
    from_version: str,
    target_version: str,
    install_type: str,
) -> Path:
    backup_dir = _backup_dir(project_root)
    backup_dir.mkdir(parents=True, exist_ok=False)

    copied: List[str] = []
    config_path = config_file_path(project_root)
    if config_path.exists():
        destination = backup_dir / config_path.name
        shutil.copy2(config_path, destination)
        copied.append(destination.name)

    state_root = state_dir_path(project_root)
    for name in STATE_BACKUP_FILES:
        source = state_root / name
        if source.exists():
            destination = backup_dir / name
            shutil.copy2(source, destination)
            copied.append(destination.name)

    manifest: Dict[str, object] = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "from_version": from_version,
        "target_version": target_version,
        "install_type": install_type,
        "copied_files": copied,
    }
    (backup_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    return backup_dir


def _upgrade_command(install_type: str, target_version: str) -> List[str]:
    spec = f"{PACKAGE_NAME}=={target_version}"
    if install_type == "pipx":
        pipx = shutil.which("pipx")
        if not pipx:
            raise UpgradeError(
                "pipx is not available on PATH, so the pipx install cannot be upgraded."
            )
        return [pipx, "install", "--force", spec]
    if install_type == "venv":
        return [sys.executable, "-m", "pip", "install", spec]
    raise UpgradeError(f"Unsupported install type: {install_type}")


def _run_upgrade_install(install_type: str, target_version: str) -> None:
    command = _upgrade_command(install_type, target_version)
    completed = bounded_run(
        command, capture_output=True, text=True, timeout=HEAVY_TASK_TIMEOUT
    )
    if completed.returncode != 0:
        details = (
            completed.stderr.strip()
            or completed.stdout.strip()
            or "upgrade command failed"
        )
        raise UpgradeError(f"Upgrade failed: {details}")


#: Sentinel argv for the synthetic result returned when there is no project
#: to validate. The summary line checks for it so it cannot report a swab
#: that never ran.
_VALIDATION_SKIPPED_ARGS: List[str] = ["<skipped: no project>"]


def _validate_upgraded_install(
    project_root: Path, verbose: bool
) -> subprocess.CompletedProcess[str]:
    """Prove the upgrade works by swabbing the project you are standing in.

    Only when that is actually a project. ``sm upgrade`` upgrades the tool,
    so it is reasonable to run from anywhere — and it defaults project_root
    to the working directory. Run from a home directory that is neither a
    git repo nor configured, the swab has nothing to scope it and walks
    hundreds of thousands of files; the reported case took thirteen minutes
    before the user killed it. A directory with no config cannot tell us
    anything about whether the upgrade succeeded, so it is skipped by name
    rather than scanned by accident.
    """
    if not config_file_path(project_root).exists():
        return subprocess.CompletedProcess(
            args=_VALIDATION_SKIPPED_ARGS,
            returncode=0,
            stdout=(
                f"Skipped post-upgrade validation: {project_root} has no "
                "slop-mop config, so there is no project here to check. "
                "Run `sm swab` inside a project to validate."
            ),
            stderr="",
        )
    command = [
        sys.executable,
        "-m",
        PACKAGE_NAME,
        VALIDATION_VERB,
        "--project-root",
        str(project_root),
    ]
    if verbose:
        command.append("--verbose")
    return bounded_run(
        command, capture_output=True, text=True, timeout=HEAVY_TASK_TIMEOUT
    )


def _run_migrations_fresh(
    project_root: Path, from_version: str, to_version: str
) -> List[str]:
    """Run config migrations in the version that was just installed.

    Calling ``run_upgrade_migrations`` directly here would run the *outgoing*
    version's migration list: this module bound that function at import time,
    and reinstalling the package on disk does not reload a module already in
    ``sys.modules``. A migration shipped by the incoming version would be
    invisible to the upgrade delivering it, and the version window excludes it
    from later upgrades too, so it could never run at all.

    Handing the work to a fresh process mirrors what post-upgrade validation
    already does, and means every future migration runs under the code that
    defined it rather than the code it replaced.
    """
    command = [
        sys.executable,
        # -I keeps the child off the working directory and off PYTHONPATH, so
        # `-m` loads the package that was just installed. Without it, running
        # the upgrade from inside a checkout that has slopmop/ on disk lets
        # the child import the checkout and run the wrong migration set — the
        # exact mismatch this function exists to avoid. The project root is
        # passed explicitly, so isolation costs nothing.
        "-I",
        "-m",
        f"{PACKAGE_NAME}.migrations",
        "--project-root",
        str(project_root),
        "--from-version",
        from_version,
        "--to-version",
        to_version,
    ]
    result = bounded_run(
        command, capture_output=True, text=True, timeout=SLOW_TOOL_TIMEOUT
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise UpgradeError(
            f"Config migrations failed after installing {to_version}: "
            f"{detail or 'no output'}"
        )

    try:
        payload = cast(Dict[str, Any], json.loads(result.stdout or "{}"))
        applied = cast(List[str], payload.get("applied") or [])
    except json.JSONDecodeError:
        # The migrations ran; only the report is unreadable. Say so rather
        # than claiming none were applied.
        raise UpgradeError(
            f"Config migrations returned unreadable output: {result.stdout!r}"
        ) from None
    return applied


def _print_check_plan(
    *,
    install_type: str,
    current_version: str,
    target_version: str,
    project_root: Path,
) -> None:
    planned = planned_upgrade_migrations(current_version, target_version)
    print(f"Current version: {current_version}")
    print(f"Target version:  {target_version}")
    print(f"Install type:    {install_type}")
    print(f"Backup dir:      {_backup_dir(project_root, 'YYYYMMDD_HHMMSS')}")
    if planned:
        print(f"Migrations:      {', '.join(planned)}")
    else:
        print(f"Migrations:      {NO_MIGRATIONS}")
    print(f"Validation:      sm {VALIDATION_VERB}")


def _require_packaging() -> None:
    """Raise ``MissingDependencyError`` when packaging is not installed."""
    try:
        from packaging.version import Version  # noqa: F401
    except ModuleNotFoundError:
        from slopmop.exceptions import MissingDependencyError

        raise MissingDependencyError(
            package="packaging",
            verb="upgrade",
            reason="needed for version comparison",
        )


def _packaging_version_class() -> type:
    _require_packaging()
    from packaging.version import Version

    return Version


def _packaging_invalid_version_class() -> type[Exception]:
    _require_packaging()
    from packaging.version import InvalidVersion

    return InvalidVersion


def _repress_gang(installed_version: str) -> Optional[str]:
    """Regenerate an already-pressed gang block against the new version.

    ``~/.slopmop/aliases.sh`` is generated once into ``$HOME``, and nothing
    ever went back for it. Every fix to wrapper generation therefore landed in
    the source and reached no machine: one install here was still running the
    wrappers 2.0.0 emitted, fifteen minor releases later, with shell
    enforcement silently disabled the whole time. Upgrading is the moment the
    generated artifact is known to be behind, so it is the moment to redo it.

    Only when a block is already pressed. Pressing one on a machine that never
    opted in would alias commands system-wide as a side effect of an upgrade,
    which is not ours to decide.

    Run as a subprocess rather than calling ``_gang_press`` directly: this
    process still holds the *pre-upgrade* slopmop in memory, so generating
    in-process would write the old wrappers under the new version's stamp —
    stale content labelled fresh, which is worse than leaving it alone.

    Returns a message for the summary, or None when there was nothing to do.
    """
    from slopmop.cli.gang import GANG_CONFIRM_PHRASE, gang_is_pressed

    if not gang_is_pressed():
        return None

    try:
        proc = bounded_run(
            [
                sys.executable,
                "-m",
                PACKAGE_NAME,
                "gang",
                "press",
                "--confirm",
                GANG_CONFIRM_PHRASE,
            ],
            capture_output=True,
            text=True,
            timeout=SLOW_TOOL_TIMEOUT,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        # An upgrade that installed cleanly has not failed because the shell
        # block could not be refreshed, so say what happened and carry on.
        return f"⚠️  Gang block not refreshed ({exc}) — re-run: sm gang press"

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        tail = detail[-1] if detail else f"exit {proc.returncode}"
        return f"⚠️  Gang block not refreshed ({tail}) — re-run: sm gang press"

    return f"🔗 Gang block re-pressed for {installed_version}"


def _print_upgrade_summary(
    *,
    current_version: str,
    installed_version: str,
    backup_dir: Path,
    applied_migrations: List[str],
    validation: "subprocess.CompletedProcess[str]",
    project_root: Path,
    gang_note: Optional[str] = None,
) -> None:
    """Report what the upgrade did, including what it deliberately did not do."""
    print(f"✅ Upgraded slopmop: {current_version} -> {installed_version}")
    print(f"📦 Backup: {backup_dir}")
    if applied_migrations:
        print(f"🔄 Migrations: {', '.join(applied_migrations)}")
    else:
        print(f"🔄 Migrations: {NO_MIGRATIONS}")
    if list(validation.args) == _VALIDATION_SKIPPED_ARGS:
        # Saying "Validation: sm swab" here would name a run that never
        # happened, which is worse than saying nothing.
        print(f"⏭️  Validation: skipped — {project_root} is not a slop-mop project")
        if validation.stdout:
            print(f"   {validation.stdout}")
    else:
        print(f"✔️  Validation: sm {VALIDATION_VERB}")
    if gang_note:
        print(gang_note)


def cmd_upgrade(args: argparse.Namespace) -> int:
    """Upgrade the installed slop-mop package and validate the result."""
    _require_packaging()
    version_class = _packaging_version_class()
    project_root = Path(getattr(args, "project_root", ".")).resolve()
    if running_from_source_checkout():
        print(f"❌ {SOURCE_CHECKOUT_UPGRADE_ERROR}", file=sys.stderr)
        return 1
    try:
        current_version = _installed_version()
        install_type = _detect_install_type()
        target_version = _resolve_target_version(getattr(args, "to_version", None))
        _validate_target_version(current_version, target_version)
    except UpgradeError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1

    if getattr(args, "check", False):
        _print_check_plan(
            install_type=install_type,
            current_version=current_version,
            target_version=target_version,
            project_root=project_root,
        )
        return 0

    if version_class(target_version) == version_class(current_version):
        print(f"slopmop is already at {current_version}; nothing to upgrade.")
        return 0

    try:
        backup_dir = _backup_upgrade_state(
            project_root,
            from_version=current_version,
            target_version=target_version,
            install_type=install_type,
        )
        _run_upgrade_install(install_type, target_version)
        installed_version = _installed_version_fresh()
        applied_migrations = _run_migrations_fresh(
            project_root, current_version, installed_version
        )
        stamp_config_version(project_root, installed_version)
        validation = _validate_upgraded_install(
            project_root, getattr(args, "verbose", False)
        )
    except UpgradeError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1

    if validation.returncode != 0:
        details = validation.stdout.strip() or validation.stderr.strip()
        print(
            f"❌ Upgrade installed {installed_version},"
            f" but validation failed. Backup: {backup_dir}",
            file=sys.stderr,
        )
        if details:
            print(details, file=sys.stderr)

        # Auto-file a barnacle issue upstream for slop-mop maintainers.
        try:
            from slopmop.cli.barnacle import auto_file_barnacle  # noqa: PLC0415

            issue_url = auto_file_barnacle(
                command=f"sm upgrade  (→ {installed_version})",
                expected="Post-upgrade validation (sm swab) passes clean",
                actual=f"sm {VALIDATION_VERB} exited {validation.returncode}",
                output_excerpt=details[:2000] if details else "",
                blocker_type="blocking",
                project_root=str(project_root),
                workflow="upgrade",
                reproduction_steps=[
                    f"sm upgrade --to-version {installed_version}",
                    f"sm {VALIDATION_VERB}",
                ],
            )
            if issue_url:
                print(
                    "🐚 Barnacle issue auto-filed:\n" f"  {issue_url}",
                    file=sys.stderr,
                )
        except Exception:
            pass  # Never let barnacle filing break the upgrade exit path

        return 1

    _print_upgrade_summary(
        current_version=current_version,
        installed_version=installed_version,
        backup_dir=backup_dir,
        applied_migrations=applied_migrations,
        validation=validation,
        project_root=project_root,
        gang_note=_repress_gang(installed_version),
    )
    return 0
