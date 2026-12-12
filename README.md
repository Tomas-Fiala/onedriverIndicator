# Onedriver Indicator

A status tray indicator for Xubuntu and Xfce that shows file transfers from [onedriver](https://github.com/jstaf/onedriver), a Linux filesystem for Microsoft OneDrive.

The tray icon shows uploads, downloads, simultaneous transfers, idle status, or a disconnected drive. Open the menu to see the number of active files for each mount and progress for individual transfers. When one file is active in a direction and its progress is available, the indicator also sends the percentage to the panel. The current interface uses Czech status labels.

## Install on Xubuntu

Download `onedriver-indicator_0.1.0_all.deb` from the [latest GitHub release](https://github.com/Tomas-Fiala/onedriverIndicator/releases/latest). Install it from the download directory:

```bash
sudo apt install ./onedriver-indicator_0.1.0_all.deb
```

Open **Onedriver Indicator** from the applications menu or run `onedriver-indicator`. Make sure the Xfce panel contains the [Status Tray plugin](https://docs.xfce.org/xfce/xfce4-panel/systray). To start the indicator at login, add `onedriver-indicator` in **Session and Startup → Application Autostart**.

## Configure onedriver

The indicator was tested with [onedriver v0.15.0](https://github.com/jstaf/onedriver/releases/tag/v0.15.0). For upload monitoring and download percentages, run your mount as an [onedriver systemd user service](https://github.com/jstaf/onedriver#multiple-drives-and-starting-onedrive-on-login-via-systemd) and set the log level to `info` or more verbose in `${XDG_CONFIG_HOME:-$HOME/.config}/onedriver/config.yml`:

```yaml
log: info
```

If you changed the log level, restart the service once current transfers finish. For a mount at `~/Onedrive`:

```bash
unit=$(systemd-escape --template=onedriver@.service --path "$HOME/Onedrive")
systemctl --user restart "$unit"
```

Restart the indicator to reload its configuration. If onedriver uses a custom cache or configuration path, pass the corresponding `--cache-dir` or `--config` option to the indicator.

## How transfer detection works

- **Uploads** use the user journal to track upload starts, chunk offsets, and completion or failure. The displayed percentage advances at chunk boundaries. After 45 seconds without an update, the indicator marks an upload as unconfirmed. The entry expires after two minutes without an update. [Upload sessions](https://github.com/jstaf/onedriver/blob/v0.15.0/fs/upload_session.go) · [Upload manager](https://github.com/jstaf/onedriver/blob/v0.15.0/fs/upload_manager.go)
- **Downloads** are detected from temporary onedriver cache files. For downloads larger than 10 MiB, the indicator uses the size reported in the chunk logs and the bytes written to the cache. Reading a file already in the cache does not trigger a transfer. [Cache handling](https://github.com/jstaf/onedriver/blob/v0.15.0/fs/fs.go#L457-L543) · [Download chunks](https://github.com/jstaf/onedriver/blob/v0.15.0/fs/graph/drive_item.go#L125-L176)
- **File counts** cover observed active transfers. The user journal does not expose the pending upload queue, and downloads start on demand when applications read files.

## Run or build from source

```bash
sudo apt install python3-gi python3-yaml gir1.2-gtk-3.0 gir1.2-ayatanaappindicator3-0.1
./onedriver-indicator.py
```

Build the Debian package with `dpkg-deb`:

```bash
./packaging/build-deb.sh
```

The generated package is written to `dist/`.
