#!/usr/bin/python3
"""Indikátor přenosů Onedriveru pro oznamovací oblast Xfce."""

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import time

import gi
import yaml

gi.require_version("Gtk", "3.0")
gi.require_version("AyatanaAppIndicator3", "0.1")
from gi.repository import AyatanaAppIndicator3, Gio, GLib, Gtk

ICON_DIR = Path(__file__).resolve().parent / "icons"
HOLD = 1.5
UPLOAD_SILENCE = 45
UPLOAD_TIMEOUT = 120
ANSI = re.compile(r"\x1b\[[0-9;]*m")
START = "Uploading file."
SUCCESS = "Upload completed!"
EXCHANGED = "Exchanged ID."
FAILURES = (
    "Upload session failed, will retry from beginning.",
    "Upload session failed too many times, cancelling session.",
)
RESET = "Serving filesystem."
UPLOAD_CHUNK = re.compile(r"Uploading bytes (\d+)-\d+/(\d+)")
DOWNLOAD_CHUNK = re.compile(r"Downloading bytes \d+-\d+/(\d+)\.")
TRANSFER_EVENTS = "|".join([
    *(re.escape(msg) for msg in (START, SUCCESS, EXCHANGED, *FAILURES, RESET)),
    UPLOAD_CHUNK.pattern,
    DOWNLOAD_CHUNK.pattern,
])
MESSAGES = re.compile(
    rf"^\d\d:\d\d:\d\d (?:INF|WRN|ERR) (?P<event>{TRANSFER_EVENTS})(?:\s+(?P<fields>.*))?$"
)


@dataclass(frozen=True)
class Upload:
    updated: float
    name: str | None
    percent: int | None = None


@dataclass(frozen=True)
class Download:
    updated: float
    name: str | None
    size: int


def config_options(args):
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    cache_home = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    path = args.config or config_home / "onedriver/config.yml"
    try:
        config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(config, dict):
            raise ValueError(f"{path}: očekává se konfigurace YAML")
    except FileNotFoundError:
        if args.config:
            raise
        config = {}
    cache_dir = args.cache_dir or config.get("cacheDir") or cache_home / "onedriver"
    log_level = str(config.get("log") or "debug").lower()
    return Path(cache_dir).expanduser().absolute(), log_level


def mounted_drives():
    drives = {}
    for line in Path("/proc/self/mountinfo").read_text(
        encoding="utf-8", errors="surrogateescape"
    ).splitlines():
        mount, _, details = line.partition(" - ")
        if details.split()[:2] != ["fuse.onedriver", "onedriver"]:
            continue
        mount_id, _, _, _, target, *_ = mount.split()
        target = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), target)
        drives[target] = mount_id
    return drives


def parse_entry(line):
    entry = json.loads(line)
    message = entry.get("MESSAGE", "")
    if isinstance(message, list):
        message = bytes(message).decode("utf-8", "replace")
    match = MESSAGES.fullmatch(ANSI.sub("", message))
    if not match:
        return None
    event, fields = match.group("event", "fields")
    try:
        values = dict(
            field.split("=", 1) for field in shlex.split(fields or "") if "=" in field
        )
    except ValueError:
        values = {}
    return (
        entry.get("_SYSTEMD_USER_UNIT"),
        entry.get("_SYSTEMD_INVOCATION_ID") or entry.get("_PID"),
        int(entry["__MONOTONIC_TIMESTAMP"]) / 1_000_000,
        event,
        values,
    )


