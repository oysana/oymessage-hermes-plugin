"""Opt in to Hermes-managed updates without uninstalling a paired bridge."""

import re
import subprocess
from pathlib import Path

NAME = "oymessage"
SOURCE = "https://github.com/oysana/oymessage-hermes-plugin.git"


def installed_version(target):
    try:
        manifest = (target / "plugin.yaml").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return "unknown"
    match = re.search(r"^version: ([0-9]+\.[0-9]+\.[0-9]+)$", manifest, re.MULTILINE)
    return match[1] if match else "unknown"


def follow(target, plugins):
    def git(*args):
        return subprocess.run(["git", "-C", str(target), *args], capture_output=True,
                              text=True, check=True, timeout=10).stdout.strip()

    def release(record):
        if not record or record.get("source") != SOURCE or git("remote", "get-url", "origin") != SOURCE:
            raise ValueError("Use an official OyMessage installation.")
        head = git("rev-parse", "HEAD")
        branch = git("branch", "--show-current")
        if (not head or record.get("revision") != head or branch not in ("", "main")
                or git("status", "--porcelain") or git("rev-parse", "refs/heads/main") != head
                or git("rev-parse", "refs/remotes/origin/main") != head
                or git("rev-parse", "--symbolic-full-name", "main@{upstream}") != "refs/remotes/origin/main"):
            raise ValueError("Install the current reviewed release before enabling updates.")
        if not branch:
            git("switch", "main")
        return {**record, "pinned": False}

    # A crash between switching and saving keeps the old hold. The next attempt can finish.
    plugins._update_install_record(NAME, release)


def updates_command(args):
    try:
        from hermes_cli import plugins_cmd as plugins
        from hermes_cli.plugins_auto_update import plugin_update_lock
        from hermes_cli.plugins_cadence import auto_apply_enabled, check_interval_hours

        target = plugins._plugins_dir() / NAME
        if target.is_symlink() or target.resolve() != Path(__file__).resolve().parent:
            raise ValueError("Run updates from the installed plugin in the active profile.")
        with plugin_update_lock(target):
            if args.follow:
                follow(target, plugins)
            record = plugins._read_install_metadata().get(NAME, {})
        hours = check_interval_hours()
        if record.get("pinned"):
            status = "pinned"
        elif record.get("source") != SOURCE:
            status = "unmanaged"
        elif not hours or not auto_apply_enabled():
            status = "disabled in Hermes"
        else:
            status = f"managed by Hermes, check interval {hours:g} h"
        print(f"OyMessage {installed_version(target)} updates: {status}")
    except (ImportError, AttributeError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        raise SystemExit(f"Cannot configure OyMessage updates ({type(exc).__name__}). Check Hermes and the official installation.") from exc