class Drive:
    def __init__(self, target, mount_id, escaped, cache_dir):
        self.target = target
        self.mount_id = mount_id
        self.unit = f"onedriver@{escaped}.service"
        self.content = cache_dir / escaped / "content"
        self.monitor = None
        self.uploads = {}
        self.downloads = set()
        self.download_info = {}
        self.upload_until = 0
        self.download_until = 0
        self.invocation = None

    def watch(self):
        if self.monitor is not None and not self.content.is_dir():
            self.close()
        if self.monitor is None and self.content.is_dir():
            try:
                self.monitor = Gio.File.new_for_path(str(self.content)).monitor_directory(
                    Gio.FileMonitorFlags.NONE, None
                )
            except GLib.Error:
                return
            self.monitor.set_rate_limit(0)
            self.monitor.connect("changed", self.cache_changed)

    def close(self):
        if self.monitor is not None:
            self.monitor.cancel()
            self.monitor = None
        self.downloads.clear()
        self.download_info.clear()
        self.download_until = 0

    def cache_changed(self, monitor, file, other, event):
        name = file.get_basename()
        if not name or not name.startswith("temp-"):
            return
        if event in (Gio.FileMonitorEvent.CREATED, Gio.FileMonitorEvent.CHANGED):
            self.downloads.add(name)
        elif event == Gio.FileMonitorEvent.DELETED and name in self.downloads:
            self.downloads.discard(name)
            self.download_info.pop(name, None)
            self.download_until = time.monotonic() + HOLD

    def clear_uploads(self):
        self.uploads.clear()
        self.upload_until = 0

    def journal_event(self, invocation, timestamp, event, fields):
        if invocation != self.invocation or event == RESET:
            self.invocation = invocation
            self.clear_uploads()
            self.download_info.clear()

        file_id = fields.get("id") or fields.get("originalID")
        if not file_id:
            return

        download_chunk = DOWNLOAD_CHUNK.fullmatch(event)
        if download_chunk:
            size = int(download_chunk[1])
            if size > 0:
                self.download_info[f"temp-{file_id}"] = Download(timestamp, fields.get("name"), size)
            return

        if event == START:
            self.uploads[file_id] = Upload(timestamp, fields.get("name"))
            return

        upload_chunk = UPLOAD_CHUNK.fullmatch(event)
        if upload_chunk:
            offset, size = map(int, upload_chunk.groups())
            previous = self.uploads.get(file_id)
            name = fields.get("name") or (previous.name if previous else None)
            percent = min(99, 100 * offset // size) if size > 0 else None
            self.uploads[file_id] = Upload(timestamp, name, percent)
            return

        # A newly created item can get a different ID after upload.
        key = fields.get("oldID") or file_id
        if self.uploads.pop(key, None) is not None:
            self.upload_until = max(self.upload_until, timestamp + HOLD)

    def activity(self, now):
        active_uploads = []
        unconfirmed = False
        for file_id, upload in list(self.uploads.items()):
            silence = now - upload.updated
            if silence >= UPLOAD_TIMEOUT:
                del self.uploads[file_id]
            elif silence >= UPLOAD_SILENCE:
                unconfirmed = True
            else:
                active_uploads.append((upload.name, upload.percent))

        for name, info in list(self.download_info.items()):
            if name not in self.downloads and now - info.updated >= UPLOAD_TIMEOUT:
                del self.download_info[name]

        active_downloads = []
        for name in sorted(self.downloads):
            info = self.download_info.get(name)
            if info is None:
                active_downloads.append((None, None))
                continue
            try:
                received = (self.content / name).stat().st_size
            except OSError:
                active_downloads.append((info.name, None))
            else:
                active_downloads.append((info.name, min(100, 100 * received // info.size)))
        return active_uploads, active_downloads, unconfirmed


class Tray:
    def __init__(self, cache_dir, log_level):
        self.cache_dir = cache_dir
        self.log_level = log_level
        self.drives = {}
        self.journal = None
        self.journal_error = False
        self.mount_error = False
        self.closing = False
        self.previous = None
        self.indicator = AyatanaAppIndicator3.Indicator.new_with_path(
            "onedriver-indicator", "onedriver-disconnected",
            AyatanaAppIndicator3.IndicatorCategory.APPLICATION_STATUS, str(ICON_DIR)
        )
        self.indicator.set_title("Onedriver")
        self.indicator.set_status(AyatanaAppIndicator3.IndicatorStatus.ACTIVE)
        self.menu = Gtk.Menu()
        self.indicator.set_menu(self.menu)
        self.refresh_mounts()
        self.follow_journal()
        self.render()
        GLib.timeout_add_seconds(1, self.refresh_mounts)
        GLib.timeout_add(200, self.render)

    def refresh_mounts(self):
        try:
            mounts = mounted_drives()
            self.mount_error = False
            for target, drive in list(self.drives.items()):
                if mounts.get(target) != drive.mount_id:
                    drive.close()
                    del self.drives[target]
            for target, mount_id in mounts.items():
                if target not in self.drives:
                    escaped = subprocess.check_output(
                        ["systemd-escape", "--path", "--", target], timeout=1
                    ).decode("ascii").strip()
                    self.drives[target] = Drive(target, mount_id, escaped, self.cache_dir)
                self.drives[target].watch()
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            self.mount_error = True
            print(f"Onedriver: {error}", file=sys.stderr)
        return GLib.SOURCE_CONTINUE

    def follow_journal(self):
        if self.closing:
            return GLib.SOURCE_REMOVE
        try:
            self.journal = Gio.Subprocess.new(
                ["journalctl", "--user", "--boot", "--user-unit=onedriver@*.service",
                 "--follow", f"--since=-{UPLOAD_TIMEOUT}s", "--lines=all", "--no-pager",
                 f"--grep={TRANSFER_EVENTS}",
                 "--output=json", "--output-fields=MESSAGE,_SYSTEMD_USER_UNIT,_SYSTEMD_INVOCATION_ID,_PID"],
                Gio.SubprocessFlags.STDOUT_PIPE,
            )
        except GLib.Error as error:
            print(f"Onedriver: {error}", file=sys.stderr)
            return self.journal_stopped()
        self.journal_error = False
        stream = Gio.DataInputStream.new(self.journal.get_stdout_pipe())
        self.read_journal(stream)
        return GLib.SOURCE_REMOVE

    def read_journal(self, stream):
        stream.read_line_async(GLib.PRIORITY_DEFAULT, None, self.journal_line)

    def journal_line(self, stream, result):
        try:
            line, _ = stream.read_line_finish(result)
        except GLib.Error:
            line = None
        if self.closing:
            return
        if not line:
            self.journal_stopped()
            return
        try:
            entry = parse_entry(line)
        except (ValueError, KeyError, TypeError):
            entry = None
        if entry:
            unit, *event = entry
            for drive in self.drives.values():
                if drive.unit == unit:
                    drive.journal_event(*event)
                    break
        self.read_journal(stream)

    def journal_stopped(self):
        self.journal = None
        self.journal_error = True
        for drive in self.drives.values():
            drive.clear_uploads()
            drive.download_info.clear()
        GLib.timeout_add_seconds(5, self.follow_journal)
        return GLib.SOURCE_REMOVE

    def render(self):
        now = time.monotonic()
        summary = []
        all_uploads = []
        all_downloads = []
        uploading = downloading = False
        upload_unknown = self.journal_error or self.log_level not in {"info", "debug", "trace"}
        warning = None
        if self.mount_error:
            warning = "Nelze zjistit připojené disky"
        elif self.drives and self.journal_error:
            warning = "Žurnál je nedostupný. Stav uploadu je neznámý."
        elif self.drives and self.log_level not in {"info", "debug", "trace"}:
            warning = f"Upload vyžaduje log: info (nastaveno: {self.log_level})"

        for target, drive in sorted(self.drives.items()):
            uploads, downloads, unconfirmed = drive.activity(now)
            all_uploads.extend(uploads)
            all_downloads.extend(downloads)
            up = bool(uploads) or drive.upload_until > now
            down = bool(downloads) or drive.download_until > now
            uploading |= up
            downloading |= down
            details = status(up, down)[1]
            if drive.monitor is None:
                warning = warning or "Cache je nedostupná. Stav downloadu je neznámý."
                details = ("Upload · " if up else "") + "Cache nedostupná"
            elif not up and upload_unknown:
                details = ("Download · " if down else "") + "Stav uploadu neznámý"
            if unconfirmed:
                warning = warning or "Chybí potvrzení výsledku uploadu."
                details = (details + " · " if up or down or drive.monitor is None else "") + "Upload nepotvrzen"
            summary.append(f"{target}  ·  {details}")
            for direction, transfers in (("Upload", uploads), ("Download", downloads)):
                if transfers:
                    summary.append(f"{direction} · aktivní soubory ({len(transfers)})")
                for name, percent in transfers:
                    if percent is not None:
                        summary.append(f"    {name or 'Soubor'} · {percent} %")

        icon, label = status(uploading, downloading)
        if not self.drives:
            icon, label = "disconnected", "Žádný disk Onedriver není připojen"
        if warning and not (uploading or downloading):
            icon, label = "warning", "Stav přenosů je neúplný"
        panel_progress = "  ".join(
            f"{arrow} {transfers[0][1]} %"
            for arrow, transfers in (("↑", all_uploads), ("↓", all_downloads))
            if len(transfers) == 1 and transfers[0][1] is not None
        )
        current = (icon, label, tuple(summary), warning, panel_progress)
        if current == self.previous:
            return GLib.SOURCE_CONTINUE
        self.previous = current
        self.indicator.set_icon_full(f"onedriver-{icon}", f"Onedriver — {label}")
        self.indicator.set_label(panel_progress, "")

        for item in self.menu.get_children():
            self.menu.remove(item)
        for text in [label, *summary, *([warning] if warning else [])]:
            item = Gtk.MenuItem.new_with_label(text)
            item.set_sensitive(False)
            self.menu.append(item)
        self.menu.append(Gtk.SeparatorMenuItem())
        quit_item = Gtk.MenuItem.new_with_label("Ukončit indikátor")
        quit_item.connect("activate", lambda _: self.quit())
        self.menu.append(quit_item)
        self.menu.show_all()
        return GLib.SOURCE_CONTINUE

    def quit(self):
        self.closing = True
        for drive in self.drives.values():
            drive.close()
        if self.journal is not None:
            self.journal.force_exit()
        Gtk.main_quit()
        return GLib.SOURCE_REMOVE


def status(uploading, downloading):
    return {
        (False, False): ("idle", "Bez přenosu"),
        (True, False): ("upload", "Upload"),
        (False, True): ("download", "Download"),
        (True, True): ("both", "Upload i download"),
    }[uploading, downloading]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="cesta ke konfiguraci Onedriveru")
    parser.add_argument("--cache-dir", type=Path, help="použít jiný kořen cache Onedriveru")
    args = parser.parse_args()
    try:
        cache_dir, log_level = config_options(args)
    except (OSError, TypeError, ValueError, yaml.YAMLError) as error:
        parser.exit(1, f"Onedriver: {error}\n")
    if not Gtk.init_check()[0]:
        parser.exit(1, "Onedriver: nelze se připojit ke grafické relaci.\n")
    tray = Tray(cache_dir, log_level)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, tray.quit)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, tray.quit)
    Gtk.main()


if __name__ == "__main__":
    main()
